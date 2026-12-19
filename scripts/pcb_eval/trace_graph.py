"""
Issue #11: Layer-aware copper connectivity graph, real planar trace length,
detour ratio, via/bend/branch counting, shared-power-trunk deduplication,
slot/ground-split crossing detection, and explicit exception tagging.

Hard guarantees:
- Builds strictly per-layer connectivity; different-layer projected crossings
  NEVER connect unless bridged by a matching via or multi-layer THT pad.
- Splits same-layer/same-net T-junctions, crossings, and arcs cleanly.
- Counts shared power trunks ONCE in `totalPlanarCopperMm`; deduplicates
  sub-tolerance track overlaps while preserving distinct opposing arcs.
- Assigns true planar distance to `pad_touch` internal bridges so triangle
  inequality (`shortestConnectedPathMm >= straightLineMm`) always holds while
  keeping `totalPlanarCopperMm` strictly copper-only.
- Never mixes assumed vertical via thickness into planar copper lengths; only
  computes separate `verticalViaMm` when snapshot stackup thickness is verified.
- Merges overlapping same-layer GND fills into connected reference islands to
  prevent false positives AND detects ground splits across multi-segment chains
  (tracks and arcs) to prevent vertex-in-gap evasion.
"""

from __future__ import annotations

import heapq
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .snapshot import load_pcb_snapshot

POWER_NET_RX = re.compile(
    r"^(?:(?:A|D|P)?V(?:CC|DD|IN|BUS|BAT|OUT|SYS|PP|REF|CORE|IO|ANA|DIG|MOT|REG|AUX|CHG|DRV)(?:\d+(?:V\d+)?|[A-Z]*\d*)?(?:[_-][A-Za-z0-9._+-]+)?|"
    r"V\d+(?:[._V]\d+)?[A-Z]?(?:[_-][A-Za-z0-9._+-]+)?|"
    r"\+?\d+(?:[._V]\d+)?V\d*[A-Z]?(?:[_-][A-Za-z0-9._+-]+)?|"
    r"P\d+V\d+[A-Z]?(?:[_-][A-Za-z0-9._+-]+)?|B\+|PWR(?:[_-].*)?|POWER(?:[_-].*)?)$",
    re.IGNORECASE,
)
GND_NET_RX = re.compile(
    r"^(?:A?D?P?C?E?S?GND\d*[A-Z]?(?:[_-][A-Za-z0-9._+-]+)?|A?D?P?VSS\d*(?:[_-][A-Za-z0-9._+-]+)?|VEE\d*(?:[_-][A-Za-z0-9._+-]+)?|B-|COM|COMMON)$",
    re.IGNORECASE,
)

DEFAULT_CONNECT_TOL_MM = 0.02
DEFAULT_DETOUR_WARN_RATIO = 1.8
BEND_MIN_ANGLE_DEG = 5.0


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _dist(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _point_to_segment(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> Tuple[float, float, Tuple[float, float]]:
    """Return (distance, parameter_t in [0,1], closest_point)."""
    dx = x2 - x1
    dy = y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - x1, py - y1), 0.0, (x1, y1)
    t = ((px - x1) * dx + (py - y1) * dy) / l2
    t = max(0.0, min(1.0, t))
    cx = x1 + t * dx
    cy = y1 + t * dy
    return math.hypot(px - cx, py - cy), t, (cx, cy)


def _segment_intersection(
    a1: Tuple[float, float],
    a2: Tuple[float, float],
    b1: Tuple[float, float],
    b2: Tuple[float, float],
    tol: float,
) -> Optional[Tuple[float, float, float, float]]:
    """If two non-collinear segments intersect within `tol`, return (ix, iy, ta, tb)."""
    x1, y1 = a1
    x2, y2 = a2
    x3, y3 = b1
    x4, y4 = b2
    if (
        max(x1, x2) + tol < min(x3, x4)
        or max(x3, x4) + tol < min(x1, x2)
        or max(y1, y2) + tol < min(y3, y4)
        or max(y3, y4) + tol < min(y1, y2)
    ):
        return None

    r_x, r_y = x2 - x1, y2 - y1
    s_x, s_y = x4 - x3, y4 - y3
    denom = r_x * s_y - r_y * s_x
    if abs(denom) <= 1e-10:
        return None
    qp_x, qp_y = x3 - x1, y3 - y1
    t = (qp_x * s_y - qp_y * s_x) / denom
    u = (qp_x * r_y - qp_y * r_x) / denom

    len_a = math.hypot(r_x, r_y)
    len_b = math.hypot(s_x, s_y)
    eps_a = tol / len_a if len_a > 1e-9 else 0.0
    eps_b = tol / len_b if len_b > 1e-9 else 0.0

    if -eps_a <= t <= 1.0 + eps_a and -eps_b <= u <= 1.0 + eps_b:
        t_c = max(0.0, min(1.0, t))
        u_c = max(0.0, min(1.0, u))
        ix = x1 + t_c * r_x
        iy = y1 + t_c * r_y
        d_b = math.hypot(ix - (x3 + u_c * s_x), iy - (y3 + u_c * s_y))
        if d_b <= max(tol * 1.5, 1e-6):
            return (ix, iy, t_c, u_c)
    return None


def _point_in_polygon(pt: Tuple[float, float], poly: Sequence[Dict[str, float]], tol: float = 1e-4) -> bool:
    """Ray-casting point-in-polygon with boundary inclusion within `tol`."""
    n = len(poly)
    if n < 3:
        return False
    px, py = pt
    inside = False
    for i in range(n):
        ax, ay = poly[i]["xMm"], poly[i]["yMm"]
        bx, by = poly[(i + 1) % n]["xMm"], poly[(i + 1) % n]["yMm"]
        d_edge, _, _ = _point_to_segment(px, py, ax, ay, bx, by)
        if d_edge <= tol:
            return True
        if (ay > py) != (by > py):
            x_int = ax + (py - ay) * (bx - ax) / (by - ay)
            if px < x_int:
                inside = not inside
    return inside


def _polygon_from_region(item: Dict[str, Any]) -> List[Dict[str, float]]:
    poly = item.get("polygon") or []
    if len(poly) >= 3:
        return poly
    bb = item.get("bboxMm")
    if isinstance(bb, dict) and all(k in bb for k in ("xminMm", "yminMm", "xmaxMm", "ymaxMm")):
        return [
            {"xMm": bb["xminMm"], "yMm": bb["yminMm"]},
            {"xMm": bb["xmaxMm"], "yMm": bb["yminMm"]},
            {"xMm": bb["xmaxMm"], "yMm": bb["ymaxMm"]},
            {"xMm": bb["xminMm"], "yMm": bb["ymaxMm"]},
        ]
    return []


def _poly_bbox_tuple(poly: Sequence[Dict[str, float]]) -> Tuple[float, float, float, float]:
    xs = [p["xMm"] for p in poly]
    ys = [p["yMm"] for p in poly]
    return (min(xs), min(ys), max(xs), max(ys))


def _segment_intersects_polygon(
    a: Tuple[float, float], b: Tuple[float, float], poly: Sequence[Dict[str, float]], tol: float = 1e-4
) -> bool:
    if len(poly) < 3:
        return False
    if _point_in_polygon(a, poly, tol) or _point_in_polygon(b, poly, tol):
        return True
    mid = ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)
    if _point_in_polygon(mid, poly, tol):
        return True
    n = len(poly)
    for i in range(n):
        p1 = (poly[i]["xMm"], poly[i]["yMm"])
        p2 = (poly[(i + 1) % n]["xMm"], poly[(i + 1) % n]["yMm"])
        if _segment_intersection(a, b, p1, p2, tol) is not None:
            return True
    return False


def _polygons_overlap(
    poly_a: Sequence[Dict[str, float]], poly_b: Sequence[Dict[str, float]], tol: float = 0.05
) -> bool:
    """Symmetric polygon overlap / contact test (vertex containment in EITHER direction OR edge crossing)."""
    if len(poly_a) < 3 or len(poly_b) < 3:
        return False
    ax0, ay0, ax1, ay1 = _poly_bbox_tuple(poly_a)
    bx0, by0, bx1, by1 = _poly_bbox_tuple(poly_b)
    if ax1 + tol < bx0 or bx1 + tol < ax0 or ay1 + tol < by0 or by1 + tol < ay0:
        return False
    if any(_point_in_polygon((p["xMm"], p["yMm"]), poly_b, tol) for p in poly_a):
        return True
    if any(_point_in_polygon((p["xMm"], p["yMm"]), poly_a, tol) for p in poly_b):
        return True
    na, nb = len(poly_a), len(poly_b)
    for i in range(na):
        a1 = (poly_a[i]["xMm"], poly_a[i]["yMm"])
        a2 = (poly_a[(i + 1) % na]["xMm"], poly_a[(i + 1) % na]["yMm"])
        for j in range(nb):
            b1 = (poly_b[j]["xMm"], poly_b[j]["yMm"])
            b2 = (poly_b[(j + 1) % nb]["xMm"], poly_b[(j + 1) % nb]["yMm"])
            if _segment_intersection(a1, a2, b1, b2, tol) is not None:
                return True
    return False


def _point_in_pad(pt: Tuple[float, float], pad: Dict[str, Any], tol: float) -> bool:
    if pad.get("xMm") is None or pad.get("yMm") is None:
        return False
    px, py = pad["xMm"], pad["yMm"]
    if _dist(pt, (px, py)) <= tol:
        return True
    w = pad.get("widthMm")
    h = pad.get("heightMm")
    if w is not None and h is not None and w > 0 and h > 0:
        return abs(pt[0] - px) <= (w * 0.5 + tol) and abs(pt[1] - py) <= (h * 0.5 + tol)
    return False


def _angle_on_arc(px: float, py: float, arc: Dict[str, Any], tol: float) -> Optional[float]:
    """If (px, py) lies on the arc within `tol`, return fractional parameter u in [0, 1]."""
    cx, cy, rad = arc["cxMm"], arc["cyMm"], arc["radiusMm"]
    dist_c = math.hypot(px - cx, py - cy)
    if abs(dist_c - rad) > tol:
        return None
    sweep = arc["sweepDeg"]
    if abs(sweep) <= 1e-6:
        return None
    a0 = arc["startAngleDeg"]
    ang = math.degrees(math.atan2(py - cy, px - cx))
    ang_tol = math.degrees(tol / max(rad, 1e-6))
    if sweep > 0:
        delta = (ang - a0) % 360.0
        if delta > sweep + ang_tol:
            if 360.0 - delta <= ang_tol:
                delta = 0.0
            else:
                return None
        return max(0.0, min(1.0, delta / sweep))
    abs_sw = abs(sweep)
    delta = (a0 - ang) % 360.0
    if delta > abs_sw + ang_tol:
        if 360.0 - delta <= ang_tol:
            delta = 0.0
        else:
            return None
    return max(0.0, min(1.0, delta / abs_sw))


def _sample_arc_points(ar: Dict[str, Any], step_mm: float = 0.15) -> List[Tuple[float, float]]:
    cx, cy, rad = ar["cxMm"], ar["cyMm"], ar["radiusMm"]
    a0, sweep = ar["startAngleDeg"], ar["sweepDeg"]
    arc_len = rad * abs(math.radians(sweep))
    n = max(11, int(math.ceil(arc_len / max(step_mm, 0.05))) + 1)
    pts: List[Tuple[float, float]] = []
    for k in range(n):
        u = k / (n - 1)
        ang = math.radians(a0 + u * sweep)
        pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    return pts


def _via_vertical_length_mm(via: Dict[str, Any], stackup: Optional[Dict[str, Any]], vertical_supported: bool) -> Optional[float]:
    """Compute vertical barrel length ONLY if verified stackup thickness exists."""
    if not vertical_supported or not stackup:
        return None
    start_l = via.get("startLayer", "top")
    end_l = via.get("endLayer", "bottom")
    if start_l == end_l:
        return 0.0
    layers = stackup.get("layers") or []
    idx_map = {ly.get("id"): i for i, ly in enumerate(layers) if ly.get("id")}
    if start_l in idx_map and end_l in idx_map:
        lo, hi = sorted((idx_map[start_l], idx_map[end_l]))
        slice_layers = layers[lo : hi + 1]
        if slice_layers and all(ly.get("thicknessMm") is not None for ly in slice_layers):
            return _r4(sum(float(ly["thicknessMm"]) for ly in slice_layers))
    if {start_l, end_l} == {"top", "bottom"} and stackup.get("totalThicknessMm") is not None:
        return _r4(float(stackup["totalThicknessMm"]))
    return None


def _build_pad_catalog(snap: Dict[str, Any]) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, List[Dict[str, Any]]]]:
    """
    Canonically sort each component's pads before assigning `#2`/`#3` disambiguators
    so duplicate same-number pads are 100% order-invariant!
    """
    pads_by_net: Dict[str, List[Dict[str, Any]]] = {}
    pads_by_ref: Dict[str, List[Dict[str, Any]]] = {}

    for comp in sorted(snap.get("components") or [], key=lambda c: c["designator"]):
        des = comp["designator"]
        sorted_pads = sorted(
            comp.get("pads") or [],
            key=lambda p: (
                str(p.get("pad") or ""),
                -1e18 if p.get("xMm") is None else float(p["xMm"]),
                -1e18 if p.get("yMm") is None else float(p["yMm"]),
                str(p.get("layer") or ""),
                str(p.get("type") or ""),
                str(p.get("net") or ""),
            ),
        )
        seen_pad_counts: Dict[str, int] = {}
        for idx, p in enumerate(sorted_pads):
            pnum = p.get("pad") or str(idx + 1)
            seen_pad_counts[pnum] = seen_pad_counts.get(pnum, 0) + 1
            base_ref = f"{des}.{pnum}"
            uid = base_ref if seen_pad_counts[pnum] == 1 else f"{base_ref}#{seen_pad_counts[pnum]}"
            rec = {
                "uid": uid,
                "ref": base_ref,
                "designator": des,
                "pad": pnum,
                "net": p.get("net") or "",
                "type": p.get("type") or "smd",
                "layer": p.get("layer") or "top",
                "layers": list(p.get("layers") or [p.get("layer") or "top"]),
                "xMm": p.get("xMm"),
                "yMm": p.get("yMm"),
                "widthMm": p.get("widthMm"),
                "heightMm": p.get("heightMm"),
            }
            if rec["net"]:
                pads_by_net.setdefault(rec["net"], []).append(rec)
            pads_by_ref.setdefault(base_ref, []).append(rec)
            pads_by_ref.setdefault(uid, []).append(rec)
            pads_by_ref.setdefault(des, []).append(rec)

    if isinstance(snap.get("nets"), dict):
        for nname in snap["nets"].keys():
            if nname:
                pads_by_net.setdefault(nname, [])
    return pads_by_net, pads_by_ref


def _extract_constraint_annotations(
    constraints_data: Optional[Dict[str, Any]],
) -> Tuple[List[Tuple[str, str, Optional[str]]], Set[str], Set[Tuple[str, str]], Set[Tuple[str, str]]]:
    pairs: List[Tuple[str, str, Optional[str]]] = []
    lm_nets: Set[str] = set()
    lm_pairs: Set[Tuple[str, str]] = set()
    strict_pairs: Set[Tuple[str, str]] = set()
    if not isinstance(constraints_data, dict):
        return pairs, lm_nets, lm_pairs, strict_pairs

    for c in constraints_data.get("constraints") or []:
        if not isinstance(c, dict):
            continue
        app = c.get("applicability") or {}
        if app.get("active") is False:
            continue
        target = c.get("target") or {}
        kind = str(target.get("kind") or "").strip().lower()
        ref = target.get("ref")
        method = str(c.get("measurementMethod") or "").strip().lower()

        if method == "length_mismatch":
            if kind == "net" and isinstance(ref, str):
                lm_nets.add(ref.strip())
            elif kind == "net_pair" and isinstance(ref, list):
                for rn in ref:
                    if isinstance(rn, str) and rn.strip():
                        lm_nets.add(rn.strip())

        if kind == "pad_pair":
            fr_s, to_s, net_h = "", "", None
            if isinstance(ref, dict):
                fr, to, net_h = ref.get("from"), ref.get("to"), ref.get("net")
                fr_s = fr if isinstance(fr, str) else (f"{fr.get('designator')}.{fr.get('pad')}" if isinstance(fr, dict) else "")
                to_s = to if isinstance(to, str) else (f"{to.get('designator')}.{to.get('pad')}" if isinstance(to, dict) else "")
            elif isinstance(ref, list) and len(ref) == 2:
                fr, to = ref[0], ref[1]
                fr_s = fr if isinstance(fr, str) else (f"{fr.get('designator')}.{fr.get('pad')}" if isinstance(fr, dict) else "")
                to_s = to if isinstance(to, str) else (f"{to.get('designator')}.{to.get('pad')}" if isinstance(to, dict) else "")
            if fr_s and to_s:
                fa_c, fb_c = fr_s.strip(), to_s.strip()
                pairs.append((fa_c, fb_c, str(net_h).strip() if net_h else None))
                if method == "length_mismatch":
                    lm_pairs.add((fa_c, fb_c))
                if method in ("routed_copper_path", "pad_center_to_center", "pad_edge_to_edge", "detour_ratio"):
                    strict_pairs.add((fa_c, fb_c))
                    strict_pairs.add((fb_c, fa_c))
    return pairs, lm_nets, lm_pairs, strict_pairs


def _merge_gnd_islands_by_layer(
    filled_copper: Sequence[Dict[str, Any]],
) -> Dict[str, List[Tuple[int, List[Dict[str, float]]]]]:
    """
    Group same-layer GND `filledCopper` polygons into connected reference islands.
    Overlapping/abutting same-layer GND polygons share the SAME island_id so
    continuous overlapping pours NEVER trigger false-positive ground-split errors!
    """
    raw_by_layer: Dict[str, List[List[Dict[str, float]]]] = {}
    for fc in filled_copper:
        if GND_NET_RX.match(fc.get("net") or ""):
            poly = _polygon_from_region(fc)
            if len(poly) >= 3:
                raw_by_layer.setdefault(fc["layer"], []).append(poly)

    islands_by_layer: Dict[str, List[Tuple[int, List[Dict[str, float]]]]] = {}
    for ly, polys in raw_by_layer.items():
        n = len(polys)
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(n):
            for j in range(i + 1, n):
                if _polygons_overlap(polys[i], polys[j], tol=0.05):
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj

        root_to_island: Dict[int, int] = {}
        out: List[Tuple[int, List[Dict[str, float]]]] = []
        for idx, poly in enumerate(polys):
            r = find(idx)
            if r not in root_to_island:
                root_to_island[r] = len(root_to_island)
            out.append((root_to_island[r], poly))
        islands_by_layer[ly] = out
    return islands_by_layer


def _check_reference_plane_splits(
    snap: Dict[str, Any],
    net_tracks: Dict[str, List[Dict[str, Any]]],
    net_arcs: Dict[str, List[Dict[str, Any]]],
    slots_polys: List[Tuple[str, List[Dict[str, float]]]],
) -> Dict[str, Any]:
    """
    Detect:
      1) Signal tracks & arcs physically crossing a board cutout/slot.
      2) Signal tracks & arcs crossing a split/gap in the best adjacent GND reference
         island — checked BOTH intra-primitive (step <= 0.15 mm) AND across connected
         same-layer signal chains (prevents vertex-in-gap evasion!).
    """
    slot_crossings: List[Dict[str, Any]] = []
    ground_split_crossings: List[Dict[str, Any]] = []

    # 1) Board cutout/slot crossings by tracks and arcs
    for net in sorted(set(net_tracks.keys()) | set(net_arcs.keys())):
        for t in net_tracks.get(net, []):
            a = (t["x1Mm"], t["y1Mm"])
            b = (t["x2Mm"], t["y2Mm"])
            for sid, poly in slots_polys:
                if _segment_intersects_polygon(a, b, poly, tol=1e-4):
                    slot_crossings.append(
                        {
                            "code": "TRACK_CROSSES_BOARD_SLOT",
                            "net": net,
                            "layer": t["layer"],
                            "trackId": t["id"],
                            "slotId": sid,
                            "coordsMm": {"xMm": _r4((a[0] + b[0]) * 0.5), "yMm": _r4((a[1] + b[1]) * 0.5)},
                            "message": f"Track {t['id']} on net '{net}' ({t['layer']}) crosses board slot '{sid}'",
                        }
                    )
        for ar in net_arcs.get(net, []):
            pts = _sample_arc_points(ar, step_mm=0.2)
            for sid, poly in slots_polys:
                if any(_segment_intersects_polygon(pts[k], pts[k + 1], poly, tol=1e-4) for k in range(len(pts) - 1)):
                    mid = pts[len(pts) // 2]
                    slot_crossings.append(
                        {
                            "code": "TRACK_CROSSES_BOARD_SLOT",
                            "net": net,
                            "layer": ar["layer"],
                            "trackId": ar["id"],
                            "slotId": sid,
                            "coordsMm": {"xMm": _r4(mid[0]), "yMm": _r4(mid[1])},
                            "message": f"Arc {ar['id']} on net '{net}' ({ar['layer']}) crosses board slot '{sid}'",
                        }
                    )

    # 2) Reference GND plane split crossings
    comp = snap.get("completeness") or {}
    copper_fill_verified = bool((comp.get("supportsAnalysis") or {}).get("copperFillAudit"))
    gnd_islands_by_layer = _merge_gnd_islands_by_layer(snap.get("filledCopper") or []) if copper_fill_verified else {}
    has_gnd_reference = copper_fill_verified and len(gnd_islands_by_layer) > 0

    if not has_gnd_reference:
        return {
            "groundSplitAuditVerified": False,
            "slotCrossings": slot_crossings,
            "groundSplitCrossings": [],
        }

    def _island_at(pt: Tuple[float, float], ref_layer: str) -> Optional[int]:
        for island_id, poly in gnd_islands_by_layer.get(ref_layer, []):
            if _point_in_polygon(pt, poly, tol=1e-4):
                return island_id
        return None

    def _best_ref_layer(sig_layer: str, sample_pts: Sequence[Tuple[float, float]]) -> Optional[str]:
        ref_layers = [rl for rl in sorted(gnd_islands_by_layer.keys()) if rl != sig_layer]
        if not ref_layers:
            return None
        if len(ref_layers) == 1:
            return ref_layers[0]
        # Prefer the reference plane covering the most samples along this primitive (deterministic tie-break)
        best_rl = ref_layers[0]
        best_cov = -1
        for rl in ref_layers:
            cov = sum(1 for pt in sample_pts if _island_at(pt, rl) is not None)
            if cov > best_cov:
                best_cov = cov
                best_rl = rl
        return best_rl

    for net in sorted(set(net_tracks.keys()) | set(net_arcs.keys())):
        if GND_NET_RX.match(net):
            continue

        # Collect primitives grouped by signal layer for both intra-primitive AND chain-level split checks
        prims_by_layer: Dict[str, List[Dict[str, Any]]] = {}
        for t in net_tracks.get(net, []):
            a, b = (t["x1Mm"], t["y1Mm"]), (t["x2Mm"], t["y2Mm"])
            seg_len = _dist(a, b)
            if seg_len <= 1e-4:
                continue
            n_s = max(11, int(math.ceil(seg_len / 0.15)) + 1)
            pts = [(a[0] + (k / (n_s - 1)) * (b[0] - a[0]), a[1] + (k / (n_s - 1)) * (b[1] - a[1])) for k in range(n_s)]
            prims_by_layer.setdefault(t["layer"], []).append({"id": t["id"], "pts": pts, "start": a, "end": b})
        for ar in net_arcs.get(net, []):
            pts = _sample_arc_points(ar, step_mm=0.15)
            if len(pts) >= 2:
                prims_by_layer.setdefault(ar["layer"], []).append({"id": ar["id"], "pts": pts, "start": pts[0], "end": pts[-1]})

        for ly, plist in sorted(prims_by_layer.items()):
            flagged_ids: Set[str] = set()
            prim_meta: List[Dict[str, Any]] = []

            for pr in plist:
                pts = pr["pts"]
                ref_ly = _best_ref_layer(ly, pts)
                if not ref_ly:
                    continue
                hits = [_island_at(pt, ref_ly) for pt in pts]
                distinct = {h for h in hits if h is not None}
                uncov = [idx for idx, h in enumerate(hits) if h is None]
                crossed = False
                gap_pt = pts[len(pts) // 2]

                if uncov and distinct:
                    first_cov = next(idx for idx, h in enumerate(hits) if h is not None)
                    last_cov = len(hits) - 1 - next(idx for idx, h in enumerate(reversed(hits)) if h is not None)
                    interior_gaps = [idx for idx in uncov if first_cov < idx < last_cov]
                    if interior_gaps:
                        crossed = True
                        gap_pt = pts[interior_gaps[len(interior_gaps) // 2]]
                if not crossed and len(distinct) >= 2:
                    for idx in range(len(hits) - 1):
                        if hits[idx] is not None and hits[idx + 1] is not None and hits[idx] != hits[idx + 1]:
                            crossed = True
                            gap_pt = pts[idx]
                            break

                if crossed:
                    flagged_ids.add(pr["id"])
                    ground_split_crossings.append(
                        {
                            "code": "GROUND_SPLIT_CROSSING",
                            "net": net,
                            "layer": ly,
                            "referenceLayer": ref_ly,
                            "trackId": pr["id"],
                            "coordsMm": {"xMm": _r4(gap_pt[0]), "yMm": _r4(gap_pt[1])},
                            "message": (
                                f"Signal primitive {pr['id']} on net '{net}' ({ly}) crosses a reference GND "
                                f"plane split on '{ref_ly}' near ({gap_pt[0]:.2f}, {gap_pt[1]:.2f}) mm"
                            ),
                        }
                    )
                prim_meta.append(
                    {
                        "id": pr["id"],
                        "start": pr["start"],
                        "end": pr["end"],
                        "refLayer": ref_ly,
                        "islands": distinct,
                        "hasUncovered": bool(uncov),
                        "startIsland": hits[0],
                        "endIsland": hits[-1],
                    }
                )

            # Chain-level split detection: catches a signal split into 2+ segments whose joint sits inside the GND gap!
            if len(prim_meta) >= 2:
                m = len(prim_meta)
                adj_c: Dict[int, List[Tuple[int, Tuple[float, float]]]] = {i: [] for i in range(m)}
                for i in range(m):
                    for j in range(i + 1, m):
                        if prim_meta[i]["refLayer"] != prim_meta[j]["refLayer"]:
                            continue
                        for pa in (prim_meta[i]["start"], prim_meta[i]["end"]):
                            for pb in (prim_meta[j]["start"], prim_meta[j]["end"]):
                                if _dist(pa, pb) <= 0.05:
                                    adj_c[i].append((j, pa))
                                    adj_c[j].append((i, pb))
                                    break
                            else:
                                continue
                            break

                visited: Set[int] = set()
                for i in range(m):
                    if i in visited:
                        continue
                    stack = [i]
                    visited.add(i)
                    chain_idxs: List[int] = []
                    void_joints: List[Tuple[str, Tuple[float, float]]] = []
                    while stack:
                        cur = stack.pop()
                        chain_idxs.append(cur)
                        for nxt, jpt in adj_c[cur]:
                            if _island_at(jpt, prim_meta[cur]["refLayer"]) is None:
                                void_joints.append((prim_meta[cur]["id"], jpt))
                            if nxt not in visited:
                                visited.add(nxt)
                                stack.append(nxt)
                    if len(chain_idxs) < 2:
                        continue
                    if any(prim_meta[ci]["id"] in flagged_ids for ci in chain_idxs):
                        continue
                    chain_islands: Set[int] = set()
                    covered_idxs: List[int] = []
                    for ci in chain_idxs:
                        chain_islands |= prim_meta[ci]["islands"]
                        if prim_meta[ci]["islands"]:
                            covered_idxs.append(ci)
                    # Check whether removing void joints splits the covered primitives into >=2 sub-components!
                    # This catches vertex-in-gap split crossings while NEVER false-flagging an exterior tail off a solid GND pour!
                    covered_split_by_void = False
                    if len(covered_idxs) >= 2 and void_joints:
                        cov_set = set(covered_idxs)
                        cov_vis: Set[int] = {covered_idxs[0]}
                        c_stack = [covered_idxs[0]]
                        while c_stack:
                            cur_c = c_stack.pop()
                            ref_l_cur = prim_meta[cur_c]["refLayer"]
                            for nxt_c, jpt in adj_c[cur_c]:
                                if nxt_c in cov_set and nxt_c not in cov_vis and _island_at(jpt, ref_l_cur) is not None:
                                    cov_vis.add(nxt_c)
                                    c_stack.append(nxt_c)
                        if len(cov_vis) < len(cov_set):
                            covered_split_by_void = True

                    if len(chain_islands) >= 2 or covered_split_by_void:
                        rep_id, gap_pt = void_joints[0] if void_joints else (prim_meta[chain_idxs[0]]["id"], prim_meta[chain_idxs[0]]["end"])
                        ref_ly = prim_meta[chain_idxs[0]]["refLayer"]
                        ground_split_crossings.append(
                            {
                                "code": "GROUND_SPLIT_CROSSING",
                                "net": net,
                                "layer": ly,
                                "referenceLayer": ref_ly,
                                "trackId": rep_id,
                                "coordsMm": {"xMm": _r4(gap_pt[0]), "yMm": _r4(gap_pt[1])},
                                "message": (
                                    f"Connected signal chain ({rep_id}) on net '{net}' ({ly}) crosses a reference GND "
                                    f"plane split on '{ref_ly}' near ({gap_pt[0]:.2f}, {gap_pt[1]:.2f}) mm"
                                ),
                            }
                        )

    return {
        "groundSplitAuditVerified": True,
        "slotCrossings": slot_crossings,
        "groundSplitCrossings": ground_split_crossings,
    }


class _LayerNetGraph:
    """
    Per-net multi-layer copper graph.
    Nodes are (layer, xMm, yMm) clustered strictly within the SAME layer.
    """

    def __init__(self, net: str, tol_mm: float = DEFAULT_CONNECT_TOL_MM) -> None:
        self.net = net
        self.tol = tol_mm
        self.nodes: List[Dict[str, Any]] = []
        self.nodes_by_layer: Dict[str, List[int]] = {}
        self.adj: Dict[int, List[Dict[str, Any]]] = {}
        self.copper_edges: List[Dict[str, Any]] = []
        self.via_edges: List[Dict[str, Any]] = []
        self._seen_copper_keys: Set[Tuple[Any, ...]] = set()
        self._seen_bridge_keys: Set[Tuple[Any, ...]] = set()

    def get_or_add_node(self, layer: str, x: float, y: float) -> int:
        bucket = self.nodes_by_layer.setdefault(layer, [])
        best_id = -1
        best_d = self.tol + 1e-9
        for nid in bucket:
            nd = self.nodes[nid]
            d = math.hypot(nd["xMm"] - x, nd["yMm"] - y)
            if d <= self.tol and d < best_d:
                best_d = d
                best_id = nid
        if best_id >= 0:
            return best_id
        nid = len(self.nodes)
        self.nodes.append({"id": nid, "layer": layer, "xMm": _r4(x), "yMm": _r4(y)})
        bucket.append(nid)
        self.adj[nid] = []
        return nid

    def add_copper_edge(
        self,
        u: int,
        v: int,
        length_mm: float,
        kind: str,
        layer: str,
        dir_uv: Tuple[float, float],
        dir_vu: Tuple[float, float],
        prim_id: str = "",
        arc_mid_xy: Optional[Tuple[float, float]] = None,
    ) -> None:
        if u == v or length_mm <= 1e-6:
            return
        a, b = (u, v) if u < v else (v, u)
        # Straight tracks dedup purely on endpoints (handles sub-tolerance jitter overlap);
        # arcs include quantized midpoint so opposing semicircles NEVER collide!
        if kind == "arc" and arc_mid_xy is not None:
            dedup_key: Tuple[Any, ...] = ("arc", layer, a, b, round(arc_mid_xy[0], 2), round(arc_mid_xy[1], 2))
        else:
            dedup_key = (kind, layer, a, b)
        if dedup_key in self._seen_copper_keys:
            return
        self._seen_copper_keys.add(dedup_key)

        edge_idx = len(self.copper_edges)
        rec = {
            "id": edge_idx,
            "u": u,
            "v": v,
            "lengthMm": length_mm,
            "kind": kind,
            "layer": layer,
            "primId": prim_id,
        }
        self.copper_edges.append(rec)
        self.adj[u].append({
            "to": v, "lengthMm": length_mm, "kind": kind, "layer": layer,
            "dirOut": dir_uv, "dirIn": (-dir_vu[0], -dir_vu[1]), "verticalViaMm": 0.0, "edgeId": edge_idx,
        })
        self.adj[v].append({
            "to": u, "lengthMm": length_mm, "kind": kind, "layer": layer,
            "dirOut": dir_vu, "dirIn": (-dir_uv[0], -dir_uv[1]), "verticalViaMm": 0.0, "edgeId": edge_idx,
        })

    def add_layer_bridge(
        self,
        u: int,
        v: int,
        kind: str,
        vertical_mm: Optional[float],
        prim_id: str = "",
        bridge_length_mm: float = 0.0,
    ) -> None:
        if u == v:
            return
        a, b = (u, v) if u < v else (v, u)
        bkey = (kind, a, b)
        if bkey in self._seen_bridge_keys:
            return
        self._seen_bridge_keys.add(bkey)

        rec = {
            "u": u,
            "v": v,
            "kind": kind,
            "verticalViaMm": vertical_mm,
            "primId": prim_id,
        }
        if kind == "via":
            self.via_edges.append(rec)
        blen = max(0.0, float(bridge_length_mm))
        self.adj[u].append({"to": v, "lengthMm": blen, "kind": kind, "layer": None, "dirOut": None, "dirIn": None, "verticalViaMm": vertical_mm, "edgeId": -1})
        self.adj[v].append({"to": u, "lengthMm": blen, "kind": kind, "layer": None, "dirOut": None, "dirIn": None, "verticalViaMm": vertical_mm, "edgeId": -1})

    def copper_degree(self, nid: int) -> int:
        return sum(1 for e in self.adj.get(nid, []) if e["kind"] in ("track", "arc"))

    def total_planar_copper_mm(self) -> float:
        return _r4(sum(e["lengthMm"] for e in self.copper_edges))

    def branch_count(self) -> int:
        return sum(1 for nid in range(len(self.nodes)) if self.copper_degree(nid) >= 3)

    def bend_count(self) -> int:
        bends = 0
        for nid in range(len(self.nodes)):
            ce = [e for e in self.adj.get(nid, []) if e["kind"] in ("track", "arc") and e["dirOut"] is not None]
            if len(ce) == 2:
                d1 = ce[0]["dirOut"]
                d2 = ce[1]["dirOut"]
                dot = max(-1.0, min(1.0, d1[0] * d2[0] + d1[1] * d2[1]))
                turn_angle_deg = abs(180.0 - math.degrees(math.acos(dot)))
                if turn_angle_deg > BEND_MIN_ANGLE_DEG:
                    bends += 1
        return bends

    def connected_component_map(self) -> Dict[int, int]:
        comp: Dict[int, int] = {}
        cid = 0
        for start in range(len(self.nodes)):
            if start in comp:
                continue
            stack = [start]
            comp[start] = cid
            while stack:
                cur = stack.pop()
                for e in self.adj.get(cur, []):
                    nxt = e["to"]
                    if nxt not in comp:
                        comp[nxt] = cid
                        stack.append(nxt)
            cid += 1
        return comp

    def shortest_path(
        self, start_nodes: Sequence[int], goal_nodes: Sequence[int], vertical_supported: bool
    ) -> Optional[Dict[str, Any]]:
        goals = set(goal_nodes)
        if not start_nodes or not goals:
            return None
        # Priority tuple: (planar_dist, via_count, pad_touch_count, node_id)
        # Preferring real copper edges over equal-length pad_touch bridges preserves exact pathBendCount!
        pq: List[Tuple[float, int, int, int]] = []
        best: Dict[int, Tuple[float, int, int]] = {}
        parent: Dict[int, Tuple[int, Dict[str, Any]]] = {}

        for s in start_nodes:
            best[s] = (0.0, 0, 0)
            heapq.heappush(pq, (0.0, 0, 0, s))

        found_goal: Optional[int] = None
        while pq:
            d, vc, ptc, u = heapq.heappop(pq)
            if (d, vc, ptc) > best.get(u, (float("inf"), 10**9, 10**9)):
                continue
            if u in goals:
                found_goal = u
                break
            for e in self.adj.get(u, []):
                v = e["to"]
                nd = round(d + e["lengthMm"], 9)
                nvc = vc + (1 if e["kind"] == "via" else 0)
                nptc = ptc + (1 if e["kind"] == "pad_touch" else 0)
                if (nd, nvc, nptc) < best.get(v, (float("inf"), 10**9, 10**9)):
                    best[v] = (nd, nvc, nptc)
                    parent[v] = (u, e)
                    heapq.heappush(pq, (nd, nvc, nptc, v))

        if found_goal is None:
            return None

        edges_rev: List[Tuple[int, int, Dict[str, Any]]] = []
        cur = found_goal
        while cur in parent:
            prev, e = parent[cur]
            edges_rev.append((prev, cur, e))
            cur = prev
        edges = list(reversed(edges_rev))

        planar_mm = best[found_goal][0]
        via_cnt = best[found_goal][1]
        layers_seq: List[str] = []
        branch_nodes_touched = 0
        bends = 0
        vert_total = 0.0
        vert_valid = vertical_supported

        prev_copper_in_dir: Optional[Tuple[float, float]] = None
        visited_nodes: List[int] = [cur] + [v for _, v, _ in edges]
        for nid in visited_nodes:
            ly = self.nodes[nid]["layer"]
            if not layers_seq or layers_seq[-1] != ly:
                layers_seq.append(ly)
            if self.copper_degree(nid) >= 3:
                branch_nodes_touched += 1

        for u, v, e in edges:
            if e["kind"] in ("via", "pad_barrel", "pad_touch"):
                if e["kind"] == "via" and vert_valid:
                    if e["verticalViaMm"] is None:
                        vert_valid = False
                    else:
                        vert_total += float(e["verticalViaMm"])
                prev_copper_in_dir = None
            elif e["kind"] in ("track", "arc") and e["dirOut"] is not None:
                dir_out = e["dirOut"]
                if prev_copper_in_dir is not None:
                    dot = max(-1.0, min(1.0, prev_copper_in_dir[0] * dir_out[0] + prev_copper_in_dir[1] * dir_out[1]))
                    ang_deg = math.degrees(math.acos(dot))
                    if ang_deg > BEND_MIN_ANGLE_DEG:
                        bends += 1
                prev_copper_in_dir = e.get("dirIn") or dir_out

        return {
            "shortestConnectedPathMm": _r4(planar_mm),
            "pathViaCount": via_cnt,
            "pathBendCount": bends,
            "pathBranchNodes": branch_nodes_touched,
            "pathLayers": layers_seq,
            "verticalViaMm": _r4(vert_total) if vert_valid else None,
        }


def _build_net_graph(
    net: str,
    pads: List[Dict[str, Any]],
    tracks: List[Dict[str, Any]],
    arcs: List[Dict[str, Any]],
    vias: List[Dict[str, Any]],
    stackup: Optional[Dict[str, Any]],
    vertical_supported: bool,
    tol_mm: float,
) -> Tuple[_LayerNetGraph, Dict[str, List[int]], List[Dict[str, Any]]]:
    """Build per-layer split connectivity graph for one net."""
    g = _LayerNetGraph(net, tol_mm=tol_mm)
    pad_node_map: Dict[str, List[int]] = {}
    seed_pts_by_layer: Dict[str, List[Tuple[float, float]]] = {}

    for p in pads:
        if p["xMm"] is None or p["yMm"] is None:
            continue
        p_nodes: List[int] = []
        for ly in p["layers"]:
            nid = g.get_or_add_node(ly, p["xMm"], p["yMm"])
            p_nodes.append(nid)
            seed_pts_by_layer.setdefault(ly, []).append((p["xMm"], p["yMm"]))
        for i in range(len(p_nodes)):
            for j in range(i + 1, len(p_nodes)):
                g.add_layer_bridge(p_nodes[i], p_nodes[j], kind="pad_barrel", vertical_mm=None, prim_id=p["uid"])
        pad_node_map[p["uid"]] = p_nodes

    def _node_for_pt_on_layer(ly: str, px: float, py: float) -> int:
        nid = g.get_or_add_node(ly, px, py)
        for p in pads:
            if ly in p["layers"] and p["xMm"] is not None and p["yMm"] is not None:
                if _point_in_pad((px, py), p, tol_mm):
                    pnid = g.get_or_add_node(ly, p["xMm"], p["yMm"])
                    if pnid != nid:
                        # True Euclidean bridge distance prevents teleportation (<1.0x detour) while keeping totalPlanarCopperMm exact!
                        d_pad = _dist((px, py), (p["xMm"], p["yMm"]))
                        g.add_layer_bridge(nid, pnid, kind="pad_touch", vertical_mm=None, prim_id=p["uid"], bridge_length_mm=d_pad)
        return nid

    via_coords: List[Tuple[float, float, Set[str]]] = []
    for vi in vias:
        vx, vy = vi["xMm"], vi["yMm"]
        v_layers = sorted(set(vi.get("layers") or [vi["startLayer"], vi["endLayer"]]))
        via_coords.append((vx, vy, set(v_layers)))
        v_nodes = []
        for ly in v_layers:
            nid = _node_for_pt_on_layer(ly, vx, vy)
            v_nodes.append((ly, nid))
            seed_pts_by_layer.setdefault(ly, []).append((vx, vy))
        vert_mm = _via_vertical_length_mm(vi, stackup, vertical_supported)
        for i in range(len(v_nodes)):
            for j in range(i + 1, len(v_nodes)):
                g.add_layer_bridge(v_nodes[i][1], v_nodes[j][1], kind="via", vertical_mm=vert_mm, prim_id=vi["id"])

    tracks_by_layer: Dict[str, List[Dict[str, Any]]] = {}
    for tr in tracks:
        ly = tr["layer"]
        tracks_by_layer.setdefault(ly, []).append(tr)
        seed_pts_by_layer.setdefault(ly, []).append((tr["x1Mm"], tr["y1Mm"]))
        seed_pts_by_layer.setdefault(ly, []).append((tr["x2Mm"], tr["y2Mm"]))

    arcs_by_layer: Dict[str, List[Dict[str, Any]]] = {}
    for ar in arcs:
        ly = ar["layer"]
        arcs_by_layer.setdefault(ly, []).append(ar)
        seed_pts_by_layer.setdefault(ly, []).append((ar["startMm"]["xMm"], ar["startMm"]["yMm"]))
        seed_pts_by_layer.setdefault(ly, []).append((ar["endMm"]["xMm"], ar["endMm"]["yMm"]))

    # Detect cross-layer track crossings with NO matching via
    cross_layer_crossings: List[Dict[str, Any]] = []
    layer_list = sorted(tracks_by_layer.keys())
    for i in range(len(layer_list)):
        for j in range(i + 1, len(layer_list)):
            la, lb = layer_list[i], layer_list[j]
            for ta in tracks_by_layer[la]:
                a1, a2 = (ta["x1Mm"], ta["y1Mm"]), (ta["x2Mm"], ta["y2Mm"])
                for tb in tracks_by_layer[lb]:
                    b1, b2 = (tb["x1Mm"], tb["y1Mm"]), (tb["x2Mm"], tb["y2Mm"])
                    hit = _segment_intersection(a1, a2, b1, b2, tol_mm)
                    if hit is not None:
                        ix, iy, _, _ = hit
                        has_via = any(
                            _dist((ix, iy), (vx, vy)) <= max(tol_mm * 5.0, 0.25) and {la, lb}.issubset(vls)
                            for vx, vy, vls in via_coords
                        )
                        if not has_via:
                            cross_layer_crossings.append(
                                {
                                    "code": "CROSS_LAYER_CROSSING_NO_VIA",
                                    "net": net,
                                    "layers": [la, lb],
                                    "trackIds": [ta["id"], tb["id"]],
                                    "coordsMm": {"xMm": _r4(ix), "yMm": _r4(iy)},
                                    "message": (
                                        f"Net '{net}' tracks {ta['id']} ({la}) and {tb['id']} ({lb}) "
                                        f"cross in projection at ({ix:.2f}, {iy:.2f}) mm with no via — NOT connected"
                                    ),
                                }
                            )

    # Split same-layer tracks at all real same-layer junctions (T-junctions, crossings, pads, vias)
    for ly, tr_list in sorted(tracks_by_layer.items()):
        split_ts: List[List[float]] = [[0.0, 1.0] for _ in tr_list]
        seeds = seed_pts_by_layer.get(ly, [])

        for i in range(len(tr_list)):
            a1 = (tr_list[i]["x1Mm"], tr_list[i]["y1Mm"])
            a2 = (tr_list[i]["x2Mm"], tr_list[i]["y2Mm"])
            for j in range(i + 1, len(tr_list)):
                b1 = (tr_list[j]["x1Mm"], tr_list[j]["y1Mm"])
                b2 = (tr_list[j]["x2Mm"], tr_list[j]["y2Mm"])
                hit = _segment_intersection(a1, a2, b1, b2, tol_mm)
                if hit is not None:
                    _, _, ti, tj = hit
                    split_ts[i].append(ti)
                    split_ts[j].append(tj)

        for i, tr in enumerate(tr_list):
            x1, y1, x2, y2 = tr["x1Mm"], tr["y1Mm"], tr["x2Mm"], tr["y2Mm"]
            for sx, sy in seeds:
                d, t_param, _ = _point_to_segment(sx, sy, x1, y1, x2, y2)
                if d <= tol_mm:
                    split_ts[i].append(t_param)
            for p in pads:
                if ly not in p["layers"] or p["xMm"] is None or p["yMm"] is None:
                    continue
                d, t_param, proj = _point_to_segment(p["xMm"], p["yMm"], x1, y1, x2, y2)
                if d <= tol_mm or _point_in_pad(proj, p, tol_mm):
                    split_ts[i].append(t_param)

        for i, tr in enumerate(tr_list):
            x1, y1, x2, y2 = tr["x1Mm"], tr["y1Mm"], tr["x2Mm"], tr["y2Mm"]
            seg_len = math.hypot(x2 - x1, y2 - y1)
            if seg_len <= 1e-6:
                continue
            ux, uy = (x2 - x1) / seg_len, (y2 - y1) / seg_len
            t_sorted = sorted(split_ts[i])
            t_dedup = [t_sorted[0]]
            for tv in t_sorted[1:]:
                if (tv - t_dedup[-1]) * seg_len > tol_mm * 0.5:
                    t_dedup.append(tv)
            if t_dedup[-1] < 1.0 - 1e-9:
                t_dedup[-1] = 1.0

            for k in range(len(t_dedup) - 1):
                ta, tb = t_dedup[k], t_dedup[k + 1]
                ax, ay = x1 + ta * (x2 - x1), y1 + ta * (y2 - y1)
                bx, by = x1 + tb * (x2 - x1), y1 + tb * (y2 - y1)
                sub_len = math.hypot(bx - ax, by - ay)
                if sub_len <= 1e-6:
                    continue
                nu = _node_for_pt_on_layer(ly, ax, ay)
                nv = _node_for_pt_on_layer(ly, bx, by)
                g.add_copper_edge(
                    nu, nv, sub_len, kind="track", layer=ly, dir_uv=(ux, uy), dir_vu=(-ux, -uy), prim_id=tr["id"]
                )

    # Materialize same-layer arcs (splitting at interior seeds & connecting off-center pad touches!)
    for ly, ar_list in sorted(arcs_by_layer.items()):
        seeds = seed_pts_by_layer.get(ly, [])
        for ar in ar_list:
            us = [0.0, 1.0]
            for sx, sy in seeds:
                u = _angle_on_arc(sx, sy, ar, tol_mm)
                if u is not None:
                    us.append(u)
            us.sort()
            arc_total_len = ar["radiusMm"] * abs(math.radians(ar["sweepDeg"]))
            if arc_total_len <= 1e-6:
                continue
            u_dedup = [us[0]]
            for uv in us[1:]:
                if (uv - u_dedup[-1]) * arc_total_len > tol_mm * 0.5:
                    u_dedup.append(uv)
            if u_dedup[-1] < 1.0 - 1e-9:
                u_dedup[-1] = 1.0

            cx, cy, rad = ar["cxMm"], ar["cyMm"], ar["radiusMm"]
            a0, sweep = ar["startAngleDeg"], ar["sweepDeg"]
            sgn = 1.0 if sweep >= 0 else -1.0
            for k in range(len(u_dedup) - 1):
                ua, ub = u_dedup[k], u_dedup[k + 1]
                ang_a = math.radians(a0 + ua * sweep)
                ang_b = math.radians(a0 + ub * sweep)
                ang_mid = math.radians(a0 + 0.5 * (ua + ub) * sweep)
                ax, ay = cx + rad * math.cos(ang_a), cy + rad * math.sin(ang_a)
                bx, by = cx + rad * math.cos(ang_b), cy + rad * math.sin(ang_b)
                mx, my = cx + rad * math.cos(ang_mid), cy + rad * math.sin(ang_mid)
                sub_len = rad * abs(math.radians((ub - ua) * sweep))
                if sub_len <= 1e-6:
                    continue
                dir_uv = (-sgn * math.sin(ang_a), sgn * math.cos(ang_a))
                dir_vu = (sgn * math.sin(ang_b), -sgn * math.cos(ang_b))
                nu = _node_for_pt_on_layer(ly, ax, ay)
                nv = _node_for_pt_on_layer(ly, bx, by)
                g.add_copper_edge(
                    nu, nv, sub_len, kind="arc", layer=ly, dir_uv=dir_uv, dir_vu=dir_vu, prim_id=ar["id"], arc_mid_xy=(mx, my)
                )

    return g, pad_node_map, cross_layer_crossings


def _check_plane_connectivity(
    net: str,
    pads: List[Dict[str, Any]],
    vias: List[Dict[str, Any]],
    filled_copper: Sequence[Dict[str, Any]],
    g: _LayerNetGraph,
    pad_node_map: Dict[str, List[int]],
) -> Dict[str, int]:
    """Union-find over explicit copper graph + filledCopper polygons (symmetric overlap!)."""
    net_fills = [
        (fc["layer"], _polygon_from_region(fc))
        for fc in filled_copper
        if fc.get("net") == net and len(_polygon_from_region(fc)) >= 3
    ]
    comp_map = g.connected_component_map()
    if not net_fills:
        return {
            p["uid"]: comp_map.get(pad_node_map[p["uid"]][0], -idx - 1)
            for idx, p in enumerate(pads)
            if p["uid"] in pad_node_map and pad_node_map[p["uid"]]
        }

    parent: Dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for nid, nd in enumerate(g.nodes):
        ck = f"c:{comp_map[nid]}"
        parent.setdefault(ck, ck)
        pt = (nd["xMm"], nd["yMm"])
        for fidx, (fly, poly) in enumerate(net_fills):
            if fly == nd["layer"] and _point_in_polygon(pt, poly, tol=0.05):
                fk = f"f:{fidx}"
                parent.setdefault(fk, fk)
                union(ck, fk)

    for i in range(len(net_fills)):
        li, pi = net_fills[i]
        for j in range(i + 1, len(net_fills)):
            lj, pj = net_fills[j]
            if li != lj:
                continue
            if _polygons_overlap(pi, pj, tol=0.05):
                fk_i, fk_j = f"f:{i}", f"f:{j}"
                parent.setdefault(fk_i, fk_i)
                parent.setdefault(fk_j, fk_j)
                union(fk_i, fk_j)

    res: Dict[str, int] = {}
    root_ids: Dict[str, int] = {}
    for p in pads:
        nids = pad_node_map.get(p["uid"]) or []
        if not nids:
            continue
        r = find(f"c:{comp_map[nids[0]]}")
        if r not in root_ids:
            root_ids[r] = len(root_ids)
        res[p["uid"]] = root_ids[r]
    return res


def analyze_traces(
    snapshot_or_path: Any,
    nets_filter: Optional[Sequence[str]] = None,
    pairs: Optional[Sequence[Tuple[str, str]]] = None,
    constraints_data: Optional[Dict[str, Any]] = None,
    detour_threshold: float = DEFAULT_DETOUR_WARN_RATIO,
    tol_mm: float = DEFAULT_CONNECT_TOL_MM,
) -> Dict[str, Any]:
    """
    Analyze per-net copper connectivity, planar length, detour ratio, vias, bends,
    branches, shared power trunks, slot detours, ground-split crossings, and open nets.
    """
    if not math.isfinite(detour_threshold) or detour_threshold <= 0:
        raise ValueError(f"detour_threshold must be finite and > 0 (got {detour_threshold})")
    if not math.isfinite(tol_mm) or tol_mm < 0:
        raise ValueError(f"tol_mm must be finite and >= 0 (got {tol_mm})")

    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    comp = snap["completeness"]
    supports = comp["supportsAnalysis"]
    trace_supported = bool(supports.get("traceAudit"))
    vertical_supported = bool(supports.get("verticalViaLength"))

    if not trace_supported:
        return {
            "ok": False,
            "verified": False,
            "reason": "MISSING_OR_INCOMPLETE_TRACE_GEOMETRY",
            "missingSections": comp.get("missingSections", []),
            "missingCopperLayers": comp.get("missingCopperLayers", []),
            "incompleteIssues": comp.get("incompleteIssues", []),
            "contentDigest": snap["contentDigest"],
            "summary": {
                "analyzedNetCount": 0,
                "analyzedPairCount": 0,
                "openNetCount": 0,
                "planeConnectedNetCount": 0,
                "flaggedDetourCount": 0,
                "crossLayerNoViaCount": 0,
                "slotCrossingCount": 0,
                "groundSplitCrossingCount": 0,
                "clearedNetAnomalyCount": 0,
                "groundSplitAuditVerified": False,
                "verticalViaLengthVerified": vertical_supported,
            },
            "nets": {},
            "pairs": [],
            "slotCrossings": [],
            "groundSplitCrossings": [],
            "anomalies": [
                {
                    "code": "TRACE_AUDIT_UNVERIFIED",
                    "net": None,
                    "endpoints": None,
                    "layer": None,
                    "coordsMm": None,
                    "message": (
                        "Cannot verify trace connectivity: snapshot is missing required geometry sections, "
                        "copper layers, or has pagination count mismatches"
                    ),
                }
            ],
        }

    pads_by_net, pads_by_ref = _build_pad_catalog(snap)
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

    filled_copper = snap.get("filledCopper") or []
    slots_polys = [(sl["id"], _polygon_from_region(sl)) for sl in (snap.get("slots") or []) if len(_polygon_from_region(sl)) >= 3]
    keepout_polys = [(ko["id"], _polygon_from_region(ko)) for ko in (snap.get("keepouts") or []) if len(_polygon_from_region(ko)) >= 3]
    obstacle_polys = slots_polys + keepout_polys

    c_pairs, lm_nets, lm_pairs, strict_pairs = _extract_constraint_annotations(constraints_data)

    all_net_names = sorted(set(pads_by_net.keys()) | set(tracks_by_net.keys()) | set(arcs_by_net.keys()) | set(vias_by_net.keys()))
    if nets_filter:
        fset = {str(n).strip() for n in nets_filter if str(n).strip()}
        all_net_names = [n for n in all_net_names if n in fset]

    explicit_pairs_by_net: Dict[str, List[Tuple[str, str]]] = {}
    all_req_pairs: List[Tuple[str, str, Optional[str]]] = [(a, b, None) for (a, b) in (pairs or [])] + c_pairs
    for a_ref, b_ref, net_hint in all_req_pairs:
        cand_a = pads_by_ref.get(a_ref) or []
        cand_b = pads_by_ref.get(b_ref) or []
        resolved_net = net_hint
        if not resolved_net:
            nets_a = {p["net"] for p in cand_a if p["net"]}
            nets_b = {p["net"] for p in cand_b if p["net"]}
            common = sorted(nets_a & nets_b)
            if common:
                resolved_net = common[0]
        if resolved_net:
            explicit_pairs_by_net.setdefault(resolved_net, []).append((a_ref, b_ref))

    plane_check = _check_reference_plane_splits(snap, tracks_by_net, arcs_by_net, slots_polys)
    anomalies: List[Dict[str, Any]] = []
    anomalies.extend(plane_check["slotCrossings"])
    anomalies.extend(plane_check["groundSplitCrossings"])

    # Detect cleared / corrupted netlist declarations vs pad nets (respecting netsHasPinLists!)
    cleared_net_anomalies: List[Dict[str, Any]] = []
    nets_has_pin_lists = bool(comp.get("netsHasPinLists", True))
    if isinstance(snap.get("nets"), dict):
        if len(snap["nets"]) == 0 and len(snap.get("components") or []) >= 2:
            cleared_net_anomalies.append(
                {
                    "code": "EMPTY_NETS_MAP",
                    "net": None,
                    "endpoints": None,
                    "layer": None,
                    "coordsMm": None,
                    "message": "Snapshot declares 0 nets despite having >= 2 components (possible cleared nets)",
                }
            )
        for decl_net, decl_pins in sorted(snap["nets"].items()):
            if not decl_net:
                continue
            # Anti-gaming: even under list-format nets (netsHasPinLists=False), a declared net with 0 pads MUST fail!
            if len(pads_by_net.get(decl_net, [])) == 0:
                cleared_net_anomalies.append(
                    {
                        "code": "DECLARED_NET_NO_PADS",
                        "net": decl_net,
                        "endpoints": list(decl_pins[:2]) if decl_pins else None,
                        "layer": None,
                        "coordsMm": None,
                        "message": f"Declared net '{decl_net}' has 0 pads carrying it in snapshot (possible cleared pad nets)",
                    }
                )
            if nets_has_pin_lists:
                pad_uids_on_net = {p["ref"] for p in pads_by_net.get(decl_net, [])} | {p["uid"] for p in pads_by_net.get(decl_net, [])}
                for pin_ref in decl_pins:
                    if pin_ref not in pad_uids_on_net:
                        cleared_net_anomalies.append(
                            {
                                "code": "DECLARED_NET_PIN_CLEARED",
                                "net": decl_net,
                                "endpoints": [pin_ref],
                                "layer": None,
                                "coordsMm": None,
                                "message": f"Net '{decl_net}' declares pin '{pin_ref}' in nets map, but pad has no matching net assignment",
                            }
                        )
                if len(decl_pins) == 0 and len(pads_by_net.get(decl_net, [])) >= 2:
                    cleared_net_anomalies.append(
                        {
                            "code": "CLEARED_NET_PIN_LIST",
                            "net": decl_net,
                            "endpoints": [p["uid"] for p in pads_by_net[decl_net][:2]],
                            "layer": pads_by_net[decl_net][0]["layer"],
                            "coordsMm": {"xMm": pads_by_net[decl_net][0]["xMm"], "yMm": pads_by_net[decl_net][0]["yMm"]},
                            "message": f"Net '{decl_net}' has empty pin list in nets map despite {len(pads_by_net[decl_net])} pads carrying it",
                        }
                    )
    anomalies.extend(cleared_net_anomalies)

    nets_out: Dict[str, Any] = {}
    pairs_out: List[Dict[str, Any]] = []
    open_net_count = 0
    plane_connected_net_count = 0
    flagged_detour_count = 0

    for net in all_net_names:
        pads = sorted(
            pads_by_net.get(net, []),
            key=lambda p: (p["uid"], p["xMm"] if p["xMm"] is not None else 0.0, p["yMm"] if p["yMm"] is not None else 0.0),
        )
        trks = tracks_by_net.get(net, [])
        arcs = arcs_by_net.get(net, [])
        vias = vias_by_net.get(net, [])

        g, pad_node_map, cross_no_via = _build_net_graph(
            net, pads, trks, arcs, vias, snap.get("stackup"), vertical_supported, tol_mm
        )
        anomalies.extend(cross_no_via)

        comp_map = g.connected_component_map()
        pad_copper_comps = {
            comp_map[pad_node_map[p["uid"]][0]]
            for p in pads
            if p["uid"] in pad_node_map and pad_node_map[p["uid"]]
        }
        plane_comp_map = _check_plane_connectivity(net, pads, vias, filled_copper, g, pad_node_map)
        pad_plane_comps = set(plane_comp_map.values())

        copper_connected = len(pads) <= 1 or len(pad_copper_comps) == 1
        plane_assisted = (not copper_connected) and len(pads) >= 2 and len(pad_plane_comps) == 1
        is_open = len(pads) >= 2 and (not copper_connected) and (not plane_assisted)

        if len(pads) == 0:
            net_status = "no_pads"
        elif len(pads) == 1:
            net_status = "single_pad"
        elif copper_connected:
            net_status = "ok"
        elif plane_assisted:
            net_status = "plane_connected_no_exact_path"
            plane_connected_net_count += 1
        else:
            net_status = "open_net"
            open_net_count += 1
            first_p = pads[0]
            first_c = comp_map.get(pad_node_map[first_p["uid"]][0]) if pad_node_map.get(first_p["uid"]) else None
            unreached = [
                p for p in pads[1:]
                if not pad_node_map.get(p["uid"]) or comp_map.get(pad_node_map[p["uid"]][0]) != first_c
            ]
            target_p = unreached[0] if unreached else pads[-1]
            anomalies.append(
                {
                    "code": "OPEN_NET",
                    "net": net,
                    "endpoints": [first_p["uid"], target_p["uid"]],
                    "layer": target_p["layer"],
                    "coordsMm": {"xMm": target_p["xMm"], "yMm": target_p["yMm"]},
                    "message": (
                        f"Net '{net}' is open/unrouted: {len(pad_plane_comps)} disconnected pad island(s); "
                        f"e.g. {first_p['uid']} ({first_p['layer']}) -> {target_p['uid']} ({target_p['layer']}) at "
                        f"({target_p['xMm']}, {target_p['yMm']}) mm"
                    ),
                }
            )

        net_vert_mm: Optional[float] = None
        if vertical_supported:
            v_vals = [_via_vertical_length_mm(vi, snap.get("stackup"), True) for vi in vias]
            if all(v is not None for v in v_vals):
                net_vert_mm = _r4(sum(float(v) for v in v_vals))

        layers_used = sorted(
            {t["layer"] for t in trks}
            | {a["layer"] for a in arcs}
            | {ly for vi in vias for ly in vi.get("layers", [])}
            | {fc["layer"] for fc in filled_copper if fc.get("net") == net}
        )
        is_power_or_gnd = bool(POWER_NET_RX.match(net) or GND_NET_RX.match(net))

        nets_out[net] = {
            "net": net,
            "status": net_status,
            "isPowerOrGround": is_power_or_gnd,
            "padCount": len(pads),
            "padIds": [p["uid"] for p in pads],
            "totalPlanarCopperMm": g.total_planar_copper_mm(),
            "verticalViaMm": net_vert_mm,
            "verticalViaNote": None if vertical_supported else "stackup_thickness_unavailable",
            "trackSegmentCount": len(trks),
            "arcCount": len(arcs),
            "viaCount": len(vias),
            "branchCount": g.branch_count(),
            "bendCount": g.bend_count(),
            "layersUsed": layers_used,
            "connectedComponentCount": len(pad_copper_comps) if pads else 0,
            "copperOnlyConnected": copper_connected,
            "planeAssistedConnected": plane_assisted,
            "openNet": is_open,
            "crossLayerCrossingsWithoutVia": cross_no_via,
        }

        # Determine endpoint pairs to analyze for this net (100% deterministic even for duplicate pad numbers!)
        req_pairs: List[Tuple[Dict[str, Any], Dict[str, Any], str, str]] = []
        seen_pair_uids: Set[Tuple[str, str]] = set()

        def _add_pair(pa: Dict[str, Any], pb: Dict[str, Any], label_a: str, label_b: str) -> None:
            key = (pa["uid"], pb["uid"])
            if key in seen_pair_uids or pa["uid"] == pb["uid"]:
                return
            seen_pair_uids.add(key)
            req_pairs.append((pa, pb, label_a, label_b))

        for fa, fb in explicit_pairs_by_net.get(net, []):
            cands_a = sorted([p for p in (pads_by_ref.get(fa) or []) if p["net"] == net], key=lambda p: p["uid"])
            cands_b = sorted([p for p in (pads_by_ref.get(fb) or []) if p["net"] == net], key=lambda p: p["uid"])
            if cands_a and cands_b:
                # Deterministically choose shortest-connected (or nearest) candidate pair across multi-pad refs!
                best_choice = None
                best_rank = None
                for pa_c in cands_a:
                    for pb_c in cands_b:
                        if pa_c["uid"] == pb_c["uid"]:
                            continue
                        sp_c = g.shortest_path(pad_node_map.get(pa_c["uid"], []), pad_node_map.get(pb_c["uid"], []), vertical_supported)
                        d_c = _dist((pa_c["xMm"], pa_c["yMm"]), (pb_c["xMm"], pb_c["yMm"]))
                        rk = (0 if sp_c is not None else 1, sp_c["shortestConnectedPathMm"] if sp_c is not None else d_c, d_c, pa_c["uid"], pb_c["uid"])
                        if best_rank is None or rk < best_rank:
                            best_rank = rk
                            best_choice = (pa_c, pb_c)
                if best_choice is not None:
                    _add_pair(best_choice[0], best_choice[1], fa, fb)

        if len(pads) == 2:
            _add_pair(pads[0], pads[1], pads[0]["uid"], pads[1]["uid"])
        elif 3 <= len(pads) <= 6 and not GND_NET_RX.match(net) and not explicit_pairs_by_net.get(net):
            anchor = pads[0]
            for other in pads[1:]:
                _add_pair(anchor, other, anchor["uid"], other["uid"])

        for pa, pb, la, lb in req_pairs:
            ax, ay = pa["xMm"], pa["yMm"]
            bx, by = pb["xMm"], pb["yMm"]
            straight_mm = _r4(_dist((ax, ay), (bx, by)))
            sp = g.shortest_path(pad_node_map.get(pa["uid"], []), pad_node_map.get(pb["uid"], []), vertical_supported)

            exceptions: List[str] = []
            if straight_mm > 1e-6:
                for oid, poly in obstacle_polys:
                    if _segment_intersects_polygon((ax, ay), (bx, by), poly, tol=1e-4):
                        exceptions.append(f"slot_or_keepout_detour:{oid}")
                        break

            if net in lm_nets or (la, lb) in lm_pairs or (lb, la) in lm_pairs:
                exceptions.append("intentional_length_matching")

            pair_status = "ok"
            reason: Optional[str] = None
            shortest_mm: Optional[float] = None
            detour_ratio: Optional[float] = None
            p_vias: Optional[int] = None
            p_bends: Optional[int] = None
            p_branches: Optional[int] = None
            p_layers: List[str] = []
            p_vert: Optional[float] = None

            if sp is not None:
                shortest_mm = sp["shortestConnectedPathMm"]
                p_vias = sp["pathViaCount"]
                p_bends = sp["pathBendCount"]
                p_branches = sp["pathBranchNodes"]
                p_layers = sp["pathLayers"]
                p_vert = sp["verticalViaMm"]

                # Shared power trunk applies ONLY when a multi-pad power/GND path traverses a branch
                # AND is NOT an explicitly constrained local decoupling / routed-path pad pair!
                is_strict_local_pair = (pa["ref"], pb["ref"]) in strict_pairs or (la, lb) in strict_pairs
                if is_power_or_gnd and len(pads) >= 3 and (p_branches is not None and p_branches >= 1) and not is_strict_local_pair:
                    exceptions.append("shared_power_trunk")

                if straight_mm <= 1e-6:
                    pair_status = "zero_straight_distance"
                    reason = "ZERO_STRAIGHT_DISTANCE"
                    detour_ratio = None
                    anomalies.append(
                        {
                            "code": "ZERO_STRAIGHT_DISTANCE",
                            "net": net,
                            "endpoints": [pa["uid"], pb["uid"]],
                            "layer": pa["layer"],
                            "coordsMm": {"xMm": ax, "yMm": ay},
                            "message": f"Endpoints {pa['uid']} and {pb['uid']} on net '{net}' share identical XY ({ax}, {ay}) mm; detourRatio undefined",
                        }
                    )
                else:
                    detour_ratio = _r4(shortest_mm / straight_mm)
            else:
                if (
                    pa["uid"] in plane_comp_map
                    and pb["uid"] in plane_comp_map
                    and plane_comp_map[pa["uid"]] == plane_comp_map[pb["uid"]]
                ):
                    pair_status = "plane_connected_no_exact_path"
                    reason = "PLANE_CONNECTED_NO_EXACT_PATH"
                    anomalies.append(
                        {
                            "code": "PLANE_CONNECTED_NO_EXACT_PATH",
                            "net": net,
                            "endpoints": [pa["uid"], pb["uid"]],
                            "layer": pa["layer"],
                            "coordsMm": {"xMm": ax, "yMm": ay},
                            "message": (
                                f"Endpoints {pa['uid']} -> {pb['uid']} on net '{net}' connect through copper plane "
                                "fill without a deterministic single-track path"
                            ),
                        }
                    )
                else:
                    pair_status = "open_net"
                    reason = "OPEN_NET"
                    if not is_open:
                        anomalies.append(
                            {
                                "code": "OPEN_NET",
                                "net": net,
                                "endpoints": [pa["uid"], pb["uid"]],
                                "layer": pb["layer"],
                                "coordsMm": {"xMm": bx, "yMm": by},
                                "message": f"No connected copper path between {pa['uid']} and {pb['uid']} on net '{net}'",
                            }
                        )

            exceeds_detour = pair_status == "ok" and detour_ratio is not None and detour_ratio > detour_threshold
            flagged_detour = bool(exceeds_detour and not exceptions)
            detour_exempted = bool(exceptions)
            if flagged_detour:
                flagged_detour_count += 1
                anomalies.append(
                    {
                        "code": "EXCESSIVE_DETOUR",
                        "net": net,
                        "endpoints": [pa["uid"], pb["uid"]],
                        "layer": p_layers[0] if p_layers else pa["layer"],
                        "coordsMm": {"xMm": ax, "yMm": ay},
                        "detourRatio": detour_ratio,
                        "shortestConnectedPathMm": shortest_mm,
                        "straightLineMm": straight_mm,
                        "message": (
                            f"Net '{net}' {pa['uid']} -> {pb['uid']} detour ratio {detour_ratio}x "
                            f"({shortest_mm} mm vs {straight_mm} mm straight) exceeds {detour_threshold}x"
                        ),
                    }
                )

            pairs_out.append(
                {
                    "net": net,
                    "from": pa["uid"],
                    "to": pb["uid"],
                    "fromCoordsMm": {"xMm": ax, "yMm": ay},
                    "toCoordsMm": {"xMm": bx, "yMm": by},
                    "fromLayers": pa["layers"],
                    "toLayers": pb["layers"],
                    "status": pair_status,
                    "reason": reason,
                    "straightLineMm": straight_mm,
                    "shortestConnectedPathMm": shortest_mm,
                    "detourRatio": detour_ratio,
                    "pathViaCount": p_vias,
                    "pathBendCount": p_bends,
                    "pathBranchNodes": p_branches,
                    "pathLayers": p_layers,
                    "verticalViaMm": p_vert,
                    "exceptions": exceptions,
                    "flaggedDetour": flagged_detour,
                    "detourExempted": detour_exempted,
                }
            )

    summary = {
        "analyzedNetCount": len(nets_out),
        "analyzedPairCount": len(pairs_out),
        "openNetCount": open_net_count,
        "planeConnectedNetCount": plane_connected_net_count,
        "flaggedDetourCount": flagged_detour_count,
        "crossLayerNoViaCount": sum(len(v["crossLayerCrossingsWithoutVia"]) for v in nets_out.values()),
        "slotCrossingCount": len(plane_check["slotCrossings"]),
        "groundSplitCrossingCount": len(plane_check["groundSplitCrossings"]),
        "clearedNetAnomalyCount": len(cleared_net_anomalies),
        "groundSplitAuditVerified": plane_check["groundSplitAuditVerified"],
        "verticalViaLengthVerified": vertical_supported,
    }

    ok = open_net_count == 0 and len(plane_check["slotCrossings"]) == 0 and len(cleared_net_anomalies) == 0
    return {
        "ok": ok,
        "verified": True,
        "contentDigest": snap["contentDigest"],
        "detourThreshold": detour_threshold,
        "tolMm": tol_mm,
        "summary": summary,
        "nets": nets_out,
        "pairs": pairs_out,
        "slotCrossings": plane_check["slotCrossings"],
        "groundSplitCrossings": plane_check["groundSplitCrossings"],
        "anomalies": anomalies,
    }
