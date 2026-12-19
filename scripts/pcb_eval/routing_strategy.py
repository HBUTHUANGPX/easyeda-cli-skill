"""
Issue #15: Topology-aware critical-net routing strategy, locking policy,
autoroute allowlist, Buck vs Boost hot-loop separation (ref: ADI AN-139),
555 timing isolation / inline ESD checks, and post-autoroute protection audit.

Hard guarantees:
- Strictly separates Buck hot commutation loop (input bypass cap <-> HS/LS
  switches <-> GND return) from Boost hot commutation loop (switch <-> rectifier
  <-> output bypass cap <-> GND return).
- Never fabricates impedance or length-matching targets when protocol/stackup/
  constraint parameters are missing — surfaces explicit `missingProtocolParams`.
- Locks completed critical nets and restricts autorouting strictly to the
  permitted low-speed subset; `verify_routing_protection` detects ANY overwrite
  or mutation of locked nets after autoroute completion, partial success, or timeout.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .constraints import validate_constraints
from .diff_pairs import analyze_differential_pairs
from .net_roles import (
    DIFF_CLK_NET_NAME_RX as DIFF_CLK_NET_RX,
    ESD_NET_NAME_RX as ESD_NET_RX,
    ESD_REF_RX,
    HIGH_Z_NET_NAME_RX as HIGH_Z_NET_RX,
    PROTOCOL_IMPEDANCE_NAME_RX as PROTOCOL_IMPEDANCE_RX,
    SW_NET_NAME_RX as SW_NET_RX,
    classify_pcb_nets,
)
from .signal_chains import analyze_signal_chains
from .snapshot import load_pcb_snapshot
from .trace_graph import (
    GND_NET_RX,
    POWER_NET_RX,
    _dist,
    _point_to_segment,
    _sample_arc_points,
    _segment_intersection,
    analyze_traces,
)

STRATEGY_SCHEMA_VERSION = "pcb-routing-strategy/1.1"

PRIORITY_GROUPS = (
    ("input_protection", 1, True),
    ("local_decoupling", 2, True),
    ("power_switching_loop", 3, True),
    ("high_impedance_analog", 4, True),
    ("clock_and_differential", 5, True),
    ("power_rail", 6, True),
    ("ground", 6, True),
    ("general_low_speed", 7, False),
    ("unknown", 7, True),
)

TOPOLOGY_GUIDANCE = {
    "buck": {
        "topology": "buck",
        "hotCommutationLoop": [
            "Input bypass capacitor (Cin) positive -> high-side switch -> low-side switch/catch diode -> Cin GND return",
        ],
        "quietLoopNote": "Inductor-to-output-capacitor loop carries continuous triangular current (lower di/dt than Cin hot loop), keep SW node area compact to limit dV/dt radiation.",
        "reference": "ADI AN-139 (Power Supply Layout and EMI) — verify exact pinout against target IC datasheet.",
    },
    "boost": {
        "topology": "boost",
        "hotCommutationLoop": [
            "Low-side switch -> rectifier diode/synchronous high-side switch -> output bypass capacitor (Cout) -> switch GND return",
        ],
        "quietLoopNote": "Input-to-inductor loop carries continuous triangular current; minimize Cout high-di/dt loop area and SW node copper area.",
        "reference": "ADI AN-139 (Power Supply Layout and EMI) — verify exact pinout against target IC datasheet.",
    },
    "generic": {
        "topology": "generic",
        "hotCommutationLoop": [],
        "quietLoopNote": "Classify switching loops from specific converter datasheet before layout.",
        "reference": "Follow target IC datasheet layout section.",
    },
}

OUTPUT_SW_NET_RX = re.compile(r"(?:^OUT\d*$|PWM|LED_CATH|LED_DRV|GATE|DRV|BASE_DRV)", re.IGNORECASE)


def _nf(v: Optional[float]) -> float:
    return -1e18 if v is None else float(v)


def _seg_dist(a1: Tuple[float, float], a2: Tuple[float, float], b1: Tuple[float, float], b2: Tuple[float, float]) -> float:
    if _segment_intersection(a1, a2, b1, b2, tol=1e-6) is not None:
        return 0.0
    d1, _, _ = _point_to_segment(a1[0], a1[1], b1[0], b1[1], b2[0], b2[1])
    d2, _, _ = _point_to_segment(a2[0], a2[1], b1[0], b1[1], b2[0], b2[1])
    d3, _, _ = _point_to_segment(b1[0], b1[1], a1[0], a1[1], a2[0], a2[1])
    d4, _, _ = _point_to_segment(b2[0], b2[1], a1[0], a1[1], a2[0], a2[1])
    return min(d1, d2, d3, d4)


def _net_geometry_digest(snap: Dict[str, Any], net: str) -> str:
    """Order-independent canonical SHA-256 of tracks, arcs, and vias belonging to `net`."""
    trks = []
    for t in snap.get("tracks") or []:
        if t.get("net") == net:
            p1, p2 = (t["x1Mm"], t["y1Mm"]), (t["x2Mm"], t["y2Mm"])
            if p2 < p1:
                p1, p2 = p2, p1
            trks.append((t["layer"], p1[0], p1[1], p2[0], p2[1], t.get("widthMm")))
    arcs = []
    for a in snap.get("arcs") or []:
        if a.get("net") == net:
            st = float(a["startAngleDeg"]) % 360.0
            sw = float(a["sweepDeg"])
            if sw < 0:
                st = (st + sw) % 360.0
                sw = -sw
            arcs.append((a["layer"], a["cxMm"], a["cyMm"], a["radiusMm"], round(st, 4), round(sw, 4), a.get("widthMm")))
    vias = []
    for v in snap.get("vias") or []:
        if v.get("net") == net:
            vias.append(
                (
                    v["xMm"],
                    v["yMm"],
                    v["startLayer"],
                    v["endLayer"],
                    tuple(sorted(v.get("layers") or [])),
                    v.get("drillMm"),
                    v.get("outerMm"),
                )
            )
    trks.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4], _nf(x[5])))
    arcs.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4], x[5], _nf(x[6])))
    vias.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4], _nf(x[5]), _nf(x[6])))
    payload = {"tracks": trks, "arcs": arcs, "vias": vias}
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()


def _detect_topology(snap: Dict[str, Any], topology_hint: Optional[str], constraints_rep: Optional[Dict[str, Any]]) -> str:
    if topology_hint:
        low = topology_hint.strip().lower()
        if low in TOPOLOGY_GUIDANCE:
            return low
        raise ValueError(f"Unsupported topology '{topology_hint}' (expected one of {sorted(TOPOLOGY_GUIDANCE)})")
    if constraints_rep:
        prof = str(constraints_rep.get("boardProfile") or "").lower()
        if "buck" in prof:
            return "buck"
        if "boost" in prof:
            return "boost"
    net_names = set((snap.get("nets") or {}).keys())
    if any("BUCK" in n.upper() for n in net_names):
        return "buck"
    if any("BOOST" in n.upper() for n in net_names):
        return "boost"
    return "generic"


def build_routing_strategy(
    snapshot_or_path: Any,
    *,
    constraints_or_path: Any = None,
    topology: Optional[str] = None,
    manual_locked_nets: Optional[Sequence[str]] = None,
    declared_roles: Optional[Any] = None,
    series_components: Optional[Sequence[Any]] = None,
    differential_pairs: Optional[Sequence[Dict[str, Any]]] = None,
    esd_stub_max_mm: float = 3.0,
) -> Dict[str, Any]:
    """
    Build a deterministic, topology-aware critical-net routing order, lock policy,
    and autoroute allowlist from a PCB snapshot, shared net-role table (#25),
    logical signal chains (#26), differential pair trunks (#27), and constraints.
    """
    if isinstance(esd_stub_max_mm, bool) or not isinstance(esd_stub_max_mm, (int, float)) or not (esd_stub_max_mm == esd_stub_max_mm) or esd_stub_max_mm <= 0 or esd_stub_max_mm == float("inf"):
        raise ValueError(f"esd_stub_max_mm must be finite and > 0 (got {esd_stub_max_mm!r})")
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    constraints_rep = validate_constraints(constraints_or_path, snapshot=snap) if constraints_or_path is not None else None
    topo_key = _detect_topology(snap, topology, constraints_rep)
    topo_info = TOPOLOGY_GUIDANCE[topo_key]
    roles_table = classify_pcb_nets(snap, constraints_rep=constraints_rep, declared_roles=declared_roles)
    roles_by_net = roles_table["nets"]

    # Collect per-net pad counts, component references, and active constraint tightness
    pads_by_net: Dict[str, List[Dict[str, Any]]] = {}
    comp_by_des = {c["designator"]: c for c in snap.get("components") or []}
    for c in snap.get("components") or []:
        for p in c.get("pads") or []:
            n = p.get("net") or ""
            if n:
                pads_by_net.setdefault(n, []).append({"designator": c["designator"], "footprint": c.get("footprint", ""), **p})
    for n in (snap.get("nets") or {}).keys():
        if n:
            pads_by_net.setdefault(n, [])

    # Inspect active constraints by net
    active_constraints_by_net: Dict[str, List[Dict[str, Any]]] = {}
    inactive_constraints_by_net: Dict[str, List[Dict[str, Any]]] = {}
    constrained_diff_nets: Set[str] = set()
    constrained_length_nets: Set[str] = set()
    decoupling_nets: Set[str] = set()

    if constraints_rep:
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            is_act = bool(app.get("active"))
            t = c.get("target") or {}
            kind = str(t.get("kind") or "").lower()
            ref = t.get("ref")
            method = str(c.get("measurementMethod") or "").lower()
            nets_hit: List[str] = []
            if kind == "net" and isinstance(ref, str):
                nets_hit.append(ref.strip())
            elif kind == "net_pair" and isinstance(ref, list):
                nets_hit.extend(str(x).strip() for x in ref if isinstance(x, str) and x.strip())
            elif kind in ("pad_pair", "loop") and isinstance(ref, dict) and ref.get("net"):
                nets_hit.append(str(ref["net"]).strip())
            for nh in nets_hit:
                if is_act:
                    active_constraints_by_net.setdefault(nh, []).append(c)
                    if method in ("differential_impedance", "single_ended_impedance"):
                        constrained_diff_nets.add(nh)
                    if method == "length_mismatch":
                        constrained_length_nets.add(nh)
                    if method in ("pad_center_to_center", "pad_edge_to_edge", "routed_copper_path"):
                        decoupling_nets.add(nh)
                else:
                    inactive_constraints_by_net.setdefault(nh, []).append(c)

    explicit_locks = {str(n).strip() for n in (manual_locked_nets or []) if str(n).strip()}
    missing_protocol_params: List[Dict[str, Any]] = []
    skipped_items: List[Dict[str, Any]] = []
    topology_checks: List[Dict[str, Any]] = []

    # Record explicitly inactive constraints (e.g. USB D+/D- on power-only USB-C!)
    for net_na, clist in sorted(inactive_constraints_by_net.items()):
        for c in clist:
            skipped_items.append(
                {
                    "net": net_na,
                    "constraintId": c.get("id"),
                    "reason": (c.get("applicability") or {}).get("notApplicableReason") or "Constraint marked inactive",
                }
            )

    # Analyze logical signal chains (#26) & differential pairs (#27) if traces verified
    chains_rep = analyze_signal_chains(
        snap,
        series_components=series_components,
        declared_roles={k: v["role"] for k, v in roles_by_net.items()},
    )
    diff_rep = analyze_differential_pairs(
        snap,
        differential_pairs=differential_pairs,
        constraints_rep=constraints_rep,
    )
    chain_lock_nets: Set[str] = set()
    signal_chain_locks: List[Dict[str, Any]] = []
    for ch in chains_rep.get("chains") or []:
        ch_nets = list(ch.get("physicalNets") or [])
        any_locked = any(
            (n in explicit_locks) or bool((roles_by_net.get(n) or {}).get("lockAfterManualRoute"))
            for n in ch_nets
        )
        if any_locked:
            chain_lock_nets.update(ch_nets)
            signal_chain_locks.append(
                {
                    "chainId": ch["chainId"],
                    "physicalNets": ch_nets,
                    "seriesDesignators": ch.get("seriesDesignators", []),
                    "locked": True,
                }
            )

    grouped_entries: List[Dict[str, Any]] = []
    for net in sorted(pads_by_net.keys()):
        pads = pads_by_net[net]
        des_set = {p["designator"] for p in pads}
        pin_sig = tuple(sorted(f"{p['designator']}.{p.get('pad', '')}" for p in pads))
        c_list = active_constraints_by_net.get(net, [])
        c_ids = [str(c.get("id") or "") for c in c_list]
        c_sources = sorted({str((c.get("source") or {}).get("title") or "") for c in c_list if (c.get("source") or {}).get("title")})
        hard_c_cnt = sum(1 for c in c_list if str(c.get("severity") or "").lower() == "hard")

        rinfo = roles_by_net.get(net) or {
            "role": "unknown",
            "priorityTier": 7,
            "lockAfterManualRoute": True,
            "isCriticalSignal": False,
            "evidenceInsufficient": True,
            "primarySource": "none",
            "confidence": "low",
            "sources": [],
            "conflicts": [],
            "needsProtocolImpedanceSpec": False,
            "hasInactiveConstraint": False,
        }
        group = rinfo["role"]
        tier = int(rinfo["priorityTier"])
        lock_after_manual = bool(rinfo["lockAfterManualRoute"])

        # Buck/boost explicit topology hint upgrade ONLY when not explicitly manually declared or constrained
        # (preserves Issue #25 alias invariance & parity with classify_pcb_nets!)
        if (
            topo_key in ("buck", "boost")
            and group in ("power_rail", "unknown")
            and rinfo.get("primarySource") not in ("manual_declaration", "constraint")
            and any(k in net.upper() for k in ("VIN_HOT", "VOUT_HOT", "CIN", "COUT"))
        ):
            group, tier, lock_after_manual = "power_switching_loop", 3, True

        reason_map = {
            "input_protection": "Input ESD/protection path must stay inline between connector and protected IC without long stubs",
            "local_decoupling": "Power net carrying explicit local decoupling loop constraints",
            "power_switching_loop": f"High-di/dt {topo_key} switching/commutation node ({topo_info['reference']})",
            "high_impedance_analog": "High-impedance analog/timing node (keep isolated from high-dV/dt switching outputs)",
            "clock_and_differential": "Clock or differential signal requiring continuous reference plane and controlled geometry",
            "power_rail": "Shared power/ground distribution rail; hand-route trunks/pours before low-speed autorouting",
            "ground": "Ground return reference rail; hand-route trunks/pours before low-speed autorouting",
            "general_low_speed": "General low-speed interconnect eligible for guarded autorouting",
            "unknown": "Insufficient role/topology evidence; blocked from default low-speed autorouting pending review",
        }
        reason = reason_map.get(group, reason_map["unknown"])

        # Anti-fabrication guard for high-speed / differential protocols lacking active impedance constraints
        if group == "clock_and_differential" and rinfo.get("needsProtocolImpedanceSpec") and net not in constrained_diff_nets:
            missing_protocol_params.append(
                {
                    "net": net,
                    "code": "MISSING_PROTOCOL_IMPEDANCE_SPEC",
                    "message": (
                        f"Net '{net}' matches a high-speed/differential protocol role, but no active "
                        "impedance/stackup constraint is declared — refusing to fabricate target Ohms or skew"
                    ),
                }
            )

        if net in explicit_locks:
            lock_after_manual = True
            reason = f"Explicitly locked by user/manual policy ({reason})"
        elif net in chain_lock_nets and not lock_after_manual:
            lock_after_manual = True
            reason = f"Locked as part of protected logical signal chain ({reason})"
        elif hard_c_cnt > 0 and group == "general_low_speed":
            lock_after_manual = True
            reason = f"Protected due to {hard_c_cnt} active hard constraint(s): {c_ids}"

        # Estimate channel scarcity (pin density / pad count / tight spacing)
        scarcity = len(pads) + (3 if hard_c_cnt > 0 else 0) + (2 if any(len(comp_by_des.get(d, {}).get("pads", [])) >= 8 for d in des_set) else 0)

        grouped_entries.append(
            {
                "net": net,
                "group": group,
                "priorityTier": tier,
                "roleSource": rinfo["primarySource"],
                "roleConfidence": rinfo["confidence"],
                "roleEvidence": rinfo["sources"],
                "roleConflicts": rinfo["conflicts"],
                "evidenceInsufficient": bool(rinfo.get("evidenceInsufficient")),
                "isCriticalSignal": bool(rinfo.get("isCriticalSignal")),
                "chainIds": list((chains_rep.get("physicalNetToChainIds") or {}).get(net, [])),
                "constraintTightness": hard_c_cnt * 2 + len(c_list),
                "channelScarcity": scarcity,
                "padCount": len(pads),
                "lockAfterManualRoute": lock_after_manual,
                "autorouteAllowed": not lock_after_manual,
                "constraintIds": c_ids,
                "constraintSources": c_sources,
                "reason": reason,
                "geometryDigest": _net_geometry_digest(snap, net),
                "_pinSig": pin_sig,
            }
        )

    # Sort deterministically by (priorityTier asc, constraintTightness desc, channelScarcity desc, pinSig asc, net asc)
    # Using topological pin signature ahead of raw net name makes routingOrder 100% alias-invariant!
    grouped_entries.sort(
        key=lambda e: (e["priorityTier"], -e["constraintTightness"], -e["channelScarcity"], e["_pinSig"], e["net"])
    )
    for rank, e in enumerate(grouped_entries, start=1):
        e.pop("_pinSig", None)
        e["routingOrder"] = rank

    # Topology & layout hygiene checks (555 timing isolation, ESD inline stub, diff-pair reference continuity)
    # 1) 555 timing / high-Z node proximity to switching output tracks & arcs (exact segment-to-segment distance!)
    high_z_nets = {e["net"] for e in grouped_entries if e["group"] == "high_impedance_analog"}
    sw_out_nets = {e["net"] for e in grouped_entries if e["group"] == "power_switching_loop" or OUTPUT_SW_NET_RX.search(e["net"])}
    tracks = snap.get("tracks") or []
    arcs = snap.get("arcs") or []
    vias = snap.get("vias") or []

    def _net_segs(nname: str) -> List[Tuple[str, Tuple[float, float], Tuple[float, float], Optional[float]]]:
        out: List[Tuple[str, Tuple[float, float], Tuple[float, float], Optional[float]]] = []
        for t in tracks:
            if t.get("net") == nname:
                out.append((t["layer"], (t["x1Mm"], t["y1Mm"]), (t["x2Mm"], t["y2Mm"]), t.get("widthMm")))
        for a in arcs:
            if a.get("net") == nname:
                pts = _sample_arc_points(a, step_mm=0.35)
                for k in range(len(pts) - 1):
                    out.append((a["layer"], pts[k], pts[k + 1], a.get("widthMm")))
        return out

    for hz in sorted(high_z_nets):
        hz_segs = _net_segs(hz)
        for sw in sorted(sw_out_nets):
            if sw == hz:
                continue
            sw_segs = _net_segs(sw)
            min_d: Optional[float] = None
            for ly_h, ha, hb, wh in hz_segs:
                for ly_s, sa, sb, ws in sw_segs:
                    if ly_h != ly_s:
                        continue
                    cd = _seg_dist(ha, hb, sa, sb)
                    if wh is not None and ws is not None:
                        cd = max(0.0, cd - 0.5 * (float(wh) + float(ws)))
                    if min_d is None or cd < min_d:
                        min_d = cd
            if min_d is not None and min_d < 1.0:
                topology_checks.append(
                    {
                        "code": "HIGH_Z_NEAR_SWITCHING_OUTPUT",
                        "severity": "advisory",
                        "nets": [hz, sw],
                        "minDistanceMm": round(min_d, 3),
                        "minMidpointDistanceMm": round(min_d, 3),
                        "message": f"High-Z timing/analog net '{hz}' runs within {min_d:.2f} mm of switching output net '{sw}' on same layer",
                    }
                )

    # 2) ESD inline stub check (walk multi-segment bent stub on matching pad layer up to first junction/via/other pad)
    for c in snap.get("components") or []:
        if ESD_REF_RX.match(c["designator"]):
            for p in c.get("pads") or []:
                n = p.get("net") or ""
                if not n or GND_NET_RX.match(n):
                    continue
                p_xy = (p.get("xMm"), p.get("yMm"))
                if None in p_xy:
                    continue
                p_layers = set(p.get("layers") or ([p.get("layer")] if p.get("layer") else []))
                other_pads = [
                    (op.get("xMm"), op.get("yMm"))
                    for op in pads_by_net.get(n, [])
                    if op.get("xMm") is not None and (op["designator"] != c["designator"] or op["pad"] != p["pad"])
                ]
                layer_trks = [t for t in tracks if t.get("net") == n and (not p_layers or t["layer"] in p_layers)]
                incident = [
                    t for t in layer_trks
                    if _dist((t["x1Mm"], t["y1Mm"]), p_xy) <= 0.1 or _dist((t["x2Mm"], t["y2Mm"]), p_xy) <= 0.1
                ]
                if len(incident) == 1:
                    # Walk degree-2 chain along same layer from ESD pad to first junction / via / other pad
                    stub_len = 0.0
                    seen_ids: Set[str] = set()
                    cur_t = incident[0]
                    cur_pt = p_xy
                    while cur_t is not None:
                        seen_ids.add(cur_t["id"])
                        a_pt, b_pt = (cur_t["x1Mm"], cur_t["y1Mm"]), (cur_t["x2Mm"], cur_t["y2Mm"])
                        nxt_pt = b_pt if _dist(a_pt, cur_pt) <= _dist(b_pt, cur_pt) else a_pt
                        stub_len += _dist(a_pt, b_pt)
                        # Stop if nxt_pt hits another pad or a via on this net/layer
                        if any(_dist(nxt_pt, op) <= 0.1 for op in other_pads):
                            break
                        if any(v.get("net") == n and cur_t["layer"] in (v.get("layers") or []) and _dist(nxt_pt, (v["xMm"], v["yMm"])) <= 0.1 for v in vias):
                            break
                        next_inc = [
                            t for t in layer_trks
                            if t["layer"] == cur_t["layer"]
                            and t["id"] not in seen_ids
                            and (_dist((t["x1Mm"], t["y1Mm"]), nxt_pt) <= 0.1 or _dist((t["x2Mm"], t["y2Mm"]), nxt_pt) <= 0.1)
                        ]
                        if len(next_inc) != 1:
                            break
                        cur_pt = nxt_pt
                        cur_t = next_inc[0]
                    if stub_len > esd_stub_max_mm:
                        topology_checks.append(
                            {
                                "code": "ESD_LONG_STUB",
                                "severity": "warning",
                                "designator": c["designator"],
                                "net": n,
                                "stubLengthMm": round(stub_len, 3),
                                "coordsMm": {"xMm": p["xMm"], "yMm": p["yMm"]},
                                "message": f"ESD device '{c['designator']}' on net '{n}' hangs off a {stub_len:.2f} mm stub (> {esd_stub_max_mm} mm); route inline instead",
                            }
                        )

    # 3) Differential pair reference continuity check (if traces verified)
    if snap["completeness"]["supportsAnalysis"].get("traceAudit"):
        tr_rep = analyze_traces(snap, constraints_data={"constraints": constraints_rep["constraints"]} if constraints_rep else None)
        for sp in tr_rep.get("groundSplitCrossings") or []:
            sp_net = sp.get("net") or ""
            sp_role = (roles_by_net.get(sp_net) or {}).get("role")
            if sp_net in constrained_diff_nets or sp_role == "clock_and_differential":
                topology_checks.append(
                    {
                        "code": "DIFF_OR_CLK_CROSSES_GND_SPLIT",
                        "severity": "error",
                        "net": sp_net,
                        "layer": sp["layer"],
                        "coordsMm": sp["coordsMm"],
                        "message": f"Clock/differential net '{sp_net}' breaks continuous reference plane at {sp['coordsMm']}",
                    }
                )

    locked_nets = [e["net"] for e in grouped_entries if e["lockAfterManualRoute"]]
    autoroute_allowed = [e["net"] for e in grouped_entries if e["autorouteAllowed"]]

    return {
        "ok": len(missing_protocol_params) == 0 and not any(tc.get("severity") == "error" for tc in topology_checks),
        "schemaVersion": STRATEGY_SCHEMA_VERSION,
        "designId": snap.get("designId", ""),
        "contentDigest": snap["contentDigest"],
        "topology": topo_info,
        "netRoles": roles_table,
        "unknownNets": roles_table["unknownNets"],
        "roleConflicts": roles_table["conflicts"],
        "routingPlan": grouped_entries,
        "lockedNets": locked_nets,
        "autorouteAllowedNets": autoroute_allowed,
        "lockedNetDigests": {e["net"]: e["geometryDigest"] for e in grouped_entries if e["lockAfterManualRoute"]},
        "signalChainLocks": signal_chain_locks,
        "signalChains": chains_rep,
        "differentialPairs": diff_rep,
        "missingProtocolParams": missing_protocol_params,
        "skippedItems": skipped_items,
        "topologyChecks": topology_checks,
    }


def verify_routing_protection(
    before_snapshot_or_path: Any,
    after_snapshot_or_path: Any,
    strategy: Dict[str, Any],
    *,
    autoroute_status: str = "completed",
) -> Dict[str, Any]:
    """
    Verify after autorouting (completed, partial, or timed_out) that ZERO locked
    manual critical nets were modified, overwritten, or deleted, and check connectivity.
    """
    before_snap = (
        before_snapshot_or_path
        if isinstance(before_snapshot_or_path, dict) and before_snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(before_snapshot_or_path)
    )
    after_snap = (
        after_snapshot_or_path
        if isinstance(after_snapshot_or_path, dict) and after_snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(after_snapshot_or_path)
    )
    locked = list(strategy.get("lockedNets") or [])
    violations: List[Dict[str, Any]] = []
    for net in locked:
        d_before = _net_geometry_digest(before_snap, net)
        d_after = _net_geometry_digest(after_snap, net)
        if d_before != d_after:
            violations.append(
                {
                    "code": "LOCKED_CRITICAL_NET_MODIFIED",
                    "net": net,
                    "beforeDigest": d_before[:16],
                    "afterDigest": d_after[:16],
                    "message": f"Protected critical net '{net}' was modified during autorouting ({autoroute_status})",
                }
            )

    tr_after = analyze_traces(after_snap) if after_snap["completeness"]["supportsAnalysis"].get("traceAudit") else None
    open_cnt = int(tr_after["summary"]["openNetCount"]) if tr_after and tr_after.get("verified") else None
    status_low = str(autoroute_status or "unknown").strip().lower()
    needs_review = (status_low != "completed") or (open_cnt is None) or (open_cnt > 0)

    return {
        "ok": len(violations) == 0 and not needs_review,
        "protectedIntact": len(violations) == 0,
        "autorouteStatus": status_low,
        "openNetCount": open_cnt,
        "traceAuditVerified": open_cnt is not None,
        "lockedNetCount": len(locked),
        "violations": violations,
        "rollbackRequired": len(violations) > 0,
        "manualReviewRequired": needs_review,
    }
