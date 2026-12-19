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

import hashlib
import heapq
import math
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .net_roles import DIFF_CLK_NET_NAME_RX as DIFF_CLK_NET_RX, SW_NET_NAME_RX as SW_NET_RX
from .snapshot import load_pcb_snapshot
from .trace_graph import (
    GND_NET_RX,
    _build_net_graph,
    _build_pad_catalog,
    _dist,
    _fills_overlap,
    _merge_gnd_islands_by_layer,
    _point_in_fill,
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


def _stable_return_event_id(
    net: str,
    sig_layer: str,
    ref_layer: Optional[str],
    event_kind: str,
    mid_xy: Tuple[float, float],
) -> str:
    """Geometry-anchored deterministic event ID invariant to track segmentation."""
    raw = f"{net}|{sig_layer}|{ref_layer or 'none'}|{event_kind}|{round(mid_xy[0] + 1e-9, 2)}|{round(mid_xy[1] + 1e-9, 2)}"
    return f"RP-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10].upper()}"


def _dielectric_distance_between_layers(
    stackup: Optional[Dict[str, Any]],
    layer_a: str,
    layer_b: str,
) -> Optional[float]:
    """Sum verified dielectric layer thicknesses between two copper layers in stackup."""
    if not isinstance(stackup, dict) or not layer_a or not layer_b or layer_a == layer_b:
        return None
    layers = stackup.get("layers") or []
    idx_map = {ly.get("id"): i for i, ly in enumerate(layers) if ly.get("id")}
    if layer_a not in idx_map or layer_b not in idx_map:
        return None
    lo, hi = sorted((idx_map[layer_a], idx_map[layer_b]))
    between = layers[lo + 1 : hi]
    if not between:
        return None
    diel = [ly for ly in between if str(ly.get("type") or "").lower() != "copper"]
    if not diel:
        return None
    if any(ly.get("thicknessMm") is None for ly in diel):
        return None
    return _r4(sum(float(ly["thicknessMm"]) for ly in diel))


def resolve_signal_reference_layer(
    sig_layer: str,
    snap: Dict[str, Any],
    available_gnd_layers: Sequence[str],
    *,
    sample_pts: Optional[Sequence[Tuple[float, float]]] = None,
    coverage_counter: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Issue #28 unified reference-layer selection shared by `return_path.py` and `trace_graph.py`.

    Rules:
    - Always reports `signalLayer`, `candidateLayers`, `referenceLayer`, `layerGap`,
      `dielectricDistanceMm`, `adjacency` (`adjacent` | `remote_only` | `none`),
      `confirmedAdjacentReference`, and `selectionBasis`.
    - Strictly prefers physically adjacent copper layers (`layerGap == 1`) that carry
      rebuilt GND copper — NEVER silently jumps over a slotted adjacent plane to a
      remote plane just because coverage is slightly higher!
    - When a signal layer (e.g., 4-layer L4) has NO GND copper on its adjacent layer
      (L3) and only a remote plane (L2) exists, sets `adjacency = "remote_only"` and
      `confirmedAdjacentReference = False` so callers NEVER claim a confirmed adjacent
      reference!
    """
    stackup = snap.get("stackup")
    has_verified_stackup = bool(isinstance(stackup, dict) and len([ly for ly in (stackup.get("layers") or []) if ly.get("type") == "copper"]) >= 2)
    stack_copper = [ly["id"] for ly in ((stackup or {}).get("layers") or []) if ly.get("type") == "copper" and ly.get("id")]
    if len(stack_copper) < 2:
        stack_copper = ["top", "bottom"]

    avail_set = {rl for rl in available_gnd_layers if rl and rl != sig_layer}
    candidates_info: List[Dict[str, Any]] = []

    sig_idx = stack_copper.index(sig_layer) if sig_layer in stack_copper else None
    for rl in sorted(avail_set):
        rl_idx = stack_copper.index(rl) if rl in stack_copper else None
        # NEVER default unmapped layers to gap=1 (prevents falsely marking remote L2 as adjacent on L4!)
        if sig_idx is not None and rl_idx is not None:
            gap: Optional[int] = abs(sig_idx - rl_idx)
            is_adj = gap == 1
        elif (not has_verified_stackup) and {sig_layer, rl} == {"top", "bottom"}:
            # 2-layer board without explicit stackup dict: top <-> bottom are adjacent
            gap = 1
            is_adj = True
        else:
            gap = None
            is_adj = False
        diel_mm = _dielectric_distance_between_layers(stackup, sig_layer, rl)
        cov = int(coverage_counter(rl, sample_pts)) if (coverage_counter is not None and sample_pts) else 0
        candidates_info.append(
            {
                "layer": rl,
                "layerGap": gap,
                "isAdjacent": is_adj,
                "dielectricDistanceMm": diel_mm,
                "sampleCoverage": cov,
            }
        )

    if not candidates_info:
        return {
            "signalLayer": sig_layer,
            "referenceLayer": None,
            "candidateLayers": [],
            "layerGap": None,
            "dielectricDistanceMm": None,
            "adjacency": "none",
            "confirmedAdjacentReference": False,
            "selectionBasis": "no_rebuilt_gnd_reference_layer",
        }

    adjacent_cands = [c for c in candidates_info if c["isAdjacent"]]
    if adjacent_cands:
        # Prefer closest dielectric distance among adjacent GND planes, then highest coverage, then deterministic layer id
        chosen = min(
            adjacent_cands,
            key=lambda c: (
                c["dielectricDistanceMm"] if c["dielectricDistanceMm"] is not None else 1e9,
                -c["sampleCoverage"],
                c["layer"],
            ),
        )
        return {
            "signalLayer": sig_layer,
            "referenceLayer": chosen["layer"],
            "candidateLayers": candidates_info,
            "layerGap": chosen["layerGap"],
            "dielectricDistanceMm": chosen["dielectricDistanceMm"],
            "adjacency": "adjacent",
            "confirmedAdjacentReference": True,
            "selectionBasis": "adjacent_stackup_gnd_plane",
        }

    # No adjacent GND plane exists (e.g., 4-layer L4 with GND only on remote L2, or unmapped layer ID!)
    chosen = min(
        candidates_info,
        key=lambda c: (
            c["layerGap"] if c["layerGap"] is not None else 999,
            c["dielectricDistanceMm"] if c["dielectricDistanceMm"] is not None else 1e9,
            -c["sampleCoverage"],
            c["layer"],
        ),
    )
    if chosen["layerGap"] is None:
        return {
            "signalLayer": sig_layer,
            "referenceLayer": chosen["layer"],
            "candidateLayers": candidates_info,
            "layerGap": None,
            "dielectricDistanceMm": chosen["dielectricDistanceMm"],
            "adjacency": "unknown",
            "confirmedAdjacentReference": False,
            "selectionBasis": "unmapped_stackup_layer_cannot_confirm_adjacency",
        }
    adj_expected = []
    if sig_idx is not None:
        if sig_idx - 1 >= 0:
            adj_expected.append(stack_copper[sig_idx - 1])
        if sig_idx + 1 < len(stack_copper):
            adj_expected.append(stack_copper[sig_idx + 1])
    return {
        "signalLayer": sig_layer,
        "referenceLayer": chosen["layer"],
        "candidateLayers": candidates_info,
        "layerGap": chosen["layerGap"],
        "dielectricDistanceMm": chosen["dielectricDistanceMm"],
        "adjacency": "remote_only",
        "confirmedAdjacentReference": False,
        "missingAdjacentLayers": adj_expected,
        "selectionBasis": f"remote_fallback_no_adjacent_gnd_on_{','.join(adj_expected) or 'adjacent'}",
    }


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
    allow_unanchored_gnd_when_no_gnd_pads: bool = False,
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
                "sameNetViaExitCount": 0,
                "adjacentAntipadCount": 0,
                "copperBreakCount": 0,
                "slotCrossingCount": 0,
                "remoteReferenceCount": 0,
                "layerChangeReturnIssueCount": 0,
                "rewardsRawViaCount": False,
            },
            "referenceLayerSelections": {},
            "floatingIslands": [],
            "narrowBridges": [],
            "unconnectedStitchingVias": [],
            "antipadBreaks": [],
            "referenceInterruptions": [],
            "sameNetViaExits": [],
            "returnPathEvents": [],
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
    fill_holes_by_id: Dict[str, List[List[Dict[str, float]]]] = {}
    fills_by_net: Dict[str, List[Tuple[Dict[str, Any], List[Dict[str, float]]]]] = {}
    fills_by_nl: Dict[Tuple[str, str], List[Tuple[Dict[str, Any], List[Dict[str, float]]]]] = {}
    for fc in filled:
        poly = _polygon_from_region(fc)
        fill_polys[fc["id"]] = poly
        if fc.get("holes"):
            fill_holes_by_id[fc["id"]] = [h for h in fc["holes"] if len(h) >= 3]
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

        # Overlapping same-layer fills (hole-aware so islands inside cutout holes never falsely merge!)
        for i in range(len(fitems)):
            fci, polyi = fitems[i]
            ni = ("fill", fci["id"])
            adj_r.setdefault(ni, set())
            for j in range(i + 1, len(fitems)):
                fcj, polyj = fitems[j]
                if fci["layer"] == fcj["layer"] and _fills_overlap(
                    polyi, fill_holes_by_id.get(fci["id"]), polyj, fill_holes_by_id.get(fcj["id"]), tol=0.05
                ):
                    _link(ni, ("fill", fcj["id"]))

        # Track-to-track & track-to-fill links on same layer
        for ti, trk in enumerate(net_trks_f):
            nt = ("trk", trk["id"])
            tly = trk["layer"]
            ta, tb = (trk["x1Mm"], trk["y1Mm"]), (trk["x2Mm"], trk["y2Mm"])
            for fc, poly in fitems:
                f_holes = fill_holes_by_id.get(fc["id"])
                if fc["layer"] == tly and (_point_in_fill(ta, poly, f_holes, tol=0.05) or _point_in_fill(tb, poly, f_holes, tol=0.05)):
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
                if fc["layer"] in vlys and _point_in_fill(vpt, poly, fill_holes_by_id.get(fc["id"]), tol=0.05):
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
                if fc["layer"] in plys and _point_in_fill(ppt, poly, fill_holes_by_id.get(fc["id"]), tol=0.05):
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
                if _fills_overlap(
                    items[i][1], fill_holes_by_id.get(items[i][0]["id"]),
                    items[j][1], fill_holes_by_id.get(items[j][0]["id"]),
                    tol=0.05,
                ):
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

        # Narrow copper bridge detection on each polygon (including cutout holes as voids!)
        for fc, poly in items:
            fc_voids = slots_polys + fill_holes_by_id.get(fc["id"], [])
            bridge = _polygon_min_bridge_width_mm(poly, fc_voids, min_bridge_mm)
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
    # Also register ALL non-GND vias piercing any copper layer in `antipad_circles_by_layer`
    # so already-cut-out anti-pad holes in real exported `filledCopper` are STILL recognized
    # as `adjacent_antipad` rather than misclassified as `slot_crossing`!
    antipad_circles_by_layer: Dict[str, List[Tuple[float, float, float, str, str]]] = {}
    seen_ap_via_layer: Set[Tuple[str, str]] = set()
    for vi in vias:
        vnet = vi.get("net") or ""
        if GND_NET_RX.match(vnet):
            continue
        r_anti = (float(vi.get("outerMm") or vi.get("drillMm") or 0.45) * 0.5) + antipad_clearance_mm
        for vly in (vi.get("layers") or [vi["startLayer"], vi["endLayer"]]):
            key_vl = (vly, vi["id"])
            if key_vl not in seen_ap_via_layer:
                seen_ap_via_layer.add(key_vl)
                antipad_circles_by_layer.setdefault(vly, []).append((vi["xMm"], vi["yMm"], r_anti, vnet, vi["id"]))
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
                and _point_in_fill((vx, vy), fill_polys[fc["id"]], fill_holes_by_id.get(fc["id"]), tol=0.05)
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

    def _antipad_hits_at(pt: Tuple[float, float], ref_ly: str, sig_net: Optional[str]) -> List[Tuple[str, str]]:
        """Return list of (viaId, viaNet) whose anti-pad void on `ref_ly` contains `pt`."""
        out_hits: List[Tuple[str, str]] = []
        for ax, ay, ar, anet, avid in antipad_circles_by_layer.get(ref_ly, []):
            if sig_net is not None and anet == sig_net:
                continue
            if _dist(pt, (ax, ay)) < ar - 1e-4:
                out_hits.append((avid, anet))
        return out_hits

    def _in_antipad_void(pt: Tuple[float, float], ref_ly: str, sig_net: Optional[str]) -> bool:
        return len(_antipad_hits_at(pt, ref_ly, sig_net)) > 0

    def _same_net_via_near(pt: Tuple[float, float], sig_net: str, ref_ly: str) -> Optional[Dict[str, Any]]:
        """Check whether `pt` sits inside/at the exit collar of a same-net via piercing `ref_ly`."""
        for vi in vias:
            if vi.get("net") != sig_net:
                continue
            vlys = set(vi.get("layers") or [vi["startLayer"], vi["endLayer"]])
            if ref_ly not in vlys:
                continue
            r_exit = max(0.30, (float(vi.get("outerMm") or vi.get("drillMm") or 0.45) * 0.5) + antipad_clearance_mm + 0.08)
            if _dist(pt, (vi["xMm"], vi["yMm"])) <= r_exit:
                return vi
        return None

    def _ref_net_at(pt: Tuple[float, float], ref_ly: str, sig_net: Optional[str] = None) -> Optional[str]:
        if any(_point_in_polygon(pt, sl, tol=-1e-4) for sl in slots_polys):
            return None
        if _in_antipad_void(pt, ref_ly, sig_net):
            return None
        for fid, rnet, poly in ref_fills_by_layer.get(ref_ly, []):
            if _point_in_fill(pt, poly, fill_holes_by_id.get(fid), tol=1e-4):
                return rnet
        return None

    gnd_fills_for_ref = [fc for fc in filled if fc["id"] in connected_fills_ids]
    if allow_unanchored_gnd_when_no_gnd_pads and not any(GND_NET_RX.match(p.get("net") or "") for p in all_pads):
        gnd_fills_for_ref = list(filled)
    gnd_islands = _merge_gnd_islands_by_layer(gnd_fills_for_ref)

    def _gnd_island_at(pt: Tuple[float, float], ref_ly: str, sig_net: Optional[str] = None) -> Optional[int]:
        if any(_point_in_polygon(pt, sl, tol=-1e-4) for sl in slots_polys):
            return None
        if _in_antipad_void(pt, ref_ly, sig_net):
            return None
        for iid, poly, holes in gnd_islands.get(ref_ly, []):
            if _point_in_fill(pt, poly, holes, tol=1e-4):
                return iid
        return None

    # Also detect raw copper presence ignoring antipads (helps classify adjacent_antipad vs true copper slot!)
    def _raw_gnd_island_ignoring_antipad(pt: Tuple[float, float], ref_ly: str) -> Optional[int]:
        if any(_point_in_polygon(pt, sl, tol=-1e-4) for sl in slots_polys):
            return None
        for iid, poly, holes in gnd_islands.get(ref_ly, []):
            if _point_in_fill(pt, poly, holes, tol=1e-4):
                return iid
        return None

    target_nets: Optional[Set[str]] = {str(n).strip() for n in critical_nets} if critical_nets else None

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

    stack_copper = [ly["id"] for ly in ((snap.get("stackup") or {}).get("layers") or []) if ly.get("type") == "copper"]
    if len(stack_copper) < 2:
        stack_copper = ["top", "bottom"]

    # Record per-signal-layer unified reference layer selection (Issue #28!)
    reference_layer_selections: Dict[str, Dict[str, Any]] = {}
    all_sig_layers = sorted(set(stack_copper) | {ly for _, _, ly, _ in prims})
    for sly in all_sig_layers:
        reference_layer_selections[sly] = resolve_signal_reference_layer(sly, snap, sorted(gnd_islands.keys()))

    def _classify_gap_span(
        net: str,
        sig_ly: str,
        ref_ly: str,
        gap_pts: Sequence[Tuple[float, float]],
        gap_len: float,
        *,
        full_unreferenced: bool = False,
        bridged_different_islands: bool = False,
    ) -> Tuple[str, str, str, List[str], List[str], str]:
        """
        Classify a return-path gap into one of the 4 Issue #28 categories:
          - same_net_via_exit (severity='info', NOT a ground-plane break!)
          - adjacent_antipad  (severity='warning', localized other-net via anti-pad void)
          - copper_break      (severity='warning', full/long trace outside reference pour)
          - slot_crossing     (severity='error', true plane split / cutout slot crossing)
        Returns (event_kind, code, severity, antipad_via_ids, antipad_via_nets, risk_reason).
        """
        mid_pt = gap_pts[len(gap_pts) // 2]
        # 1) Check same-net via exit FIRST (e.g., BIAS gap 0.03 mm from same-net via!)
        if not full_unreferenced and gap_len <= 1.2:
            sn_via = (
                _same_net_via_near(mid_pt, net, ref_ly)
                or _same_net_via_near(gap_pts[0], net, ref_ly)
                or _same_net_via_near(gap_pts[-1], net, ref_ly)
            )
            if sn_via is not None:
                # Confirm the gap isn't actually a long board slot crossing far from the via
                if all(_dist(pt, (sn_via["xMm"], sn_via["yMm"])) <= max(0.85, (float(sn_via.get("outerMm") or 0.5) * 0.5) + antipad_clearance_mm + 0.35) for pt in gap_pts):
                    return (
                        "same_net_via_exit",
                        "SAME_NET_VIA_EXIT",
                        "info",
                        [sn_via["id"]],
                        [net],
                        f"Localized exit collar around same-net via '{sn_via['id']}' on '{net}'; does not indicate a severed GND plane",
                    )

        # 2) Check whether gap samples are caused by other-net anti-pad voids while underlying GND copper surrounds them
        ap_ids: Set[str] = set()
        ap_nets: Set[str] = set()
        ap_covered_samples = 0
        raw_copper_under = 0
        for pt in gap_pts:
            hits_ap = _antipad_hits_at(pt, ref_ly, net)
            if hits_ap:
                ap_covered_samples += 1
                for avid, anet in hits_ap:
                    ap_ids.add(avid)
                    if anet:
                        ap_nets.add(anet)
            if _raw_gnd_island_ignoring_antipad(pt, ref_ly) is not None:
                raw_copper_under += 1

        if ap_ids and not full_unreferenced and ap_covered_samples >= max(1, len(gap_pts) - 2):
            if (not bridged_different_islands) or (len(ap_ids) == 1 and gap_len <= 1.8):
                return (
                    "adjacent_antipad",
                    "ADJACENT_ANTIPAD_VOID",
                    "warning",
                    sorted(ap_ids),
                    sorted(ap_nets),
                    f"Signal '{net}' passes over localized anti-pad clearance of neighboring via(s) {sorted(ap_ids)} (nets {sorted(ap_nets)}) on '{ref_ly}'",
                )

        if full_unreferenced:
            return (
                "copper_break",
                "COPPER_BREAK_UNREFERENCED",
                "warning",
                sorted(ap_ids),
                sorted(ap_nets),
                f"Signal '{net}' ({sig_ly}) runs completely outside '{ref_ly}' reference copper (missing reference strip)",
            )

        return (
            "slot_crossing",
            "GROUND_SLOT_CROSSING",
            "error",
            sorted(ap_ids),
            sorted(ap_nets),
            f"Signal '{net}' ({sig_ly}) crosses a reference GND plane split/slot on '{ref_ly}'",
        )

    def _refine_gap_boundary(
        p_in: Tuple[float, float], p_out: Tuple[float, float], rl: str, net_name: str
    ) -> Tuple[float, float]:
        """Binary-search exact copper boundary between covered p_in and uncovered p_out (< 1e-4 mm)."""
        lo_x, lo_y = p_in
        hi_x, hi_y = p_out
        for _ in range(14):
            mx, my = (lo_x + hi_x) * 0.5, (lo_y + hi_y) * 0.5
            if _gnd_island_at((mx, my), rl, net_name) is not None:
                lo_x, lo_y = mx, my
            else:
                hi_x, hi_y = mx, my
        return (hi_x, hi_y)

    raw_events: List[Dict[str, Any]] = []
    prim_meta: List[Tuple[str, str, str, str, Dict[str, Any], List[Tuple[float, float]], List[Optional[int]]]] = []
    # Pre-index primitive endpoints per (net, layer) so we know whether an uncovered end is a true open exterior end
    # or connects to another same-(net, layer) primitive (prevents double-counting split >5 mm slots & exterior runs!)
    prim_endpoints_by_nl: Dict[Tuple[str, str], List[Tuple[str, Tuple[float, float]]]] = {}
    for pid, net, ly, pts in prims:
        prim_endpoints_by_nl.setdefault((net, ly), []).append((pid, pts[0]))
        prim_endpoints_by_nl[(net, ly)].append((pid, pts[-1]))

    def _end_connects_to_sibling_prim(pid_cur: str, net_cur: str, ly_cur: str, pt_cur: Tuple[float, float]) -> bool:
        for opid, opt in prim_endpoints_by_nl.get((net_cur, ly_cur), []):
            if opid != pid_cur and _dist(pt_cur, opt) <= 0.08:
                return True
        return False

    for pid, net, ly, pts in prims:
        sel = resolve_signal_reference_layer(
            ly,
            snap,
            sorted(gnd_islands.keys()),
            sample_pts=pts,
            coverage_counter=lambda rl, sp: sum(1 for pt in sp if _gnd_island_at(pt, rl, net) is not None),
        )
        best_rl = sel["referenceLayer"]
        if not best_rl:
            continue
        hits = [_gnd_island_at(pt, best_rl, net) for pt in pts]
        prim_meta.append((pid, net, ly, best_rl, sel, pts, hits))

        # Issue #28: if signal layer ONLY has a remote reference layer (e.g., 4-layer L4 with GND only on L2),
        # NEVER pretend it has a confirmed adjacent reference — emit explicit remote_reference_only event!
        if sel["adjacency"] == "remote_only":
            full_len = sum(_dist(pts[k], pts[k + 1]) for k in range(len(pts) - 1))
            raw_events.append(
                {
                    "eventKind": "remote_reference_only",
                    "code": "REMOTE_REFERENCE_ONLY",
                    "severity": "warning",
                    "net": net,
                    "primitiveIds": [pid],
                    "layer": ly,
                    "referenceLayer": best_rl,
                    "adjacency": "remote_only",
                    "confirmedAdjacentReference": False,
                    "dielectricDistanceMm": sel["dielectricDistanceMm"],
                    "selectionBasis": sel["selectionBasis"],
                    "startMm": {"xMm": _r4(pts[0][0]), "yMm": _r4(pts[0][1])},
                    "endMm": {"xMm": _r4(pts[-1][0]), "yMm": _r4(pts[-1][1])},
                    "gapLengthMm": _r4(full_len),
                    "antipadViaIds": [],
                    "antipadViaNets": [],
                    "riskReason": (
                        f"Signal '{net}' on '{ly}' has NO adjacent GND plane (missing {sel.get('missingAdjacentLayers', [])}); "
                        f"only remote plane '{best_rl}' (dielectric={sel['dielectricDistanceMm']} mm) exists"
                    ),
                }
            )

        # (b) 100%-unreferenced signal segment outside reference pour
        if not any(h is not None for h in hits):
            full_len = sum(_dist(pts[k], pts[k + 1]) for k in range(len(pts) - 1))
            ekind, ecode, esev, ap_ids, ap_nets, ereason = _classify_gap_span(
                net, ly, best_rl, pts, full_len, full_unreferenced=True
            )
            raw_events.append(
                {
                    "eventKind": ekind,
                    "code": ecode,
                    "severity": esev,
                    "net": net,
                    "primitiveIds": [pid],
                    "layer": ly,
                    "referenceLayer": best_rl,
                    "adjacency": sel["adjacency"],
                    "confirmedAdjacentReference": sel["confirmedAdjacentReference"],
                    "dielectricDistanceMm": sel["dielectricDistanceMm"],
                    "selectionBasis": sel["selectionBasis"],
                    "startMm": {"xMm": _r4(pts[0][0]), "yMm": _r4(pts[0][1])},
                    "endMm": {"xMm": _r4(pts[-1][0]), "yMm": _r4(pts[-1][1])},
                    "gapLengthMm": _r4(full_len),
                    "unreferencedFullSegment": True,
                    "antipadViaIds": ap_ids,
                    "antipadViaNets": ap_nets,
                    "riskReason": ereason,
                }
            )
            continue

        first_cov = next(i for i, h in enumerate(hits) if h is not None)
        last_cov = len(hits) - 1 - next(i for i, h in enumerate(reversed(hits)) if h is not None)

        # (b2) Detect localized same-net via exit OR long unreferenced exterior run (>5 mm & >=50% of trace)
        prim_total_len = sum(_dist(pts[k], pts[k + 1]) for k in range(len(pts) - 1))
        for end_is_start, cov_idx in ((True, first_cov), (False, last_cov)):
            end_pt = pts[0] if end_is_start else pts[-1]
            end_hit = hits[0] if end_is_start else hits[-1]
            if end_hit is not None:
                continue
            if end_is_start:
                bnd = _refine_gap_boundary(pts[cov_idx], pts[cov_idx - 1], best_rl, net) if cov_idx > 0 else end_pt
                t_pts = [end_pt, bnd]
                t_len = sum(_dist(pts[k], pts[k + 1]) for k in range(0, max(0, cov_idx - 1))) + (_dist(pts[cov_idx - 1], bnd) if cov_idx > 0 else 0.0)
            else:
                bnd = _refine_gap_boundary(pts[cov_idx], pts[cov_idx + 1], best_rl, net) if cov_idx + 1 < len(pts) else end_pt
                t_pts = [bnd, end_pt]
                t_len = (_dist(bnd, pts[cov_idx + 1]) if cov_idx + 1 < len(pts) else 0.0) + sum(_dist(pts[k], pts[k + 1]) for k in range(cov_idx + 1, len(pts) - 1))
            sn_via = _same_net_via_near(end_pt, net, best_rl)
            if sn_via is not None and t_len <= 1.2 and _dist(bnd, (sn_via["xMm"], sn_via["yMm"])) <= max(0.85, (float(sn_via.get("outerMm") or 0.5) * 0.5) + antipad_clearance_mm + 0.35):
                raw_events.append(
                    {
                        "eventKind": "same_net_via_exit",
                        "code": "SAME_NET_VIA_EXIT",
                        "severity": "info",
                        "net": net,
                        "primitiveIds": [pid],
                        "layer": ly,
                        "referenceLayer": best_rl,
                        "adjacency": sel["adjacency"],
                        "confirmedAdjacentReference": sel["confirmedAdjacentReference"],
                        "dielectricDistanceMm": sel["dielectricDistanceMm"],
                        "selectionBasis": sel["selectionBasis"],
                        "startMm": {"xMm": _r4(t_pts[0][0]), "yMm": _r4(t_pts[0][1])},
                        "endMm": {"xMm": _r4(t_pts[1][0]), "yMm": _r4(t_pts[1][1])},
                        "gapLengthMm": _r4(t_len),
                        "antipadViaIds": [sn_via["id"]],
                        "antipadViaNets": [net],
                        "riskReason": f"Localized exit collar around same-net via '{sn_via['id']}' on '{net}'; does not indicate a severed GND plane",
                    }
                )
            elif t_len > 5.0 and not _end_connects_to_sibling_prim(pid, net, ly, end_pt):
                raw_events.append(
                    {
                        "eventKind": "copper_break",
                        "code": "COPPER_BREAK_UNREFERENCED",
                        "severity": "warning",
                        "net": net,
                        "primitiveIds": [pid],
                        "layer": ly,
                        "referenceLayer": best_rl,
                        "adjacency": sel["adjacency"],
                        "confirmedAdjacentReference": sel["confirmedAdjacentReference"],
                        "dielectricDistanceMm": sel["dielectricDistanceMm"],
                        "selectionBasis": sel["selectionBasis"],
                        "startMm": {"xMm": _r4(t_pts[0][0]), "yMm": _r4(t_pts[0][1])},
                        "endMm": {"xMm": _r4(t_pts[1][0]), "yMm": _r4(t_pts[1][1])},
                        "gapLengthMm": _r4(t_len),
                        "antipadViaIds": [],
                        "antipadViaNets": [],
                        "longExteriorUnreferenced": True,
                        "riskReason": f"Signal '{net}' ({ly}) runs {t_len:.2f} mm outside '{best_rl}' reference copper",
                    }
                )

        # (c) Contiguous interior uncovered spans AND direct sub-step island-to-island transitions
        idx = first_cov
        while idx <= last_cov:
            if hits[idx] is None:
                s_i = idx
                while idx <= last_cov and hits[idx] is None:
                    idx += 1
                e_i = idx - 1
                sp_a = _refine_gap_boundary(pts[s_i - 1], pts[s_i], best_rl, net) if s_i > 0 else pts[s_i]
                sp_b = _refine_gap_boundary(pts[e_i + 1], pts[e_i], best_rl, net) if e_i + 1 < len(pts) else pts[e_i]
                span_pts = pts[s_i : e_i + 1]
                gap_len = _dist(sp_a, pts[s_i]) + sum(_dist(pts[k], pts[k + 1]) for k in range(s_i, e_i)) + _dist(pts[e_i], sp_b)
                left_isl = hits[max(0, s_i - 1)]
                right_isl = hits[min(len(pts) - 1, e_i + 1)]
                diff_isl = left_isl is not None and right_isl is not None and left_isl != right_isl
                ekind, ecode, esev, ap_ids, ap_nets, ereason = _classify_gap_span(
                    net, ly, best_rl, span_pts, gap_len, bridged_different_islands=diff_isl
                )
                raw_events.append(
                    {
                        "eventKind": ekind,
                        "code": ecode,
                        "severity": esev,
                        "net": net,
                        "primitiveIds": [pid],
                        "layer": ly,
                        "referenceLayer": best_rl,
                        "adjacency": sel["adjacency"],
                        "confirmedAdjacentReference": sel["confirmedAdjacentReference"],
                        "dielectricDistanceMm": sel["dielectricDistanceMm"],
                        "selectionBasis": sel["selectionBasis"],
                        "startMm": {"xMm": _r4(sp_a[0]), "yMm": _r4(sp_a[1])},
                        "endMm": {"xMm": _r4(sp_b[0]), "yMm": _r4(sp_b[1])},
                        "gapLengthMm": _r4(gap_len),
                        "antipadViaIds": ap_ids,
                        "antipadViaNets": ap_nets,
                        "riskReason": ereason,
                    }
                )
            else:
                if idx + 1 <= last_cov and hits[idx + 1] is not None and hits[idx + 1] != hits[idx]:
                    sp_a, sp_b = pts[idx], pts[idx + 1]
                    gap_len = _dist(sp_a, sp_b)
                    ekind, ecode, esev, ap_ids, ap_nets, ereason = _classify_gap_span(
                        net, ly, best_rl, [sp_a, sp_b], gap_len, bridged_different_islands=True
                    )
                    raw_events.append(
                        {
                            "eventKind": ekind,
                            "code": ecode,
                            "severity": esev,
                            "net": net,
                            "primitiveIds": [pid],
                            "layer": ly,
                            "referenceLayer": best_rl,
                            "adjacency": sel["adjacency"],
                            "confirmedAdjacentReference": sel["confirmedAdjacentReference"],
                            "dielectricDistanceMm": sel["dielectricDistanceMm"],
                            "selectionBasis": sel["selectionBasis"],
                            "startMm": {"xMm": _r4(sp_a[0]), "yMm": _r4(sp_a[1])},
                            "endMm": {"xMm": _r4(sp_b[0]), "yMm": _r4(sp_b[1])},
                            "gapLengthMm": _r4(gap_len),
                            "antipadViaIds": ap_ids,
                            "antipadViaNets": ap_nets,
                            "riskReason": ereason,
                        }
                    )
                idx += 1

    # (a) Chain-level vertex-in-gap split detection across connected same-(net, layer) primitives!
    # Also bridge multi-segment uncovered chains (e.g. t1 covered->gap + t2 fully in gap + t3 gap->covered)!
    reported_vertex_gaps: Set[Tuple[str, str, float, float]] = set()
    for i in range(len(prim_meta)):
        pid_i, net_i, ly_i, rl_i, sel_i, pts_i, hits_i = prim_meta[i]
        if not any(h is not None for h in hits_i):
            continue
        ends_i = [(0, pts_i[0], hits_i[0]), (len(pts_i) - 1, pts_i[-1], hits_i[-1])]
        for ei_idx, ei_pt, ei_hit in ends_i:
            if ei_hit is not None:
                continue
            if ei_idx == 0:
                cov_i = next(k for k, h in enumerate(hits_i) if h is not None)
                span_a = _refine_gap_boundary(pts_i[cov_i], pts_i[cov_i - 1], rl_i, net_i) if cov_i > 0 else pts_i[cov_i]
                tail_pts_i = pts_i[:cov_i] + [span_a]
                len_i = sum(_dist(pts_i[k], pts_i[k + 1]) for k in range(0, max(0, cov_i - 1))) + (_dist(pts_i[cov_i - 1], span_a) if cov_i > 0 else 0.0)
            else:
                cov_i = len(hits_i) - 1 - next(k for k, h in enumerate(reversed(hits_i)) if h is not None)
                span_a = _refine_gap_boundary(pts_i[cov_i], pts_i[cov_i + 1], rl_i, net_i) if cov_i + 1 < len(pts_i) else pts_i[cov_i]
                tail_pts_i = [span_a] + pts_i[cov_i + 1 :]
                len_i = (_dist(span_a, pts_i[cov_i + 1]) if cov_i + 1 < len(pts_i) else 0.0) + sum(_dist(pts_i[k], pts_i[k + 1]) for k in range(cov_i + 1, len(pts_i) - 1))
            for j in range(i + 1, len(prim_meta)):
                pid_j, net_j, ly_j, rl_j, sel_j, pts_j, hits_j = prim_meta[j]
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
                        span_b = _refine_gap_boundary(pts_j[cov_j], pts_j[cov_j - 1], rl_j, net_j) if cov_j > 0 else pts_j[cov_j]
                        tail_pts_j = pts_j[:cov_j] + [span_b]
                        len_j = sum(_dist(pts_j[k], pts_j[k + 1]) for k in range(0, max(0, cov_j - 1))) + (_dist(pts_j[cov_j - 1], span_b) if cov_j > 0 else 0.0)
                    else:
                        cov_j = len(hits_j) - 1 - next(k for k, h in enumerate(reversed(hits_j)) if h is not None)
                        span_b = _refine_gap_boundary(pts_j[cov_j], pts_j[cov_j + 1], rl_j, net_j) if cov_j + 1 < len(pts_j) else pts_j[cov_j]
                        tail_pts_j = [span_b] + pts_j[cov_j + 1 :]
                        len_j = (_dist(span_b, pts_j[cov_j + 1]) if cov_j + 1 < len(pts_j) else 0.0) + sum(_dist(pts_j[k], pts_j[k + 1]) for k in range(cov_j + 1, len(pts_j) - 1))
                    tot_gap = len_i + len_j
                    ekind, ecode, esev, ap_ids, ap_nets, ereason = _classify_gap_span(
                        net_i, ly_i, rl_i, list(tail_pts_i) + list(tail_pts_j), tot_gap, bridged_different_islands=(hits_i[cov_i] != hits_j[cov_j])
                    )
                    raw_events.append(
                        {
                            "eventKind": ekind,
                            "code": ecode,
                            "severity": esev,
                            "net": net_i,
                            "primitiveIds": sorted({pid_i, pid_j}),
                            "layer": ly_i,
                            "referenceLayer": rl_i,
                            "adjacency": sel_i["adjacency"],
                            "confirmedAdjacentReference": sel_i["confirmedAdjacentReference"],
                            "dielectricDistanceMm": sel_i["dielectricDistanceMm"],
                            "selectionBasis": sel_i["selectionBasis"],
                            "startMm": {"xMm": _r4(span_a[0]), "yMm": _r4(span_a[1])},
                            "endMm": {"xMm": _r4(span_b[0]), "yMm": _r4(span_b[1])},
                            "gapLengthMm": _r4(tot_gap),
                            "vertexInGap": True,
                            "antipadViaIds": ap_ids,
                            "antipadViaNets": ap_nets,
                            "riskReason": ereason,
                        }
                    )

    # ---- Merge spatially contiguous / segmented fragments of the SAME physical event! ----
    # Guarantees Issue #28 & #29: splitting a trace into N segments over the same physical
    # gap/antipad/unreferenced-span NEVER inflates event count or changes the stable eventId!
    # Also upgrade a chain of [tail-uncovered -> fully-unreferenced middle segment -> tail-uncovered]
    # into a single merged gap event when connected!
    def _ev_endpoints(ev: Dict[str, Any]) -> Tuple[Tuple[float, float], Tuple[float, float]]:
        return (
            (ev["startMm"]["xMm"], ev["startMm"]["yMm"]),
            (ev["endMm"]["xMm"], ev["endMm"]["yMm"]),
        )

    def _ev_touch_or_close(a: Dict[str, Any], b: Dict[str, Any], tol: float = 0.25) -> bool:
        a1, a2 = _ev_endpoints(a)
        b1, b2 = _ev_endpoints(b)
        if min(_dist(a1, b1), _dist(a1, b2), _dist(a2, b1), _dist(a2, b2)) <= tol:
            return True
        if min(
            _point_to_segment(a1[0], a1[1], b1[0], b1[1], b2[0], b2[1])[0],
            _point_to_segment(a2[0], a2[1], b1[0], b1[1], b2[0], b2[1])[0],
            _point_to_segment(b1[0], b1[1], a1[0], a1[1], a2[0], a2[1])[0],
            _point_to_segment(b2[0], b2[1], a1[0], a1[1], a2[0], a2[1])[0],
        ) <= tol:
            return True
        return False

    # First check if a `copper_break` (100%-unreferenced middle segment) connects on BOTH ends to
    # covered segments on the same (net, layer, refLayer) -> it's part of a bridged slot crossing or antipad!
    covered_tails_by_nlr: Dict[Tuple[str, str, str], List[Tuple[str, Tuple[float, float], Tuple[float, float], Optional[int], float, List[Tuple[float, float]]]]] = {}
    for pid, net, ly, rl, sel, pts, hits in prim_meta:
        if not any(h is not None for h in hits):
            continue
        if hits[0] is None:
            cov = next(k for k, h in enumerate(hits) if h is not None)
            bnd = _refine_gap_boundary(pts[cov], pts[cov - 1], rl, net) if cov > 0 else pts[cov]
            tlen = sum(_dist(pts[k], pts[k + 1]) for k in range(0, max(0, cov - 1))) + (_dist(pts[cov - 1], bnd) if cov > 0 else 0.0)
            covered_tails_by_nlr.setdefault((net, ly, rl), []).append((pid, pts[0], bnd, hits[cov], tlen, pts[:cov] + [bnd]))
        if hits[-1] is None:
            cov = len(hits) - 1 - next(k for k, h in enumerate(reversed(hits)) if h is not None)
            bnd = _refine_gap_boundary(pts[cov], pts[cov + 1], rl, net) if cov + 1 < len(pts) else pts[cov]
            tlen = (_dist(bnd, pts[cov + 1]) if cov + 1 < len(pts) else 0.0) + sum(_dist(pts[k], pts[k + 1]) for k in range(cov + 1, len(pts) - 1))
            covered_tails_by_nlr.setdefault((net, ly, rl), []).append((pid, pts[-1], bnd, hits[cov], tlen, [bnd] + pts[cov + 1 :]))

    # Cluster raw_events within each (net, layer, referenceLayer, eventKind)
    merged_events: List[Dict[str, Any]] = []
    # Keep track of whether copper_break clusters get promoted to bridged slot_crossing/antipad
    # Group by (net, layer, referenceLayer, eventKind)
    ev_groups: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = {}
    for ev in raw_events:
        gkey = (ev["net"], ev["layer"], ev["referenceLayer"], ev["eventKind"])
        ev_groups.setdefault(gkey, []).append(ev)

    for (gnet, gly, grl, gkind), evlist in sorted(ev_groups.items()):
        m = len(evlist)
        parent_e = list(range(m))

        def _find_e(x: int) -> int:
            while parent_e[x] != x:
                parent_e[x] = parent_e[parent_e[x]]
                x = parent_e[x]
            return x

        for i in range(m):
            for j in range(i + 1, m):
                # Merge if endpoints touch/overlap OR if both are remote_reference_only on the same contiguous chain
                if _ev_touch_or_close(evlist[i], evlist[j], tol=0.25):
                    ri, rj = _find_e(i), _find_e(j)
                    if ri != rj:
                        parent_e[ri] = rj

        clusters_e: Dict[int, List[Dict[str, Any]]] = {}
        for i in range(m):
            clusters_e.setdefault(_find_e(i), []).append(evlist[i])

        for clist in clusters_e.values():
            pts_ends: List[Tuple[float, float]] = []
            prim_ids: Set[str] = set()
            ap_ids: Set[str] = set()
            ap_nets: Set[str] = set()
            tot_gap = 0.0
            for item in clist:
                a, b = _ev_endpoints(item)
                pts_ends.extend([a, b])
                prim_ids.update(item.get("primitiveIds") or [])
                ap_ids.update(item.get("antipadViaIds") or [])
                ap_nets.update(item.get("antipadViaNets") or [])
                tot_gap += float(item.get("gapLengthMm") or 0.0)

            # Compute cluster graph vertices and open (degree-1) terminals so bent/jogged chains
            # across slots or exterior runs preserve exact endpoints instead of picking a bend apex!
            v_pts: List[Tuple[float, float]] = []
            v_deg: List[int] = []
            for item in clist:
                for pt_ep in _ev_endpoints(item):
                    found_vi = None
                    for vi_i, vp in enumerate(v_pts):
                        if _dist(vp, pt_ep) <= 0.08:
                            found_vi = vi_i
                            break
                    if found_vi is None:
                        v_pts.append(pt_ep)
                        v_deg.append(1)
                    else:
                        v_deg[found_vi] += 1
            term_pts = [v_pts[i] for i in range(len(v_pts)) if v_deg[i] == 1]
            cand_eps = term_pts if len(term_pts) >= 2 else (v_pts or pts_ends)

            best_pair = (cand_eps[0], cand_eps[-1])
            best_d = -1.0
            for pa in cand_eps:
                for pb in cand_eps:
                    d = _dist(pa, pb)
                    if d > best_d:
                        best_d = d
                        best_pair = (pa, pb)
            sp_a, sp_b = best_pair
            if sp_b < sp_a:
                sp_a, sp_b = sp_b, sp_a

            # If this is a copper_break cluster whose ends touch covered tails on (gnet, gly, grl):
            # - Two distinct tails touching two distinct cluster endpoints -> bridge & reclassify as slot_crossing / antipad!
            # - Single tail touching a cluster endpoint -> extend span with tail length `tl[4]` to enforce exact
            #   segmentation invariance (`tot_gap + tl[4] <= 5.0` skips short solid-pour edge exits; `> 5.0` emits copper_break)!
            eff_kind = gkind
            eff_code = clist[0]["code"]
            eff_sev = clist[0]["severity"]
            eff_reason = clist[0]["riskReason"]
            is_exterior_tail = False
            if gkind == "copper_break" and not any(bool(item.get("longExteriorUnreferenced")) for item in clist):
                tails = covered_tails_by_nlr.get((gnet, gly, grl), [])
                # Match tails against ALL cluster endpoints (preferring degree-1 terminals and minimum total distance!)
                all_cluster_eps = term_pts + [vp for vp in v_pts if vp not in term_pts]
                best_tail_pair: Optional[Tuple[Any, Any]] = None
                best_tail_cost: Tuple[int, float] = (999, 1e9)
                for ti_idx, ta in enumerate(tails):
                    m_a = [
                        (0 if ep in term_pts else 1, _dist(ta[1], ep), epi)
                        for epi, ep in enumerate(all_cluster_eps)
                        if _dist(ta[1], ep) <= 0.08
                    ]
                    if not m_a:
                        continue
                    for tj_idx, tb in enumerate(tails):
                        if ti_idx == tj_idx or tb[0] == ta[0]:
                            continue
                        m_b = [
                            (0 if ep in term_pts else 1, _dist(tb[1], ep), epi)
                            for epi, ep in enumerate(all_cluster_eps)
                            if _dist(tb[1], ep) <= 0.08
                        ]
                        if not m_b:
                            continue
                        for pa_pri, da_a, epi_a in m_a:
                            for pb_pri, db_b, epi_b in m_b:
                                if epi_a == epi_b and len(all_cluster_eps) > 1:
                                    continue
                                cost = (pa_pri + pb_pri, da_a + db_b)
                                if cost < best_tail_cost:
                                    best_tail_cost = cost
                                    best_tail_pair = (ta, tb)
                if best_tail_pair is not None:
                    ta, tb = best_tail_pair
                    sp_a, sp_b = ta[2], tb[2]
                    if sp_b < sp_a:
                        sp_a, sp_b = sp_b, sp_a
                    tot_gap += ta[4] + tb[4]
                    prim_ids.update([ta[0], tb[0]])
                    sample_bridge = [sp_a, ((sp_a[0] + sp_b[0]) * 0.5, (sp_a[1] + sp_b[1]) * 0.5), sp_b]
                    eff_kind, eff_code, eff_sev, ap_i2, ap_n2, eff_reason = _classify_gap_span(
                        gnet, gly, grl, sample_bridge, tot_gap, bridged_different_islands=(ta[3] != tb[3])
                    )
                    ap_ids.update(ap_i2)
                    ap_nets.update(ap_n2)
                else:
                    # Single-tail attachment (exterior run exiting a solid pour edge)
                    best_single: Optional[Tuple[Any, int]] = None
                    best_s_cost: Tuple[int, float] = (999, 1e9)
                    for tl in tails:
                        for epi, ep in enumerate(all_cluster_eps):
                            d_ep = _dist(tl[1], ep)
                            if d_ep <= 0.08:
                                sc = (0 if ep in term_pts else 1, d_ep)
                                if sc < best_s_cost:
                                    best_s_cost = sc
                                    best_single = (tl, epi)
                    if best_single is not None:
                        tl, matched_epi = best_single
                        tot_gap += tl[4]
                        prim_ids.add(tl[0])
                        other_eps = [ep for idx_ep, ep in enumerate(all_cluster_eps) if idx_ep != matched_epi]
                        far_end = max(other_eps, key=lambda ep: _dist(tl[2], ep)) if other_eps else sp_b
                        sp_a, sp_b = tl[2], far_end
                        if sp_b < sp_a:
                            sp_a, sp_b = sp_b, sp_a
                        if tot_gap <= 5.0:
                            is_exterior_tail = True

            if is_exterior_tail:
                continue

            mid_xy = ((sp_a[0] + sp_b[0]) * 0.5, (sp_a[1] + sp_b[1]) * 0.5)
            ev_id = _stable_return_event_id(gnet, gly, grl, eff_kind, mid_xy)
            merged_events.append(
                {
                    "eventId": ev_id,
                    "eventKind": eff_kind,
                    "code": eff_code,
                    "severity": eff_sev,
                    "net": gnet,
                    "primitiveId": "+".join(sorted(prim_ids)),
                    "primitiveIds": sorted(prim_ids),
                    "layer": gly,
                    "referenceLayer": grl,
                    "adjacency": clist[0]["adjacency"],
                    "confirmedAdjacentReference": clist[0]["confirmedAdjacentReference"],
                    "dielectricDistanceMm": clist[0]["dielectricDistanceMm"],
                    "selectionBasis": clist[0]["selectionBasis"],
                    "coordsMm": {"xMm": _r4(mid_xy[0]), "yMm": _r4(mid_xy[1])},
                    "startMm": {"xMm": _r4(sp_a[0]), "yMm": _r4(sp_a[1])},
                    "endMm": {"xMm": _r4(sp_b[0]), "yMm": _r4(sp_b[1])},
                    "gapLengthMm": _r4(tot_gap),
                    "antipadViaIds": sorted(ap_ids),
                    "antipadViaNets": sorted(ap_nets),
                    "vertexInGap": any(bool(item.get("vertexInGap")) for item in clist),
                    "unreferencedFullSegment": any(bool(item.get("unreferencedFullSegment")) for item in clist),
                    "riskReason": eff_reason,
                    "message": (
                        f"[{eff_kind}] Signal '{gnet}' ({gly} -> ref '{grl}') from "
                        f"({sp_a[0]:.2f},{sp_a[1]:.2f}) to ({sp_b[0]:.2f},{sp_b[1]:.2f}) mm "
                        f"(span {tot_gap:.2f} mm): {eff_reason}"
                    ),
                }
            )

    # Deduplicate by eventId deterministically
    uniq_ev: Dict[str, Dict[str, Any]] = {}
    for ev in merged_events:
        if ev["eventId"] not in uniq_ev or ev["gapLengthMm"] > uniq_ev[ev["eventId"]]["gapLengthMm"]:
            uniq_ev[ev["eventId"]] = ev
    return_path_events = sorted(uniq_ev.values(), key=lambda e: (e["net"], e["layer"], e["eventKind"], e["eventId"]))

    # Separate informational same-net via exits from actionable return-path interruptions!
    same_net_via_exits = [e for e in return_path_events if e["eventKind"] == "same_net_via_exit"]
    reference_interruptions = [e for e in return_path_events if e["eventKind"] != "same_net_via_exit"]

    # 5) Layer-change return-path audit at every signal via
    layer_change_audits: List[Dict[str, Any]] = []
    stack_copper = [ly["id"] for ly in ((snap.get("stackup") or {}).get("layers") or []) if ly.get("type") == "copper"]
    if len(stack_copper) < 2:
        stack_copper = ["top", "bottom"]

    def _adjacent_ref_net(
        sig_layer: str, pt: Tuple[float, float], sig_net: str, via_outer_mm: Optional[float] = None
    ) -> Tuple[Optional[str], Optional[str]]:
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
            # If rebuilt filledCopper has an actual cut-out anti-pad hole at via center, probe concentric rings
            # outside the via's anti-pad radius to identify the surrounding plane net!
            base_probe = (float(via_outer_mm or 0.5) * 0.5) + antipad_clearance_mm
            for extra_r in (0.15, 0.45):
                r_probe = base_probe + extra_r
                ring_votes: Dict[str, int] = {}
                for k in range(8):
                    ang = (math.pi / 4.0) * k
                    rpt = (pt[0] + r_probe * math.cos(ang), pt[1] + r_probe * math.sin(ang))
                    rn = _ref_net_at(rpt, rl, sig_net)
                    if rn:
                        ring_votes[rn] = ring_votes.get(rn, 0) + 1
                if ring_votes:
                    top_net, top_cnt = max(ring_votes.items(), key=lambda kv: (kv[1], kv[0]))
                    if top_cnt >= 4:
                        return rl, top_net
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
        v_outer = vi.get("outerMm") or vi.get("drillMm")
        rl1, rnet1 = _adjacent_ref_net(l_start, vpt, vnet, v_outer)
        rl2, rnet2 = _adjacent_ref_net(l_end, vpt, vnet, v_outer)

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
                    and fc.get("net") == gnet and _point_in_fill(cg_pt, fill_polys[fc["id"]], fill_holes_by_id.get(fc["id"]), tol=0.05)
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
                                    if _point_in_fill(npt, fill_polys[fc["id"]], fill_holes_by_id.get(fc["id"]), tol=0.05):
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
        "sameNetViaExitCount": len(same_net_via_exits),
        "adjacentAntipadCount": sum(1 for e in reference_interruptions if e["eventKind"] == "adjacent_antipad"),
        "copperBreakCount": sum(1 for e in reference_interruptions if e["eventKind"] == "copper_break"),
        "slotCrossingCount": sum(1 for e in reference_interruptions if e["eventKind"] == "slot_crossing"),
        "remoteReferenceCount": sum(1 for e in reference_interruptions if e["eventKind"] == "remote_reference_only"),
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
        "referenceLayerSelections": reference_layer_selections,
        "summary": summary,
        "floatingIslands": floating_islands,
        "narrowBridges": narrow_bridges,
        "unconnectedStitchingVias": unconnected_stitching_vias,
        "antipadBreaks": antipad_breaks,
        "referenceInterruptions": reference_interruptions,
        "sameNetViaExits": same_net_via_exits,
        "returnPathEvents": return_path_events,
        "layerChangeAudits": layer_change_audits,
        "decouplingLoops": decoupling_loops,
    }
