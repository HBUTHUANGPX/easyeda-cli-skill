"""
Issue #25: Unified PCB net-role classification table shared across
`routing_strategy.py` and `scoring.py`.

Combines evidence from:
  1. Explicit manual declarations (`netRoles` / `declared_roles`)
  2. Active traceable constraints (`pcb-constraints/1.0`)
  3. Pin roles (`pinName` / `pinRole`) and circuit topology (e.g., MCU BOOT0
     pulldown strap vs power-converter bootstrap capacitor to SW/inductor,
     ESD inline devices, series resistors, LED/config straps, decoupling caps)
  4. Unified protocol/signal naming heuristics (lowest precedence)

Hard guarantees:
- Outputs provenance (`sources`), `confidence`, `conflicts`, and `isCriticalSignal`
  so `routing-strategy` and `pcb-score` NEVER disagree on net roles.
- Never misclassifies an MCU BOOT0 pulldown strap as `power_switching_loop`,
  while still detecting genuine DC-DC bootstrap capacitors tied to SW/inductor.
- Marks insufficient-evidence nets as `unknown` with `autorouteAllowed = False`
  (never silently dumping unknown nets into `general_low_speed` autorouting).
- Once a net's role is established by declaration, constraint, or pin/topology
  evidence, renaming the net to any arbitrary alias preserves its role, lock
  status, critical-path membership, score, and routing rank.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .snapshot import load_pcb_snapshot
from .trace_graph import GND_NET_RX, POWER_NET_RX

NET_ROLES_SCHEMA_VERSION = "pcb-net-roles/1.0"

# Canonical role definitions: (role, priorityTier, lockAfterManualRoute, isCriticalSignal)
ROLE_SPECS: Dict[str, Tuple[int, bool, bool]] = {
    "input_protection": (1, True, True),
    "local_decoupling": (2, True, True),
    "power_switching_loop": (3, True, True),
    "high_impedance_analog": (4, True, True),
    "clock_and_differential": (5, True, True),
    "power_rail": (6, True, False),
    "ground": (6, True, False),
    "general_low_speed": (7, False, False),
    "unknown": (7, True, False),
}

# Friendly aliases accepted in manual declarations
ROLE_ALIASES: Dict[str, str] = {
    "esd": "input_protection",
    "protection": "input_protection",
    "input_protection": "input_protection",
    "decoupling": "local_decoupling",
    "local_decoupling": "local_decoupling",
    "switching": "power_switching_loop",
    "switch": "power_switching_loop",
    "bootstrap": "power_switching_loop",
    "power_switching_loop": "power_switching_loop",
    "analog": "high_impedance_analog",
    "high_z": "high_impedance_analog",
    "high_impedance_analog": "high_impedance_analog",
    "clock": "clock_and_differential",
    "clk": "clock_and_differential",
    "diff": "clock_and_differential",
    "differential": "clock_and_differential",
    "can": "clock_and_differential",
    "spi": "clock_and_differential",
    "sync": "clock_and_differential",
    "i2c": "clock_and_differential",
    "high_speed": "clock_and_differential",
    "clock_and_differential": "clock_and_differential",
    "power": "power_rail",
    "power_rail": "power_rail",
    "pwr": "power_rail",
    "gnd": "ground",
    "ground": "ground",
    "low_speed": "general_low_speed",
    "gpio": "general_low_speed",
    "strap": "general_low_speed",
    "config": "general_low_speed",
    "general_low_speed": "general_low_speed",
    "unknown": "unknown",
}

ESD_REF_RX = re.compile(r"^(?:TVS|ESD|D_ESD|U_ESD)\d*$", re.IGNORECASE)
RESISTOR_REF_RX = re.compile(r"^(?:R|RN)(?:\d+[A-Z]?|_[A-Z0-9_]+)$", re.IGNORECASE)
CAP_REF_RX = re.compile(r"^C(?:\d+[A-Z]?|_[A-Z0-9_]+|IN\d*|OUT\d*|BST\d*|BOOT\d*)$", re.IGNORECASE)
INDUCTOR_REF_RX = re.compile(r"^(?:L|FB)(?:\d+[A-Z]?|_[A-Z0-9_]+)$", re.IGNORECASE)
LED_REF_RX = re.compile(r"^(?:LED|DS)\d+[A-Z]?$", re.IGNORECASE)
SWITCH_REF_RX = re.compile(r"^(?:SW|KEY|BTN)\d+[A-Z]?$", re.IGNORECASE)
TRANSISTOR_REF_RX = re.compile(r"^Q\d+[A-Z]?$", re.IGNORECASE)
IC_REF_RX = re.compile(r"^(?:U|IC)\d*[A-Z0-9_]*$", re.IGNORECASE)
CRYSTAL_REF_RX = re.compile(r"^(?:Y|X|XTAL)\d+$", re.IGNORECASE)

# Pin-name / pin-role patterns
BOOT_STRAP_PIN_RX = re.compile(r"(?:^|[^A-Z0-9])(?:BOOT\d+|PB\d+[_-]?BOOT\d*|STRAP|CFG\d*|MODE\d*)(?:$|[^A-Z0-9])", re.IGNORECASE)
BOOTSTRAP_CAP_PIN_RX = re.compile(r"(?:^|[^A-Z0-9])(?:BST\d*|CBST\d*|VBST\d*|BOOT_?CAP|HS_?BOOT|BUCK_?BOOT|BOOST_?BOOT)(?:$|[^A-Z0-9])", re.IGNORECASE)
SW_PIN_RX = re.compile(r"(?:^|[^A-Z0-9])(?:SW\d*|LX\d*|PH\d*|PHASE\d*|SWITCH\d*)(?:$|[^A-Z0-9])", re.IGNORECASE)
CLK_DIFF_PIN_RX = re.compile(
    r"(?:^|[^A-Z0-9])(?:CAN[_-]?[HL]|CANH|CANL|CAN[_-]?TX|CAN[_-]?RX|CANFD|"
    r"SCK\d*|SCLK\d*|SPI\d*[_-]?(?:SCK|CLK|MISO|MOSI|CSN?|NSS)|MISO\d*|MOSI\d*|"
    r"FSYNC\d*|SYNC\d*|CLK\d*|CLOCK|MCLK|BCLK|XTAL\d*|OSC[_-]?(?:IN|OUT)?|HSE|LSE|"
    r"USB[_-]?D[PM]|D[PM]|ETH[_-]?[RT]X[PN]?|LVDS|MIPI|HDMI|DDR|RS485[_-]?[AB]|"
    r"SWDIO|SWCLK|JTAG|TCK|TMS|TDI|TDO|I2C\d*[_-]?(?:SCL|SDA)|SCL\d*|SDA\d*|NRST|RESET)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
HIGH_Z_PIN_RX = re.compile(
    r"(?:^|[^A-Z0-9])(?:TRIG\d*|THR\d*|THRESH|CTRL|DIS\d*|FB\d*|VFB|COMP|SENSE|AIN\d*|ADC\d*|VREF|NTC|TIMING|ISEN|VSEN)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
LOW_SPEED_PIN_RX = re.compile(
    r"(?:^|[^A-Z0-9])(?:GPIO\d*|LED\d*|BTN\d*|KEY\d*|EN\d*|SHDN|PG|PGOOD|FAULT|STAT\d*|CC[12]|INT\d*|DRDY\d*)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
POWER_PIN_RX = re.compile(
    r"(?:^|[^A-Z0-9])(?:VCC\d*|VDD[A-Z0-9]*|VIN\d*|VBUS\d*|VBAT\d*|VOUT\d*|VSYS|VMOT|AVDD|DVDD|PVDD|VREG|VPP)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
GND_PIN_RX = re.compile(
    r"(?:^|[^A-Z0-9])(?:GND\d*|AGND|DGND|PGND|SGND|VSS[A-Z0-9]*|VEE\d*|EP|EPAD|THERMAL_?PAD)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)

# Unified net-name heuristics (STRICT: no bare BOOT -> switching!)
SW_NET_NAME_RX = re.compile(r"(?:^SW\d*$|SWITCH|^LX\d*$|^PH\d*$|BUCK_SW|BOOST_SW|(?:^|_)C?V?BST\d*$)", re.IGNORECASE)
ESD_NET_NAME_RX = re.compile(r"(?:ESD|TVS|VBUS_IN|USB_IN|PROT|CLAMP)", re.IGNORECASE)
HIGH_Z_NET_NAME_RX = re.compile(r"(?:TRIG|THR|THRESH|CTRL|DIS\d*$|FB\d*$|VFB|COMP|SENSE|AIN|ADC|VREF|NTC|TIMING|RC_)", re.IGNORECASE)
DIFF_CLK_NET_NAME_RX = re.compile(
    r"(?:USB_D[PM]|(?:^|_)D[PM]$|"
    r"(?:^|_)CAN\d*[_-]?[HL](?:$|_|\d)|^CAN[HL]\d*$|"
    r"ETH_[RT]X[PN]|LVDS|MIPI|HDMI|DDR|RS485|"
    r"(?:^|_)RF(?:$|_|\d)|(?:^|_)ANT(?:$|_|\d)|(?:^|_)DIFF(?:$|_|\d)|TUNED|SERP|MATCH|"
    r"(?:^|_)SPI\d*[_-]?(?:SCK|CLK|MISO|MOSI|CSN?|NSS)\d*$|"
    r"^(?:SCK|SCLK|MISO|MOSI)\d*$|"
    r"(?:^|_)(?:FSYNC|SYNC)\d*$|^SY[AB]\d*$|^FS\d+$|^CK\d+[AB]?$|"
    r"(?:^|_)(?:SWDIO|SWCLK|JTAG|TCK|TMS|TDI|TDO|NRST|RESET|RSTC?)(?:$|_|\d)|"
    r"(?:^|_)(?:CLK|CLOCK|XTAL|OSC|HSE|LSE|MCLK|SCL|SDA)\d*(?:$|_|\d))",
    re.IGNORECASE,
)
LOW_SPEED_NET_NAME_RX = re.compile(
    r"(?:^CC[12]$|^LED_|^BASE_DRV$|^EMIT_|^BTN_|^KEY_|^GPIO\d*|^BOOT[01]$|^OUT\d*$|(?:^|_)LOW(?:$|_|SPEED)|^SIG_LOW\d*$)",
    re.IGNORECASE,
)
PROTOCOL_IMPEDANCE_NAME_RX = re.compile(
    r"(?:USB_D|CAN[_-]?[HL]|^CAN[HL]\d*$|ETH_|LVDS|MIPI|HDMI|DDR|(?:^|_)RF(?:$|_|\d)|(?:^|_)ANT(?:$|_|\d))",
    re.IGNORECASE,
)
POWER_IC_ROLE_RX = re.compile(r"(?:buck|boost|dcdc|dc-dc|smps|regulator|pmic|gate_?driver|switcher)", re.IGNORECASE)


def normalize_role_name(raw_role: str) -> str:
    low = str(raw_role or "").strip().lower()
    if low in ROLE_SPECS:
        return low
    if low in ROLE_ALIASES:
        return ROLE_ALIASES[low]
    raise ValueError(f"Unsupported net role '{raw_role}' (expected one of {sorted(ROLE_SPECS)})")


def _extract_declared_roles(
    snap: Dict[str, Any],
    constraints_rep: Optional[Dict[str, Any]],
    declared_roles: Optional[Any],
) -> Dict[str, Dict[str, Any]]:
    """Collect explicit net-role declarations from argument, snapshot, and constraints."""
    out: Dict[str, Dict[str, Any]] = {}

    def _ingest(src_obj: Any, origin: str) -> None:
        if src_obj is None:
            return
        if isinstance(src_obj, dict):
            for net_k, val in src_obj.items():
                nname = str(net_k).strip()
                if not nname:
                    continue
                if isinstance(val, str):
                    out[nname] = {"role": normalize_role_name(val), "origin": origin, "protocol": None, "critical": None}
                elif isinstance(val, dict) and val.get("role"):
                    out[nname] = {
                        "role": normalize_role_name(val["role"]),
                        "origin": str(val.get("source") or origin),
                        "protocol": val.get("protocol"),
                        "critical": val.get("critical") if isinstance(val.get("critical"), bool) else None,
                        "lock": val.get("lock") if isinstance(val.get("lock"), bool) else None,
                        "reason": str(val.get("reason") or ""),
                    }
        elif isinstance(src_obj, list):
            for item in src_obj:
                if not isinstance(item, dict):
                    continue
                nname = str(item.get("net") or "").strip()
                if nname and item.get("role"):
                    out[nname] = {
                        "role": normalize_role_name(item["role"]),
                        "origin": str(item.get("source") or origin),
                        "protocol": item.get("protocol"),
                        "critical": item.get("critical") if isinstance(item.get("critical"), bool) else None,
                        "lock": item.get("lock") if isinstance(item.get("lock"), bool) else None,
                        "reason": str(item.get("reason") or ""),
                    }

    if isinstance(constraints_rep, dict):
        _ingest(constraints_rep.get("netRoles"), "constraints.netRoles")
    _ingest(snap.get("netRoles"), "snapshot.netRoles")
    _ingest(declared_roles, "explicit_declared_roles")
    return out


def classify_pcb_nets(
    snapshot_or_path: Any,
    *,
    constraints_rep: Optional[Dict[str, Any]] = None,
    declared_roles: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Build the single shared net-role table used by both `routing_strategy` and `scoring`.

    Returns:
      {
        "schemaVersion": "pcb-net-roles/1.0",
        "nets": { net_name: { ... } },
        "criticalSignalNets": [...],
        "unknownNets": [...],
        "conflictCount": int,
        "conflicts": [...]
      }
    """
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )

    comps = snap.get("components") or []
    comp_by_des: Dict[str, Dict[str, Any]] = {c["designator"]: c for c in comps}
    pads_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for c in comps:
        for p in c.get("pads") or []:
            n = p.get("net") or ""
            if n:
                pads_by_net.setdefault(n, []).append(
                    {
                        "designator": c["designator"],
                        "footprint": c.get("footprint", ""),
                        "componentRole": str(c.get("componentRole") or ""),
                        "value": str(c.get("value") or ""),
                        "dnp": bool(c.get("dnp")),
                        **p,
                    }
                )
    for n in (snap.get("nets") or {}).keys():
        if n:
            pads_by_net.setdefault(n, [])

    # Pre-index 2-pin passive bridges: resistor/capacitor/inductor other-end nets
    comp_nets_map: Dict[str, List[str]] = {}
    for c in comps:
        des = c["designator"]
        c_nets = [p.get("net") or "" for p in c.get("pads") or [] if p.get("net")]
        comp_nets_map[des] = c_nets

    def _other_nets_through(des: str, this_net: str) -> List[str]:
        return [x for x in comp_nets_map.get(des, []) if x and x != this_net]

    # Pre-collect active & inactive constraints per net
    active_c_by_net: Dict[str, List[Dict[str, Any]]] = {}
    inactive_c_by_net: Dict[str, List[Dict[str, Any]]] = {}
    if isinstance(constraints_rep, dict):
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            is_act = bool(app.get("active"))
            if str(c.get("confirmationStatus") or "").strip().lower() == "waived":
                continue
            t = c.get("target") or {}
            kind = str(t.get("kind") or "").strip().lower()
            ref = t.get("ref")
            nets_hit: List[str] = []
            if kind == "net" and isinstance(ref, str) and ref.strip():
                nets_hit.append(ref.strip())
            elif kind == "net_pair" and isinstance(ref, list):
                nets_hit.extend(str(x).strip() for x in ref if isinstance(x, str) and x.strip())
            elif kind in ("pad_pair", "loop") and isinstance(ref, dict) and ref.get("net"):
                nets_hit.append(str(ref["net"]).strip())
            for nh in nets_hit:
                if is_act:
                    active_c_by_net.setdefault(nh, []).append(c)
                else:
                    inactive_c_by_net.setdefault(nh, []).append(c)

    decl_map = _extract_declared_roles(snap, constraints_rep, declared_roles)

    # Identify known switching nodes (connected to an inductor + IC/switch pin, or declared switching)
    known_sw_nets: Set[str] = set()
    for n, plist in pads_by_net.items():
        if n in decl_map and decl_map[n]["role"] == "power_switching_loop":
            known_sw_nets.add(n)
            continue
        has_ind = any(INDUCTOR_REF_RX.match(p["designator"]) for p in plist)
        has_sw_pin = any(
            SW_PIN_RX.search(str(p.get("pinName") or "") + " " + str(p.get("pinRole") or ""))
            for p in plist
        )
        if has_ind and (has_sw_pin or any(IC_REF_RX.match(p["designator"]) or TRANSISTOR_REF_RX.match(p["designator"]) for p in plist)):
            known_sw_nets.add(n)
        elif SW_NET_NAME_RX.search(n) and (has_ind or has_sw_pin):
            known_sw_nets.add(n)

    # Helper: infer pin-role vote and topology vote for a net
    def _infer_pin_vote(net: str, plist: List[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str], List[str]]:
        """Return (role, subtype, evidence_notes) from pad pinName / pinRole metadata."""
        notes: List[str] = []
        votes: List[Tuple[str, str]] = []
        for p in plist:
            ptext = f"{p.get('pinName') or ''} {p.get('pinRole') or ''}".strip()
            if not ptext:
                continue
            des = p["designator"]
            c_info = comp_by_des.get(des) or {}
            c_meta = f"{p.get('componentRole') or ''} {c_info.get('value') or ''} {c_info.get('mpn') or ''}".lower()
            is_power_ic = bool(POWER_IC_ROLE_RX.search(c_meta))
            # Check power-IC bootstrap pins BEFORE MCU BOOT_STRAP_PIN_RX so dual-channel buck BOOT1 is never misclassified as MCU strap!
            if BOOTSTRAP_CAP_PIN_RX.search(ptext) or (re.search(r"\bBOOT\d*\b", ptext, re.IGNORECASE) and is_power_ic):
                votes.append(("power_switching_loop", "power_bootstrap_pin"))
                notes.append(f"pin {des}.{p.get('pad')} ({ptext}) on power IC -> bootstrap node")
            elif BOOT_STRAP_PIN_RX.search(ptext):
                votes.append(("general_low_speed", "mcu_boot_strap"))
                notes.append(f"pin {des}.{p.get('pad')} ({ptext}) -> MCU config/boot strap")
            elif SW_PIN_RX.search(ptext) and (is_power_ic or any(INDUCTOR_REF_RX.match(x["designator"]) for x in plist)):
                votes.append(("power_switching_loop", "switching_node"))
                notes.append(f"pin {des}.{p.get('pad')} ({ptext}) -> switching node")
            elif CLK_DIFF_PIN_RX.search(ptext):
                votes.append(("clock_and_differential", "protocol_or_clock_pin"))
                notes.append(f"pin {des}.{p.get('pad')} ({ptext}) -> clock/protocol signal")
            elif HIGH_Z_PIN_RX.search(ptext):
                votes.append(("high_impedance_analog", "analog_or_timing_pin"))
                notes.append(f"pin {des}.{p.get('pad')} ({ptext}) -> high-Z/analog node")
            elif GND_PIN_RX.search(ptext):
                votes.append(("ground", "ground_pin"))
                notes.append(f"pin {des}.{p.get('pad')} ({ptext}) -> ground")
            elif POWER_PIN_RX.search(ptext):
                votes.append(("power_rail", "power_pin"))
                notes.append(f"pin {des}.{p.get('pad')} ({ptext}) -> power rail")
            elif LOW_SPEED_PIN_RX.search(ptext):
                votes.append(("general_low_speed", "low_speed_pin"))
                notes.append(f"pin {des}.{p.get('pad')} ({ptext}) -> low-speed/GPIO")
        if not votes:
            return None, None, []
        # Highest urgency role among pin votes wins (tier ascending)
        votes.sort(key=lambda x: ROLE_SPECS[x[0]][0])
        return votes[0][0], votes[0][1], notes

    def _is_gnd_or_pwr_net_basic(nname: str) -> bool:
        if nname in decl_map:
            return decl_map[nname]["role"] in ("ground", "power_rail", "local_decoupling")
        if GND_NET_RX.match(nname) or POWER_NET_RX.match(nname):
            return True
        for p in pads_by_net.get(nname, []):
            ptext = f"{p.get('pinName') or ''} {p.get('pinRole') or ''}".strip()
            if ptext and (GND_PIN_RX.search(ptext) or POWER_PIN_RX.search(ptext)):
                return True
        return False

    def _infer_topology_vote(net: str, plist: List[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str], List[str]]:
        """Return (role, subtype, evidence_notes) purely from circuit topology."""
        notes: List[str] = []
        des_set = {p["designator"] for p in plist}

        # 1) ESD device connected to non-GND net
        if any(ESD_REF_RX.match(d) for d in des_set) and not GND_NET_RX.match(net):
            notes.append("Connected to ESD/TVS protection device")
            return "input_protection", "esd_device_node", notes

        # 2) Switching node (inductor + IC/transistor switch)
        if net in known_sw_nets:
            notes.append("Connected to switching inductor and active switch/IC")
            return "power_switching_loop", "inductor_switch_node", notes

        # 3) Power bootstrap capacitor topology: cap bridging this net <-> known switching node (or inductor)
        for p in plist:
            des = p["designator"]
            if CAP_REF_RX.match(des) and not p.get("dnp"):
                others = _other_nets_through(des, net)
                if any(on in known_sw_nets for on in others):
                    notes.append(f"Bootstrap capacitor '{des}' bridges to switching node {others}")
                    return "power_switching_loop", "power_bootstrap_cap", notes

        # 4) Crystal oscillator pins
        if any(CRYSTAL_REF_RX.match(d) for d in des_set):
            notes.append("Connected to crystal/resonator component")
            return "clock_and_differential", "crystal_node", notes

        # 5) MCU BOOT0/config strap pulldown/pullup topology:
        #    Connects IC/connector pin(s) + pulldown/pullup resistor(s) to GND/PWR, with NO bootstrap cap to SW/L!
        has_pull_res = False
        for p in plist:
            des = p["designator"]
            if RESISTOR_REF_RX.match(des) and not p.get("dnp"):
                others = _other_nets_through(des, net)
                if others and all(_is_gnd_or_pwr_net_basic(on) for on in others):
                    has_pull_res = True
        has_cap_to_sw = any(
            CAP_REF_RX.match(p["designator"]) and any(on in known_sw_nets for on in _other_nets_through(p["designator"], net))
            for p in plist
        )
        non_passive_des = [d for d in des_set if not RESISTOR_REF_RX.match(d) and not CAP_REF_RX.match(d)]
        if has_pull_res and not has_cap_to_sw and len(non_passive_des) <= 2 and all(
            not POWER_IC_ROLE_RX.search(str(comp_by_des.get(d, {}).get("componentRole") or ""))
            for d in non_passive_des
        ):
            # Only emit config_strap if the net isn't obviously a crystal/clock/high-Z pin
            pin_r, _, _ = _infer_pin_vote(net, plist)
            if pin_r in (None, "general_low_speed"):
                # Specifically distinguish boot/CC/LED/switch straps from arbitrary single-resistor signal nets
                # (Do NOT include SW\d* here — tactile switches are already matched via SWITCH_REF_RX on designators,
                # while SW1 with a pulldown on a converter board is a switching node!)
                has_boot_or_strap_hint = (
                    bool(re.match(r"^(?:BOOT\d*|CC[12]|STRAP|CFG|MODE|EN)$", net, re.IGNORECASE))
                    or any(LED_REF_RX.match(d) or SWITCH_REF_RX.match(d) or TRANSISTOR_REF_RX.match(d) for d in des_set)
                    or any(BOOT_STRAP_PIN_RX.search(str(p.get("pinName") or "") + " " + str(p.get("pinRole") or "")) for p in plist)
                )
                if has_boot_or_strap_hint:
                    notes.append("Single/config node with pulldown/pullup resistor to GND/PWR and no bootstrap cap to SW/inductor")
                    return "general_low_speed", "config_or_boot_strap_pulldown", notes

        # 6) LED / switch / BJT discrete low-speed driver topology
        if any(LED_REF_RX.match(d) or SWITCH_REF_RX.match(d) or TRANSISTOR_REF_RX.match(d) for d in des_set):
            if not any(HIGH_Z_PIN_RX.search(str(p.get("pinName") or "")) for p in plist) and not HIGH_Z_NET_NAME_RX.search(net):
                notes.append("Discrete LED/switch/transistor low-speed drive node")
                return "general_low_speed", "discrete_low_speed_drive", notes

        # 7) Decoupling-cap bridge topology: net connects >=1 IC/regulator + >=1 cap to GND (suggests power rail when non-signal)
        caps_to_gnd = [
            p["designator"]
            for p in plist
            if CAP_REF_RX.match(p["designator"])
            and not p.get("dnp")
            and any(GND_NET_RX.match(on) for on in _other_nets_through(p["designator"], net))
        ]
        if len(caps_to_gnd) >= 2 and any(IC_REF_RX.match(d) for d in des_set):
            notes.append(f"Connected to IC and {len(caps_to_gnd)} bypass capacitors to GND ({sorted(set(caps_to_gnd))})")
            return "power_rail", "bypass_cap_rail_topology", notes

        return None, None, []

    def _infer_constraint_vote(net: str) -> Tuple[Optional[str], List[str]]:
        clist = active_c_by_net.get(net, [])
        if not clist:
            return None, []
        notes: List[str] = []
        votes: List[str] = []
        for c in clist:
            cid = str(c.get("id") or "")
            if c.get("netRole"):
                votes.append(normalize_role_name(c["netRole"]))
                notes.append(f"constraint {cid} explicit netRole={c['netRole']}")
                continue
            method = str(c.get("measurementMethod") or "").strip().lower()
            if method in ("differential_impedance", "single_ended_impedance", "length_mismatch"):
                votes.append("clock_and_differential")
                notes.append(f"constraint {cid} ({method})")
            elif method in ("pad_center_to_center", "pad_edge_to_edge", "routed_copper_path"):
                if _is_gnd_or_pwr_net_basic(net):
                    votes.append("local_decoupling")
                    notes.append(f"constraint {cid} ({method}) on power rail")
        if not votes:
            return None, []
        votes.sort(key=lambda r: ROLE_SPECS[r][0])
        return votes[0], notes

    def _infer_name_vote(net: str) -> Tuple[Optional[str], List[str]]:
        if ESD_NET_NAME_RX.search(net):
            return "input_protection", [f"name '{net}' matches ESD/protection pattern"]
        if GND_NET_RX.match(net):
            return "ground", [f"name '{net}' matches GND pattern"]
        if POWER_NET_RX.match(net):
            return "power_rail", [f"name '{net}' matches power rail pattern"]
        if SW_NET_NAME_RX.search(net):
            return "power_switching_loop", [f"name '{net}' matches switching node pattern"]
        if DIFF_CLK_NET_NAME_RX.search(net):
            return "clock_and_differential", [f"name '{net}' matches clock/SPI/CAN/sync/diff pattern"]
        if HIGH_Z_NET_NAME_RX.search(net):
            return "high_impedance_analog", [f"name '{net}' matches high-Z/analog/timing pattern"]
        if LOW_SPEED_NET_NAME_RX.search(net):
            return "general_low_speed", [f"name '{net}' matches low-speed/config pattern"]
        return None, []

    # First pass: classify each net from manual -> constraint -> pin_role -> topology -> name
    prelim: Dict[str, Dict[str, Any]] = {}
    for net in sorted(pads_by_net.keys()):
        plist = pads_by_net[net]
        m_decl = decl_map.get(net)
        c_role, c_notes = _infer_constraint_vote(net)
        p_role, p_sub, p_notes = _infer_pin_vote(net, plist)
        t_role, t_sub, t_notes = _infer_topology_vote(net, plist)
        n_role, n_notes = _infer_name_vote(net)

        candidates: List[Tuple[str, str, List[str]]] = []
        if m_decl is not None:
            candidates.append(("manual_declaration", m_decl["role"], [f"declared via {m_decl['origin']}"]))
        if c_role is not None:
            candidates.append(("constraint", c_role, c_notes))
        if p_role is not None:
            candidates.append(("pin_role", p_role, p_notes))
        if t_role is not None:
            candidates.append(("topology", t_role, t_notes))
        if n_role is not None:
            candidates.append(("name_heuristic", n_role, n_notes))

        prelim[net] = {
            "m_decl": m_decl,
            "c_role": c_role,
            "p_role": p_role,
            "p_sub": p_sub,
            "t_role": t_role,
            "t_sub": t_sub,
            "n_role": n_role,
            "candidates": candidates,
        }

    # Second pass: fixpoint BFS propagation of strong roles across 2-pin non-DNP series resistors!
    # (e.g., MCU SCK pin -> CK2A -> R7 (series) -> SCK2 -> IMU SCK pin, supporting multi-hop chains)
    # Exclude parallel differential terminators bridging two pins of the same IC/connector!
    series_edges: List[Tuple[str, str, str]] = []
    for c in comps:
        des = c["designator"]
        if not RESISTOR_REF_RX.match(des) or c.get("dnp"):
            continue
        cpads = [p for p in c.get("pads") or [] if p.get("net")]
        if len(cpads) != 2:
            continue
        na, nb = cpads[0]["net"], cpads[1]["net"]
        if not na or not nb or na == nb:
            continue
        if _is_gnd_or_pwr_net_basic(na) or _is_gnd_or_pwr_net_basic(nb):
            continue
        # Block parallel termination resistors bridging two pins of the same IC/connector
        devs_a = {p["designator"] for p in pads_by_net.get(na, []) if p["designator"] != des and not RESISTOR_REF_RX.match(p["designator"]) and not CAP_REF_RX.match(p["designator"])}
        devs_b = {p["designator"] for p in pads_by_net.get(nb, []) if p["designator"] != des and not RESISTOR_REF_RX.match(p["designator"]) and not CAP_REF_RX.match(p["designator"])}
        if devs_a & devs_b:
            continue
        series_edges.append((des, na, nb))

    series_propagated: Dict[str, Tuple[str, str]] = {}
    changed_prop = True
    while changed_prop:
        changed_prop = False
        for des, na, nb in series_edges:
            for src_n, dst_n in ((na, nb), (nb, na)):
                sp = prelim.get(src_n)
                dp = prelim.get(dst_n)
                if not sp or not dp:
                    continue
                src_strong = sp["m_decl"]["role"] if sp["m_decl"] else (sp["c_role"] or sp["p_role"] or (series_propagated[src_n][0] if src_n in series_propagated else None))
                dst_strong = dp["m_decl"]["role"] if dp["m_decl"] else (dp["c_role"] or dp["p_role"])
                if src_strong in ("clock_and_differential", "high_impedance_analog") and dst_strong is None and dst_n not in series_propagated:
                    series_propagated[dst_n] = (src_strong, f"series resistor '{des}' from {src_strong} net '{src_n}'")
                    changed_prop = True

    nets_out: Dict[str, Dict[str, Any]] = {}
    all_conflicts: List[Dict[str, Any]] = []
    critical_signal_nets: List[str] = []
    unknown_nets: List[str] = []

    for net in sorted(pads_by_net.keys()):
        info = prelim[net]
        candidates = list(info["candidates"])
        if net in series_propagated:
            prop_role, prop_note = series_propagated[net]
            # Insert topology propagation BEFORE name_heuristic
            ins_idx = next((i for i, x in enumerate(candidates) if x[0] == "name_heuristic"), len(candidates))
            candidates.insert(ins_idx, ("topology_series_propagation", prop_role, [prop_note]))

        m_decl = info["m_decl"]
        if not candidates:
            resolved_role = "unknown"
            primary_source = "none"
            confidence = "low"
            evidence_insufficient = True
        else:
            # Precedence: manual_declaration > constraint > pin_role > topology > topology_series_propagation > name_heuristic
            # Special rule: confirmed power_bootstrap_cap topology (cap bridging to known SW/inductor) outranks
            # generic MCU `mcu_boot_strap` pin heuristic (e.g. buck converter pin named BOOT1)!
            primary_source, resolved_role, _ = candidates[0]
            if primary_source == "pin_role" and info["p_sub"] == "mcu_boot_strap" and info["t_sub"] == "power_bootstrap_cap":
                primary_source = "topology"
                resolved_role = "power_switching_loop"
            evidence_insufficient = False

            # Upgrade power_rail to local_decoupling if constraint marks decoupling on a declared/pin power rail
            if resolved_role == "power_rail" and info["c_role"] == "local_decoupling":
                resolved_role = "local_decoupling"
                primary_source = "constraint"

            if primary_source in ("manual_declaration", "constraint"):
                confidence = "high"
            elif primary_source == "pin_role":
                confidence = "high"
            elif primary_source in ("topology", "topology_series_propagation"):
                confidence = "high" if any(r == resolved_role for s, r, _ in candidates[1:]) else "medium"
            else:
                # Name heuristic only
                confidence = "medium"

        # Detect conflicts between distinct evidence sources
        conflicts: List[Dict[str, Any]] = []
        distinct_votes: Dict[str, List[str]] = {}
        for s_name, s_role, _ in candidates:
            # Treat power_rail vs local_decoupling as refinement, not conflict
            canon_r = "power_rail" if s_role == "local_decoupling" else s_role
            distinct_votes.setdefault(canon_r, []).append(s_name)
        if len(distinct_votes) >= 2:
            c_rec = {
                "net": net,
                "votes": {r: srcs for r, srcs in sorted(distinct_votes.items())},
                "resolvedRole": resolved_role,
                "resolvedBy": primary_source,
                "message": (
                    f"Net '{net}' has conflicting role signals ({distinct_votes}); "
                    f"resolved to '{resolved_role}' via '{primary_source}'"
                ),
            }
            conflicts.append(c_rec)
            all_conflicts.append(c_rec)

        tier, default_lock, default_crit = ROLE_SPECS[resolved_role]
        # Allow explicit declaration overrides for critical / lock if specified
        lock_after = default_lock
        is_crit = default_crit
        if m_decl is not None:
            if m_decl.get("lock") is not None:
                lock_after = bool(m_decl["lock"])
            if m_decl.get("critical") is not None:
                is_crit = bool(m_decl["critical"])

        # Inactive constraints suppress protocol-missing warnings on explicitly unused pins (e.g. power-only USB D+/D-)
        has_inactive_c = bool(inactive_c_by_net.get(net))
        has_active_c = bool(active_c_by_net.get(net))
        if has_inactive_c and not has_active_c and m_decl is None:
            is_crit = False

        # Name-independent protocol hint (uses declared protocol, pinName/pinRole when pin-detected, or net name ONLY when name-heuristic!)
        proto_hint = (m_decl or {}).get("protocol")
        needs_impedance_spec = False
        if resolved_role == "clock_and_differential" and not has_inactive_c:
            if proto_hint and re.search(r"(?:USB|CAN|ETH|LVDS|MIPI|HDMI|DDR|RF|ANT)", str(proto_hint), re.IGNORECASE):
                needs_impedance_spec = True
            elif primary_source == "pin_role":
                pin_blob = " ".join(f"{p.get('pinName') or ''} {p.get('pinRole') or ''}" for p in pads_by_net.get(net, []))
                if PROTOCOL_IMPEDANCE_NAME_RX.search(pin_blob):
                    needs_impedance_spec = True
            elif m_decl is None and primary_source == "name_heuristic" and PROTOCOL_IMPEDANCE_NAME_RX.search(net):
                needs_impedance_spec = True

        if is_crit:
            critical_signal_nets.append(net)
        if resolved_role == "unknown":
            unknown_nets.append(net)

        nets_out[net] = {
            "net": net,
            "role": resolved_role,
            "group": resolved_role,
            "priorityTier": tier,
            "lockAfterManualRoute": lock_after,
            "autorouteAllowed": not lock_after,
            "isCriticalSignal": is_crit,
            "isPowerOrGround": resolved_role in ("power_rail", "ground", "local_decoupling"),
            "evidenceInsufficient": evidence_insufficient,
            "primarySource": primary_source,
            "confidence": confidence,
            "sources": [{"source": s, "role": r, "notes": ns} for s, r, ns in candidates],
            "conflicts": conflicts,
            "protocol": proto_hint,
            "needsProtocolImpedanceSpec": needs_impedance_spec,
            "hasInactiveConstraint": has_inactive_c,
        }

    return {
        "schemaVersion": NET_ROLES_SCHEMA_VERSION,
        "designId": snap.get("designId", ""),
        "contentDigest": snap["contentDigest"],
        "nets": nets_out,
        "criticalSignalNets": sorted(critical_signal_nets),
        "unknownNets": sorted(unknown_nets),
        "conflictCount": len(all_conflicts),
        "conflicts": all_conflicts,
    }
