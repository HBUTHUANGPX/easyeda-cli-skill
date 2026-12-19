"""
Issue #12: Netlist-driven functional partitioning, weighted signal clustering
(down-weighting high-fanout power/GND nets so independent subcircuits sharing
VCC/GND are NEVER falsely merged), priority mechanical/interface placement,
plug-direction & lock-conflict checks, editable group manifest, and offline SVG.

Strictly read-only: outputs reviewable recommendations without moving confirmed parts.
"""

from __future__ import annotations

import html
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .snapshot import load_pcb_snapshot
from .trace_graph import GND_NET_RX, POWER_NET_RX, _dist

PARTITION_SCHEMA_VERSION = "pcb-layout-partition/1.0"

MECH_LOCK_PRIORITY_RX = re.compile(r"^(?:H|MH|FID|J|USB|CON|CN|JP|P|SW|BTN|KEY|LED)(?:\d+|_[A-Za-z0-9_]+)?$", re.IGNORECASE)
USB_FP_RX = re.compile(r"(?:USB|TYPE-?C)", re.IGNORECASE)
LED_REF_RX = re.compile(r"^LED\d*$", re.IGNORECASE)
CAP_REF_RX = re.compile(r"^C\d+$", re.IGNORECASE)
IC_REF_RX = re.compile(r"^(?:U|IC)(?:\d+|_[A-Za-z0-9_]+)?$", re.IGNORECASE)
IMU_HINT_RX = re.compile(r"(?:IMU|BMI|ICM|MPU|LSM|GYRO|ACCEL)", re.IGNORECASE)
CHARGE_HINT_RX = re.compile(r"(?:CHG|BAT|VBAT|TP405|BQ2|BMS|STAT|PROG)", re.IGNORECASE)
TIMER_HINT_RX = re.compile(r"(?:555|TRIG|THR|DIS\d*$|CTRL|TIMING|OSC)", re.IGNORECASE)


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _req_finite_opt(val: Any, label: str, *, nonneg: bool = False) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    if nonneg and f < 0:
        raise ValueError(f"{label} must be >= 0 (got {val!r})")
    return f


def _bboxes_overlap(a: Dict[str, float], b: Dict[str, float], margin: float = 0.0) -> bool:
    return not (
        a["xmaxMm"] + margin <= b["xminMm"]
        or b["xmaxMm"] + margin <= a["xminMm"]
        or a["ymaxMm"] + margin <= b["yminMm"]
        or b["ymaxMm"] + margin <= a["yminMm"]
    )


def _classify_group_role(
    members: Sequence[str],
    comp_map: Dict[str, Dict[str, Any]],
    member_nets: Set[str],
) -> Tuple[str, float, Optional[str]]:
    """Infer functional module label, confidence in [0, 1], and optional confirmation note."""
    fps = " ".join(comp_map[m].get("footprint", "") for m in members if m in comp_map)
    nets_u = " ".join(sorted(member_nets)).upper()
    refs_u = " ".join(sorted(members)).upper()

    if any(USB_FP_RX.search(comp_map[m].get("footprint", "")) for m in members if m in comp_map) or ("CC1" in member_nets or "CC2" in member_nets or "USB_DP" in member_nets):
        return "usb_input", 0.92, None
    if IMU_HINT_RX.search(fps) or IMU_HINT_RX.search(nets_u):
        return "sensor_imu", 0.90, None
    if CHARGE_HINT_RX.search(fps) or CHARGE_HINT_RX.search(nets_u):
        return "power_and_battery", 0.88, None
    if any(LED_REF_RX.match(m) for m in members) and any(m.upper().startswith(("Q", "M")) for m in members):
        return "led_driver", 0.90, None
    if TIMER_HINT_RX.search(nets_u) or TIMER_HINT_RX.search(fps):
        return "timer_oscillator", 0.88, None
    if any(LED_REF_RX.match(m) for m in members):
        return "indicator_led", 0.82, None
    if any(m.upper().startswith(("D", "L", "FB", "SW", "JP")) for m in members) and any(POWER_NET_RX.match(n) for n in member_nets):
        return "power_input_stage", 0.80, None
    if any(IC_REF_RX.match(m) for m in members):
        return "core_ic_module", 0.65, "Generic IC cluster — confirm exact functional role in group manifest"
    return "unclassified_subcircuit", 0.45, f"Insufficient semantic hints for {sorted(members)} ({refs_u}); assign role manually"


def _mating_edge_from_deg(deg: float) -> str:
    rad = math.radians(deg)
    vx, vy = math.cos(rad), math.sin(rad)
    if abs(vx) >= abs(vy):
        return "right" if vx >= 0 else "left"
    return "top" if vy >= 0 else "bottom"


def _nearest_board_edge(cx: float, cy: float, board_bb: Dict[str, float]) -> Tuple[str, Tuple[float, float]]:
    d_left = abs(cx - board_bb["xminMm"])
    d_right = abs(board_bb["xmaxMm"] - cx)
    d_bot = abs(cy - board_bb["yminMm"])
    d_top = abs(board_bb["ymaxMm"] - cy)
    edge, vec, _ = min(
        [
            ("left", (-1.0, 0.0), d_left),
            ("right", (1.0, 0.0), d_right),
            ("bottom", (0.0, -1.0), d_bot),
            ("top", (0.0, 1.0), d_top),
        ],
        key=lambda item: item[2],
    )
    return edge, vec


def _check_edge_connector_orientation(
    comp: Dict[str, Any],
    board_bb: Optional[Dict[str, float]],
    spec: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    Detect if an edge connector's mating direction faces INWARD toward board center
    instead of OUTWARD toward its nearest board edge!
    """
    if not board_bb or comp.get("xMm") is None or comp.get("yMm") is None:
        return None
    mating_deg = _req_finite_opt(spec.get("matingDirectionDeg") if isinstance(spec, dict) else None, f"{comp['designator']}.matingDirectionDeg")
    if mating_deg is None:
        return None

    cx, cy = comp["xMm"], comp["yMm"]
    nearest_edge, outward_vec = _nearest_board_edge(cx, cy, board_bb)
    rad = math.radians(mating_deg)
    mvec = (math.cos(rad), math.sin(rad))
    dot = mvec[0] * outward_vec[0] + mvec[1] * outward_vec[1]
    if dot < 0.5:
        return {
            "code": "PLUG_ORIENTATION_WRONG",
            "designator": comp["designator"],
            "nearestEdge": nearest_edge,
            "matingDirectionDeg": mating_deg,
            "coordsMm": {"xMm": cx, "yMm": cy},
            "message": (
                f"Edge connector '{comp['designator']}' near '{nearest_edge}' edge has matingDirectionDeg={mating_deg} "
                f"which does not face outward (dot={dot:.2f}); plug/cable would collide with board interior"
            ),
        }
    return None


def analyze_layout_partitions(
    snapshot_or_path: Any,
    *,
    manual_assignments: Optional[Dict[str, str]] = None,
    interface_specs: Optional[Dict[str, Dict[str, Any]]] = None,
    power_fanout_threshold: int = 4,
    assembly_clearance_mm: float = 0.5,
) -> Dict[str, Any]:
    """
    Partition components into functional modules from netlist topology (without
    falsely merging independent subcircuits via high-fanout VCC/GND), establish
    priority placement order for mechanical/edge interfaces, detect plug/lock
    conflicts, and emit an editable manifest + SVG diagram.
    """
    if isinstance(power_fanout_threshold, bool) or not isinstance(power_fanout_threshold, int) or power_fanout_threshold < 2:
        raise ValueError(f"power_fanout_threshold must be an integer >= 2 (got {power_fanout_threshold!r})")
    asm_clr = _req_finite_opt(assembly_clearance_mm, "assembly_clearance_mm", nonneg=True)
    assert asm_clr is not None
    assembly_clearance_mm = asm_clr

    if interface_specs is not None and not isinstance(interface_specs, dict):
        raise ValueError("interface_specs must be a JSON object mapping designator -> spec")
    if manual_assignments is not None and not isinstance(manual_assignments, dict):
        raise ValueError("manual_assignments must be a JSON object mapping designator -> groupId (or editableGroupManifest)")

    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    comps = sorted(snap.get("components") or [], key=lambda c: c["designator"])
    comp_map = {c["designator"]: c for c in comps}
    locks_by_des = {lk["designator"]: lk for lk in (snap.get("mechanicalLocks") or [])}
    board_bb = (snap.get("boardOutline") or {}).get("bboxMm")
    iface_specs = interface_specs or {}
    # Seamlessly support passing back `editableGroupManifest` directly!
    raw_manual = manual_assignments or {}
    if "manualAssignments" in raw_manual and isinstance(raw_manual["manualAssignments"], dict):
        raw_manual = raw_manual["manualAssignments"]
    manual_map = {str(k).strip(): str(v).strip() for k, v in raw_manual.items() if str(k).strip() and str(v).strip()}
    warnings: List[Dict[str, Any]] = []
    for mk in sorted(manual_map.keys()):
        if mk not in comp_map:
            warnings.append({"code": "UNKNOWN_MANUAL_ASSIGNMENT_DESIGNATOR", "designator": mk, "message": f"manualAssignments references unknown component '{mk}'"})
    # Pre-validate ALL interface_specs entries up front (fail fast on invalid types/NaN; warn on unknown designators!)
    for ik, ispec in sorted(iface_specs.items()):
        if not isinstance(ispec, dict):
            raise ValueError(f"interface_specs[{ik}] must be an object")
        _req_finite_opt(ispec.get("matingDirectionDeg"), f"interface_specs[{ik}].matingDirectionDeg")
        _req_finite_opt(ispec.get("allowOverhangMm"), f"interface_specs[{ik}].allowOverhangMm", nonneg=True)
        if ik not in comp_map:
            warnings.append({"code": "UNKNOWN_INTERFACE_SPEC_DESIGNATOR", "designator": ik, "message": f"interfaceSpecs references unknown component '{ik}'"})

    # 1) Build net -> component map and classify high-fanout power/GND vs local signal nets
    net_to_comps: Dict[str, Set[str]] = {}
    comp_to_nets: Dict[str, Set[str]] = {c["designator"]: set() for c in comps}
    for c in comps:
        des = c["designator"]
        for p in c.get("pads") or []:
            n = p.get("net") or ""
            if n:
                net_to_comps.setdefault(n, set()).add(des)
                comp_to_nets[des].add(n)

    # Identify decoupling caps (2-pin cap connected exclusively to 1 power net + 1 GND net)
    decoupling_pairs: List[Dict[str, Any]] = []
    decoupling_caps: Set[str] = set()
    for c in comps:
        des = c["designator"]
        if not CAP_REF_RX.match(des):
            continue
        cnets = comp_to_nets[des]
        gnd_ns = [n for n in cnets if GND_NET_RX.match(n)]
        pwr_ns = [n for n in cnets if POWER_NET_RX.match(n) and not GND_NET_RX.match(n)]
        if len(cnets) == 2 and len(pwr_ns) == 1 and len(gnd_ns) == 1:
            pwr_net = pwr_ns[0]
            ics = sorted(d for d in net_to_comps.get(pwr_net, set()) if IC_REF_RX.match(d))
            if ics:
                if c.get("xMm") is not None and c.get("yMm") is not None:
                    best_ic = min(
                        ics,
                        key=lambda icd: _dist((c["xMm"], c["yMm"]), (comp_map[icd]["xMm"], comp_map[icd]["yMm"]))
                        if comp_map[icd].get("xMm") is not None and comp_map[icd].get("yMm") is not None else 1e9,
                    )
                else:
                    best_ic = ics[0]
                decoupling_caps.add(des)
                decoupling_pairs.append({"capacitor": des, "ic": best_ic, "powerNet": pwr_net, "gndNet": gnd_ns[0]})

    # 2) Build weighted signal connectivity graph — strictly excluding power/GND AND high-fanout
    #    shared rails (>= power_fanout_threshold) from unweighted merging!
    edge_weights: Dict[Tuple[str, str], float] = {}
    power_links: List[Dict[str, Any]] = []

    for net, cset in sorted(net_to_comps.items()):
        clist = sorted(cset)
        if len(clist) < 2:
            continue
        is_pwr_gnd = bool(POWER_NET_RX.match(net) or GND_NET_RX.match(net))
        is_high_fanout = len(clist) >= power_fanout_threshold
        if is_pwr_gnd or is_high_fanout:
            power_links.append(
                {
                    "net": net,
                    "fanout": len(clist),
                    "components": clist,
                    "excludedFromClustering": True,
                    "reason": "power_or_gnd_rail" if is_pwr_gnd else f"high_fanout_net (>={power_fanout_threshold})",
                }
            )
            continue
        w = 2.0 / max(1.0, float(len(clist) - 1))
        for i in range(len(clist)):
            for j in range(i + 1, len(clist)):
                a, b = clist[i], clist[j]
                edge_weights[(a, b)] = edge_weights.get((a, b), 0.0) + w

    # Attach each decoupling cap strongly to its target IC (so it clusters with its IC!)
    for dp in decoupling_pairs:
        a, b = sorted((dp["capacitor"], dp["ic"]))
        edge_weights[(a, b)] = edge_weights.get((a, b), 0.0) + 3.0

    # Build clustering adjacency STRICTLY from edges meeting the weighted signal threshold!
    signal_adj: Dict[str, Set[str]] = {c["designator"]: set() for c in comps}
    for (a, b), w in edge_weights.items():
        if w >= 0.5:
            signal_adj[a].add(b)
            signal_adj[b].add(a)

    # 3) Connected-component clustering on signal+decoupling graph (zero power-rail false merging!)
    visited: Set[str] = set()
    raw_clusters: List[List[str]] = []
    for des in sorted(comp_map.keys()):
        if des in visited:
            continue
        stack = [des]
        visited.add(des)
        cluster = []
        while stack:
            cur = stack.pop()
            cluster.append(cur)
            for nxt in sorted(signal_adj.get(cur, set())):
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        raw_clusters.append(sorted(cluster))

    # Apply manual group assignments (`manual_assignments`) cleanly
    groups_dict: Dict[str, List[str]] = {}
    group_meta: Dict[str, Dict[str, Any]] = {}
    for idx, members in enumerate(raw_clusters, start=1):
        m_nets = set().union(*(comp_to_nets[m] for m in members))
        role, conf, note = _classify_group_role(members, comp_map, m_nets)
        gid = f"grp_{idx}_{role}"
        for m in members:
            target_gid = manual_map.get(m, gid)
            groups_dict.setdefault(target_gid, []).append(m)
            if target_gid not in group_meta:
                group_meta[target_gid] = {
                    "role": target_gid if target_gid != gid else role,
                    "confidence": 1.0 if target_gid != gid else conf,
                    "needsConfirmationReason": None if target_gid != gid else note,
                }

    # Build final group records, inter-group adjacency, and reserved routing channels
    comp_to_group: Dict[str, str] = {}
    groups_out: List[Dict[str, Any]] = []
    for gid in sorted(groups_dict.keys()):
        members = sorted(groups_dict[gid])
        for m in members:
            comp_to_group[m] = gid
        m_nets = sorted(set().union(*(comp_to_nets[m] for m in members)))
        locked_in_grp = [m for m in members if m in locks_by_des or comp_map[m].get("locked")]
        # Local placement order inside group: locked -> IC/active -> decoupling -> passives
        def _local_rank(d: str) -> Tuple[int, str]:
            if d in locked_in_grp:
                return (0, d)
            if IC_REF_RX.match(d):
                return (1, d)
            if d in decoupling_caps:
                return (2, d)
            if d.upper().startswith(("Q", "M", "D", "L")):
                return (3, d)
            return (4, d)

        meta = group_meta[gid]
        groups_out.append(
            {
                "groupId": gid,
                "role": meta["role"],
                "members": members,
                "localPlacementOrder": sorted(members, key=_local_rank),
                "lockedMembers": locked_in_grp,
                "nets": m_nets,
                "confidence": meta["confidence"],
                "needsConfirmationReason": meta["needsConfirmationReason"],
            }
        )

    # Inter-group signal & power adjacency
    adj_pairs: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for net, cset in sorted(net_to_comps.items()):
        gset = sorted({comp_to_group[c] for c in cset if c in comp_to_group})
        if len(gset) < 2:
            continue
        is_pg = bool(POWER_NET_RX.match(net) or GND_NET_RX.match(net))
        for i in range(len(gset)):
            for j in range(i + 1, len(gset)):
                key = (gset[i], gset[j])
                rec = adj_pairs.setdefault(key, {"groups": [gset[i], gset[j]], "signalNets": [], "powerNets": [], "reservedChannelWidthMm": 0.0})
                if is_pg:
                    rec["powerNets"].append(net)
                else:
                    rec["signalNets"].append(net)
    for rec in adj_pairs.values():
        rec["signalNets"] = sorted(set(rec["signalNets"]))
        rec["powerNets"] = sorted(set(rec["powerNets"]))
        # Reserve 0.5 mm per signal + 1.0 mm per power corridor (pre-routing planning estimate)
        rec["reservedChannelWidthMm"] = _r4(max(1.0, len(rec["signalNets"]) * 0.5 + len(rec["powerNets"]) * 1.0))

    # 4) Mechanical & interface priority placement plan + plug/lock conflict checks
    fixed_interfaces: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    locked_bboxes: List[Tuple[str, str, Dict[str, float]]] = []

    for c in comps:
        des = c["designator"]
        lk = locks_by_des.get(des)
        is_fixed = bool(lk or c.get("locked") or des in iface_specs or MECH_LOCK_PRIORITY_RX.match(des) or USB_FP_RX.search(c.get("footprint", "")))
        if not is_fixed:
            continue
        sp = iface_specs.get(des) or {}
        if not isinstance(sp, dict):
            raise ValueError(f"interface_specs[{des}] must be an object")
        lk_ov = _req_finite_opt(lk.get("allowOverhangMm") if lk else None, f"{des}.lock.allowOverhangMm", nonneg=True) or 0.0
        sp_ov = _req_finite_opt(sp.get("allowOverhangMm"), f"{des}.spec.allowOverhangMm", nonneg=True) or 0.0
        allow_ov = max(lk_ov, sp_ov)
        cbb = c.get("bodyBBoxMm")
        # Distinguish body vs pads vs assembly clearance vs mating/tool sweep
        pad_xs = [p["xMm"] for p in c.get("pads", []) if p.get("xMm") is not None]
        pad_ys = [p["yMm"] for p in c.get("pads", []) if p.get("yMm") is not None]
        pad_bb = (
            {"xminMm": _r4(min(pad_xs)), "yminMm": _r4(min(pad_ys)), "xmaxMm": _r4(max(pad_xs)), "ymaxMm": _r4(max(pad_ys))}
            if pad_xs and pad_ys
            else None
        )
        asm_bb = (
            {
                "xminMm": _r4(cbb["xminMm"] - assembly_clearance_mm),
                "yminMm": _r4(cbb["yminMm"] - assembly_clearance_mm),
                "xmaxMm": _r4(cbb["xmaxMm"] + assembly_clearance_mm),
                "ymaxMm": _r4(cbb["ymaxMm"] + assembly_clearance_mm),
            }
            if cbb
            else None
        )
        fixed_interfaces.append(
            {
                "designator": des,
                "locked": bool(lk or c.get("locked")),
                "layer": c["layer"],
                "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                "bodyBBoxMm": cbb,
                "padBBoxMm": pad_bb,
                "assemblyClearanceBBoxMm": asm_bb,
                "allowOverhangMm": allow_ov,
                "plugSweepMm": sp.get("plugSweepMm"),
                "cableBendMm": sp.get("cableBendMm"),
                "toolClearanceMm": sp.get("toolClearanceMm"),
            }
        )
        if cbb and (lk or c.get("locked")):
            locked_bboxes.append((des, c["layer"], cbb))
        # Apply `allowOverhangMm` STRICTLY to the connector's mating edge (0.0 on all 3 non-mating edges!)
        if cbb and board_bb:
            mating_edge: Optional[str] = None
            mdeg = _req_finite_opt(sp.get("matingDirectionDeg"), f"{des}.matingDirectionDeg")
            exp_edge = str(sp.get("expectedEdge") or sp.get("matingEdge") or "").strip().lower()
            if exp_edge in ("left", "right", "top", "bottom"):
                mating_edge = exp_edge
            elif mdeg is not None:
                mating_edge = _mating_edge_from_deg(mdeg)
            elif allow_ov > 0 and c.get("xMm") is not None and c.get("yMm") is not None:
                mating_edge, _ = _nearest_board_edge(c["xMm"], c["yMm"], board_bb)
            edge_protrusions = {
                "left": board_bb["xminMm"] - cbb["xminMm"],
                "right": cbb["xmaxMm"] - board_bb["xmaxMm"],
                "bottom": board_bb["yminMm"] - cbb["yminMm"],
                "top": cbb["ymaxMm"] - board_bb["ymaxMm"],
            }
            for ed_name, prot_mm in edge_protrusions.items():
                allowed_this_edge = allow_ov if (ed_name == mating_edge) else 0.0
                excess = prot_mm - allowed_this_edge
                if excess > 0.05:
                    conflicts.append(
                        {
                            "code": "LOCKED_INTERFACE_OVERHANG_VIOLATION" if (lk or c.get("locked")) else "INTERFACE_OVERHANG_VIOLATION",
                            "designator": des,
                            "edge": ed_name,
                            "matingEdge": mating_edge,
                            "protrusionMm": _r4(prot_mm),
                            "excessMm": _r4(excess),
                            "allowOverhangMm": allowed_this_edge,
                            "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                            "message": (
                                f"Interface '{des}' protrudes {prot_mm:.2f} mm past '{ed_name}' edge "
                                f"(allowed on '{ed_name}' edge: {allowed_this_edge} mm)"
                            ),
                        }
                    )
        orient_err = _check_edge_connector_orientation(c, board_bb, sp)
        if orient_err:
            conflicts.append(orient_err)

    # Check overlapping locked components on same layer
    for i in range(len(locked_bboxes)):
        for j in range(i + 1, len(locked_bboxes)):
            da, la, bba = locked_bboxes[i]
            db, lb, bbb = locked_bboxes[j]
            if la == lb and _bboxes_overlap(bba, bbb):
                conflicts.append(
                    {
                        "code": "LOCKED_PARTS_COLLISION",
                        "designators": [da, db],
                        "layer": la,
                        "message": f"Locked components '{da}' and '{db}' collide on layer '{la}'",
                    }
                )

    editable_manifest = {
        "schemaVersion": PARTITION_SCHEMA_VERSION,
        "designId": snap.get("designId", ""),
        "manualAssignments": {c["designator"]: comp_to_group[c["designator"]] for c in comps},
    }

    report = {
        "ok": len(conflicts) == 0,
        "readOnly": True,
        "schemaVersion": PARTITION_SCHEMA_VERSION,
        "designId": snap.get("designId", ""),
        "contentDigest": snap["contentDigest"],
        "fixedInterfaces": fixed_interfaces,
        "groups": groups_out,
        "decouplingPairs": decoupling_pairs,
        "powerDistributionLinks": power_links,
        "groupAdjacency": sorted(adj_pairs.values(), key=lambda x: tuple(x["groups"])),
        "conflicts": conflicts,
        "warnings": warnings,
        "editableGroupManifest": editable_manifest,
    }
    report["svg"] = render_partition_svg(snap, report)
    return report


def render_partition_svg(snap: Dict[str, Any], partition_report: Dict[str, Any]) -> str:
    """Render an offline standalone SVG map of functional partitions and locked interfaces."""
    bb = (snap.get("boardOutline") or {}).get("bboxMm") or {"xminMm": 0.0, "yminMm": 0.0, "xmaxMm": 50.0, "ymaxMm": 40.0}
    pad = 4.0
    scale = 10.0
    w_mm = max(10.0, bb["xmaxMm"] - bb["xminMm"] + 2 * pad)
    h_mm = max(10.0, bb["ymaxMm"] - bb["yminMm"] + 2 * pad)
    w_px, h_px = int(w_mm * scale), int(h_mm * scale)

    def tx(x: float) -> float:
        return round((x - bb["xminMm"] + pad) * scale, 2)

    def ty(y: float) -> float:
        return round((bb["ymaxMm"] - y + pad) * scale, 2)

    palette = ["#2563eb", "#059669", "#d97706", "#7c3aed", "#db2777", "#0891b2", "#4f46e5", "#65a30d"]
    comp_map = {c["designator"]: c for c in snap.get("components") or []}
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w_px}" height="{h_px}" viewBox="0 0 {w_px} {h_px}">',
        '<rect width="100%" height="100%" fill="#0f172a"/>',
        f'<rect x="{tx(bb["xminMm"])}" y="{ty(bb["ymaxMm"])}" width="{round((bb["xmaxMm"]-bb["xminMm"])*scale,2)}" '
        f'height="{round((bb["ymaxMm"]-bb["yminMm"])*scale,2)}" fill="#1e293b" stroke="#94a3b8" stroke-width="2"/>',
    ]
    for gidx, grp in enumerate(partition_report.get("groups") or []):
        color = palette[gidx % len(palette)]
        for des in grp["members"]:
            c = comp_map.get(des)
            if not c or c.get("xMm") is None or c.get("yMm") is None:
                continue
            cbb = c.get("bodyBBoxMm") or {"xminMm": c["xMm"] - 1, "yminMm": c["yMm"] - 1, "xmaxMm": c["xMm"] + 1, "ymaxMm": c["yMm"] + 1}
            stroke = "#facc15" if des in grp["lockedMembers"] else color
            lines.append(
                f'<rect x="{tx(cbb["xminMm"])}" y="{ty(cbb["ymaxMm"])}" '
                f'width="{max(4.0, round((cbb["xmaxMm"]-cbb["xminMm"])*scale,2))}" '
                f'height="{max(4.0, round((cbb["ymaxMm"]-cbb["yminMm"])*scale,2))}" '
                f'fill="{color}" fill-opacity="0.30" stroke="{stroke}" stroke-width="1.5"/>'
            )
            lines.append(
                f'<text x="{tx(c["xMm"])}" y="{ty(c["yMm"])}" fill="#f8fafc" font-size="9" '
                f'font-family="monospace" text-anchor="middle" dominant-baseline="middle">{html.escape(des)}</text>'
            )
    lines.append("</svg>")
    return "\n".join(lines)
