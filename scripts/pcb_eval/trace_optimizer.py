"""
Issue #17: Guarded local trace straightening, collinear merging, backtrack
cleanup, and redundant paired-via removal with strict dry-run default,
protected-net isolation, return-path/clearance rejection, and verified rollback.

Hard guarantees:
- Default mode is STRICTLY dry-run (`apply=False`). Writing requires explicit
  `authorized_copy=True` and generates a deterministic `groupId` + pre-edit
  snapshot for full rollback on ANY failure, exception, or unknown gate state.
- Only modifies general low-speed nets permitted by `build_routing_strategy` (#15).
- Strictly preserves T-junction nodes (degree >= 3), test points (`TP*`),
  locked traces, differential/length-matched/RF/power/GND/high-Z/sensitive nets,
  and all return/thermal/stitching/ambiguous-purpose vias.
- Rejects any shortcut that crosses a GND plane split, crosses a keepout/slot,
  violates other-net clearance, or creates sharp acute bends/stubs.
- 100% idempotent: re-running on an already-optimized snapshot emits 0 edits.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .return_path import analyze_return_path
from .routing_strategy import (
    DIFF_CLK_NET_RX,
    ESD_NET_RX,
    HIGH_Z_NET_RX,
    SW_NET_RX,
    build_routing_strategy,
    verify_routing_protection,
)
from .snapshot import load_pcb_snapshot
from .trace_graph import (
    GND_NET_RX,
    POWER_NET_RX,
    _dist,
    _merge_gnd_islands_by_layer,
    _point_in_fill,
    _point_in_polygon,
    _point_to_segment,
    _polygon_from_region,
    _sample_arc_points,
    _segment_intersects_polygon,
    analyze_traces,
)

OPTIMIZER_SCHEMA_VERSION = "pcb-trace-optimize/1.0"
TESTPOINT_REF_RX = re.compile(r"^TP(?:\d+|[_-].*)$", re.IGNORECASE)


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _req_finite(val: Any, label: str, *, positive: bool = False, nonneg: bool = False) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    if positive and f <= 0:
        raise ValueError(f"{label} must be > 0 (got {val!r})")
    if nonneg and f < 0:
        raise ValueError(f"{label} must be >= 0 (got {val!r})")
    return f


def _extract_locked_track_ids(snapshot_or_path: Any) -> Set[str]:
    """Harvest per-track `locked: true` IDs from either dict OR file path before normalization strips unknown keys."""
    raw: Any = None
    if isinstance(snapshot_or_path, dict):
        raw = snapshot_or_path
    elif isinstance(snapshot_or_path, (str, Path)):
        try:
            raw = json.loads(Path(snapshot_or_path).read_text(encoding="utf-8-sig"))
        except Exception:
            raw = None
    if not isinstance(raw, dict):
        return set()
    return {
        str(t.get("id") or f"trk_{idx + 1}")
        for idx, t in enumerate(raw.get("tracks") or [])
        if isinstance(t, dict) and t.get("locked") is True
    }


def _segment_clearance_mm(a1: Tuple[float, float], a2: Tuple[float, float], b1: Tuple[float, float], b2: Tuple[float, float]) -> float:
    """Minimum Euclidean distance between two line segments."""
    from .trace_graph import _segment_intersection
    if _segment_intersection(a1, a2, b1, b2, tol=1e-6) is not None:
        return 0.0
    d1, _, _ = _point_to_segment(a1[0], a1[1], b1[0], b1[1], b2[0], b2[1])
    d2, _, _ = _point_to_segment(a2[0], a2[1], b1[0], b1[1], b2[0], b2[1])
    d3, _, _ = _point_to_segment(b1[0], b1[1], a1[0], a1[1], a2[0], a2[1])
    d4, _, _ = _point_to_segment(b2[0], b2[1], a1[0], a1[1], a2[0], a2[1])
    return min(d1, d2, d3, d4)


def _are_collinear_same_dir(p0: Tuple[float, float], p1: Tuple[float, float], p2: Tuple[float, float], ang_tol_deg: float = 1.0) -> bool:
    v1 = (p1[0] - p0[0], p1[1] - p0[1])
    v2 = (p2[0] - p1[0], p2[1] - p1[1])
    l1, l2 = math.hypot(*v1), math.hypot(*v2)
    if l1 <= 1e-6 or l2 <= 1e-6:
        return True
    dot = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
    return math.degrees(math.acos(dot)) <= ang_tol_deg


def _is_short_backtrack(p0: Tuple[float, float], p1: Tuple[float, float], p2: Tuple[float, float]) -> bool:
    """True if p0->p1->p2 reverses direction by > 135 deg (hairpin / U-turn backtrack)."""
    v1 = (p1[0] - p0[0], p1[1] - p0[1])
    v2 = (p2[0] - p1[0], p2[1] - p1[1])
    l1, l2 = math.hypot(*v1), math.hypot(*v2)
    if l1 <= 1e-6 or l2 <= 1e-6:
        return False
    dot = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
    return math.degrees(math.acos(dot)) >= 135.0


def _segment_safe_on_layer(
    working_tracks: Sequence[Dict[str, Any]],
    working_arcs: Sequence[Dict[str, Any]],
    working_vias: Sequence[Dict[str, Any]],
    components: Sequence[Dict[str, Any]],
    net: str,
    layer: str,
    a: Tuple[float, float],
    b: Tuple[float, float],
    width_mm: float,
    min_clearance_mm: float,
    gnd_islands: Dict[str, List[Tuple[int, List[Dict[str, float]], List[List[Dict[str, float]]]]]],
    slots_polys: Sequence[List[Dict[str, float]]],
    keepout_items: Sequence[Tuple[Set[str], List[Dict[str, float]]]],
    stack_copper: Optional[Sequence[str]] = None,
) -> Tuple[bool, Optional[str]]:
    """
    Validate a candidate replacement segment (a -> b) on `layer` for `net`:
      1. Must NOT cross board slots or active keepouts on `layer`.
      2. Must NOT violate clearance against any OTHER net's tracks, arcs, pads, or vias on `layer`.
      3. Must NOT cross a GND reference plane split (if rebuilt pad-anchored GND fills exist on an adjacent layer!).
    """
    # 1) Board slots & keepouts
    for sp in slots_polys:
        if _segment_intersects_polygon(a, b, sp, tol=1e-4):
            return False, "CROSSES_BOARD_SLOT"
    for klayers, kpoly in keepout_items:
        if ("all" in klayers or layer in klayers) and _segment_intersects_polygon(a, b, kpoly, tol=1e-4):
            return False, "CROSSES_KEEPOUT"

    # 2) Other-net track, arc, pad, and via clearances on `layer`
    for t in working_tracks:
        if t.get("net") == net or t.get("layer") != layer:
            continue
        tw = float(t.get("widthMm") or 0.25)
        req = 0.5 * (width_mm + tw) + min_clearance_mm
        if _segment_clearance_mm(a, b, (t["x1Mm"], t["y1Mm"]), (t["x2Mm"], t["y2Mm"])) < req - 1e-6:
            return False, f"CLEARANCE_CONFLICT_TRACK:{t['id']}"

    for ar in working_arcs:
        if ar.get("net") == net or ar.get("layer") != layer:
            continue
        aw = float(ar.get("widthMm") or 0.25)
        req = 0.5 * (width_mm + aw) + min_clearance_mm
        apts = _sample_arc_points(ar, step_mm=0.25)
        for k in range(len(apts) - 1):
            if _segment_clearance_mm(a, b, apts[k], apts[k + 1]) < req - 1e-6:
                return False, f"CLEARANCE_CONFLICT_ARC:{ar['id']}"

    for c in components:
        for p in c.get("pads") or []:
            if p.get("net") == net or layer not in (p.get("layers") or []) or p.get("xMm") is None:
                continue
            pr = max(float(p.get("widthMm") or 0.6), float(p.get("heightMm") or 0.6)) * 0.5
            d, _, _ = _point_to_segment(p["xMm"], p["yMm"], a[0], a[1], b[0], b[1])
            if d < 0.5 * width_mm + pr + min_clearance_mm - 1e-6:
                return False, f"CLEARANCE_CONFLICT_PAD:{c['designator']}.{p['pad']}"

    for vi in working_vias:
        if vi.get("net") == net or layer not in (vi.get("layers") or [vi["startLayer"], vi["endLayer"]]):
            continue
        vr = float(vi.get("outerMm") or 0.45) * 0.5
        d, _, _ = _point_to_segment(vi["xMm"], vi["yMm"], a[0], a[1], b[0], b[1])
        if d < 0.5 * width_mm + vr + min_clearance_mm - 1e-6:
            return False, f"CLEARANCE_CONFLICT_VIA:{vi['id']}"

    # 3) Reference GND plane continuity check (prefer adjacent stackup copper layer first!)
    ref_layers = [rl for rl in sorted(gnd_islands.keys()) if rl != layer]
    if stack_copper and layer in stack_copper:
        s_idx = list(stack_copper).index(layer)
        adj_layers = [stack_copper[k] for k in (s_idx - 1, s_idx + 1) if 0 <= k < len(stack_copper) and stack_copper[k] in gnd_islands]
        if adj_layers:
            ref_layers = adj_layers
    if ref_layers:
        slen = _dist(a, b)
        ns = max(13, int(math.ceil(slen / 0.15)) + 1)
        pts = [(a[0] + (k / (ns - 1)) * (b[0] - a[0]), a[1] + (k / (ns - 1)) * (b[1] - a[1])) for k in range(ns)]
        best_rl = max(
            ref_layers,
            key=lambda rl: sum(
                1 for pt in pts
                if any(_point_in_fill(pt, poly, holes, tol=1e-4) for _, poly, holes in gnd_islands[rl])
            ),
        )
        hits: List[Optional[int]] = []
        for pt in pts:
            hit_id = None
            for iid, poly, holes in gnd_islands[best_rl]:
                if _point_in_fill(pt, poly, holes, tol=1e-4):
                    hit_id = iid
                    break
            hits.append(hit_id)
        distinct = {h for h in hits if h is not None}
        if len(distinct) >= 2:
            return False, "SHORTCUT_CROSSES_GROUND_SPLIT"
        if distinct and any(h is None for h in hits):
            first_c = next(i for i, h in enumerate(hits) if h is not None)
            last_c = len(hits) - 1 - next(i for i, h in enumerate(reversed(hits)) if h is not None)
            if any(hits[k] is None for k in range(first_c, last_c + 1)):
                return False, "SHORTCUT_CROSSES_GROUND_SPLIT"

    return True, None


def _creates_acute_angle(
    vtx: Tuple[float, float],
    other_end: Tuple[float, float],
    remaining_tracks: Sequence[Dict[str, Any]],
    remaining_arcs: Sequence[Dict[str, Any]],
    tol_mm: float,
) -> bool:
    """Return True if segment (vtx -> other_end) meets any remaining incident track/arc at < 90 deg."""
    vx, vy = other_end[0] - vtx[0], other_end[1] - vtx[1]
    vl = math.hypot(vx, vy)
    if vl <= 1e-6:
        return True
    ux, uy = vx / vl, vy / vl

    for t in remaining_tracks:
        p1, p2 = (t["x1Mm"], t["y1Mm"]), (t["x2Mm"], t["y2Mm"])
        if _dist(p1, vtx) <= tol_mm:
            rx, ry = p2[0] - p1[0], p2[1] - p1[1]
        elif _dist(p2, vtx) <= tol_mm:
            rx, ry = p1[0] - p2[0], p1[1] - p2[1]
        else:
            continue
        rl = math.hypot(rx, ry)
        if rl <= 1e-6:
            continue
        dot = max(-1.0, min(1.0, ux * (rx / rl) + uy * (ry / rl)))
        if math.degrees(math.acos(dot)) < 90.0 - 1e-3:
            return True

    for ar in remaining_arcs:
        apts = _sample_arc_points(ar, step_mm=0.25)
        if len(apts) < 2:
            continue
        if _dist(apts[0], vtx) <= tol_mm:
            rx, ry = apts[1][0] - apts[0][0], apts[1][1] - apts[0][1]
        elif _dist(apts[-1], vtx) <= tol_mm:
            rx, ry = apts[-2][0] - apts[-1][0], apts[-2][1] - apts[-1][1]
        else:
            continue
        rl = math.hypot(rx, ry)
        if rl <= 1e-6:
            continue
        dot = max(-1.0, min(1.0, ux * (rx / rl) + uy * (ry / rl)))
        if math.degrees(math.acos(dot)) < 90.0 - 1e-3:
            return True
    return False


def plan_trace_optimizations(
    snapshot_or_path: Any,
    *,
    constraints_or_path: Any = None,
    strategy: Optional[Dict[str, Any]] = None,
    min_clearance_mm: float = 0.2,
    min_gain_mm: float = 0.2,
    tol_mm: float = 0.03,
    locked_track_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Read-only / dry-run local trace optimization planner.
    Proposes safe collinear merges, backtrack/detour straightenings, and redundant
    paired via removals ONLY on permitted low-speed nets, rejecting any edit that
    breaks reference planes, clearances, T-nodes, test points, or protected nets.
    """
    min_clearance_mm = _req_finite(min_clearance_mm, "min_clearance_mm", nonneg=True)
    min_gain_mm = _req_finite(min_gain_mm, "min_gain_mm", nonneg=True)
    tol_mm = _req_finite(tol_mm, "tol_mm", positive=True)

    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    stack_copper = [ly["id"] for ly in ((snap.get("stackup") or {}).get("layers") or []) if ly.get("type") == "copper"]
    if len(stack_copper) < 2:
        stack_copper = ["top", "bottom"]
    strat = strategy or build_routing_strategy(snap, constraints_or_path=constraints_or_path)
    # Strictly honor routing strategy: ONLY autorouteAllowed (general_low_speed) nets may be optimized!
    # Insufficient-evidence `unknown` nets are strictly protected in BOTH dry-run and apply (Issue #25).
    plan_by_net = {e["net"]: e for e in (strat.get("routingPlan") or [])}
    locked_nets: Set[str] = set()
    allowed_nets: Set[str] = set()
    for n, e in plan_by_net.items():
        if e.get("autorouteAllowed"):
            allowed_nets.add(n)
        else:
            locked_nets.add(n)

    # Collect protected coordinates: all pads (incl. test points), all T-junctions
    pad_coords_by_net: Dict[str, List[Tuple[float, float, str]]] = {}
    tp_coords: List[Tuple[float, float]] = []
    for c in snap.get("components") or []:
        is_tp = bool(TESTPOINT_REF_RX.match(c["designator"]))
        for p in c.get("pads") or []:
            if p.get("xMm") is None:
                continue
            pt = (p["xMm"], p["yMm"])
            if is_tp:
                tp_coords.append(pt)
            if p.get("net"):
                pad_coords_by_net.setdefault(p["net"], []).append((pt[0], pt[1], f"{c['designator']}.{p['pad']}"))

    slots_polys = [_polygon_from_region(sl) for sl in (snap.get("slots") or []) if len(_polygon_from_region(sl)) >= 3]
    keepout_items = [
        (set(ko.get("layers") or ["all"]), _polygon_from_region(ko))
        for ko in (snap.get("keepouts") or [])
        if len(_polygon_from_region(ko)) >= 3
    ]
    # Only trust pad-anchored, rebuilt GND fills (exclude floating copper islands!)
    rp_pre = analyze_return_path(snap)
    has_pours_or_fills = bool((snap.get("pourBoundaries") or []) or (snap.get("filledCopper") or []))
    return_path_verified = bool(rp_pre.get("verified"))
    floating_ids = {fi["fillId"] for fi in (rp_pre.get("floatingIslands") or [])}
    gnd_islands = (
        _merge_gnd_islands_by_layer([fc for fc in (snap.get("filledCopper") or []) if fc["id"] not in floating_ids])
        if return_path_verified
        else {}
    )

    proposals: List[Dict[str, Any]] = []
    rejected_candidates: List[Dict[str, Any]] = []
    skipped_protected_nets: List[Dict[str, Any]] = []

    for e in strat.get("routingPlan") or []:
        if not e["autorouteAllowed"]:
            skipped_protected_nets.append({"net": e["net"], "group": e["group"], "reason": e["reason"]})

    # Live working copies so sequential accepted proposals NEVER create mutual short circuits!
    working_tracks: List[Dict[str, Any]] = copy.deepcopy(snap.get("tracks") or [])
    working_arcs: List[Dict[str, Any]] = copy.deepcopy(snap.get("arcs") or [])
    working_vias: List[Dict[str, Any]] = copy.deepcopy(snap.get("vias") or [])
    components = snap.get("components") or []

    # Collect original locked-track flag from dict OR file path plus explicit caller set
    locked_track_ids_set: Set[str] = {str(x) for x in (locked_track_ids or []) if str(x)} | _extract_locked_track_ids(snapshot_or_path)

    for net in sorted(allowed_nets):
        # Defense-in-depth protected net guard
        if (
            net in locked_nets
            or POWER_NET_RX.match(net)
            or GND_NET_RX.match(net)
            or DIFF_CLK_NET_RX.search(net)
            or SW_NET_RX.search(net)
            or HIGH_Z_NET_RX.search(net)
            or ESD_NET_RX.search(net)
        ):
            continue

        net_trks = [t for t in working_tracks if t.get("net") == net]
        net_arcs = [a for a in working_arcs if a.get("net") == net]
        net_vias = [v for v in working_vias if v.get("net") == net]
        if not net_trks:
            continue

        by_layer: Dict[str, List[Dict[str, Any]]] = {}
        for t in net_trks:
            by_layer.setdefault(t["layer"], []).append(t)
        arcs_by_layer: Dict[str, List[Tuple[Dict[str, Any], Tuple[float, float], Tuple[float, float]]]] = {}
        for a in net_arcs:
            apts = _sample_arc_points(a, step_mm=0.25)
            if len(apts) >= 2:
                arcs_by_layer.setdefault(a["layer"], []).append((a, apts[0], apts[-1]))

        # ---- Pass 1: Redundant paired layer-change via removal (L1 -> via1 -> L2 -> via2 -> L1) ----
        if len(net_vias) >= 2:
            used_via_ids: Set[str] = set()
            for t_hop in list(net_trks):
                if t_hop["id"] in locked_track_ids_set:
                    continue
                ly_hop = t_hop["layer"]
                p_a, p_b = (t_hop["x1Mm"], t_hop["y1Mm"]), (t_hop["x2Mm"], t_hop["y2Mm"])
                va = next((v for v in net_vias if v["id"] not in used_via_ids and _dist((v["xMm"], v["yMm"]), p_a) <= tol_mm), None)
                vb = next((v for v in net_vias if v["id"] not in used_via_ids and (va is None or v["id"] != va["id"]) and _dist((v["xMm"], v["yMm"]), p_b) <= tol_mm), None)
                if not va or not vb:
                    continue
                other_layers = sorted((set(va.get("layers") or []) & set(vb.get("layers") or [])) - {ly_hop})
                if len(other_layers) != 1:
                    continue
                ret_ly = other_layers[0]
                hop_inc_a = [t for t in by_layer.get(ly_hop, []) if _dist((t["x1Mm"], t["y1Mm"]), p_a) <= tol_mm or _dist((t["x2Mm"], t["y2Mm"]), p_a) <= tol_mm]
                hop_inc_b = [t for t in by_layer.get(ly_hop, []) if _dist((t["x1Mm"], t["y1Mm"]), p_b) <= tol_mm or _dist((t["x2Mm"], t["y2Mm"]), p_b) <= tol_mm]
                ret_inc_a = [t for t in by_layer.get(ret_ly, []) if _dist((t["x1Mm"], t["y1Mm"]), p_a) <= tol_mm or _dist((t["x2Mm"], t["y2Mm"]), p_a) <= tol_mm]
                ret_inc_b = [t for t in by_layer.get(ret_ly, []) if _dist((t["x1Mm"], t["y1Mm"]), p_b) <= tol_mm or _dist((t["x2Mm"], t["y2Mm"]), p_b) <= tol_mm]
                # Also reject if ANY arc touches either via on hop or return layer!
                arc_touch = any(
                    _dist(ep, pt) <= tol_mm
                    for ly_chk in (ly_hop, ret_ly)
                    for _, ea, eb in arcs_by_layer.get(ly_chk, [])
                    for ep in (ea, eb)
                    for pt in (p_a, p_b)
                )
                if arc_touch or len(hop_inc_a) != 1 or len(hop_inc_b) != 1 or len(ret_inc_a) != 1 or len(ret_inc_b) != 1:
                    continue
                if any(_dist(pt, (px, py)) <= tol_mm for pt in (p_a, p_b) for px, py, _ in pad_coords_by_net.get(net, [])):
                    continue
                if any(_dist(pt, tp) <= tol_mm for pt in (p_a, p_b) for tp in tp_coords):
                    continue

                # Width consistency check across ret_inc_a, t_hop, ret_inc_b
                w_hop = t_hop.get("widthMm")
                w_ra = ret_inc_a[0].get("widthMm")
                w_rb = ret_inc_b[0].get("widthMm")
                explicit_ws = {w for w in (w_hop, w_ra, w_rb) if w is not None}
                if len(explicit_ws) > 1:
                    rejected_candidates.append(
                        {
                            "kind": "remove_redundant_via_pair",
                            "net": net,
                            "layer": ret_ly,
                            "trackIds": [t_hop["id"]],
                            "viaIds": [va["id"], vb["id"]],
                            "rejectionReason": "WIDTH_MISMATCH_AT_VIA_HOP",
                        }
                    )
                    continue
                w_out = next(iter(explicit_ws)) if explicit_ws else None
                w_mm = float(w_out or 0.25)

                safe, rej_reason = _segment_safe_on_layer(
                    working_tracks, working_arcs, working_vias, components,
                    net, ret_ly, p_a, p_b, w_mm, min_clearance_mm, gnd_islands, slots_polys, keepout_items,
                    stack_copper=stack_copper,
                )
                if safe and (
                    _creates_acute_angle(p_a, p_b, ret_inc_a, [a for a, _, _ in arcs_by_layer.get(ret_ly, [])], tol_mm)
                    or _creates_acute_angle(p_b, p_a, ret_inc_b, [a for a, _, _ in arcs_by_layer.get(ret_ly, [])], tol_mm)
                ):
                    safe, rej_reason = False, "CREATES_ACUTE_ANGLE"

                if safe:
                    used_via_ids.add(va["id"])
                    used_via_ids.add(vb["id"])
                    new_trk = {"id": f"opt_trk_{len(proposals)+1}", "net": net, "layer": ret_ly, "x1Mm": p_a[0], "y1Mm": p_a[1], "x2Mm": p_b[0], "y2Mm": p_b[1], "widthMm": w_out}
                    proposals.append(
                        {
                            "id": f"opt_{len(proposals)+1}",
                            "kind": "remove_redundant_via_pair",
                            "net": net,
                            "layer": ret_ly,
                            "removeTrackIds": [t_hop["id"]],
                            "removeViaIds": [va["id"], vb["id"]],
                            "addTracks": [new_trk],
                            "before": {"copperMm": _r4(_dist(p_a, p_b)), "vias": 2, "bends": 0, "layers": [ret_ly, ly_hop]},
                            "after": {"copperMm": _r4(_dist(p_a, p_b)), "vias": 0, "bends": 0, "layers": [ret_ly]},
                            "deltaCopperMm": 0.0,
                            "deltaVias": -2,
                            "riskDelta": "reduced_via_discontinuity",
                        }
                    )
                    # Update live working set immediately!
                    working_tracks = [wt for wt in working_tracks if wt["id"] != t_hop["id"]] + [new_trk]
                    working_vias = [wv for wv in working_vias if wv["id"] not in (va["id"], vb["id"])]
                    by_layer[ly_hop] = [wt for wt in by_layer.get(ly_hop, []) if wt["id"] != t_hop["id"]]
                    by_layer.setdefault(ret_ly, []).append(new_trk)
                    net_vias = [wv for wv in net_vias if wv["id"] not in (va["id"], vb["id"])]
                else:
                    rejected_candidates.append(
                        {
                            "kind": "remove_redundant_via_pair",
                            "net": net,
                            "layer": ret_ly,
                            "trackIds": [t_hop["id"]],
                            "viaIds": [va["id"], vb["id"]],
                            "rejectionReason": rej_reason,
                        }
                    )

        # ---- Pass 2: Same-layer collinear merging, backtrack removal & local detour straightening ----
        for ly, ltrks in sorted(by_layer.items()):
            if len(ltrks) < 2:
                continue
            larcs = arcs_by_layer.get(ly, [])
            via_pts_ly = [(v["xMm"], v["yMm"]) for v in net_vias if ly in (v.get("layers") or [])]

            # Build tolerance-clustered degree count (includes tracks AND same-layer arcs!)
            def _incident_count(pt: Tuple[float, float]) -> int:
                cnt = 0
                for tr in ltrks:
                    if _dist((tr["x1Mm"], tr["y1Mm"]), pt) <= tol_mm:
                        cnt += 1
                    if _dist((tr["x2Mm"], tr["y2Mm"]), pt) <= tol_mm:
                        cnt += 1
                for _, ea, eb in larcs:
                    if _dist(ea, pt) <= tol_mm:
                        cnt += 1
                    if _dist(eb, pt) <= tol_mm:
                        cnt += 1
                return cnt

            def _is_pinned_pt_ly(pt: Tuple[float, float]) -> bool:
                if any(_dist(pt, (px, py)) <= tol_mm for px, py, _ in pad_coords_by_net.get(net, [])):
                    return True
                if any(_dist(pt, tp) <= tol_mm for tp in tp_coords):
                    return True
                if any(_dist(pt, vp) <= tol_mm for vp in via_pts_ly):
                    return True
                if any(_dist(pt, ep) <= tol_mm for _, ea, eb in larcs for ep in (ea, eb)):
                    return True
                if _incident_count(pt) >= 3:
                    return True
                return False

            # Collect all potential mid-segment tap points (track endpoints, arc endpoints, pads, vias, TPs)
            all_tap_pts: List[Tuple[float, float]] = []
            for tr in ltrks:
                all_tap_pts.append((tr["x1Mm"], tr["y1Mm"]))
                all_tap_pts.append((tr["x2Mm"], tr["y2Mm"]))
            for _, ea, eb in larcs:
                all_tap_pts.extend([ea, eb])
            for px, py, _ in pad_coords_by_net.get(net, []):
                all_tap_pts.append((px, py))
            all_tap_pts.extend(via_pts_ly)
            all_tap_pts.extend(tp_coords)

            def _has_mid_segment_tap(tr: Dict[str, Any]) -> bool:
                p1, p2 = (tr["x1Mm"], tr["y1Mm"]), (tr["x2Mm"], tr["y2Mm"])
                for tp in all_tap_pts:
                    if _dist(tp, p1) <= tol_mm or _dist(tp, p2) <= tol_mm:
                        continue
                    d_seg, _, _ = _point_to_segment(tp[0], tp[1], p1[0], p1[1], p2[0], p2[1])
                    if d_seg <= tol_mm:
                        return True
                return False

            visited_t: Set[str] = set()
            for t in list(ltrks):
                if t["id"] in visited_t or t["id"] in locked_track_ids_set or _has_mid_segment_tap(t):
                    continue
                chain: List[Dict[str, Any]] = [t]
                visited_t.add(t["id"])
                w0 = t.get("widthMm")
                pts: List[Tuple[float, float]] = [(t["x1Mm"], t["y1Mm"]), (t["x2Mm"], t["y2Mm"])]

                def _extend(at_end: bool) -> None:
                    while True:
                        tip = pts[-1] if at_end else pts[0]
                        if _is_pinned_pt_ly(tip):
                            break
                        if _incident_count(tip) != 2:
                            break
                        nxt = next(
                            (
                                cand for cand in ltrks
                                if cand["id"] not in visited_t
                                and cand["id"] not in locked_track_ids_set
                                and not _has_mid_segment_tap(cand)
                                and cand.get("widthMm") == w0
                                and (_dist((cand["x1Mm"], cand["y1Mm"]), tip) <= tol_mm or _dist((cand["x2Mm"], cand["y2Mm"]), tip) <= tol_mm)
                            ),
                            None,
                        )
                        if nxt is None:
                            break
                        visited_t.add(nxt["id"])
                        c1, c2 = (nxt["x1Mm"], nxt["y1Mm"]), (nxt["x2Mm"], nxt["y2Mm"])
                        other = c2 if _dist(c1, tip) <= tol_mm else c1
                        if at_end:
                            chain.append(nxt)
                            pts.append(other)
                        else:
                            chain.insert(0, nxt)
                            pts.insert(0, other)

                _extend(True)
                _extend(False)
                if len(chain) < 2:
                    continue

                before_len = sum(_dist(pts[k], pts[k + 1]) for k in range(len(pts) - 1))
                direct_len = _dist(pts[0], pts[-1])
                # Skip closed loops / degenerate zero-length replacements!
                if direct_len <= 1e-4:
                    continue
                all_collinear = all(_are_collinear_same_dir(pts[k], pts[k + 1], pts[k + 2]) for k in range(len(pts) - 2))
                has_backtrack = any(_is_short_backtrack(pts[k], pts[k + 1], pts[k + 2]) for k in range(len(pts) - 2))
                gain = before_len - direct_len

                kind: Optional[str] = None
                if all_collinear:
                    kind = "merge_collinear_segments"
                elif has_backtrack and gain > 0.05:
                    kind = "eliminate_backtrack"
                elif gain >= min_gain_mm:
                    kind = "straighten_local_detour"

                if kind is None:
                    continue
                w_use = float(w0 or 0.25)
                chain_ids = {ct["id"] for ct in chain}
                rem_trks_ly = [tr for tr in ltrks if tr["id"] not in chain_ids]
                rem_arcs_ly = [a for a, _, _ in larcs]

                safe, rej_reason = _segment_safe_on_layer(
                    working_tracks, working_arcs, working_vias, components,
                    net, ly, pts[0], pts[-1], w_use, min_clearance_mm, gnd_islands, slots_polys, keepout_items,
                    stack_copper=stack_copper,
                )
                if safe and (
                    _creates_acute_angle(pts[0], pts[-1], rem_trks_ly, rem_arcs_ly, tol_mm)
                    or _creates_acute_angle(pts[-1], pts[0], rem_trks_ly, rem_arcs_ly, tol_mm)
                ):
                    safe, rej_reason = False, "CREATES_ACUTE_ANGLE"

                if safe:
                    new_trk = {"id": f"opt_trk_{len(proposals)+1}", "net": net, "layer": ly, "x1Mm": pts[0][0], "y1Mm": pts[0][1], "x2Mm": pts[-1][0], "y2Mm": pts[-1][1], "widthMm": w0}
                    proposals.append(
                        {
                            "id": f"opt_{len(proposals)+1}",
                            "kind": kind,
                            "net": net,
                            "layer": ly,
                            "removeTrackIds": [ct["id"] for ct in chain],
                            "removeViaIds": [],
                            "addTracks": [new_trk],
                            "before": {"copperMm": _r4(before_len), "vias": 0, "segments": len(chain), "bends": 0 if all_collinear else len(chain) - 1},
                            "after": {"copperMm": _r4(direct_len), "vias": 0, "segments": 1, "bends": 0},
                            "deltaCopperMm": _r4(direct_len - before_len),
                            "deltaVias": 0,
                            "riskDelta": "reduced_length_and_bends",
                        }
                    )
                    # Update live working tracks immediately so subsequent nets check against the new trace!
                    working_tracks = [wt for wt in working_tracks if wt["id"] not in chain_ids] + [new_trk]
                    ltrks[:] = [wt for wt in ltrks if wt["id"] not in chain_ids] + [new_trk]
                else:
                    rejected_candidates.append(
                        {
                            "kind": kind,
                            "net": net,
                            "layer": ly,
                            "trackIds": [ct["id"] for ct in chain],
                            "potentialGainMm": _r4(gain),
                            "rejectionReason": rej_reason,
                        }
                    )

    return {
        "ok": True,
        "mode": "dry_run",
        "schemaVersion": OPTIMIZER_SCHEMA_VERSION,
        "contentDigest": snap["contentDigest"],
        "returnPathVerified": return_path_verified,
        "poursNeedRebuild": has_pours_or_fills and not return_path_verified,
        "proposalCount": len(proposals),
        "rejectedCount": len(rejected_candidates),
        "totalCopperDeltaMm": _r4(sum(p["deltaCopperMm"] for p in proposals)),
        "totalViaDelta": sum(p["deltaVias"] for p in proposals),
        "proposals": proposals,
        "rejectedCandidates": rejected_candidates,
        "skippedProtectedNets": skipped_protected_nets,
    }


def apply_trace_optimizations(
    snapshot_or_path: Any,
    *,
    constraints_or_path: Any = None,
    authorized_copy: bool = False,
    min_clearance_mm: float = 0.2,
    min_gain_mm: float = 0.2,
    post_edit_verifier: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Execute guarded trace optimizations ONLY when `authorized_copy=True`.
    - Captures pre-edit snapshot + deterministic `groupId`.
    - Applies proposals atomically to a deep copy, updates expectedCounts, and runs
      post-edit verification (trace connectivity, return-path non-regression,
      protected-net integrity, and optional external verifier / DRC hook).
    - On ANY failure, unknown state, or raised exception, rolls back completely to
      the pre-edit snapshot and verifies `restoredDigest == beforeDigest`.
    """
    min_clearance_mm = _req_finite(min_clearance_mm, "min_clearance_mm", nonneg=True)
    min_gain_mm = _req_finite(min_gain_mm, "min_gain_mm", nonneg=True)

    raw_locked_tids = sorted(_extract_locked_track_ids(snapshot_or_path))
    raw_in = copy.deepcopy(snapshot_or_path) if isinstance(snapshot_or_path, dict) else load_pcb_snapshot(snapshot_or_path)
    before_snap = load_pcb_snapshot(raw_in)
    before_digest = before_snap["contentDigest"]
    strat = build_routing_strategy(before_snap, constraints_or_path=constraints_or_path)
    plan = plan_trace_optimizations(
        before_snap,
        constraints_or_path=constraints_or_path,
        strategy=strat,
        min_clearance_mm=min_clearance_mm,
        min_gain_mm=min_gain_mm,
        locked_track_ids=raw_locked_tids,
    )

    if not authorized_copy:
        return {
            **plan,
            "applied": False,
            "rolledBack": False,
            "groupId": None,
            "reason": "DRY_RUN_ONLY_PASS_AUTHORIZED_COPY_TRUE_TO_APPLY",
            "snapshot": before_snap,
        }

    group_id = f"grp_opt_{hashlib.sha256(before_digest.encode('utf-8')).hexdigest()[:12]}"
    # Stop-on-unknown-state rule (#17): refuse to apply shortcuts when copper pours exist but are stale/unverified!
    if plan.get("poursNeedRebuild"):
        return {
            **plan,
            "ok": False,
            "mode": "apply",
            "applied": False,
            "rolledBack": False,
            "groupId": group_id,
            "reason": "RETURN_PATH_UNVERIFIED_REBUILD_POURS_FIRST",
            "beforeDigest": before_digest,
            "afterDigest": before_digest,
            "snapshot": before_snap,
        }
    if plan["proposalCount"] == 0:
        return {
            **plan,
            "mode": "apply",
            "applied": False,
            "rolledBack": False,
            "groupId": group_id,
            "reason": "NO_SAFE_OPTIMIZATIONS_NEEDED",
            "beforeDigest": before_digest,
            "afterDigest": before_digest,
            "snapshot": before_snap,
        }

    # Pre-edit return-path baseline for non-regression gate
    rp_before = analyze_return_path(before_snap)
    before_rp_issues = (
        rp_before["summary"]["referenceInterruptionCount"]
        + rp_before["summary"]["floatingIslandCount"]
        + rp_before["summary"]["unconnectedStitchingViaCount"]
        if rp_before.get("verified")
        else None
    )

    candidate_snap = copy.deepcopy(before_snap)
    try:
        # Apply proposals SEQUENTIALLY so Pass-2 edits consuming Pass-1 tracks never leave duplicate intermediate tracks!
        cur_tracks = list(candidate_snap.get("tracks") or [])
        cur_vias = list(candidate_snap.get("vias") or [])
        surviving_added_ids: Set[str] = set()
        for prop in plan["proposals"]:
            rm_t = set(prop["removeTrackIds"])
            rm_v = set(prop["removeViaIds"])
            cur_tracks = [t for t in cur_tracks if t["id"] not in rm_t] + list(prop["addTracks"])
            cur_vias = [v for v in cur_vias if v["id"] not in rm_v]
            surviving_added_ids.difference_update(rm_t)
            surviving_added_ids.update(t["id"] for t in prop["addTracks"])

        candidate_snap["tracks"] = cur_tracks
        candidate_snap["vias"] = cur_vias
        surviving_added_tracks = [t for t in cur_tracks if t["id"] in surviving_added_ids]
        # Keep extraction expectedCounts synchronized with applied edits
        exp = candidate_snap.get("extraction", {}).get("expectedCounts")
        if isinstance(exp, dict):
            if "tracks" in exp:
                exp["tracks"] = len(candidate_snap["tracks"])
            if "vias" in exp:
                exp["vias"] = len(candidate_snap["vias"])
            if isinstance(exp.get("tracksByLayer"), dict):
                by_ly: Dict[str, int] = {}
                for t in candidate_snap["tracks"]:
                    by_ly[t["layer"]] = by_ly.get(t["layer"], 0) + 1
                for k in list(exp["tracksByLayer"].keys()):
                    exp["tracksByLayer"][k] = by_ly.get(k, 0)

        after_snap = load_pcb_snapshot(candidate_snap)

        # Post-edit verification gates: connectivity, protected nets, inter-net clearance/shorts, return path, and optional caller hook!
        tr_after = analyze_traces(after_snap)
        prot = verify_routing_protection(before_snap, after_snap, strat)
        rp_after = analyze_return_path(after_snap)

        fail_reasons: List[str] = []
        if not tr_after.get("verified") or tr_after["summary"]["openNetCount"] > 0 or tr_after["summary"]["slotCrossingCount"] > 0:
            fail_reasons.append(f"POST_EDIT_CONNECTIVITY_OR_SLOT_FAIL (open={tr_after['summary']['openNetCount']})")
        if not prot["protectedIntact"]:
            fail_reasons.append("PROTECTED_CRITICAL_NET_MODIFIED")

        # Mandatory post-edit inter-net clearance / short-circuit verification on every added track!
        after_tracks = after_snap.get("tracks") or []
        after_arcs = after_snap.get("arcs") or []
        after_vias = after_snap.get("vias") or []
        after_comps = after_snap.get("components") or []
        after_slots = [_polygon_from_region(sl) for sl in (after_snap.get("slots") or []) if len(_polygon_from_region(sl)) >= 3]
        after_keepouts = [
            (set(ko.get("layers") or ["all"]), _polygon_from_region(ko))
            for ko in (after_snap.get("keepouts") or [])
            if len(_polygon_from_region(ko)) >= 3
        ]
        for at in surviving_added_tracks:
            ok_clr, clr_err = _segment_safe_on_layer(
                after_tracks, after_arcs, after_vias, after_comps,
                at["net"], at["layer"], (at["x1Mm"], at["y1Mm"]), (at["x2Mm"], at["y2Mm"]),
                float(at.get("widthMm") or 0.25), min_clearance_mm, {}, after_slots, after_keepouts,
            )
            if not ok_clr:
                fail_reasons.append(f"POST_EDIT_CLEARANCE_FAIL:{at['id']}:{clr_err}")

        if before_rp_issues is not None:
            if not rp_after.get("verified"):
                fail_reasons.append("POST_EDIT_RETURN_PATH_UNVERIFIED")
            else:
                after_rp_issues = (
                    rp_after["summary"]["referenceInterruptionCount"]
                    + rp_after["summary"]["floatingIslandCount"]
                    + rp_after["summary"]["unconnectedStitchingViaCount"]
                )
                if after_rp_issues > before_rp_issues:
                    fail_reasons.append(f"RETURN_PATH_REGRESSION ({before_rp_issues} -> {after_rp_issues})")

        if post_edit_verifier is not None:
            ext_res = post_edit_verifier(after_snap)
            if not isinstance(ext_res, dict) or ext_res.get("ok") is not True:
                fail_reasons.append(f"EXTERNAL_VERIFIER_FAILED:{ext_res}")

        if fail_reasons:
            # Roll back atomically to pre-edit snapshot & verify digest!
            restored = load_pcb_snapshot(copy.deepcopy(before_snap))
            return {
                **plan,
                "ok": False,
                "mode": "apply",
                "applied": False,
                "rolledBack": True,
                "rollbackVerified": restored["contentDigest"] == before_digest,
                "groupId": group_id,
                "beforeDigest": before_digest,
                "afterDigest": restored["contentDigest"],
                "rollbackReasons": fail_reasons,
                "snapshot": restored,
            }

        return {
            **plan,
            "ok": True,
            "mode": "apply",
            "applied": True,
            "rolledBack": False,
            "groupId": group_id,
            "beforeDigest": before_digest,
            "afterDigest": after_snap["contentDigest"],
            "postEditVerification": {
                "openNetCount": tr_after["summary"]["openNetCount"],
                "protectedIntact": prot["protectedIntact"],
                "returnPathVerified": rp_after.get("verified", False),
            },
            "snapshot": after_snap,
        }
    except Exception as exc:
        restored = load_pcb_snapshot(copy.deepcopy(before_snap))
        return {
            **plan,
            "ok": False,
            "mode": "apply",
            "applied": False,
            "rolledBack": True,
            "rollbackVerified": restored["contentDigest"] == before_digest,
            "groupId": group_id,
            "beforeDigest": before_digest,
            "afterDigest": restored["contentDigest"],
            "rollbackReasons": [f"EXCEPTION_DURING_APPLY:{exc}"],
            "snapshot": restored,
        }
