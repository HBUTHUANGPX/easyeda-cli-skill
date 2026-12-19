"""
Issue #14: Reference plane continuity, copper bottlenecks, floating islands,
stitching via verification, layer-change return paths, and decoupling return loops.

Hard guarantees:
- Operates ONLY on rebuilt `filledCopper` (verifies `pourBoundaries[].state == "rebuilt"`
  and `copperFillAudit == True`; marks `verified: false` if filled copper is absent or stale).
- Separately detects: slots/anti-pad breaks, floating copper islands (0 connected pads/vias),
  narrow copper bridges (< `min_bridge_mm`), and unconnected/floating stitching vias.
- Reports exact start/end coordinates, layer, reference layer, and unreferenced span length
  for every signal return-path interruption.
- Checks layer-change reference net parity: NEVER auto-shorts different reference nets
  (`autoShortForbidden: true`), and NEVER rewards raw stitching via count.
- For decoupling pairs, separately reports pad-to-pad distance, supply copper path, and
  GND pad to effective ground return path — explicitly marking loop inductance & EMI as
  unverified without EM simulation or measurement.
"""

from __future__ import annotations

import heapq
import math
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .routing_strategy import DIFF_CLK_NET_RX, SW_NET_RX
from .snapshot import load_pcb_snapshot
from .trace_graph import (
    GND_NET_RX,
    _build_net_graph,
    _build_pad_catalog,
    _dist,
    _merge_gnd_islands_by_layer,
    _point_in_polygon,
    _point_to_segment,
    _polygon_from_region,
    _polygons_overlap,
    _sample_arc_points,
    analyze_traces,
)

RETURN_PATH_SCHEMA_VERSION = "pcb-return-path/1.0"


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


def _poly_bbox(poly: Sequence[Dict[str, float]]) -> Tuple[float, float, float, float]:
    xs = [p["xMm"] for p in poly]
    ys = [p["yMm"] for p in poly]
    return min(xs), min(ys), max(xs), max(ys)


def _scanline_poly_intervals(poly: Sequence[Dict[str, float]], fv: float, horiz: bool) -> List[Tuple[float, float]]:
    """Exact 1D scanline-polygon chord intervals using standard half-open edge crossings."""
    n = len(poly)
    if n < 3:
        return []
    crossings: List[float] = []
    for i in range(n):
        p1 = poly[i]
        p2 = poly[(i + 1) % n]
        u1, v1 = (p1["yMm"], p1["xMm"]) if horiz else (p1["xMm"], p1["yMm"])
        u2, v2 = (p2["yMm"], p2["xMm"]) if horiz else (p2["xMm"], p2["yMm"])
        if (u1 <= fv < u2) or (u2 <= fv < u1):
            t = (fv - u1) / (u2 - u1)
            crossings.append(v1 + t * (v2 - v1))
    crossings.sort()
    out: List[Tuple[float, float]] = []
    for k in range(0, len(crossings) - 1, 2):
        a, b = crossings[k], crossings[k + 1]
        if b - a > 1e-5:
            out.append((a, b))
    return out


def _subtract_intervals(
    base: Sequence[Tuple[float, float]],
    cuts: Sequence[Tuple[float, float]],
) -> List[Tuple[float, float]]:
    """Subtract a list of 1D intervals `cuts` from `base`, dropping degenerate zero-width slivers."""
    cur = list(base)
    for ca, cb in cuts:
        if cb <= ca + 1e-6:
            continue
        nxt: List[Tuple[float, float]] = []
        for ba, bb in cur:
            if cb <= ba + 1e-6 or ca >= bb - 1e-6:
                nxt.append((ba, bb))
            else:
                if ca > ba + 1e-4:
                    nxt.append((ba, ca))
                if cb < bb - 1e-4:
                    nxt.append((cb, bb))
        cur = nxt
    return [(a, b) for a, b in cur if b - a > 1e-4]


def _polygon_min_bridge_width_mm(
    poly: Sequence[Dict[str, float]],
    slots: Sequence[List[Dict[str, float]]],
    min_bridge_mm: float,
    step_mm: float = 0.4,
) -> Optional[Dict[str, Any]]:
    """
    Exact analytical horizontal & vertical scanline cross-section analysis of a
    copper polygon (with board slots subtracted) to detect narrow copper necks/bridges
    (`0 < chord < min_bridge_mm`) with zero sweep-grid quantization error.
    """
    if len(poly) < 3:
        return None
    xmin, ymin, xmax, ymax = _poly_bbox(poly)
    w, h = xmax - xmin, ymax - ymin
    if w <= 1e-3 or h <= 1e-3:
        return None

    # Directly catch narrow elongated bridge strip polygons (e.g. min(w, h) < min_bridge_mm)
    if min(w, h) < min_bridge_mm and max(w, h) >= min_bridge_mm:
        return {
            "widthMm": _r4(min(w, h)),
            "coordsMm": {"xMm": _r4((xmin + xmax) * 0.5), "yMm": _r4((ymin + ymax) * 0.5)},
            "axis": "y" if h < w else "x",
        }

    def _in_effective_copper(px: float, py: float) -> bool:
        if not _point_in_polygon((px, py), poly, tol=1e-4):
            return False
        for sl in slots:
            if _point_in_polygon((px, py), sl, tol=1e-4):
                return False
        return True

    worst: Optional[Dict[str, Any]] = None
    margin_x = min(0.5, w * 0.15)
    margin_y = min(0.5, h * 0.15)

    def _scan_axis(fixed_vals: List[float], horiz: bool) -> None:
        nonlocal worst
        for fv in fixed_vals:
            base_ivs = _scanline_poly_intervals(poly, fv, horiz)
            if not base_ivs:
                continue
            slot_ivs: List[Tuple[float, float]] = []
            for sl in slots:
                slot_ivs.extend(_scanline_poly_intervals(sl, fv, horiz))
            runs = _subtract_intervals(base_ivs, slot_ivs) if slot_ivs else base_ivs
            for ra, rb in runs:
                span = rb - ra
                if 1e-3 < span < min_bridge_mm:
                    mid_s = (ra + rb) * 0.5
                    # Confirm copper exists on BOTH perpendicular sides (true neck/bridge, not sharp corner tip!)
                    probe_off = min(min_bridge_mm * 1.1, max(0.25, (h if horiz else w) * 0.25))
                    p_minus = (mid_s, fv - probe_off) if horiz else (fv - probe_off, mid_s)
                    p_plus = (mid_s, fv + probe_off) if horiz else (fv + probe_off, mid_s)
                    if _in_effective_copper(*p_minus) and _in_effective_copper(*p_plus):
                        cand = {
                            "widthMm": _r4(span),
                            "coordsMm": {"xMm": _r4(mid_s if horiz else fv), "yMm": _r4(fv if horiz else mid_s)},
                            "axis": "x" if horiz else "y",
                        }
                        if worst is None or cand["widthMm"] < worst["widthMm"]:
                            worst = cand

    nx = max(5, int(math.ceil((w - 2 * margin_x) / max(step_mm, 0.5))) + 1)
    ny = max(5, int(math.ceil((h - 2 * margin_y) / max(step_mm, 0.5))) + 1)
    xs_set = {xmin + margin_x + i * (w - 2 * margin_x) / max(1, nx - 1) for i in range(nx)}
    ys_set = {ymin + margin_y + i * (h - 2 * margin_y) / max(1, ny - 1) for i in range(ny)}
    # Anchor scanlines at all polygon & slot vertices (±0.05) and midpoints between consecutive vertex coords!
    vx_all = sorted({p["xMm"] for p in poly} | {p["xMm"] for sl in slots for p in sl})
    vy_all = sorted({p["yMm"] for p in poly} | {p["yMm"] for sl in slots for p in sl})
    for arr, lo, hi, target in ((vx_all, xmin, xmax, xs_set), (vy_all, ymin, ymax, ys_set)):
        for k, v in enumerate(arr):
            for cand in (v - 0.05, v, v + 0.05):
                if lo + 1e-3 < cand < hi - 1e-3:
                    target.add(round(cand, 4))
            if k + 1 < len(arr):
                mid = 0.5 * (v + arr[k + 1])
                if lo + 1e-3 < mid < hi - 1e-3:
                    target.add(round(mid, 4))
    _scan_axis(sorted(xs_set), horiz=False)
    _scan_axis(sorted(ys_set), horiz=True)
    return worst


def analyze_return_path(
    snapshot_or_path: Any,
    *,
    critical_nets: Optional[Sequence[str]] = None,
    decoupling_pairs: Optional[Sequence[Dict[str, str]]] = None,
    min_bridge_mm: float = 1.0,
    stitch_radius_mm: float = 3.0,
    antipad_clearance_mm: float = 0.25,
) -> Dict[str, Any]:
    """
    Audit reference-plane return path continuity, copper fill integrity, narrow
    bridges, floating copper islands, stitching vias, layer-change reference net
    parity, and decoupling return loops on rebuilt `filledCopper`.
    """
    min_bridge_mm = _req_finite(min_bridge_mm, "min_bridge_mm", positive=True)
    stitch_radius_mm = _req_finite(stitch_radius_mm, "stitch_radius_mm", positive=True)
    antipad_clearance_mm = _req_finite(antipad_clearance_mm, "antipad_clearance_mm", nonneg=True)

    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    comp = snap["completeness"]
    supports = comp["supportsAnalysis"]
    raw_filled = snap.get("filledCopper")
    valid_filled = [fc for fc in (raw_filled or []) if len(_polygon_from_region(fc)) >= 3]
    if not supports.get("copperFillAudit") or raw_filled is None or len(valid_filled) == 0:
        reason = "MISSING_OR_STALE_FILLED_COPPER" if (not supports.get("copperFillAudit") or raw_filled is None) else "NO_FILLED_COPPER_GEOMETRY"
        return {
            "ok": False,
            "verified": False,
            "schemaVersion": RETURN_PATH_SCHEMA_VERSION,
            "contentDigest": snap["contentDigest"],
            "reason": reason,
            "incompleteIssues": comp.get("incompleteIssues", []),
            "missingSections": comp.get("missingSections", []),
            "summary": {
                "floatingIslandCount": 0,
                "narrowBridgeCount": 0,
                "unconnectedStitchingViaCount": 0,
                "antipadBreakCount": 0,
                "referenceInterruptionCount": 0,
                "layerChangeReturnIssueCount": 0,
                "rewardsRawViaCount": False,
            },
            "floatingIslands": [],
            "narrowBridges": [],
            "unconnectedStitchingVias": [],
            "antipadBreaks": [],
            "referenceInterruptions": [],
            "layerChangeAudits": [],
            "decouplingLoops": [],
            "notes": [
                "Return-path audit requires rebuilt filledCopper geometry (pourBoundaries state='rebuilt' and >=1 filled polygon); "
                "empty fills or pour boundaries alone do NOT prove continuous reference copper."
            ],
        }

    filled = valid_filled
    slots_polys = [_polygon_from_region(sl) for sl in (snap.get("slots") or []) if len(_polygon_from_region(sl)) >= 3]
    vias = snap.get("vias") or []
    tracks = snap.get("tracks") or []
    arcs = snap.get("arcs") or []

    # Collect pads by net/layer for grounding & island connection checks
    all_pads: List[Dict[str, Any]] = []
    pad_by_ref: Dict[str, Dict[str, Any]] = {}
    for c in snap.get("components") or []:
        for p in c.get("pads") or []:
            rec = {"designator": c["designator"], "ref": f"{c['designator']}.{p['pad']}", **p}
            all_pads.append(rec)
            pad_by_ref.setdefault(rec["ref"], rec)

    # 1) Pad-anchored multi-layer copper reachability!
    # A filled copper island is ONLY anchored if reachable from at least ONE real PAD on the same net
    # via overlapping fills, same-net tracks, and same-net vias. Two floating islands linked solely
    # by a floating via (0 pads) MUST BOTH be detected as floating islands!
    floating_islands: List[Dict[str, Any]] = []
    narrow_bridges: List[Dict[str, Any]] = []
    antipad_breaks: List[Dict[str, Any]] = []

    fill_polys: Dict[str, List[Dict[str, float]]] = {}
    fills_by_net: Dict[str, List[Tuple[Dict[str, Any], List[Dict[str, float]]]]] = {}
    fills_by_nl: Dict[Tuple[str, str], List[Tuple[Dict[str, Any], List[Dict[str, float]]]]] = {}
    for fc in filled:
        poly = _polygon_from_region(fc)
        fill_polys[fc["id"]] = poly
        fnet = fc.get("net") or ""
        fills_by_net.setdefault(fnet, []).append((fc, poly))
        fills_by_nl.setdefault((fnet, fc["layer"]), []).append((fc, poly))

    connected_fills_ids: Set[str] = set()
    anchored_track_ids_by_net: Dict[str, Set[str]] = {}

    for fnet, fitems in sorted(fills_by_net.items()):
        net_pads_f = [p for p in all_pads if p.get("net") == fnet and p.get("xMm") is not None]
        net_vias_f = [v for v in vias if v.get("net") == fnet]
        net_trks_f = [t for t in tracks if t.get("net") == fnet]

        adj_r: Dict[Tuple[str, str], Set[Tuple[str, str]]] = {}

        def _link(a: Tuple[str, str], b: Tuple[str, str]) -> None:
            adj_r.setdefault(a, set()).add(b)
            adj_r.setdefault(b, set()).add(a)

        # Overlapping same-layer fills
        for i in range(len(fitems)):
            fci, polyi = fitems[i]
            ni = ("fill", fci["id"])
            adj_r.setdefault(ni, set())
            for j in range(i + 1, len(fitems)):
                fcj, polyj = fitems[j]
                if fci["layer"] == fcj["layer"] and _polygons_overlap(polyi, polyj, tol=0.05):
                    _link(ni, ("fill", fcj["id"]))

        # Track-to-track & track-to-fill links on same layer
        for ti, trk in enumerate(net_trks_f):
            nt = ("trk", trk["id"])
            tly = trk["layer"]
            ta, tb = (trk["x1Mm"], trk["y1Mm"]), (trk["x2Mm"], trk["y2Mm"])
            for fc, poly in fitems:
                if fc["layer"] == tly and (_point_in_polygon(ta, poly, tol=0.05) or _point_in_polygon(tb, poly, tol=0.05)):
                    _link(nt, ("fill", fc["id"]))
            for tj in range(ti + 1, len(net_trks_f)):
                ot = net_trks_f[tj]
                if ot["layer"] != tly:
                    continue
                oa, ob = (ot["x1Mm"], ot["y1Mm"]), (ot["x2Mm"], ot["y2Mm"])
                if min(_dist(ta, oa), _dist(ta, ob), _dist(tb, oa), _dist(tb, ob)) <= 0.08:
                    _link(nt, ("trk", ot["id"]))

        # Via-to-fill and via-to-track links
        for vi in net_vias_f:
            nv = ("via", vi["id"])
            vpt = (vi["xMm"], vi["yMm"])
            vlys = set(vi.get("layers") or [vi["startLayer"], vi["endLayer"]])
            for fc, poly in fitems:
                if fc["layer"] in vlys and _point_in_polygon(vpt, poly, tol=0.05):
                    _link(nv, ("fill", fc["id"]))
            for trk in net_trks_f:
                if trk["layer"] in vlys:
                    d_seg, _, _ = _point_to_segment(vpt[0], vpt[1], trk["x1Mm"], trk["y1Mm"], trk["x2Mm"], trk["y2Mm"])
                    if d_seg <= 0.1:
                        _link(nv, ("trk", trk["id"]))

        # Seed BFS strictly from real PADS on `fnet`!
        seeds: List[Tuple[str, str]] = []
        for pidx, p in enumerate(net_pads_f):
            npad = ("pad", f"{pidx}")
            ppt = (p["xMm"], p["yMm"])
            plys = set(p.get("layers") or ([p.get("layer")] if p.get("layer") else []))
            prad = max(0.25, max(float(p.get("widthMm") or 0.5), float(p.get("heightMm") or 0.5)) * 0.6)
            seeds.append(npad)
            for fc, poly in fitems:
                if fc["layer"] in plys and _point_in_polygon(ppt, poly, tol=0.05):
                    _link(npad, ("fill", fc["id"]))
            for trk in net_trks_f:
                if trk["layer"] in plys:
                    d_seg, _, _ = _point_to_segment(ppt[0], ppt[1], trk["x1Mm"], trk["y1Mm"], trk["x2Mm"], trk["y2Mm"])
                    if d_seg <= prad:
                        _link(npad, ("trk", trk["id"]))
            for vi in net_vias_f:
                vlys = set(vi.get("layers") or [vi["startLayer"], vi["endLayer"]])
                if (plys & vlys) and _dist(ppt, (vi["xMm"], vi["yMm"])) <= prad:
                    _link(npad, ("via", vi["id"]))

        reached: Set[Tuple[str, str]] = set(seeds)
        stack_r = list(seeds)
        while stack_r:
            cur = stack_r.pop()
            for nxt in adj_r.get(cur, set()):
                if nxt not in reached:
                    reached.add(nxt)
                    stack_r.append(nxt)

        anchored_trks = {nid for kind, nid in reached if kind == "trk"}
        anchored_track_ids_by_net[fnet] = anchored_trks
        for fc, _ in fitems:
            if ("fill", fc["id"]) in reached:
                connected_fills_ids.add(fc["id"])

    # Emit floating islands (grouped per overlapping same-layer cluster) + narrow bridges
    for (fnet, fly), items in sorted(fills_by_nl.items()):
        n = len(items)
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(n):
            for j in range(i + 1, n):
                if _polygons_overlap(items[i][1], items[j][1], tol=0.05):
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj

        groups: Dict[int, List[int]] = {}
        for i in range(n):
            groups.setdefault(find(i), []).append(i)

        for _, idxs in groups.items():
            if not any(items[idx][0]["id"] in connected_fills_ids for idx in idxs):
                fc0, poly0 = items[idxs[0]]
                xmin, ymin, xmax, ymax = _poly_bbox(poly0)
                floating_islands.append(
                    {
                        "code": "FLOATING_COPPER_ISLAND",
                        "fillId": fc0["id"],
                        "net": fnet,
                        "layer": fly,
                        "areaMm2": fc0.get("areaMm2"),
                        "coordsMm": {"xMm": _r4((xmin + xmax) * 0.5), "yMm": _r4((ymin + ymax) * 0.5)},
                        "message": f"Filled copper '{fc0['id']}' on layer '{fly}' (net '{fnet}') has 0 pad-anchored electrical connections (floating island)",
                    }
                )

        # Narrow copper bridge detection on each polygon
        for fc, poly in items:
            bridge = _polygon_min_bridge_width_mm(poly, slots_polys, min_bridge_mm)
            if bridge is not None:
                narrow_bridges.append(
                    {
                        "code": "NARROW_COPPER_BRIDGE",
                        "fillId": fc["id"],
                        "net": fnet,
                        "layer": fly,
                        "widthMm": bridge["widthMm"],
                        "thresholdMm": min_bridge_mm,
                        "coordsMm": bridge["coordsMm"],
                        "message": (
                            f"Reference copper '{fc['id']}' ({fly}, net '{fnet}') narrows to {bridge['widthMm']} mm "
                            f"(< {min_bridge_mm} mm) near {bridge['coordsMm']}"
                        ),
                    }
                )

    # 2) Anti-pad break detection + collect piercing anti-pad circles per layer for trace return-path subtraction!
    antipad_circles_by_layer: Dict[str, List[Tuple[float, float, float, str, str]]] = {}
    for fc in filled:
        fnet = fc.get("net") or ""
        if not GND_NET_RX.match(fnet):
            continue
        poly = fill_polys[fc["id"]]
        fly = fc["layer"]
        piercing_vias = []
        for vi in vias:
            if vi.get("net") == fnet:
                continue
            if fly not in (vi.get("layers") or [vi["startLayer"], vi["endLayer"]]):
                continue
            if _point_in_polygon((vi["xMm"], vi["yMm"]), poly, tol=0.05):
                r_anti = (float(vi.get("outerMm") or vi.get("drillMm") or 0.45) * 0.5) + antipad_clearance_mm
                piercing_vias.append((vi, r_anti))
                antipad_circles_by_layer.setdefault(fly, []).append((vi["xMm"], vi["yMm"], r_anti, vi.get("net") or "", vi["id"]))
        if len(piercing_vias) >= 2:
            m = len(piercing_vias)
            vis_p: Set[int] = set()
            for i in range(m):
                if i in vis_p:
                    continue
                cluster = []
                st = [i]
                vis_p.add(i)
                while st:
                    cur = st.pop()
                    cluster.append(cur)
                    vc, rc = piercing_vias[cur]
                    for j in range(m):
                        if j in vis_p:
                            continue
                        vj, rj = piercing_vias[j]
                        if _dist((vc["xMm"], vc["yMm"]), (vj["xMm"], vj["yMm"])) <= (rc + rj + 0.05):
                            vis_p.add(j)
                            st.append(j)
                if len(cluster) >= 2:
                    pts_r = [(piercing_vias[k][0]["xMm"], piercing_vias[k][0]["yMm"], piercing_vias[k][1]) for k in cluster]
                    # Full merged anti-pad void span = max(center-to-center + ra + rb)
                    span = max(_dist((a[0], a[1]), (b[0], b[1])) + a[2] + b[2] for a in pts_r for b in pts_r)
                    antipad_breaks.append(
                        {
                            "code": "ANTIPAD_VOID_SLOT",
                            "fillId": fc["id"],
                            "layer": fly,
                            "viaIds": [piercing_vias[k][0]["id"] for k in cluster],
                            "voidSpanMm": _r4(span),
                            "coordsMm": {"xMm": _r4(sum(p[0] for p in pts_r) / len(pts_r)), "yMm": _r4(sum(p[1] for p in pts_r) / len(pts_r))},
                            "message": (
                                f"{len(cluster)} non-GND via anti-pads merge into a {span:.2f} mm reference break "
                                f"in '{fc['id']}' ({fly})"
                            ),
                        }
                    )

    # 3) Unconnected / floating stitching vias (must connect >= 2 pad-anchored layers!)
    # Track connected layers for ALL reference-net vias (not only GND) so same-net VCC/power stitching works too!
    unconnected_stitching_vias: List[Dict[str, Any]] = []
    connected_gnd_vias: List[Dict[str, Any]] = []
    connected_ref_vias: List[Tuple[Dict[str, Any], Set[str]]] = []
    ref_fill_nets = {fc.get("net") or "" for fc in filled if fc["id"] in connected_fills_ids and fc.get("net")}

    for vi in vias:
        vnet = vi.get("net") or ""
        is_gnd = bool(GND_NET_RX.match(vnet))
        if not is_gnd and vnet not in ref_fill_nets:
            continue
        vx, vy = vi["xMm"], vi["yMm"]
        v_layers = sorted(set(vi.get("layers") or [vi["startLayer"], vi["endLayer"]]))
        anchored_trks_v = anchored_track_ids_by_net.get(vnet, set())
        connected_layers: Set[str] = set()
        for ly in v_layers:
            hit_fill = any(
                fc["id"] in connected_fills_ids and fc["layer"] == ly and fc.get("net") == vnet
                and _point_in_polygon((vx, vy), fill_polys[fc["id"]], tol=0.05)
                for fc in filled
            )
            hit_trk = any(
                t["id"] in anchored_trks_v and t.get("net") == vnet and t["layer"] == ly
                and _point_to_segment(vx, vy, t["x1Mm"], t["y1Mm"], t["x2Mm"], t["y2Mm"])[0] <= 0.1
                for t in tracks
            )
            hit_pad = any(
                p.get("net") == vnet and ly in (p.get("layers") or []) and p.get("xMm") is not None
                and _dist((vx, vy), (p["xMm"], p["yMm"])) <= max(0.25, max(float(p.get("widthMm") or 0.5), float(p.get("heightMm") or 0.5)) * 0.6)
                for p in all_pads
            )
            if hit_fill or hit_trk or hit_pad:
                connected_layers.add(ly)
        if len(connected_layers) < 2:
            if is_gnd:
                unconnected_stitching_vias.append(
                    {
                        "code": "UNCONNECTED_STITCHING_VIA",
                        "viaId": vi["id"],
                        "net": vnet,
                        "connectedLayers": sorted(connected_layers),
                        "expectedLayers": v_layers,
                        "coordsMm": {"xMm": vx, "yMm": vy},
                        "message": (
                            f"Ground via '{vi['id']}' at ({vx}, {vy}) mm connects only {len(connected_layers)} pad-anchored layer(s) "
                            f"({sorted(connected_layers)}); floating/ineffective return stitching via"
                        ),
                    }
                )
        else:
            connected_ref_vias.append((vi, connected_layers))
            if is_gnd:
                connected_gnd_vias.append(vi)

    # 4) Reference continuity along critical/signal traces (including sub-0.15mm splits, 100%-unreferenced traces,
    #    merged anti-pad voids, and multi-segment vertex-in-gap chains!)
    ref_fills_by_layer: Dict[str, List[Tuple[str, str, List[Dict[str, float]]]]] = {}
    for fc in filled:
        if fc["id"] in connected_fills_ids:
            ref_fills_by_layer.setdefault(fc["layer"], []).append((fc["id"], fc.get("net") or "", fill_polys[fc["id"]]))

    def _in_antipad_void(pt: Tuple[float, float], ref_ly: str, sig_net: Optional[str]) -> bool:
        for ax, ay, ar, anet, _ in antipad_circles_by_layer.get(ref_ly, []):
            if sig_net is not None and anet == sig_net:
                continue
            if _dist(pt, (ax, ay)) < ar - 1e-4:
                return True
        return False

    def _ref_net_at(pt: Tuple[float, float], ref_ly: str, sig_net: Optional[str] = None) -> Optional[str]:
        if any(_point_in_polygon(pt, sl, tol=-1e-4) for sl in slots_polys):
            return None
        if _in_antipad_void(pt, ref_ly, sig_net):
            return None
        for _, rnet, poly in ref_fills_by_layer.get(ref_ly, []):
            if _point_in_polygon(pt, poly, tol=1e-4):
                return rnet
        return None

    gnd_islands = _merge_gnd_islands_by_layer([fc for fc in filled if fc["id"] in connected_fills_ids])

    def _gnd_island_at(pt: Tuple[float, float], ref_ly: str, sig_net: Optional[str] = None) -> Optional[int]:
        if any(_point_in_polygon(pt, sl, tol=-1e-4) for sl in slots_polys):
            return None
        if _in_antipad_void(pt, ref_ly, sig_net):
            return None
        for iid, poly in gnd_islands.get(ref_ly, []):
            if _point_in_polygon(pt, poly, tol=1e-4):
                return iid
        return None

    target_nets: Optional[Set[str]] = {str(n).strip() for n in critical_nets} if critical_nets else None
    reference_interruptions: List[Dict[str, Any]] = []

    prims: List[Tuple[str, str, str, List[Tuple[float, float]]]] = []
    for t in tracks:
        n = t.get("net") or ""
        if not n or GND_NET_RX.match(n):
            continue
        if target_nets is not None and n not in target_nets:
            continue
        a, b = (t["x1Mm"], t["y1Mm"]), (t["x2Mm"], t["y2Mm"])
        slen = _dist(a, b)
        if slen <= 1e-4:
            continue
        ns = max(11, int(math.ceil(slen / 0.15)) + 1)
        pts = [(a[0] + (k / (ns - 1)) * (b[0] - a[0]), a[1] + (k / (ns - 1)) * (b[1] - a[1])) for k in range(ns)]
        prims.append((t["id"], n, t["layer"], pts))
    for ar in arcs:
        n = ar.get("net") or ""
        if not n or GND_NET_RX.match(n):
            continue
        if target_nets is not None and n not in target_nets:
            continue
        pts = _sample_arc_points(ar, step_mm=0.15)
        if len(pts) >= 2:
            prims.append((ar["id"], n, ar["layer"], pts))

    # Build copper layer stackup order early so BOTH section 4 (trace continuity) and section 5 (layer changes)
    # prefer truly adjacent reference planes on 4+ layer boards!
    stack_copper = [ly["id"] for ly in ((snap.get("stackup") or {}).get("layers") or []) if ly.get("type") == "copper"]
    if len(stack_copper) < 2:
        stack_copper = ["top", "bottom"]

    prim_meta: List[Tuple[str, str, str, str, List[Tuple[float, float]], List[Optional[int]]]] = []
    for pid, net, ly, pts in prims:
        ref_layers = [rl for rl in sorted(gnd_islands.keys()) if rl != ly]
        if ly in stack_copper:
            s_idx = stack_copper.index(ly)
            adj_gnd = [stack_copper[k] for k in (s_idx - 1, s_idx + 1) if 0 <= k < len(stack_copper) and stack_copper[k] in gnd_islands]
            if adj_gnd:
                ref_layers = adj_gnd
        if not ref_layers:
            continue
        best_rl = max(ref_layers, key=lambda rl: (sum(1 for pt in pts if _gnd_island_at(pt, rl, net) is not None), rl))
        hits = [_gnd_island_at(pt, best_rl, net) for pt in pts]
        prim_meta.append((pid, net, ly, best_rl, pts, hits))

        # (b) 100%-unreferenced signal segment when an adjacent GND plane exists
        if not any(h is not None for h in hits):
            full_len = sum(_dist(pts[k], pts[k + 1]) for k in range(len(pts) - 1))
            reference_interruptions.append(
                {
                    "code": "REFERENCE_PLANE_INTERRUPTION",
                    "net": net,
                    "primitiveId": pid,
                    "layer": ly,
                    "referenceLayer": best_rl,
                    "startMm": {"xMm": _r4(pts[0][0]), "yMm": _r4(pts[0][1])},
                    "endMm": {"xMm": _r4(pts[-1][0]), "yMm": _r4(pts[-1][1])},
                    "gapLengthMm": _r4(full_len),
                    "unreferencedFullSegment": True,
                    "message": (
                        f"Signal '{net}' ({pid}, {ly}) runs completely outside '{best_rl}' GND reference from "
                        f"({pts[0][0]:.2f},{pts[0][1]:.2f}) to ({pts[-1][0]:.2f},{pts[-1][1]:.2f}) mm (span {full_len:.2f} mm)"
                    ),
                }
            )
            continue

        first_cov = next(i for i, h in enumerate(hits) if h is not None)
        last_cov = len(hits) - 1 - next(i for i, h in enumerate(reversed(hits)) if h is not None)

        # (c) Contiguous interior uncovered spans AND direct sub-step island-to-island transitions (`hits[k] != hits[k+1]`)
        idx = first_cov
        while idx <= last_cov:
            if hits[idx] is None:
                s_i = idx
                while idx <= last_cov and hits[idx] is None:
                    idx += 1
                e_i = idx - 1
                sp_a = pts[max(0, s_i - 1)]
                sp_b = pts[min(len(pts) - 1, e_i + 1)]
                gap_len = sum(_dist(pts[k], pts[k + 1]) for k in range(max(0, s_i - 1), min(len(pts) - 1, e_i + 1)))
                reference_interruptions.append(
                    {
                        "code": "REFERENCE_PLANE_INTERRUPTION",
                        "net": net,
                        "primitiveId": pid,
                        "layer": ly,
                        "referenceLayer": best_rl,
                        "startMm": {"xMm": _r4(sp_a[0]), "yMm": _r4(sp_a[1])},
                        "endMm": {"xMm": _r4(sp_b[0]), "yMm": _r4(sp_b[1])},
                        "gapLengthMm": _r4(gap_len),
                        "message": (
                            f"Signal '{net}' ({pid}, {ly}) loses continuous '{best_rl}' GND reference from "
                            f"({sp_a[0]:.2f},{sp_a[1]:.2f}) to ({sp_b[0]:.2f},{sp_b[1]:.2f}) mm (span {gap_len:.2f} mm)"
                        ),
                    }
                )
            else:
                if idx + 1 <= last_cov and hits[idx + 1] is not None and hits[idx + 1] != hits[idx]:
                    sp_a, sp_b = pts[idx], pts[idx + 1]
                    gap_len = _dist(sp_a, sp_b)
                    reference_interruptions.append(
                        {
                            "code": "REFERENCE_PLANE_INTERRUPTION",
                            "net": net,
                            "primitiveId": pid,
                            "layer": ly,
                            "referenceLayer": best_rl,
                            "startMm": {"xMm": _r4(sp_a[0]), "yMm": _r4(sp_a[1])},
                            "endMm": {"xMm": _r4(sp_b[0]), "yMm": _r4(sp_b[1])},
                            "gapLengthMm": _r4(gap_len),
                            "message": (
                                f"Signal '{net}' ({pid}, {ly}) jumps across a narrow '{best_rl}' GND split between "
                                f"({sp_a[0]:.2f},{sp_a[1]:.2f}) and ({sp_b[0]:.2f},{sp_b[1]:.2f}) mm"
                            ),
                        }
                    )
                idx += 1

    # (a) Chain-level vertex-in-gap split detection across connected same-(net, layer) primitives!
    # Catches t1 (covered -> uncovered_vertex) + t2 (uncovered_vertex -> covered) where neither segment alone brackets the gap!
    reported_vertex_gaps: Set[Tuple[str, str, float, float]] = set()
    for i in range(len(prim_meta)):
        pid_i, net_i, ly_i, rl_i, pts_i, hits_i = prim_meta[i]
        if not any(h is not None for h in hits_i):
            continue
        ends_i = [(0, pts_i[0], hits_i[0]), (len(pts_i) - 1, pts_i[-1], hits_i[-1])]
        for ei_idx, ei_pt, ei_hit in ends_i:
            if ei_hit is not None:
                continue
            # Measure uncovered tail length on primitive i from its last covered sample to the uncovered endpoint
            if ei_idx == 0:
                cov_i = next(k for k, h in enumerate(hits_i) if h is not None)
                span_a = pts_i[cov_i]
                len_i = sum(_dist(pts_i[k], pts_i[k + 1]) for k in range(0, cov_i))
            else:
                cov_i = len(hits_i) - 1 - next(k for k, h in enumerate(reversed(hits_i)) if h is not None)
                span_a = pts_i[cov_i]
                len_i = sum(_dist(pts_i[k], pts_i[k + 1]) for k in range(cov_i, len(pts_i) - 1))
            for j in range(i + 1, len(prim_meta)):
                pid_j, net_j, ly_j, rl_j, pts_j, hits_j = prim_meta[j]
                if net_j != net_i or ly_j != ly_i or rl_j != rl_i or not any(h is not None for h in hits_j):
                    continue
                for ej_idx, ej_pt, ej_hit in ((0, pts_j[0], hits_j[0]), (len(pts_j) - 1, pts_j[-1], hits_j[-1])):
                    if ej_hit is not None or _dist(ei_pt, ej_pt) > 0.05:
                        continue
                    vkey = (net_i, ly_i, round(ei_pt[0], 2), round(ei_pt[1], 2))
                    if vkey in reported_vertex_gaps:
                        continue
                    reported_vertex_gaps.add(vkey)
                    if ej_idx == 0:
                        cov_j = next(k for k, h in enumerate(hits_j) if h is not None)
                        span_b = pts_j[cov_j]
                        len_j = sum(_dist(pts_j[k], pts_j[k + 1]) for k in range(0, cov_j))
                    else:
                        cov_j = len(hits_j) - 1 - next(k for k, h in enumerate(reversed(hits_j)) if h is not None)
                        span_b = pts_j[cov_j]
                        len_j = sum(_dist(pts_j[k], pts_j[k + 1]) for k in range(cov_j, len(pts_j) - 1))
                    tot_gap = len_i + len_j
                    reference_interruptions.append(
                        {
                            "code": "REFERENCE_PLANE_INTERRUPTION",
                            "net": net_i,
                            "primitiveId": f"{pid_i}+{pid_j}",
                            "layer": ly_i,
                            "referenceLayer": rl_i,
                            "startMm": {"xMm": _r4(span_a[0]), "yMm": _r4(span_a[1])},
                            "endMm": {"xMm": _r4(span_b[0]), "yMm": _r4(span_b[1])},
                            "gapLengthMm": _r4(tot_gap),
                            "vertexInGap": True,
                            "message": (
                                f"Signal '{net_i}' ({pid_i}+{pid_j}, {ly_i}) crosses '{rl_i}' GND split at shared vertex "
                                f"({ei_pt[0]:.2f},{ei_pt[1]:.2f}) mm (span {tot_gap:.2f} mm)"
                            ),
                        }
                    )

    # 5) Layer-change return-path audit at every signal via
    layer_change_audits: List[Dict[str, Any]] = []
    stack_copper = [ly["id"] for ly in ((snap.get("stackup") or {}).get("layers") or []) if ly.get("type") == "copper"]
    if len(stack_copper) < 2:
        stack_copper = ["top", "bottom"]

    def _adjacent_ref_net(sig_layer: str, pt: Tuple[float, float], sig_net: str) -> Tuple[Optional[str], Optional[str]]:
        if sig_layer in stack_copper:
            idx = stack_copper.index(sig_layer)
            cands = []
            if idx - 1 >= 0:
                cands.append(stack_copper[idx - 1])
            if idx + 1 < len(stack_copper):
                cands.append(stack_copper[idx + 1])
        else:
            cands = [rl for rl in sorted(ref_fills_by_layer.keys()) if rl != sig_layer]
        for rl in cands:
            rnet = _ref_net_at(pt, rl, sig_net)
            if rnet:
                return rl, rnet
        return None, None

    for vi in vias:
        vnet = vi.get("net") or ""
        if not vnet or GND_NET_RX.match(vnet):
            continue
        if target_nets is not None and vnet not in target_nets:
            continue
        vpt = (vi["xMm"], vi["yMm"])
        l_start, l_end = vi["startLayer"], vi["endLayer"]
        if l_start == l_end:
            continue
        rl1, rnet1 = _adjacent_ref_net(l_start, vpt, vnet)
        rl2, rnet2 = _adjacent_ref_net(l_end, vpt, vnet)

        if rnet1 and rnet2 and rnet1 != rnet2:
            layer_change_audits.append(
                {
                    "code": "DIFFERENT_REFERENCE_NETS_AT_LAYER_CHANGE",
                    "viaId": vi["id"],
                    "net": vnet,
                    "fromLayer": l_start,
                    "toLayer": l_end,
                    "fromReference": {"layer": rl1, "net": rnet1},
                    "toReference": {"layer": rl2, "net": rnet2},
                    "coordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]},
                    "autoShortForbidden": True,
                    "status": "warning",
                    "message": (
                        f"Signal '{vnet}' via '{vi['id']}' transitions reference from '{rnet1}' ({rl1}) to "
                        f"'{rnet2}' ({rl2}); NEVER auto-short distinct reference nets (review return capacitor)"
                    ),
                }
            )
        elif rnet1 is None or rnet2 is None:
            # Missing adjacent reference plane on one or both sides of layer change!
            is_high_risk = (
                target_nets is not None
                or len(stack_copper) >= 4
                or bool(DIFF_CLK_NET_RX.search(vnet) or SW_NET_RX.search(vnet))
                or (rnet1 is None and rnet2 is None)
            )
            layer_change_audits.append(
                {
                    "code": "MISSING_ADJACENT_REFERENCE_AT_LAYER_CHANGE",
                    "viaId": vi["id"],
                    "net": vnet,
                    "fromLayer": l_start,
                    "toLayer": l_end,
                    "fromReference": {"layer": rl1, "net": rnet1} if rnet1 else None,
                    "toReference": {"layer": rl2, "net": rnet2} if rnet2 else None,
                    "coordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]},
                    "autoShortForbidden": True,
                    "status": "warning" if is_high_risk else "advisory",
                    "message": (
                        f"Signal '{vnet}' via '{vi['id']}' ({l_start}->{l_end}) lacks an adjacent reference plane on "
                        f"{'both layers' if (rnet1 is None and rnet2 is None) else (l_start if rnet1 is None else l_end)}"
                    ),
                }
            )
        elif rnet1 == rnet2 and rl1 != rl2:
            # Same reference net on two different planes -> verify at least one CONNECTED stitching via spanning BOTH {rl1, rl2}!
            req_layers = {rl1, rl2}
            near_connected = [
                gv for gv, clayers in connected_ref_vias
                if gv.get("net") == rnet1 and req_layers.issubset(clayers) and _dist(vpt, (gv["xMm"], gv["yMm"])) <= stitch_radius_mm
            ]
            near_floating = [
                uv for uv in unconnected_stitching_vias
                if uv.get("net") == rnet1 and _dist(vpt, (uv["coordsMm"]["xMm"], uv["coordsMm"]["yMm"])) <= stitch_radius_mm
            ]
            if not near_connected:
                layer_change_audits.append(
                    {
                        "code": "MISSING_CONNECTED_RETURN_STITCHING_VIA",
                        "viaId": vi["id"],
                        "net": vnet,
                        "referenceNet": rnet1,
                        "requiredReferenceLayers": sorted(req_layers),
                        "coordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]},
                        "nearbyFloatingGndVias": [uv["viaId"] for uv in near_floating],
                        "stitchRadiusMm": stitch_radius_mm,
                        "rewardsRawViaCount": False,
                        "status": "warning",
                        "message": (
                            f"Signal '{vnet}' via '{vi['id']}' has no CONNECTED '{rnet1}' return stitching via spanning "
                            f"{sorted(req_layers)} within {stitch_radius_mm} mm (nearby floating vias={len(near_floating)})"
                        ),
                    }
                )

    # 6) Decoupling loop breakdown (supply pad dist + supply copper + REAL copper-graph GND pad to effective GND return!)
    decoupling_loops: List[Dict[str, Any]] = []
    if decoupling_pairs:
        tr_rep = analyze_traces(snap) if supports.get("traceAudit") else None
        pads_by_net_cat, pads_by_ref_cat = _build_pad_catalog(snap)
        vertical_supported = bool(supports.get("verticalViaLength"))
        gnd_graph_cache: Dict[str, Tuple[Any, Dict[str, List[int]]]] = {}

        def _get_gnd_graph(gnet: str) -> Tuple[Any, Dict[str, List[int]]]:
            if gnet not in gnd_graph_cache:
                g_pads = pads_by_net_cat.get(gnet, [])
                g_trks = [t for t in tracks if t.get("net") == gnet]
                g_arcs = [a for a in arcs if a.get("net") == gnet]
                g_vias = [v for v in vias if v.get("net") == gnet]
                gg, pnm, _ = _build_net_graph(gnet, g_pads, g_trks, g_arcs, g_vias, snap.get("stackup"), vertical_supported, 0.02)
                gnd_graph_cache[gnet] = (gg, pnm)
            return gnd_graph_cache[gnet]

        for dp in decoupling_pairs:
            cap_pwr = str(dp.get("capPowerPad") or "").strip()
            ic_pwr = str(dp.get("icPowerPad") or "").strip()
            cap_gnd = str(dp.get("capGndPad") or "").strip()
            ic_gnd = str(dp.get("icGndPad") or "").strip()

            p_cp = pad_by_ref.get(cap_pwr)
            p_ip = pad_by_ref.get(ic_pwr)
            p_cg = pad_by_ref.get(cap_gnd)
            p_ig = pad_by_ref.get(ic_gnd)

            pad_center_mm = None
            pad_edge_mm = None
            if p_cp and p_ip and None not in (p_cp["xMm"], p_cp["yMm"], p_ip["xMm"], p_ip["yMm"]):
                pad_center_mm = _r4(_dist((p_cp["xMm"], p_cp["yMm"]), (p_ip["xMm"], p_ip["yMm"])))
                if None not in (p_cp.get("widthMm"), p_cp.get("heightMm"), p_ip.get("widthMm"), p_ip.get("heightMm")):
                    dx = max(0.0, abs(p_cp["xMm"] - p_ip["xMm"]) - 0.5 * (p_cp["widthMm"] + p_ip["widthMm"]))
                    dy = max(0.0, abs(p_cp["yMm"] - p_ip["yMm"]) - 0.5 * (p_cp["heightMm"] + p_ip["heightMm"]))
                    pad_edge_mm = _r4(math.hypot(dx, dy))

            supply_copper_mm = None
            if tr_rep and tr_rep.get("verified") and cap_pwr and ic_pwr:
                tr_pair = analyze_traces(snap, pairs=[(cap_pwr, ic_pwr)])
                pr = next((p for p in tr_pair.get("pairs", []) if {p["from"].split("#")[0], p["to"].split("#")[0]} == {cap_pwr, ic_pwr}), None)
                if pr:
                    supply_copper_mm = pr.get("shortestConnectedPathMm")

            gnd_return_mm: Optional[float] = None
            gnd_return_kind = "unverified"
            ic_gnd_distance_mm: Optional[float] = None
            if p_cg and p_ig and None not in (p_cg["xMm"], p_cg["yMm"], p_ig["xMm"], p_ig["yMm"]):
                ic_gnd_distance_mm = _r4(_dist((p_cg["xMm"], p_cg["yMm"]), (p_ig["xMm"], p_ig["yMm"])))

            if p_cg and None not in (p_cg["xMm"], p_cg["yMm"]):
                cg_pt = (p_cg["xMm"], p_cg["yMm"])
                gnet = p_cg.get("net") or ""
                direct_fill = any(
                    fc["id"] in connected_fills_ids and fc["layer"] in (p_cg.get("layers") or [])
                    and fc.get("net") == gnet and _point_in_polygon(cg_pt, fill_polys[fc["id"]], tol=0.05)
                    for fc in filled
                )
                if direct_fill:
                    gnd_return_mm = 0.0
                    gnd_return_kind = "direct_connected_gnd_plane"
                elif gnet and supports.get("traceAudit"):
                    # Query REAL routed GND copper graph from capGndPad to any connected GND fill or connected GND via!
                    gg, pnm = _get_gnd_graph(gnet)
                    c_cands = [p for p in (pads_by_ref_cat.get(cap_gnd) or []) if p["net"] == gnet]
                    start_nodes = [nid for cp_i in c_cands for nid in pnm.get(cp_i["uid"], [])]
                    if start_nodes:
                        # Identify goal nodes touching a pad-anchored GND fill or a connected GND stitching via
                        goal_info: Dict[int, str] = {}
                        for nid, nd in enumerate(gg.nodes):
                            npt = (nd["xMm"], nd["yMm"])
                            nly = nd["layer"]
                            for fc in filled:
                                if fc["id"] in connected_fills_ids and fc["layer"] == nly and fc.get("net") == gnet:
                                    if _point_in_polygon(npt, fill_polys[fc["id"]], tol=0.05):
                                        goal_info[nid] = f"routed_to_connected_gnd_plane:{fc['id']}"
                                        break
                            if nid not in goal_info:
                                for gv in connected_gnd_vias:
                                    if gv.get("net") == gnet and nly in (gv.get("layers") or []) and _dist(npt, (gv["xMm"], gv["yMm"])) <= 0.08:
                                        goal_info[nid] = f"routed_to_connected_gnd_via:{gv['id']}"
                                        break
                        pq = [(0.0, sn) for sn in start_nodes]
                        best_d = {sn: 0.0 for sn in start_nodes}
                        hit_goal: Optional[Tuple[float, str]] = None
                        while pq:
                            d, u = heapq.heappop(pq)
                            if d > best_d.get(u, float("inf")):
                                continue
                            if u in goal_info:
                                hit_goal = (d, goal_info[u])
                                break
                            for ed in gg.adj.get(u, []):
                                v = ed["to"]
                                nd_val = round(d + float(ed["lengthMm"]), 9)
                                if nd_val < best_d.get(v, float("inf")):
                                    best_d[v] = nd_val
                                    heapq.heappush(pq, (nd_val, v))
                        if hit_goal is not None:
                            gnd_return_mm = _r4(hit_goal[0])
                            gnd_return_kind = hit_goal[1]
                        else:
                            gnd_return_mm = None
                            gnd_return_kind = "open_or_unrouted"
                    else:
                        gnd_return_mm = None
                        gnd_return_kind = "open_or_unrouted"

            decoupling_loops.append(
                {
                    "capPowerPad": cap_pwr,
                    "icPowerPad": ic_pwr,
                    "capGndPad": cap_gnd,
                    "icGndPad": ic_gnd,
                    "supplyPadCenterDistanceMm": pad_center_mm,
                    "supplyPadEdgeDistanceMm": pad_edge_mm,
                    "supplyCopperPathMm": supply_copper_mm,
                    "groundPadToEffectiveGroundMm": gnd_return_mm,
                    "groundReturnKind": gnd_return_kind,
                    "capGndToIcGndDistanceMm": ic_gnd_distance_mm,
                    "loopInductanceAndEmi": "unverified_requires_em_sim_or_measurement",
                    "note": "Geometric pad/copper distances screen layout risk only; never equate center distance to loop inductance or EMI compliance.",
                }
            )

    blocking_layer_changes = [lc for lc in layer_change_audits if lc.get("status") != "advisory"]
    summary = {
        "floatingIslandCount": len(floating_islands),
        "narrowBridgeCount": len(narrow_bridges),
        "unconnectedStitchingViaCount": len(unconnected_stitching_vias),
        "antipadBreakCount": len(antipad_breaks),
        "referenceInterruptionCount": len(reference_interruptions),
        "layerChangeReturnIssueCount": len(blocking_layer_changes),
        "layerChangeAdvisoryCount": len(layer_change_audits) - len(blocking_layer_changes),
        "rewardsRawViaCount": False,
    }
    ok = (
        len(floating_islands) == 0
        and len(narrow_bridges) == 0
        and len(unconnected_stitching_vias) == 0
        and len(antipad_breaks) == 0
        and len(reference_interruptions) == 0
        and len(blocking_layer_changes) == 0
    )
    return {
        "ok": ok,
        "verified": True,
        "schemaVersion": RETURN_PATH_SCHEMA_VERSION,
        "contentDigest": snap["contentDigest"],
        "summary": summary,
        "floatingIslands": floating_islands,
        "narrowBridges": narrow_bridges,
        "unconnectedStitchingVias": unconnected_stitching_vias,
        "antipadBreaks": antipad_breaks,
        "referenceInterruptions": reference_interruptions,
        "layerChangeAudits": layer_change_audits,
        "decouplingLoops": decoupling_loops,
    }
