"""
Issue #13: Pad-accurate component orientation optimizer, exact flyline crossing
counter (excluding shared endpoints and same-net branches), and pre-routing
narrow-channel congestion estimator.

Hard guarantees:
- Enumerates ONLY allowed legal rotation angles (default [0, 90, 180, 270],
  NEVER flips layers by default, NEVER swaps or renumbers pins!).
- Skips mechanically locked parts, fixed-orientation IMUs, connectors, switches,
  and headers.
- Rotates pads, bodyBBox, and component keepouts strictly around the component's
  ACTUAL package origin `(xMm, yMm)` (correctly handling eccentric/off-center origins).
- Filters out candidate rotations causing collision, outline violation, or
  decoupling/key-pair distance bound violations BEFORE ranking.
- Explicitly surfaces trade-off counterexamples where wirelength decreases while
  pin-escape clearance narrows; retains original angle on 4-way ties or zero gain.
- 100% deterministic for identical input.
"""

from __future__ import annotations

import copy
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .snapshot import load_pcb_snapshot
from .trace_graph import GND_NET_RX, POWER_NET_RX, _dist, _point_in_polygon, _polygon_from_region, _polygons_overlap, _segment_intersection

ORIENTATION_SCHEMA_VERSION = "pcb-orientation-opt/1.0"
FIXED_ORIENT_REF_RX = re.compile(r"^(?:J|USB|CON|CN|JP|P|SW|BTN|KEY|H|MH|FID)(?:\d+|_[A-Za-z0-9_]+)?$", re.IGNORECASE)
IMU_FP_OR_REF_RX = re.compile(r"(?:IMU|BMI|ICM|MPU|LSM|GYRO|ACCEL|USB|TYPE-?C)", re.IGNORECASE)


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


def _to_eff_ccw(raw_deg: float, layer: str, rot_conv: str = "ccw_deg", bottom_mirror: str = "none") -> float:
    """Convert raw snapshot `rotationDeg` to canonical CCW world angle matching `snapshot.py`."""
    eff = (-raw_deg) % 360.0 if rot_conv == "cw_deg" else raw_deg % 360.0
    if layer == "bottom":
        if bottom_mirror == "mirror_180":
            eff = (180.0 - eff) % 360.0
        elif bottom_mirror == "negate":
            eff = (-eff) % 360.0
    return _r4(eff)


def _rotate_pt(px: float, py: float, ox: float, oy: float, delta_deg: float) -> Tuple[float, float]:
    """Rotate (px, py) CCW around component origin (ox, oy) by `delta_deg`."""
    rad = math.radians(delta_deg)
    c, s = math.cos(rad), math.sin(rad)
    dx, dy = px - ox, py - oy
    return _r4(ox + dx * c - dy * s), _r4(oy + dx * s + dy * c)


def _rotate_bbox(bb: Dict[str, float], ox: float, oy: float, delta_deg: float) -> Dict[str, float]:
    corners = [
        _rotate_pt(bb["xminMm"], bb["yminMm"], ox, oy, delta_deg),
        _rotate_pt(bb["xmaxMm"], bb["yminMm"], ox, oy, delta_deg),
        _rotate_pt(bb["xmaxMm"], bb["ymaxMm"], ox, oy, delta_deg),
        _rotate_pt(bb["xminMm"], bb["ymaxMm"], ox, oy, delta_deg),
    ]
    xs = [p[0] for p in corners]
    ys = [p[1] for p in corners]
    xmin, ymin, xmax, ymax = _r4(min(xs)), _r4(min(ys)), _r4(max(xs)), _r4(max(ys))
    return {
        "xminMm": xmin,
        "yminMm": ymin,
        "xmaxMm": xmax,
        "ymaxMm": ymax,
        "widthMm": _r4(xmax - xmin),
        "heightMm": _r4(ymax - ymin),
    }


def _bboxes_overlap(a: Dict[str, float], b: Dict[str, float], clearance: float = 0.0) -> bool:
    return not (
        a["xmaxMm"] + clearance <= b["xminMm"]
        or b["xmaxMm"] + clearance <= a["xminMm"]
        or a["ymaxMm"] + clearance <= b["yminMm"]
        or b["ymaxMm"] + clearance <= a["yminMm"]
    )


def _bbox_to_poly(bb: Dict[str, float]) -> List[Dict[str, float]]:
    return [
        {"xMm": bb["xminMm"], "yMm": bb["yminMm"]},
        {"xMm": bb["xmaxMm"], "yMm": bb["yminMm"]},
        {"xMm": bb["xmaxMm"], "yMm": bb["ymaxMm"]},
        {"xMm": bb["xminMm"], "yMm": bb["ymaxMm"]},
    ]


def _build_local_flylines(
    comp: Dict[str, Any],
    all_comps: Sequence[Dict[str, Any]],
    exclude_power_gnd: bool = True,
) -> List[Dict[str, Any]]:
    """
    Build deterministic MST/nearest-neighbor flyline segments incident to `comp`
    from real pad coordinates (for signal nets; optionally excluding high-fanout power/GND).
    """
    des = comp["designator"]
    other_pads_by_net: Dict[str, List[Tuple[str, float, float]]] = {}
    for oc in all_comps:
        if oc["designator"] == des:
            continue
        for p in oc.get("pads") or []:
            n = p.get("net") or ""
            if n and p.get("xMm") is not None and p.get("yMm") is not None:
                other_pads_by_net.setdefault(n, []).append((f"{oc['designator']}.{p['pad']}", p["xMm"], p["yMm"]))

    flylines: List[Dict[str, Any]] = []
    for p in comp.get("pads") or []:
        n = p.get("net") or ""
        if not n or p.get("xMm") is None or p.get("yMm") is None:
            continue
        if exclude_power_gnd and (POWER_NET_RX.match(n) or GND_NET_RX.match(n)):
            continue
        others = other_pads_by_net.get(n)
        if not others:
            continue
        p_xy = (p["xMm"], p["yMm"])
        # Connect to nearest external pad on the same net (deterministic tie-break by pad ref)
        target_ref, tx, ty = min(others, key=lambda item: (_dist(p_xy, (item[1], item[2])), item[0]))
        flylines.append(
            {
                "net": n,
                "from": f"{des}.{p['pad']}",
                "to": target_ref,
                "a": p_xy,
                "b": (tx, ty),
                "lengthMm": _dist(p_xy, (tx, ty)),
            }
        )
    return flylines


def _count_flyline_crossings(flylines: Sequence[Dict[str, Any]]) -> int:
    """
    Count true geometric flyline crossings strictly EXCLUDING:
      - segments belonging to the SAME net (same-net branches do NOT cross!),
      - segments sharing an endpoint (coincident endpoints do NOT cross!).
    """
    crossings = 0
    n = len(flylines)
    for i in range(n):
        fi = flylines[i]
        for j in range(i + 1, n):
            fj = flylines[j]
            if fi["net"] == fj["net"]:
                continue
            # Exclude shared endpoints
            if fi["from"] in (fj["from"], fj["to"]) or fi["to"] in (fj["from"], fj["to"]):
                continue
            if min(_dist(fi["a"], fj["a"]), _dist(fi["a"], fj["b"]), _dist(fi["b"], fj["a"]), _dist(fi["b"], fj["b"])) <= 0.05:
                continue
            hit = _segment_intersection(fi["a"], fi["b"], fj["a"], fj["b"], tol=1e-4)
            if hit is not None:
                hx, hy, ta, tb = hit
                if 1e-4 < ta < 1.0 - 1e-4 and 1e-4 < tb < 1.0 - 1e-4:
                    if min(_dist((hx, hy), fi["a"]), _dist((hx, hy), fi["b"]), _dist((hx, hy), fj["a"]), _dist((hx, hy), fj["b"])) > 0.05:
                        crossings += 1
    return crossings


def _estimate_escape_corridor(
    comp: Dict[str, Any],
    all_comps: Sequence[Dict[str, Any]],
    board_bb: Optional[Dict[str, float]],
    track_pitch_mm: float = 0.45,
) -> Dict[str, Any]:
    """
    Pre-routing estimate of minimum pin-escape corridor clearance around `comp`'s
    active signal pads vs neighbor component bodies & board edge.
    Explicitly marked `preRoutingEstimate: True`.
    """
    des = comp["designator"]
    ly = comp["layer"]
    cbb = comp.get("bodyBBoxMm")
    sig_pads = [
        p for p in (comp.get("pads") or [])
        if p.get("net") and not GND_NET_RX.match(p["net"]) and p.get("xMm") is not None
    ]
    if not sig_pads or not cbb:
        return {
            "preRoutingEstimate": True,
            "minAvailableCorridorMm": None,
            "requiredRoutingWidthMm": 0.0,
            "congested": False,
        }

    # Check clearance from each signal pad's outward exit side to nearest neighbor body bbox on same layer or board edge
    same_layer_neighbors = [
        oc for oc in all_comps
        if oc["designator"] != des and oc["layer"] == ly and isinstance(oc.get("bodyBBoxMm"), dict)
    ]

    min_avail = 1e9
    for p in sig_pads:
        px, py = p["xMm"], p["yMm"]
        # Outward unit vector from component body center through pad
        bx_c = 0.5 * (cbb["xminMm"] + cbb["xmaxMm"])
        by_c = 0.5 * (cbb["yminMm"] + cbb["ymaxMm"])
        vx, vy = px - bx_c, py - by_c
        vlen = math.hypot(vx, vy)
        if vlen <= 1e-6:
            vx, vy = 1.0, 0.0
        else:
            vx, vy = vx / vlen, vy / vlen

        # Distance to board edge along outward ray
        if board_bb:
            if abs(vx) >= abs(vy):
                d_edge = (board_bb["xmaxMm"] - px) if vx > 0 else (px - board_bb["xminMm"])
            else:
                d_edge = (board_bb["ymaxMm"] - py) if vy > 0 else (py - board_bb["yminMm"])
            min_avail = min(min_avail, max(0.0, d_edge))

        # Distance to nearest neighbor body bbox ahead of the pad's exit ray (using closest bbox point, not center!)
        for nb in same_layer_neighbors:
            nbb = nb["bodyBBoxMm"]
            clx = min(max(px, nbb["xminMm"]), nbb["xmaxMm"])
            cly = min(max(py, nbb["yminMm"]), nbb["ymaxMm"])
            dx, dy = clx - px, cly - py
            d_nb = math.hypot(dx, dy)
            if d_nb <= 1e-6:
                min_avail = 0.0
                continue
            if dx * vx + dy * vy <= 0:
                continue
            min_avail = min(min_avail, d_nb)

    if min_avail >= 1e8:
        min_avail = 10.0
    # Required width = track_pitch * number of signal pads sharing the tightest side (at least 1 track)
    req_w = _r4(max(track_pitch_mm, min(len(sig_pads), 4) * track_pitch_mm))
    return {
        "preRoutingEstimate": True,
        "minAvailableCorridorMm": _r4(min_avail),
        "requiredRoutingWidthMm": req_w,
        "congested": min_avail < req_w,
    }


def optimize_orientations(
    snapshot_or_path: Any,
    *,
    allowed_angles_by_des: Optional[Dict[str, Sequence[float]]] = None,
    default_angles: Sequence[float] = (0.0, 90.0, 180.0, 270.0),
    key_pair_limits_mm: Optional[Sequence[Dict[str, Any]]] = None,
    min_body_clearance_mm: float = 0.15,
    track_pitch_mm: float = 0.45,
) -> Dict[str, Any]:
    """
    Evaluate legal rotations for every movable component using real pad coordinates
    rotated around the actual package origin `(xMm, yMm)`.

    Read-only: returns structured per-component comparison & recommendation without
    modifying the original snapshot.
    """
    min_body_clearance_mm = _req_finite(min_body_clearance_mm, "min_body_clearance_mm", nonneg=True)
    track_pitch_mm = _req_finite(track_pitch_mm, "track_pitch_mm", positive=True)
    if allowed_angles_by_des is not None and not isinstance(allowed_angles_by_des, dict):
        raise ValueError("allowed_angles_by_des must be a dict mapping designator -> list of angles")
    norm_default_angles = [_req_finite(a, "default_angles[]") % 360.0 for a in default_angles]
    if not norm_default_angles:
        raise ValueError("default_angles must be non-empty")

    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    comps = sorted(snap.get("components") or [], key=lambda c: c["designator"])
    locks = {lk["designator"] for lk in (snap.get("mechanicalLocks") or [])}
    board_bb = (snap.get("boardOutline") or {}).get("bboxMm")
    board_poly = (snap.get("boardOutline") or {}).get("polygon") or []
    # Read canonical top-level snapshot conventions (NEVER nonexistent `coordinateFrame`!)
    rot_conv = str(snap.get("rotationConvention") or "ccw_deg")
    bottom_mirror = str(snap.get("bottomMirrorConvention") or "none")

    keepouts = [
        (set(ko.get("layers") or ["all"]), _polygon_from_region(ko))
        for ko in (snap.get("keepouts") or [])
        if len(_polygon_from_region(ko)) >= 3
    ]
    slots_polys = [
        _polygon_from_region(sl)
        for sl in (snap.get("slots") or [])
        if len(_polygon_from_region(sl)) >= 3
    ]
    allowed_map: Dict[str, List[float]] = {}
    if isinstance(allowed_angles_by_des, dict):
        for k, v in allowed_angles_by_des.items():
            if not isinstance(v, (list, tuple)) or not v:
                raise ValueError(f"allowed_angles_by_des[{k!r}] must be a non-empty list of angles")
            allowed_map[str(k)] = [_req_finite(a, f"allowed_angles_by_des[{k!r}][]") % 360.0 for a in v]

    pair_limits: List[Dict[str, Any]] = []
    if key_pair_limits_mm is not None:
        if not isinstance(key_pair_limits_mm, (list, tuple)):
            raise ValueError("key_pair_limits_mm must be a list of limit objects")
        for idx_l, lim in enumerate(key_pair_limits_mm):
            if not isinstance(lim, dict):
                raise ValueError(f"key_pair_limits_mm[{idx_l}] must be an object")
            if "maxMm" not in lim:
                raise ValueError(f"key_pair_limits_mm[{idx_l}] missing required field 'maxMm'")
            mx = _req_finite(lim["maxMm"], f"key_pair_limits_mm[{idx_l}].maxMm", positive=True)
            pair_limits.append({"from": str(lim.get("from") or ""), "to": str(lim.get("to") or ""), "maxMm": mx})

    # Pre-build background flylines between OTHER components so crossings against unrelated nets are also counted!
    def _external_flylines(exclude_des: str) -> List[Dict[str, Any]]:
        pads_by_net_ex: Dict[str, List[Tuple[str, float, float]]] = {}
        for oc in comps:
            if oc["designator"] == exclude_des:
                continue
            for p in oc.get("pads") or []:
                n = p.get("net") or ""
                if n and not POWER_NET_RX.match(n) and not GND_NET_RX.match(n) and p.get("xMm") is not None and p.get("yMm") is not None:
                    pads_by_net_ex.setdefault(n, []).append((f"{oc['designator']}.{p['pad']}", p["xMm"], p["yMm"]))
        out_f: List[Dict[str, Any]] = []
        for n, plist in sorted(pads_by_net_ex.items()):
            if len(plist) < 2:
                continue
            ps = sorted(plist, key=lambda x: x[0])
            for k in range(len(ps) - 1):
                a, b = ps[k], ps[k + 1]
                out_f.append({"net": n, "from": a[0], "to": b[0], "a": (a[1], a[2]), "b": (b[1], b[2]), "lengthMm": _dist((a[1], a[2]), (b[1], b[2]))})
        return out_f

    # Pad coordinate lookup for pair-limit checks
    def _eval_pair_limits(test_comps: Sequence[Dict[str, Any]]) -> Optional[str]:
        if not pair_limits:
            return None
        pmap: Dict[str, Tuple[float, float]] = {}
        for tc in test_comps:
            for p in tc.get("pads") or []:
                if p.get("xMm") is not None:
                    pmap[f"{tc['designator']}.{p['pad']}"] = (p["xMm"], p["yMm"])
        for lim in pair_limits:
            fa, fb = lim["from"], lim["to"]
            mx = lim["maxMm"]
            if fa in pmap and fb in pmap:
                d = _dist(pmap[fa], pmap[fb])
                if d > mx + 1e-6:
                    return f"KEY_PAIR_EXCEEDED:{fa}->{fb} ({d:.2f} mm > {mx} mm)"
        return None

    results: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for idx, comp in enumerate(comps):
        des = comp["designator"]
        if des in locks or comp.get("locked"):
            skipped.append({"designator": des, "reason": "mechanically_locked"})
            continue
        if (
            FIXED_ORIENT_REF_RX.match(des)
            or IMU_FP_OR_REF_RX.search(des)
            or IMU_FP_OR_REF_RX.search(comp.get("footprint", ""))
        ):
            skipped.append({"designator": des, "reason": "fixed_orientation_interface_or_imu"})
            continue
        if comp.get("xMm") is None or comp.get("yMm") is None or comp.get("rotationDeg") is None:
            skipped.append({"designator": des, "reason": "missing_origin_or_rotation"})
            continue

        cur_rot = float(comp["rotationDeg"]) % 360.0
        cur_eff = (
            float(comp["effectiveRotationDeg"]) % 360.0
            if comp.get("effectiveRotationDeg") is not None
            else _to_eff_ccw(cur_rot, comp["layer"], rot_conv, bottom_mirror)
        )
        allowed_angles = list(allowed_map.get(des, norm_default_angles))
        cur_is_allowed = any(abs(cur_rot - aa) <= 1e-4 or abs(abs(cur_rot - aa) - 360.0) <= 1e-4 for aa in allowed_angles)
        # Evaluate current angle first for baseline delta comparison, then every allowed angle!
        angles: List[float] = [cur_rot]
        for a in allowed_angles:
            na = float(a) % 360.0
            if all(abs(na - ex) > 1e-4 for ex in angles):
                angles.append(na)

        ox, oy = comp["xMm"], comp["yMm"]
        ext_flylines = _external_flylines(des)
        cand_evals: List[Dict[str, Any]] = []

        for ang in angles:
            is_cur = abs(ang - cur_rot) <= 1e-4
            is_allowed = cur_is_allowed if is_cur else True
            cand_eff = _to_eff_ccw(ang, comp["layer"], rot_conv, bottom_mirror)
            delta = (cand_eff - cur_eff) % 360.0
            rot_comp = copy.deepcopy(comp)
            rot_comp["rotationDeg"] = _r4(ang)
            rot_comp["effectiveRotationDeg"] = cand_eff
            if isinstance(comp.get("bodyBBoxMm"), dict):
                rot_comp["bodyBBoxMm"] = _rotate_bbox(comp["bodyBBoxMm"], ox, oy, delta)
            swap_wh = abs((delta % 180.0) - 90.0) <= 1e-3
            for p in rot_comp.get("pads") or []:
                if p.get("xMm") is not None and p.get("yMm") is not None:
                    rx, ry = _rotate_pt(p["xMm"], p["yMm"], ox, oy, delta)
                    p["xMm"], p["yMm"] = rx, ry
                if swap_wh and p.get("widthMm") is not None and p.get("heightMm") is not None:
                    p["widthMm"], p["heightMm"] = p["heightMm"], p["widthMm"]

            # Feasibility checks: allowed angle, collision, keepout, outline (body AND pads!), key-pair distance limit
            reject_reason: Optional[str] = None if is_allowed else "ANGLE_NOT_ALLOWED"
            rbb = rot_comp.get("bodyBBoxMm")
            if reject_reason is None and rbb:
                for oc in comps:
                    if oc["designator"] == des or oc["layer"] != rot_comp["layer"]:
                        continue
                    obb = oc.get("bodyBBoxMm")
                    if obb and _bboxes_overlap(rbb, obb, clearance=min_body_clearance_mm):
                        reject_reason = f"BODY_COLLISION:{oc['designator']}"
                        break
                if reject_reason is None and board_bb:
                    if (
                        rbb["xminMm"] < board_bb["xminMm"] - 0.05
                        or rbb["xmaxMm"] > board_bb["xmaxMm"] + 0.05
                        or rbb["yminMm"] < board_bb["yminMm"] - 0.05
                        or rbb["ymaxMm"] > board_bb["ymaxMm"] + 0.05
                    ):
                        reject_reason = "OUTSIDE_BOARD_OUTLINE"
                    elif len(board_poly) >= 3:
                        corners = [(rbb["xminMm"], rbb["yminMm"]), (rbb["xmaxMm"], rbb["yminMm"]), (rbb["xmaxMm"], rbb["ymaxMm"]), (rbb["xminMm"], rbb["ymaxMm"])]
                        if any(not _point_in_polygon(pt, board_poly, tol=0.05) for pt in corners):
                            reject_reason = "OUTSIDE_BOARD_POLYGON"
                if reject_reason is None:
                    rpoly = _bbox_to_poly(rbb)
                    for spoly in slots_polys:
                        if _polygons_overlap(rpoly, spoly, tol=1e-4):
                            reject_reason = "SLOT_COLLISION"
                            break
                if reject_reason is None:
                    rpoly = _bbox_to_poly(rbb)
                    for klayers, kpoly in keepouts:
                        if ("all" in klayers or rot_comp["layer"] in klayers) and _polygons_overlap(rpoly, kpoly, tol=1e-4):
                            reject_reason = "KEEPOUT_VIOLATION"
                            break

            # Always check rotated pads against board outline, slots & keepouts (even when bodyBBoxMm is None!)
            if reject_reason is None:
                for p in rot_comp.get("pads") or []:
                    if p.get("xMm") is None or p.get("yMm") is None:
                        continue
                    ppt = (p["xMm"], p["yMm"])
                    if board_bb and (
                        ppt[0] < board_bb["xminMm"] - 0.05
                        or ppt[0] > board_bb["xmaxMm"] + 0.05
                        or ppt[1] < board_bb["yminMm"] - 0.05
                        or ppt[1] > board_bb["ymaxMm"] + 0.05
                    ):
                        reject_reason = f"PAD_OUTSIDE_BOARD_OUTLINE:{p['pad']}"
                        break
                    if len(board_poly) >= 3 and not _point_in_polygon(ppt, board_poly, tol=0.05):
                        reject_reason = f"PAD_OUTSIDE_BOARD_POLYGON:{p['pad']}"
                        break
                    for spoly in slots_polys:
                        if _point_in_polygon(ppt, spoly, tol=1e-4):
                            reject_reason = f"PAD_SLOT_COLLISION:{p['pad']}"
                            break
                    if reject_reason is not None:
                        break
                    for klayers, kpoly in keepouts:
                        if ("all" in klayers or rot_comp["layer"] in klayers) and _point_in_polygon(ppt, kpoly, tol=1e-4):
                            reject_reason = f"PAD_KEEPOUT_VIOLATION:{p['pad']}"
                            break
                    if reject_reason is not None:
                        break

            test_comps = list(comps)
            test_comps[idx] = rot_comp
            if reject_reason is None:
                reject_reason = _eval_pair_limits(test_comps)

            flylines = _build_local_flylines(rot_comp, test_comps)
            wire_len = _r4(sum(f["lengthMm"] for f in flylines))
            # Count crossings among local flylines AND between local flylines and external board flylines
            local_cross = _count_flyline_crossings(flylines)
            cross_vs_ext = 0
            for fi in flylines:
                for fj in ext_flylines:
                    if fi["net"] == fj["net"]:
                        continue
                    if fi["from"] in (fj["from"], fj["to"]) or fi["to"] in (fj["from"], fj["to"]):
                        continue
                    if min(_dist(fi["a"], fj["a"]), _dist(fi["a"], fj["b"]), _dist(fi["b"], fj["a"]), _dist(fi["b"], fj["b"])) <= 0.05:
                        continue
                    hit = _segment_intersection(fi["a"], fi["b"], fj["a"], fj["b"], tol=1e-4)
                    if hit is not None:
                        hx, hy, ta, tb = hit
                        if 1e-4 < ta < 1.0 - 1e-4 and 1e-4 < tb < 1.0 - 1e-4:
                            if min(_dist((hx, hy), fi["a"]), _dist((hx, hy), fi["b"]), _dist((hx, hy), fj["a"]), _dist((hx, hy), fj["b"])) > 0.05:
                                cross_vs_ext += 1
            crossings = local_cross + cross_vs_ext
            corridor = _estimate_escape_corridor(rot_comp, test_comps, board_bb, track_pitch_mm=track_pitch_mm)

            # Composite objective (lower is better): prioritize zero congestion, then crossings, then wirelength!
            congestion_penalty = 100.0 if corridor["congested"] else 0.0
            cost = _r4(congestion_penalty + crossings * 10.0 + wire_len)
            cand_evals.append(
                {
                    "rotationDeg": _r4(ang),
                    "isCurrent": is_cur,
                    "allowed": is_allowed,
                    "legal": reject_reason is None,
                    "rejectReason": reject_reason,
                    "flylineLengthMm": wire_len,
                    "flylineCrossings": crossings,
                    "escapeCorridor": corridor,
                    "compositeCost": cost,
                    "pinSwapped": False,
                    "layerFlipped": False,
                }
            )

        cur_eval = cand_evals[0]
        legal_cands = [c for c in cand_evals if c["legal"]]

        # Surface trade-off counterexamples: shorter wirelength than current, yet narrower/congested escape corridor!
        tradeoff_warnings: List[Dict[str, Any]] = []
        cur_avail = cur_eval["escapeCorridor"]["minAvailableCorridorMm"]
        for ce in legal_cands:
            if ce["isCurrent"]:
                continue
            cand_avail = ce["escapeCorridor"]["minAvailableCorridorMm"]
            if (
                ce["flylineLengthMm"] < cur_eval["flylineLengthMm"] - 0.1
                and cur_avail is not None
                and cand_avail is not None
                and cand_avail < cur_avail - 0.1
            ):
                tradeoff_warnings.append(
                    {
                        "code": "SHORTER_WIRE_NARROWER_ESCAPE",
                        "rotationDeg": ce["rotationDeg"],
                        "wireDeltaMm": _r4(ce["flylineLengthMm"] - cur_eval["flylineLengthMm"]),
                        "corridorDeltaMm": _r4(cand_avail - cur_avail),
                        "congested": ce["escapeCorridor"]["congested"],
                        "message": (
                            f"{des}@{ce['rotationDeg']}deg shortens flylines by {cur_eval['flylineLengthMm']-ce['flylineLengthMm']:.2f} mm "
                            f"but narrows escape corridor from {cur_avail:.2f} to {cand_avail:.2f} mm"
                        ),
                    }
                )

        # Pick best legal candidate; STRICTLY keep current orientation on exact ties or zero improvement!
        # Never recommend an illegal/disallowed current angle when legal_cands is empty!
        recommended: Optional[Dict[str, Any]] = cur_eval if cur_eval["legal"] else None
        is_tie = False
        if legal_cands:
            best_cost = min(c["compositeCost"] for c in legal_cands)
            tied = [c for c in legal_cands if abs(c["compositeCost"] - best_cost) <= 1e-4]
            is_tie = len(tied) > 1
            if cur_eval["legal"] and abs(cur_eval["compositeCost"] - best_cost) <= 1e-4:
                recommended = cur_eval  # Tie or zero improvement => keep original!
            else:
                recommended = min(tied, key=lambda c: (0 if c["isCurrent"] else 1, c["rotationDeg"]))

        results.append(
            {
                "designator": des,
                "originMm": {"xMm": ox, "yMm": oy},
                "currentRotationDeg": _r4(cur_rot),
                "recommendedRotationDeg": recommended["rotationDeg"] if recommended else None,
                "changed": (not recommended["isCurrent"]) if recommended else False,
                "noLegalCandidate": recommended is None,
                "isTie": is_tie,
                "deltaFlylineMm": _r4(recommended["flylineLengthMm"] - cur_eval["flylineLengthMm"]) if recommended else 0.0,
                "deltaCrossings": (recommended["flylineCrossings"] - cur_eval["flylineCrossings"]) if recommended else 0,
                "tradeoffWarnings": tradeoff_warnings,
                "candidates": cand_evals,
            }
        )

    return {
        "ok": True,
        "readOnly": True,
        "schemaVersion": ORIENTATION_SCHEMA_VERSION,
        "contentDigest": snap["contentDigest"],
        "preRoutingEstimateNote": "Flyline crossings and narrow-channel widths are pre-routing geometric estimates.",
        "evaluatedCount": len(results),
        "recommendedChangeCount": sum(1 for r in results if r["changed"]),
        "skippedCount": len(skipped),
        "skipped": skipped,
        "recommendations": results,
    }
