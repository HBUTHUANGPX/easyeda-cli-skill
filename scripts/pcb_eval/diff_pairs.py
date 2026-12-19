"""
Issue #27: Differential-pair trunk vs termination / TVS / DNP stub separation,
series common-mode choke traversal, coupling geometry audit, and anti-fabrication
guards for missing protocol budgets or stackup parameters.

Hard guarantees:
- Strictly separates main source->sink trunk length and layer changes (`trunk`)
  from shunt/T-stub branches to termination resistors, TVS/ESD diodes, or DNP
  pads (`stubs`), preventing false length-skew conclusions and bad length tuning.
- Preserves physical copper stubs even when the attached component is DNP
  (`loadState = "dnp"`), explicitly flagging unpopulated stub copper.
- Distinguishes termination resistors (bridging P<->N), TVS/ESD clamps, and
  4-pin series common-mode chokes (traversing across the choke while reporting
  choke body span separately).
- Computes uncoupled length, max/min pair spacing, asymmetric layer-change
  coordinates, and reference layers.
- Refuses to auto-generate length-tuning suggestions or impedance compliance
  conclusions whenever protocol skew/impedance budget or verified stackup
  dielectric data is missing.
"""

from __future__ import annotations

import heapq
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .snapshot import load_pcb_snapshot
from .trace_graph import (
    DEFAULT_CONNECT_TOL_MM,
    GND_NET_RX,
    _build_net_graph,
    _build_pad_catalog,
    _dist,
)

DIFF_PAIRS_SCHEMA_VERSION = "pcb-diff-pairs/1.0"

TERM_REF_RX = re.compile(r"^R\d+[A-Z]?$", re.IGNORECASE)
TVS_REF_RX = re.compile(r"^(?:TVS|ESD|D_ESD|U_ESD|D)\d+[A-Z]?$", re.IGNORECASE)
CMC_REF_RX = re.compile(r"^(?:L|CMC|CM|FB|T)\d+[A-Z]?$", re.IGNORECASE)
CONN_REF_RX = re.compile(r"^(?:J|CN|P|JP|CON|HDR)\d*[A-Z0-9_]*$", re.IGNORECASE)
IC_REF_RX = re.compile(r"^(?:U|IC)\d*[A-Z0-9_]*$", re.IGNORECASE)

DIFF_PAIR_SUFFIXES = (
    ("H", "L"),
    ("_H", "_L"),
    ("_P", "_N"),
    ("P", "N"),
    ("_DP", "_DM"),
    ("DP", "DM"),
    ("_A", "_B"),
    ("A", "B"),
    ("+", "-"),
)


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _shortest_path_detailed(
    g: Any,
    start_nodes: Sequence[int],
    end_nodes: Sequence[int],
) -> Optional[Dict[str, Any]]:
    if not start_nodes or not end_nodes:
        return None
    end_set = set(end_nodes)
    pq: List[Tuple[float, int, int]] = []
    best: Dict[int, Tuple[float, int]] = {}
    parent: Dict[int, Tuple[int, Dict[str, Any]]] = {}
    for s in start_nodes:
        best[s] = (0.0, 0)
        heapq.heappush(pq, (0.0, 0, s))

    goal: Optional[int] = None
    while pq:
        dist, vias, u = heapq.heappop(pq)
        if (dist, vias) > best.get(u, (float("inf"), 10**9)):
            continue
        if u in end_set:
            goal = u
            break
        for edge in g.adj.get(u, []):
            v = edge["to"]
            nd = round(dist + float(edge["lengthMm"]), 9)
            nv = vias + (1 if edge["kind"] == "via" else 0)
            if (nd, nv) < best.get(v, (float("inf"), 10**9)):
                best[v] = (nd, nv)
                parent[v] = (u, edge)
                heapq.heappush(pq, (nd, nv, v))

    if goal is None:
        return None

    node_seq = [goal]
    edge_seq: List[Dict[str, Any]] = []
    cur = goal
    while cur in parent:
        prev, ed = parent[cur]
        node_seq.append(prev)
        edge_seq.append(ed)
        cur = prev
    node_seq.reverse()
    edge_seq.reverse()

    planar_mm = 0.0
    copper_edge_ids: Set[int] = set()
    via_events: List[Dict[str, Any]] = []
    layers_used: Set[str] = set()
    segments: List[Tuple[str, Tuple[float, float], Tuple[float, float]]] = []

    for idx, ed in enumerate(edge_seq):
        u_nd = g.nodes[node_seq[idx]]
        v_nd = g.nodes[node_seq[idx + 1]]
        if ed["kind"] in ("track", "arc"):
            planar_mm += float(ed["lengthMm"])
            if ed.get("edgeId", -1) >= 0:
                copper_edge_ids.add(int(ed["edgeId"]))
            layers_used.add(ed["layer"])
            segments.append((ed["layer"], (u_nd["xMm"], u_nd["yMm"]), (v_nd["xMm"], v_nd["yMm"])))
        elif ed["kind"] == "via":
            via_events.append(
                {
                    "xMm": v_nd["xMm"],
                    "yMm": v_nd["yMm"],
                    "fromLayer": u_nd["layer"],
                    "toLayer": v_nd["layer"],
                }
            )
            layers_used.add(u_nd["layer"])
            layers_used.add(v_nd["layer"])

    return {
        "planarCopperMm": _r4(planar_mm),
        "viaCount": len(via_events),
        "vias": via_events,
        "layersUsed": sorted(layers_used),
        "copperEdgeIds": copper_edge_ids,
        "nodeIds": set(node_seq),
        "segments": segments,
    }


def _sample_segments_with_layers(
    segments: Sequence[Tuple[str, Tuple[float, float], Tuple[float, float]]],
    step_mm: float = 0.25,
) -> List[Tuple[str, Tuple[float, float], float]]:
    """Return list of (layer, (x, y), ds_mm) along a trunk polyline."""
    samples: List[Tuple[str, Tuple[float, float], float]] = []
    for ly, a, b in segments:
        slen = _dist(a, b)
        if slen <= 1e-6:
            continue
        n = max(2, int(math.ceil(slen / max(step_mm, 0.1))))
        ds = slen / n
        for k in range(n):
            t = (k + 0.5) / n
            samples.append((ly, (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), ds))
    return samples


def _auto_detect_diff_pairs(
    snap: Dict[str, Any],
    constraints_rep: Optional[Dict[str, Any]],
    explicit_pairs: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Collect and MERGE explicit differential pairs from caller, snapshot, constraints, and canonical naming pairs."""
    pairs_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    order: List[Tuple[str, str]] = []

    def _merge(pnet: str, nnet: str, meta: Optional[Dict[str, Any]] = None) -> None:
        key = tuple(sorted((pnet, nnet)))
        if not pnet or not nnet or pnet == nnet:
            return
        if key not in pairs_by_key:
            rec = dict(meta or {})
            rec["posNet"] = pnet
            rec["negNet"] = nnet
            pairs_by_key[key] = rec
            order.append(key)
        elif meta:
            dst = pairs_by_key[key]
            # Merge missing metadata fields (especially maxSkewMm / targetImpedanceOhm across multiple constraints!)
            for mk, mv in meta.items():
                if mv is None or mk in ("posNet", "negNet"):
                    continue
                if mk == "maxSkewMm":
                    dst["maxSkewMm"] = min(float(dst["maxSkewMm"]), float(mv)) if dst.get("maxSkewMm") is not None else float(mv)
                elif mk not in dst or dst.get(mk) is None:
                    dst[mk] = mv

    def _dp_nets(dp: Any) -> Tuple[str, str]:
        if not isinstance(dp, dict):
            return "", ""
        p = str(dp.get("posNet") or dp.get("positiveNet") or "").strip()
        n = str(dp.get("negNet") or dp.get("negativeNet") or "").strip()
        return p, n

    for dp in explicit_pairs or []:
        pn, nn = _dp_nets(dp)
        if pn and nn:
            _merge(pn, nn, dp)

    for dp in snap.get("differentialPairs") or []:
        pn, nn = _dp_nets(dp)
        if pn and nn:
            _merge(pn, nn, dp)

    if isinstance(constraints_rep, dict):
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            if not app.get("active"):
                continue
            t = c.get("target") or {}
            if str(t.get("kind") or "").lower() == "net_pair" and isinstance(t.get("ref"), list) and len(t["ref"]) == 2:
                method = str(c.get("measurementMethod") or "").lower()
                b = c.get("bounds") or {}
                meta: Dict[str, Any] = {"constraintSource": f"constraint:{c.get('id')}"}
                if method == "length_mismatch" and b.get("max") is not None:
                    meta["maxSkewMm"] = float(b["max"])
                if method == "differential_impedance" and b.get("target") is not None:
                    meta["targetImpedanceOhm"] = float(b["target"])
                _merge(str(t["ref"][0]).strip(), str(t["ref"][1]).strip(), meta)

    if explicit_pairs:
        explicit_keys = {tuple(sorted(_dp_nets(dp))) for dp in explicit_pairs if all(_dp_nets(dp))}
        return [pairs_by_key[k] for k in order if k in explicit_keys]

    # Auto-detect standard pairs present in snapshot (CANH/CANL, CAN_H/CAN_L, SYA/SYB, USB_DP/USB_DM, *_P/*_N)
    all_nets = sorted((snap.get("nets") or {}).keys())
    net_set = set(all_nets)
    explicit_net_patterns = [
        (r"^(CAN\d*[_-]?)H$", r"\1L"),
        (r"^(USB\d*[_-]?)DP$", r"\1DM"),
        (r"^(SY\d*[_-]?)A$", r"\1B"),
        (r"^(RS485\d*[_-]?)A$", r"\1B"),
        (r"^(.+[_-])P$", r"\1N"),
        (r"^(.+[_-])POS$", r"\1NEG"),
    ]
    for n in all_nets:
        for pat, repl in explicit_net_patterns:
            m = re.match(pat, n, re.IGNORECASE)
            if m:
                mate = re.sub(pat, repl, n, flags=re.IGNORECASE)
                mate_exact = next((x for x in all_nets if x.upper() == mate.upper() and x != n), None)
                if mate_exact and mate_exact in net_set:
                    _merge(n, mate_exact, {"source": "auto_pair_name"})
    return [pairs_by_key[k] for k in order]


def _find_series_cmc(
    pos_net: str,
    neg_net: str,
    comps: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    Detect a 4-pin common-mode choke (L*/CMC*/FB*) bridging (pos_net, neg_net)
    to another pair (pos_out, neg_out).
    """
    for c in comps:
        des = c["designator"]
        if not CMC_REF_RX.match(des) or c.get("dnp"):
            continue
        pads = [p for p in (c.get("pads") or []) if p.get("net")]
        if len(pads) != 4:
            continue
        p_nets = {p["net"] for p in pads}
        if pos_net in p_nets and neg_net in p_nets and len(p_nets) == 4:
            other_nets = sorted(p_nets - {pos_net, neg_net})
            # Pair pins: standard 4-pin CMC winding pairs are (1,2)/(4,3) or (1,4)/(2,3) or declared windings
            pos_pad = next(p for p in pads if p["net"] == pos_net)
            neg_pad = next(p for p in pads if p["net"] == neg_net)
            other_pads = [p for p in pads if p["net"] in other_nets]
            # Match each input pad to output pad by minimum total pair Euclidean distance (rotation-invariant!)
            def _pd(pa: Dict[str, Any], pb: Dict[str, Any]) -> float:
                return _dist((pa.get("xMm") or 0.0, pa.get("yMm") or 0.0), (pb.get("xMm") or 0.0, pb.get("yMm") or 0.0))

            if _pd(pos_pad, other_pads[0]) + _pd(neg_pad, other_pads[1]) <= _pd(pos_pad, other_pads[1]) + _pd(neg_pad, other_pads[0]):
                pos_out_pad, neg_out_pad = other_pads[0], other_pads[1]
            else:
                pos_out_pad, neg_out_pad = other_pads[1], other_pads[0]
            return {
                "designator": des,
                "posInPad": pos_pad,
                "posOutPad": pos_out_pad,
                "negInPad": neg_pad,
                "negOutPad": neg_out_pad,
                "posOutNet": pos_out_pad["net"],
                "negOutNet": neg_out_pad["net"],
                "posSpanMm": _r4(_dist((pos_pad["xMm"], pos_pad["yMm"]), (pos_out_pad["xMm"], pos_out_pad["yMm"])))
                if None not in (pos_pad.get("xMm"), pos_pad.get("yMm"), pos_out_pad.get("xMm"), pos_out_pad.get("yMm"))
                else None,
                "negSpanMm": _r4(_dist((neg_pad["xMm"], neg_pad["yMm"]), (neg_out_pad["xMm"], neg_out_pad["yMm"])))
                if None not in (neg_pad.get("xMm"), neg_pad.get("yMm"), neg_out_pad.get("xMm"), neg_out_pad.get("yMm"))
                else None,
            }
    return None


def analyze_differential_pairs(
    snapshot_or_path: Any,
    *,
    differential_pairs: Optional[Sequence[Dict[str, Any]]] = None,
    constraints_rep: Optional[Dict[str, Any]] = None,
    coupling_max_spacing_mm: float = 2.0,
    tol_mm: float = DEFAULT_CONNECT_TOL_MM,
    reference_layer_lookup: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Analyze differential pairs separating main source->sink trunks from
    termination/TVS/DNP stubs, reporting coupling metrics and blocking fabricated
    tuning/impedance conclusions when protocol budget or stackup is missing.
    """
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    comp = snap["completeness"]
    supports = comp["supportsAnalysis"]
    if not supports.get("traceAudit"):
        return {
            "ok": False,
            "verified": False,
            "schemaVersion": DIFF_PAIRS_SCHEMA_VERSION,
            "contentDigest": snap["contentDigest"],
            "reason": "TRACE_AUDIT_UNVERIFIED",
            "pairs": [],
        }

    vertical_supported = bool(supports.get("verticalViaLength"))
    stackup = snap.get("stackup")
    has_stackup_dielectric = bool(
        isinstance(stackup, dict)
        and any(
            ly.get("type") in ("dielectric", "prepreg", "core") and ly.get("thicknessMm") is not None
            for ly in (stackup.get("layers") or [])
        )
    )
    pads_by_net, pads_by_ref = _build_pad_catalog(snap)
    comps = snap.get("components") or []
    comp_by_des = {c["designator"]: c for c in comps}

    tracks_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for tr in snap.get("tracks") or []:
        if tr.get("net"):
            tracks_by_net.setdefault(tr["net"], []).append(tr)
    arcs_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for ar in snap.get("arcs") or []:
        if ar.get("net"):
            arcs_by_net.setdefault(ar["net"], []).append(ar)
    vias_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for vi in snap.get("vias") or []:
        if vi.get("net"):
            vias_by_net.setdefault(vi["net"], []).append(vi)

    graph_cache: Dict[str, Tuple[Any, Dict[str, List[int]]]] = {}

    def _get_graph(net: str) -> Tuple[Any, Dict[str, List[int]]]:
        if net not in graph_cache:
            g, pnm, _ = _build_net_graph(
                net,
                pads_by_net.get(net, []),
                tracks_by_net.get(net, []),
                arcs_by_net.get(net, []),
                vias_by_net.get(net, []),
                stackup,
                vertical_supported,
                tol_mm,
            )
            graph_cache[net] = (g, pnm)
        return graph_cache[net]

    pair_specs = _auto_detect_diff_pairs(snap, constraints_rep, explicit_pairs=differential_pairs)
    pairs_out: List[Dict[str, Any]] = []
    seen_cmc_pair_nets: Set[frozenset] = set()

    for idx_p, spec in enumerate(pair_specs, start=1):
        pnet = str(spec.get("posNet") or "").strip()
        nnet = str(spec.get("negNet") or "").strip()
        if not pnet or not nnet:
            continue
        if frozenset({pnet, nnet}) in seen_cmc_pair_nets:
            continue

        # Check if a 4-pin common-mode choke bridges (pnet, nnet) to downstream (pnet2, nnet2)
        cmc = _find_series_cmc(pnet, nnet, comps)
        if cmc:
            seen_cmc_pair_nets.add(frozenset({cmc["posOutNet"], cmc["negOutNet"]}))

        pos_pads = pads_by_net.get(pnet, [])
        neg_pads = pads_by_net.get(nnet, [])
        if cmc:
            pos_all_pads = pos_pads + pads_by_net.get(cmc["posOutNet"], [])
            neg_all_pads = neg_pads + pads_by_net.get(cmc["negOutNet"], [])
        else:
            pos_all_pads = pos_pads
            neg_all_pads = neg_pads

        # Identify shared devices touching BOTH P and N sides
        pos_des = {p["designator"] for p in pos_all_pads}
        neg_des = {p["designator"] for p in neg_all_pads}
        shared_des = sorted(pos_des & neg_des)
        if cmc:
            shared_des = [d for d in shared_des if d != cmc["designator"]]

        # Classify shared devices into main endpoints (connectors/ICs) vs shunt stubs (termination R, TVS/ESD)
        explicit_src = str(spec.get("source") or "").strip()
        explicit_sink = str(spec.get("sink") or "").strip()
        explicit_stubs = {str(x).strip() for x in (spec.get("stubComponents") or []) if str(x).strip()}

        trunk_devices: List[str] = []
        stub_devices: List[Dict[str, Any]] = []

        for d in shared_des:
            cobj = comp_by_des.get(d, {})
            if d in (explicit_src, explicit_sink):
                trunk_devices.append(d)
                continue
            if d in explicit_stubs:
                skind = "termination" if TERM_REF_RX.match(d) else ("tvs_esd" if TVS_REF_RX.match(d) else "general_stub")
                stub_devices.append({"designator": d, "stubKind": skind, "dnp": bool(cobj.get("dnp"))})
                continue
            if TERM_REF_RX.match(d):
                stub_devices.append({"designator": d, "stubKind": "termination", "dnp": bool(cobj.get("dnp"))})
            elif TVS_REF_RX.match(d):
                stub_devices.append({"designator": d, "stubKind": "tvs_esd", "dnp": bool(cobj.get("dnp"))})
            elif CONN_REF_RX.match(d) or IC_REF_RX.match(d):
                trunk_devices.append(d)
            else:
                stub_devices.append({"designator": d, "stubKind": "general_stub", "dnp": bool(cobj.get("dnp"))})

        # Also check single-sided stub devices (e.g., an asymmetric resistor/TVS hanging off only P or only N!)
        for side_lbl, spads in (("pos", pos_all_pads), ("neg", neg_all_pads)):
            for p in spads:
                d = p["designator"]
                if d in shared_des or (cmc and d == cmc["designator"]):
                    continue
                if TERM_REF_RX.match(d) or TVS_REF_RX.match(d) or d in explicit_stubs:
                    if not any(sd["designator"] == d for sd in stub_devices):
                        cobj = comp_by_des.get(d, {})
                        skind = "termination" if TERM_REF_RX.match(d) else ("tvs_esd" if TVS_REF_RX.match(d) else "general_stub")
                        stub_devices.append({"designator": d, "stubKind": skind, "dnp": bool(cobj.get("dnp")), "singleSide": side_lbl})

        # Pick source and sink trunk devices
        src_des = explicit_src if explicit_src in pos_des and explicit_src in neg_des else None
        sink_des = explicit_sink if explicit_sink in pos_des and explicit_sink in neg_des else None
        if not src_des or not sink_des:
            # Prefer connector -> IC ordering when available
            ordered = sorted(
                trunk_devices,
                key=lambda d: (0 if CONN_REF_RX.match(d) else (1 if IC_REF_RX.match(d) else 2), d),
            )
            if len(ordered) >= 2:
                src_des = src_des or ordered[0]
                sink_des = sink_des or ordered[-1]
            elif len(ordered) == 1:
                src_des = src_des or ordered[0]

        def _trace_side(
            side: str,
            net_a: str,
            net_b: Optional[str],
            cmc_in_pad: Optional[Dict[str, Any]],
            cmc_out_pad: Optional[Dict[str, Any]],
        ) -> Dict[str, Any]:
            g1, pnm1 = _get_graph(net_a)
            total_copper = g1.total_planar_copper_mm()
            total_vias = len(vias_by_net.get(net_a, []))
            if net_b:
                g2, pnm2 = _get_graph(net_b)
                total_copper = _r4(total_copper + g2.total_planar_copper_mm())
                total_vias += len(vias_by_net.get(net_b, []))
            else:
                g2, pnm2 = None, None

            if not src_des or not sink_des:
                return {
                    "net": net_a,
                    "downstreamNet": net_b,
                    "trunkConnected": False,
                    "trunkLengthMm": None,
                    "trunkViaCount": None,
                    "trunkVias": [],
                    "trunkLayers": [],
                    "trunkSegments": [],
                    "totalCopperMm": total_copper,
                    "totalViaCount": total_vias,
                    "stubs": [],
                    "reason": "Could not identify both source and sink trunk endpoints",
                }

            # Orient CMC nets cleanly so src_des sits on net_a and sink_des sits on net_b (fixes auto-detect & IC-side decl!)
            if net_b:
                src_on_a = any(p["designator"] == src_des for p in pads_by_net.get(net_a, []))
                src_on_b = any(p["designator"] == src_des for p in pads_by_net.get(net_b, []))
                if not src_on_a and src_on_b:
                    net_a, net_b = net_b, net_a
                    cmc_in_pad, cmc_out_pad = cmc_out_pad, cmc_in_pad
                    g1, pnm1 = _get_graph(net_a)
                    g2, pnm2 = _get_graph(net_b)

            src_pads_a = [p for p in pads_by_net.get(net_a, []) if p["designator"] == src_des]
            if not net_b:
                sink_pads_a = [p for p in pads_by_net.get(net_a, []) if p["designator"] == sink_des]
                sp = _shortest_path_detailed(
                    g1,
                    [nid for p in src_pads_a for nid in pnm1.get(p["uid"], [])],
                    [nid for p in sink_pads_a for nid in pnm1.get(p["uid"], [])],
                )
                trunk_edge_ids_1 = sp["copperEdgeIds"] if sp else set()
                trunk_node_ids_1 = sp["nodeIds"] if sp else set()
                trunk_len = sp["planarCopperMm"] if sp else None
                trunk_vias = [{**v, "net": net_a} for v in (sp["vias"] if sp else [])]
                trunk_layers = sp["layersUsed"] if sp else []
                trunk_segs = sp["segments"] if sp else []
                trunk_ok = sp is not None
                trunk_edge_ids_2: Set[int] = set()
                trunk_node_ids_2: Set[int] = set()
            else:
                assert g2 is not None and pnm2 is not None and cmc_in_pad and cmc_out_pad
                in_uid = next((p["uid"] for p in pads_by_net.get(net_a, []) if p["designator"] == cmc["designator"] and p["pad"] == cmc_in_pad["pad"]), None)
                out_uid = next((p["uid"] for p in pads_by_net.get(net_b, []) if p["designator"] == cmc["designator"] and p["pad"] == cmc_out_pad["pad"]), None)
                sink_pads_b = [p for p in pads_by_net.get(net_b, []) if p["designator"] == sink_des]
                sp1 = _shortest_path_detailed(
                    g1,
                    [nid for p in src_pads_a for nid in pnm1.get(p["uid"], [])],
                    pnm1.get(in_uid or "", []),
                )
                sp2 = _shortest_path_detailed(
                    g2,
                    pnm2.get(out_uid or "", []),
                    [nid for p in sink_pads_b for nid in pnm2.get(p["uid"], [])],
                )
                trunk_ok = sp1 is not None and sp2 is not None
                trunk_len = _r4(sp1["planarCopperMm"] + sp2["planarCopperMm"]) if trunk_ok else None
                trunk_vias = [{**v, "net": net_a} for v in (sp1["vias"] if sp1 else [])] + [{**v, "net": net_b} for v in (sp2["vias"] if sp2 else [])]
                trunk_layers = sorted(set((sp1["layersUsed"] if sp1 else []) + (sp2["layersUsed"] if sp2 else [])))
                trunk_segs = (sp1["segments"] if sp1 else []) + (sp2["segments"] if sp2 else [])
                trunk_edge_ids_1 = sp1["copperEdgeIds"] if sp1 else set()
                trunk_node_ids_1 = sp1["nodeIds"] if sp1 else set()
                trunk_edge_ids_2 = sp2["copperEdgeIds"] if sp2 else set()
                trunk_node_ids_2 = sp2["nodeIds"] if sp2 else set()

            # Measure each stub attached on net_a (or net_b): shortest path from trunk_nodes to stub pad
            # plus report remaining off-trunk copper and off-trunk vias!
            stubs_out: List[Dict[str, Any]] = []
            for sdev in stub_devices:
                sdes = sdev["designator"]
                for cur_net, cur_g, cur_pnm, t_nodes, t_edges in (
                    (net_a, g1, pnm1, trunk_node_ids_1, trunk_edge_ids_1),
                    *(([(net_b, g2, pnm2, trunk_node_ids_2, trunk_edge_ids_2)] if net_b and g2 and pnm2 else [])),
                ):
                    st_pads = [p for p in pads_by_net.get(cur_net, []) if p["designator"] == sdes]
                    if not st_pads or not t_nodes:
                        continue
                    st_nodes = [nid for p in st_pads for nid in cur_pnm.get(p["uid"], [])]
                    # Check if pad lies directly inline on the trunk (stub length == 0)
                    if set(st_nodes) & t_nodes:
                        stubs_out.append(
                            {
                                "side": side,
                                "net": cur_net,
                                "designator": sdes,
                                "pad": st_pads[0]["uid"],
                                "stubKind": sdev["stubKind"],
                                "loadState": "dnp" if sdev["dnp"] else "populated",
                                "inlineOnTrunk": True,
                                "lengthMm": 0.0,
                                "viaCount": 0,
                                "vias": [],
                                "hasUnpopulatedCopperStub": False,
                            }
                        )
                    else:
                        sp_st = _shortest_path_detailed(cur_g, sorted(t_nodes), st_nodes)
                        if sp_st is not None:
                            stubs_out.append(
                                {
                                    "side": side,
                                    "net": cur_net,
                                    "designator": sdes,
                                    "pad": st_pads[0]["uid"],
                                    "stubKind": sdev["stubKind"],
                                    "loadState": "dnp" if sdev["dnp"] else "populated",
                                    "inlineOnTrunk": False,
                                    "lengthMm": sp_st["planarCopperMm"],
                                    "viaCount": sp_st["viaCount"],
                                    "vias": sp_st["vias"],
                                    "hasUnpopulatedCopperStub": bool(sdev["dnp"] and sp_st["planarCopperMm"] > 1e-4),
                                }
                            )

            return {
                "net": net_a,
                "downstreamNet": net_b,
                "trunkConnected": trunk_ok,
                "trunkLengthMm": trunk_len,
                "trunkViaCount": len(trunk_vias) if trunk_ok else None,
                "trunkVias": trunk_vias,
                "trunkLayers": trunk_layers,
                "trunkSegments": trunk_segs,
                "totalCopperMm": total_copper,
                "totalViaCount": total_vias,
                "offTrunkCopperMm": _r4(max(0.0, total_copper - trunk_len)) if trunk_len is not None else None,
                "offTrunkViaCount": max(0, total_vias - len(trunk_vias)) if trunk_ok else None,
                "stubs": stubs_out,
            }

        pos_res = _trace_side(
            "pos",
            pnet,
            cmc["posOutNet"] if cmc else None,
            cmc["posInPad"] if cmc else None,
            cmc["posOutPad"] if cmc else None,
        )
        neg_res = _trace_side(
            "neg",
            nnet,
            cmc["negOutNet"] if cmc else None,
            cmc["negInPad"] if cmc else None,
            cmc["negOutPad"] if cmc else None,
        )

        trunk_skew_mm: Optional[float] = None
        total_copper_diff_mm = _r4(abs(pos_res["totalCopperMm"] - neg_res["totalCopperMm"]))
        if pos_res["trunkLengthMm"] is not None and neg_res["trunkLengthMm"] is not None:
            trunk_skew_mm = _r4(abs(pos_res["trunkLengthMm"] - neg_res["trunkLengthMm"]))

        # Symmetric bidirectional coupling geometry along main trunk (pos->neg AND neg->pos!)
        uncoupled_mm: Optional[float] = None
        max_spacing_mm: Optional[float] = None
        min_spacing_mm: Optional[float] = None
        if pos_res["trunkConnected"] and neg_res["trunkConnected"]:
            pos_samples = _sample_segments_with_layers(pos_res["trunkSegments"], step_mm=0.25)
            neg_samples = _sample_segments_with_layers(neg_res["trunkSegments"], step_mm=0.25)
            if pos_samples and neg_samples:
                def _one_way_coupling(src_s: Sequence[Any], dst_s: Sequence[Any]) -> Tuple[float, List[float]]:
                    u_acc = 0.0
                    d_all: List[float] = []
                    for sly, spt, ds in src_s:
                        same_ly_dst = [dpt for dly, dpt, _ in dst_s if dly == sly]
                        if not same_ly_dst:
                            u_acc += ds
                            d_all.append(min(_dist(spt, dpt) for _, dpt, _ in dst_s))
                        else:
                            d_same = min(_dist(spt, dpt) for dpt in same_ly_dst)
                            d_all.append(d_same)
                            if d_same > coupling_max_spacing_mm + 1e-6:
                                u_acc += ds
                    return u_acc, d_all

                unc_p, dp_all = _one_way_coupling(pos_samples, neg_samples)
                unc_n, dn_all = _one_way_coupling(neg_samples, pos_samples)
                dists_all = dp_all + dn_all
                uncoupled_mm = _r4(max(unc_p, unc_n))
                max_spacing_mm = _r4(max(dists_all))
                min_spacing_mm = _r4(min(dists_all))

        # Asymmetric layer changes on the TRUNK (match pos trunk vias to nearest neg trunk via within 2.5 mm)
        asymmetric_changes: List[Dict[str, Any]] = []
        p_vias = list(pos_res["trunkVias"])
        n_vias = list(neg_res["trunkVias"])
        used_n: Set[int] = set()
        for pv in p_vias:
            match_i = None
            for ni, nv in enumerate(n_vias):
                if ni in used_n:
                    continue
                if {pv["fromLayer"], pv["toLayer"]} == {nv["fromLayer"], nv["toLayer"]} and _dist((pv["xMm"], pv["yMm"]), (nv["xMm"], nv["yMm"])) <= 2.5:
                    match_i = ni
                    break
            if match_i is not None:
                used_n.add(match_i)
            else:
                asymmetric_changes.append(
                    {
                        "side": "pos",
                        "net": pv.get("net") or pnet,
                        "coordsMm": {"xMm": pv["xMm"], "yMm": pv["yMm"]},
                        "fromLayer": pv["fromLayer"],
                        "toLayer": pv["toLayer"],
                        "reason": "Unmatched layer-change via on positive trunk",
                    }
                )
        for ni, nv in enumerate(n_vias):
            if ni not in used_n:
                asymmetric_changes.append(
                    {
                        "side": "neg",
                        "net": nv.get("net") or nnet,
                        "coordsMm": {"xMm": nv["xMm"], "yMm": nv["yMm"]},
                        "fromLayer": nv["fromLayer"],
                        "toLayer": nv["toLayer"],
                        "reason": "Unmatched layer-change via on negative trunk",
                    }
                )

        # Reference layers on trunk
        ref_layers_summary: Dict[str, Any] = {}
        if reference_layer_lookup is not None:
            for side_k, res_s in (("pos", pos_res), ("neg", neg_res)):
                rlist = []
                for ly in res_s["trunkLayers"]:
                    r_info = reference_layer_lookup(ly, res_s["net"])
                    rlist.append({"signalLayer": ly, **(r_info if isinstance(r_info, dict) else {"referenceLayer": r_info})})
                ref_layers_summary[side_k] = rlist

        # Anti-fabrication guard for length tuning & impedance conclusions!
        has_skew_budget = spec.get("maxSkewMm") is not None
        has_imp_budget = spec.get("targetImpedanceOhm") is not None
        missing_params: List[str] = []
        if not has_skew_budget:
            missing_params.append("protocol_max_skew_budget")
        if not has_imp_budget:
            missing_params.append("protocol_target_impedance_ohm")
        if not has_stackup_dielectric:
            missing_params.append("verified_stackup_dielectric")

        needs_stackup_for_tune = (
            (pos_res["trunkViaCount"] or 0) > 0
            or (neg_res["trunkViaCount"] or 0) > 0
            or (pos_res["trunkLayers"] != neg_res["trunkLayers"])
        )
        auto_tune_allowed = (
            has_skew_budget
            and pos_res["trunkConnected"]
            and neg_res["trunkConnected"]
            and (has_stackup_dielectric or not needs_stackup_for_tune)
        )
        impedance_conclusion = (
            "unverified_missing_protocol_or_stackup"
            if (not has_imp_budget or not has_stackup_dielectric)
            else "geometry_ready_for_field_solver"
        )

        all_stubs = pos_res["stubs"] + neg_res["stubs"]
        pairs_out.append(
            {
                "pairId": str(spec.get("id") or f"diff_{idx_p}_{pnet}_{nnet}"),
                "posNet": pnet,
                "negNet": nnet,
                "source": src_des,
                "sink": sink_des,
                "seriesCommonModeChoke": (
                    {
                        "designator": cmc["designator"],
                        "downstreamNets": [cmc["posOutNet"], cmc["negOutNet"]],
                        "posSpanMm": cmc["posSpanMm"],
                        "negSpanMm": cmc["negSpanMm"],
                    }
                    if cmc
                    else None
                ),
                "trunk": {
                    "connected": pos_res["trunkConnected"] and neg_res["trunkConnected"],
                    "posLengthMm": pos_res["trunkLengthMm"],
                    "negLengthMm": neg_res["trunkLengthMm"],
                    "skewMm": trunk_skew_mm,
                    "posViaCount": pos_res["trunkViaCount"],
                    "negViaCount": neg_res["trunkViaCount"],
                    "posLayers": pos_res["trunkLayers"],
                    "negLayers": neg_res["trunkLayers"],
                    "asymmetricLayerChanges": asymmetric_changes,
                    "uncoupledLengthMm": uncoupled_mm,
                    "maxSpacingMm": max_spacing_mm,
                    "minSpacingMm": min_spacing_mm,
                    "referenceLayers": ref_layers_summary,
                },
                "totals": {
                    "posTotalCopperMm": pos_res["totalCopperMm"],
                    "negTotalCopperMm": neg_res["totalCopperMm"],
                    "totalCopperDiffMm": total_copper_diff_mm,
                    "posTotalViaCount": pos_res["totalViaCount"],
                    "negTotalViaCount": neg_res["totalViaCount"],
                    "posOffTrunkCopperMm": pos_res.get("offTrunkCopperMm"),
                    "negOffTrunkCopperMm": neg_res.get("offTrunkCopperMm"),
                    "posOffTrunkViaCount": pos_res.get("offTrunkViaCount"),
                    "negOffTrunkViaCount": neg_res.get("offTrunkViaCount"),
                },
                "stubs": all_stubs,
                "hasDnpCopperStub": any(s.get("hasUnpopulatedCopperStub") for s in all_stubs),
                "budgets": {
                    "maxSkewMm": float(spec["maxSkewMm"]) if spec.get("maxSkewMm") is not None else None,
                    "targetImpedanceOhm": float(spec["targetImpedanceOhm"]) if spec.get("targetImpedanceOhm") is not None else None,
                },
                "missingParameters": missing_params,
                "autoLengthTuneAllowed": auto_tune_allowed,
                "lengthTuningRecommendation": (
                    None
                    if not auto_tune_allowed
                    else (
                        "within_budget"
                        if trunk_skew_mm is not None and trunk_skew_mm <= float(spec["maxSkewMm"])
                        else f"trunk_skew_{trunk_skew_mm}mm_exceeds_budget_{spec['maxSkewMm']}mm"
                    )
                ),
                "impedanceConclusion": impedance_conclusion,
            }
        )

    ok = all(p["trunk"]["connected"] for p in pairs_out) if pairs_out else True
    return {
        "ok": ok,
        "verified": True,
        "schemaVersion": DIFF_PAIRS_SCHEMA_VERSION,
        "contentDigest": snap["contentDigest"],
        "pairCount": len(pairs_out),
        "pairs": pairs_out,
    }
