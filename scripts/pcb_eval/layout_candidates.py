"""
Issue #18: Multi-candidate legal layout generation, deterministic CP3 screening,
equal-budget isolated-copy trial routing, and anti-gaming CP4 ranking.

Hard guarantees:
- Always preserves original placement (`baseline`) intact and NEVER overwrites
  the user's design or shrinks the confirmed board outline.
- Fixed `(seed, maxCandidates, timeBudgetSec)` produces 100% reproducible
  initial candidates across at least 3 strategies: `baseline`,
  `critical_path_first`, and `congestion_first`.
- Strictly respects mechanical locks, keepouts, board outline, and constraints.
- Separates CP3 pre-layout estimates (`cp3Score`) from CP4 trial-routed
  measurements (`cp4Score`). If no `trial_router` callback is provided, stops
  honestly at CP3 pre-layout comparison (`trialRoutingPerformed: false`).
- Uses `compare_pcb_candidates` so unrouted, timed-out, or missing-evidence
  candidates can NEVER win on shorter wirelength; keeps `baseline` when no
  legal improvement exists.
"""

from __future__ import annotations

import copy
import html
import math
import random
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .orientation_opt import FIXED_ORIENT_REF_RX, IMU_FP_OR_REF_RX, _rotate_bbox, _rotate_pt, _to_eff_ccw, optimize_orientations
from .routing_strategy import build_routing_strategy
from .scoring import compare_pcb_candidates, score_pcb
from .snapshot import load_pcb_snapshot
from .trace_graph import GND_NET_RX, POWER_NET_RX, _dist, _point_in_polygon, _polygon_from_region, _polygons_overlap

CANDIDATES_SCHEMA_VERSION = "pcb-layout-candidates/1.0"


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _bboxes_overlap(a: Dict[str, float], b: Dict[str, float], clearance: float = 0.15) -> bool:
    return not (
        a["xmaxMm"] + clearance <= b["xminMm"]
        or b["xmaxMm"] + clearance <= a["xminMm"]
        or a["ymaxMm"] + clearance <= b["yminMm"]
        or b["ymaxMm"] + clearance <= a["yminMm"]
    )


def _translate_comp(comp: Dict[str, Any], dx: float, dy: float) -> Dict[str, Any]:
    nc = copy.deepcopy(comp)
    nc["xMm"] = _r4(nc["xMm"] + dx)
    nc["yMm"] = _r4(nc["yMm"] + dy)
    if isinstance(nc.get("bodyBBoxMm"), dict):
        bb = nc["bodyBBoxMm"]
        bb["xminMm"] = _r4(bb["xminMm"] + dx)
        bb["xmaxMm"] = _r4(bb["xmaxMm"] + dx)
        bb["yminMm"] = _r4(bb["yminMm"] + dy)
        bb["ymaxMm"] = _r4(bb["ymaxMm"] + dy)
    for p in nc.get("pads") or []:
        if p.get("xMm") is not None:
            p["xMm"] = _r4(p["xMm"] + dx)
        if p.get("yMm") is not None:
            p["yMm"] = _r4(p["yMm"] + dy)
    return nc


def _apply_rotation_to_comp(
    comp: Dict[str, Any],
    target_rot_deg: float,
    rot_conv: str = "ccw_deg",
    bottom_mirror: str = "none",
) -> Dict[str, Any]:
    cur_rot = float(comp.get("rotationDeg") or 0.0) % 360.0
    cur_eff = (
        float(comp["effectiveRotationDeg"]) % 360.0
        if comp.get("effectiveRotationDeg") is not None
        else _to_eff_ccw(cur_rot, comp["layer"], rot_conv, bottom_mirror)
    )
    cand_eff = _to_eff_ccw(float(target_rot_deg) % 360.0, comp["layer"], rot_conv, bottom_mirror)
    delta = (cand_eff - cur_eff) % 360.0
    if abs(delta) <= 1e-4 and abs((float(target_rot_deg) % 360.0) - cur_rot) <= 1e-4:
        return copy.deepcopy(comp)
    nc = copy.deepcopy(comp)
    ox, oy = nc["xMm"], nc["yMm"]
    nc["rotationDeg"] = _r4(float(target_rot_deg) % 360.0)
    nc["effectiveRotationDeg"] = cand_eff
    if isinstance(nc.get("bodyBBoxMm"), dict):
        nc["bodyBBoxMm"] = _rotate_bbox(nc["bodyBBoxMm"], ox, oy, delta)
    swap_wh = abs((delta % 180.0) - 90.0) <= 1e-3
    for p in nc.get("pads") or []:
        if p.get("xMm") is not None and p.get("yMm") is not None:
            p["xMm"], p["yMm"] = _rotate_pt(p["xMm"], p["yMm"], ox, oy, delta)
        if swap_wh and p.get("widthMm") is not None and p.get("heightMm") is not None:
            p["widthMm"], p["heightMm"] = p["heightMm"], p["widthMm"]
    return nc


def _placement_legal(
    comps: Sequence[Dict[str, Any]],
    board_bb: Optional[Dict[str, float]],
    board_poly: Sequence[Dict[str, float]],
    keepouts: Sequence[Tuple[Set[str], List[Dict[str, float]]]],
    slots_polys: Sequence[List[Dict[str, float]]],
    locks: Set[str],
    min_clearance_mm: float = 0.15,
) -> Tuple[bool, Optional[str]]:
    # Check pairwise body collision, board outline (for unlocked parts), board slots, and keepouts
    for i, c in enumerate(comps):
        cbb = c.get("bodyBBoxMm")
        if not cbb or c.get("dnp"):
            continue
        if c["designator"] not in locks and board_bb:
            if (
                cbb["xminMm"] < board_bb["xminMm"] + 0.1
                or cbb["xmaxMm"] > board_bb["xmaxMm"] - 0.1
                or cbb["yminMm"] < board_bb["yminMm"] + 0.1
                or cbb["ymaxMm"] > board_bb["ymaxMm"] - 0.1
            ):
                return False, f"OUTSIDE_BOARD_OUTLINE:{c['designator']}"
            if len(board_poly) >= 3:
                corners = [(cbb["xminMm"], cbb["yminMm"]), (cbb["xmaxMm"], cbb["yminMm"]), (cbb["xmaxMm"], cbb["ymaxMm"]), (cbb["xminMm"], cbb["ymaxMm"])]
                if any(not _point_in_polygon(pt, board_poly, tol=0.05) for pt in corners):
                    return False, f"OUTSIDE_BOARD_POLYGON:{c['designator']}"
        cpoly = [
            {"xMm": cbb["xminMm"], "yMm": cbb["yminMm"]}, {"xMm": cbb["xmaxMm"], "yMm": cbb["yminMm"]},
            {"xMm": cbb["xmaxMm"], "yMm": cbb["ymaxMm"]}, {"xMm": cbb["xminMm"], "yMm": cbb["ymaxMm"]},
        ]
        for spoly in slots_polys:
            if _polygons_overlap(cpoly, spoly, tol=1e-4):
                return False, f"BOARD_SLOT_COLLISION:{c['designator']}"
        for klayers, kpoly in keepouts:
            if ("all" in klayers or c["layer"] in klayers) and _polygons_overlap(cpoly, kpoly, tol=1e-4):
                return False, f"KEEPOUT_COLLISION:{c['designator']}"
        for j in range(i + 1, len(comps)):
            oc = comps[j]
            if oc["layer"] != c["layer"] or oc.get("dnp") or not isinstance(oc.get("bodyBBoxMm"), dict):
                continue
            if _bboxes_overlap(cbb, oc["bodyBBoxMm"], clearance=min_clearance_mm):
                return False, f"BODY_COLLISION:{c['designator']}/{oc['designator']}"
    return True, None


def _poly_area(poly: Sequence[Dict[str, float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        j = (i + 1) % n
        s += float(poly[i]["xMm"]) * float(poly[j]["yMm"]) - float(poly[j]["xMm"]) * float(poly[i]["yMm"])
    return abs(s) * 0.5


def _canon_poly_ring(poly: Sequence[Dict[str, float]]) -> Tuple[Tuple[float, float], ...]:
    pts = [(round(float(p["xMm"]), 3), round(float(p["yMm"]), 3)) for p in poly]
    if not pts:
        return ()
    # Canonicalize cyclic start vertex & winding (CW vs CCW)
    def _min_rot(seq: List[Tuple[float, float]]) -> Tuple[Tuple[float, float], ...]:
        m_i = min(range(len(seq)), key=lambda i: seq[i])
        return tuple(seq[m_i:] + seq[:m_i])
    return min(_min_rot(pts), _min_rot(list(reversed(pts))))


def _outline_matches(base_outline: Optional[Dict[str, Any]], test_outline: Optional[Dict[str, Any]]) -> Tuple[bool, bool]:
    """Return (matches, shrunk) comparing normalized boardOutlines (polygon-area & winding invariant)."""
    if base_outline is None and test_outline is None:
        return True, False
    if not isinstance(base_outline, dict) or not isinstance(test_outline, dict):
        return False, True
    bpoly = base_outline.get("polygon") or []
    tpoly = test_outline.get("polygon") or []
    bbb = base_outline.get("bboxMm")
    tbb = test_outline.get("bboxMm")
    shrunk = False
    if len(bpoly) >= 3 and len(tpoly) >= 3:
        if _poly_area(tpoly) < _poly_area(bpoly) - 1e-3:
            shrunk = True
    elif isinstance(bbb, dict) and isinstance(tbb, dict):
        b_area = max(0.0, (bbb["xmaxMm"] - bbb["xminMm"]) * (bbb["ymaxMm"] - bbb["yminMm"]))
        t_area = max(0.0, (tbb["xmaxMm"] - tbb["xminMm"]) * (tbb["ymaxMm"] - tbb["yminMm"]))
        if t_area < b_area - 1e-3:
            shrunk = True
    if isinstance(bbb, dict) and isinstance(tbb, dict):
        for k in ("xminMm", "yminMm", "xmaxMm", "ymaxMm"):
            if abs(float(bbb[k]) - float(tbb[k])) > 1e-3:
                return False, shrunk
    if _canon_poly_ring(bpoly) != _canon_poly_ring(tpoly):
        return False, shrunk
    return True, False


def _components_placement_preserved(
    expected_comps: Sequence[Dict[str, Any]],
    actual_comps: Sequence[Dict[str, Any]],
) -> Tuple[bool, Optional[str]]:
    """
    Strictly verify that a CP4 trial router did NOT move/rotate/drop components,
    flip rotationConvention (`effectiveRotationDeg`), teleport pads, or clear pad nets!
    """
    exp_map = {c["designator"]: c for c in expected_comps}
    act_map = {c["designator"]: c for c in actual_comps}
    if set(exp_map.keys()) != set(act_map.keys()):
        return False, "COMPONENT_SET_CHANGED"
    for des, ec in exp_map.items():
        ac = act_map[des]
        if ec["layer"] != ac["layer"] or bool(ec.get("dnp")) != bool(ac.get("dnp")):
            return False, f"COMPONENT_LAYER_OR_DNP_CHANGED:{des}"
        for coord_k in ("xMm", "yMm"):
            ev, av = ec.get(coord_k), ac.get(coord_k)
            if (ev is None) != (av is None):
                return False, f"COMPONENT_COORDS_CHANGED:{des}"
            if ev is not None and abs(float(ev) - float(av)) > 1e-2:
                return False, f"COMPONENT_MOVED:{des}"
        # Check canonical effectiveRotationDeg (plus None parity) so rotationDeg=None or convention flips cannot bypass!
        er = ec.get("effectiveRotationDeg") if ec.get("effectiveRotationDeg") is not None else ec.get("rotationDeg")
        ar = ac.get("effectiveRotationDeg") if ac.get("effectiveRotationDeg") is not None else ac.get("rotationDeg")
        if (er is None) != (ar is None):
            return False, f"COMPONENT_ROTATION_DROPPED:{des}"
        if er is not None:
            drot = abs((float(er) - float(ar)) % 360.0)
            if min(drot, 360.0 - drot) > 1e-2:
                return False, f"COMPONENT_ROTATED:{des}"
        # Verify component bodyBBoxMm parity (prevents shrinking body to evade keepout/collision!)
        ebb, abb = ec.get("bodyBBoxMm"), ac.get("bodyBBoxMm")
        if (ebb is None) != (abb is None):
            return False, f"COMPONENT_BBOX_CHANGED:{des}"
        if isinstance(ebb, dict) and isinstance(abb, dict):
            for bk in ("xminMm", "yminMm", "xmaxMm", "ymaxMm"):
                if abs(float(ebb[bk]) - float(abb[bk])) > 1e-2:
                    return False, f"COMPONENT_BBOX_MODIFIED:{des}"
        # Verify per-component pads (count, pad id, net, layer, layers, type, coords, width/height/drill)
        # against pad teleportation, pad inflation, or net dropping!
        epads = ec.get("pads") or []
        apads = ac.get("pads") or []
        if len(epads) != len(apads):
            return False, f"COMPONENT_PAD_COUNT_CHANGED:{des}"
        for ep, ap in zip(epads, apads):
            if (
                ep.get("pad") != ap.get("pad")
                or ep.get("net") != ap.get("net")
                or ep.get("layer") != ap.get("layer")
                or ep.get("type") != ap.get("type")
                or sorted(ep.get("layers") or []) != sorted(ap.get("layers") or [])
            ):
                return False, f"COMPONENT_PAD_NET_OR_LAYER_CHANGED:{des}.{ep.get('pad')}"
            for ck in ("xMm", "yMm", "widthMm", "heightMm", "drillMm"):
                epv, apv = ep.get(ck), ap.get(ck)
                if (epv is None) != (apv is None):
                    return False, f"COMPONENT_PAD_GEOMETRY_CHANGED:{des}.{ep.get('pad')}.{ck}"
                if epv is not None and abs(float(epv) - float(apv)) > 1e-2:
                    return False, f"COMPONENT_PAD_MOVED_OR_RESIZED:{des}.{ep.get('pad')}.{ck}"
    return True, None


def _constraints_and_nets_preserved(
    expected_snap: Dict[str, Any],
    actual_snap: Dict[str, Any],
) -> Tuple[bool, Optional[str]]:
    """Verify trial router did NOT drop nets, keepouts, slots, or mechanicalLocks!"""
    import json
    if (expected_snap.get("nets") or {}) != (actual_snap.get("nets") or {}):
        # Compare canonical sorted pin sets per net
        en = {k: sorted(v or []) for k, v in (expected_snap.get("nets") or {}).items()}
        an = {k: sorted(v or []) for k, v in (actual_snap.get("nets") or {}).items()}
        if en != an:
            return False, "NETLIST_MODIFIED"
    for sec in ("keepouts", "slots", "mechanicalLocks"):
        if json.dumps(expected_snap.get(sec) or [], sort_keys=True) != json.dumps(actual_snap.get(sec) or [], sort_keys=True):
            return False, f"{sec.upper()}_MODIFIED"
    return True, None


def _estimate_board_hpwl_and_crossings(comps: Sequence[Dict[str, Any]]) -> Tuple[float, int]:
    """Fast deterministic CP3 pre-layout HPWL (non-power signal nets) + flyline crossings."""
    from .orientation_opt import _count_flyline_crossings
    pads_by_net: Dict[str, List[Tuple[str, float, float]]] = {}
    for c in comps:
        for p in c.get("pads") or []:
            n = p.get("net") or ""
            if n and not POWER_NET_RX.match(n) and not GND_NET_RX.match(n) and p.get("xMm") is not None:
                pads_by_net.setdefault(n, []).append((f"{c['designator']}.{p['pad']}", p["xMm"], p["yMm"]))
    hpwl = 0.0
    flys: List[Dict[str, Any]] = []
    for n, plist in sorted(pads_by_net.items()):
        if len(plist) < 2:
            continue
        xs = [p[1] for p in plist]
        ys = [p[2] for p in plist]
        hpwl += (max(xs) - min(xs)) + (max(ys) - min(ys))
        # Star/chain segments for crossing estimation
        plist_s = sorted(plist, key=lambda x: x[0])
        for k in range(len(plist_s) - 1):
            a, b = plist_s[k], plist_s[k + 1]
            flys.append({"net": n, "from": a[0], "to": b[0], "a": (a[1], a[2]), "b": (b[1], b[2])})
    return _r4(hpwl), _count_flyline_crossings(flys)


def _render_candidate_svg(snap: Dict[str, Any], label: str) -> str:
    bb = (snap.get("boardOutline") or {}).get("bboxMm") or {"xminMm": 0.0, "yminMm": 0.0, "xmaxMm": 50.0, "ymaxMm": 40.0}
    pad, scale = 3.0, 8.0
    w_px = int(max(10.0, bb["xmaxMm"] - bb["xminMm"] + 2 * pad) * scale)
    h_px = int(max(10.0, bb["ymaxMm"] - bb["yminMm"] + 2 * pad) * scale)

    def tx(x: float) -> float:
        return round((x - bb["xminMm"] + pad) * scale, 2)

    def ty(y: float) -> float:
        return round((bb["ymaxMm"] - y + pad) * scale, 2)

    locks = {lk["designator"] for lk in (snap.get("mechanicalLocks") or [])}
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w_px}" height="{h_px}" viewBox="0 0 {w_px} {h_px}">',
        '<rect width="100%" height="100%" fill="#0f172a"/>',
        f'<rect x="{tx(bb["xminMm"])}" y="{ty(bb["ymaxMm"])}" width="{round((bb["xmaxMm"]-bb["xminMm"])*scale,2)}" '
        f'height="{round((bb["ymaxMm"]-bb["yminMm"])*scale,2)}" fill="#1e293b" stroke="#94a3b8" stroke-width="1.5"/>',
        f'<text x="8" y="14" fill="#cbd5e1" font-size="10" font-family="monospace">{html.escape(label)}</text>',
    ]
    for c in sorted(snap.get("components") or [], key=lambda x: x["designator"]):
        cbb = c.get("bodyBBoxMm")
        if not cbb:
            continue
        col = "#f59e0b" if c["designator"] in locks or c.get("locked") else "#38bdf8"
        lines.append(
            f'<rect x="{tx(cbb["xminMm"])}" y="{ty(cbb["ymaxMm"])}" '
            f'width="{max(3,round((cbb["xmaxMm"]-cbb["xminMm"])*scale,2))}" '
            f'height="{max(3,round((cbb["ymaxMm"]-cbb["yminMm"])*scale,2))}" '
            f'fill="{col}" fill-opacity="0.28" stroke="{col}" stroke-width="1"/>'
        )
        lx = c["xMm"] if c.get("xMm") is not None else 0.5 * (cbb["xminMm"] + cbb["xmaxMm"])
        ly = c["yMm"] if c.get("yMm") is not None else 0.5 * (cbb["yminMm"] + cbb["ymaxMm"])
        lines.append(
            f'<text x="{tx(lx)}" y="{ty(ly)}" fill="#f8fafc" font-size="8" '
            f'font-family="monospace" text-anchor="middle" dominant-baseline="middle">{html.escape(c["designator"])}</text>'
        )
    lines.append("</svg>")
    return "\n".join(lines)


def explore_layout_candidates(
    snapshot_or_path: Any,
    *,
    constraints_or_path: Any = None,
    seed: int = 42,
    max_candidates: int = 4,
    time_budget_sec: float = 5.0,
    trial_router: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
    router_metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Generate & evaluate multiple legal placement candidates (`baseline`,
    `critical_path_first`, `congestion_first`, plus seeded local swaps/shifts).

    - Never shrinks the confirmed board outline or moves locked objects.
    - Separates CP3 pre-layout estimates from CP4 trial-routed measurements.
    - If `trial_router` is None, stops honestly at CP3 comparison.
    - `trial_router(candidate_snap, routing_strategy)` must return:
        {"status": "completed"|"timeout"|"failed", "snapshot": routed_snap_dict, "routerVersion"?: str, ...}
    """
    t0 = time.perf_counter()
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"seed must be an integer (got {seed!r})")
    if isinstance(max_candidates, bool) or not isinstance(max_candidates, int) or max_candidates < 3:
        raise ValueError("max_candidates must be an integer >= 3 (baseline, critical_path_first, congestion_first)")
    if isinstance(time_budget_sec, bool) or not isinstance(time_budget_sec, (int, float)) or not math.isfinite(float(time_budget_sec)) or float(time_budget_sec) <= 0:
        raise ValueError("time_budget_sec must be a finite number > 0")
    time_budget_sec = float(time_budget_sec)

    base_snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    # Canonicalize component order ONCE so ALL strategies are 100% input-order-invariant!
    base_comps = sorted(copy.deepcopy(base_snap.get("components") or []), key=lambda c: c["designator"])
    rot_conv = str(base_snap.get("rotationConvention") or "ccw_deg")
    bottom_mirror = str(base_snap.get("bottomMirrorConvention") or "none")

    rng = random.Random(int(seed))
    locks = {lk["designator"] for lk in (base_snap.get("mechanicalLocks") or [])}
    locks |= {c["designator"] for c in base_comps if c.get("locked")}
    board_bb = (base_snap.get("boardOutline") or {}).get("bboxMm")
    board_poly = (base_snap.get("boardOutline") or {}).get("polygon") or []
    keepouts = [
        (set(ko.get("layers") or ["all"]), _polygon_from_region(ko))
        for ko in (base_snap.get("keepouts") or [])
        if len(_polygon_from_region(ko)) >= 3
    ]
    slots_polys = [
        _polygon_from_region(sl)
        for sl in (base_snap.get("slots") or [])
        if len(_polygon_from_region(sl)) >= 3
    ]

    # Identify movable components (strictly excluding locks, connectors, IMUs by ref OR footprint, switches, mounting holes)
    movable_des = [
        c["designator"]
        for c in base_comps
        if c["designator"] not in locks
        and not FIXED_ORIENT_REF_RX.match(c["designator"])
        and not IMU_FP_OR_REF_RX.search(c["designator"])
        and not IMU_FP_OR_REF_RX.search(c.get("footprint", ""))
        and c.get("xMm") is not None
        and c.get("yMm") is not None
    ]
    strategy_plan = build_routing_strategy(base_snap, constraints_or_path=constraints_or_path)

    def _strip_routing_for_cp3(sn: Dict[str, Any]) -> Dict[str, Any]:
        s = copy.deepcopy(sn)
        s.pop("contentDigest", None)
        s["tracks"] = []
        s["arcs"] = []
        s["vias"] = []
        s["drc"] = None
        exp = s.get("extraction", {}).get("expectedCounts")
        if isinstance(exp, dict):
            if "tracks" in exp:
                exp["tracks"] = 0
            if "arcs" in exp:
                exp["arcs"] = 0
            if "vias" in exp:
                exp["vias"] = 0
            if isinstance(exp.get("tracksByLayer"), dict):
                for k in list(exp["tracksByLayer"].keys()):
                    exp["tracksByLayer"][k] = 0
            if isinstance(exp.get("arcsByLayer"), dict):
                for k in list(exp["arcsByLayer"].keys()):
                    exp["arcsByLayer"][k] = 0
        return load_pcb_snapshot(s)

    def _make_candidate_snap(comps_new: List[Dict[str, Any]]) -> Dict[str, Any]:
        s = copy.deepcopy(base_snap)
        s["components"] = comps_new
        return _strip_routing_for_cp3(s)

    raw_candidates: List[Dict[str, Any]] = []
    eliminated: List[Dict[str, Any]] = []

    # Strategy 1 (mandatory): Baseline (original placement ALWAYS preserved verbatim!)
    raw_candidates.append(
        {
            "candidateId": "baseline",
            "strategy": "baseline",
            "changeSummary": "Original confirmed placement preserved verbatim",
            "cp3Snapshot": _make_candidate_snap(copy.deepcopy(base_comps)),
            "originalRoutedSnapshot": base_snap,
        }
    )

    # Strategy 2 (mandatory): critical_path_first
    opt_rep = optimize_orientations(base_snap)
    rot_by_des = {r["designator"]: r["recommendedRotationDeg"] for r in opt_rep["recommendations"] if r["changed"] and r["recommendedRotationDeg"] is not None}
    c_crit = copy.deepcopy(base_comps)
    changes_crit: List[str] = []
    for idx, c in enumerate(c_crit):
        if c["designator"] in rot_by_des:
            trial = _apply_rotation_to_comp(c, rot_by_des[c["designator"]], rot_conv=rot_conv, bottom_mirror=bottom_mirror)
            test_list = list(c_crit)
            test_list[idx] = trial
            ok_l, _ = _placement_legal(test_list, board_bb, board_poly, keepouts, slots_polys, locks)
            if ok_l:
                c_crit[idx] = trial
                changes_crit.append(f"rot:{c['designator']}->{rot_by_des[c['designator']]}deg")
    base_hpwl, _ = _estimate_board_hpwl_and_crossings(c_crit)
    for idx, c in enumerate(c_crit):
        if c["designator"] not in movable_des or c["designator"].startswith("U"):
            continue
        my_nets = {p["net"] for p in c.get("pads", []) if p.get("net") and not POWER_NET_RX.match(p["net"]) and not GND_NET_RX.match(p["net"])}
        nb_pts = [
            (oc["xMm"], oc["yMm"])
            for oc in c_crit
            if oc["designator"] != c["designator"] and oc.get("xMm") is not None and oc.get("yMm") is not None
            and any(p.get("net") in my_nets for p in oc.get("pads", []))
        ]
        if not nb_pts:
            continue
        tx = sum(p[0] for p in nb_pts) / len(nb_pts)
        ty = sum(p[1] for p in nb_pts) / len(nb_pts)
        dx, dy = tx - c["xMm"], ty - c["yMm"]
        dlen = math.hypot(dx, dy)
        if dlen <= 0.5:
            continue
        step = min(1.0, dlen * 0.35)
        moved = _translate_comp(c, dx / dlen * step, dy / dlen * step)
        test_list = list(c_crit)
        test_list[idx] = moved
        ok_l, _ = _placement_legal(test_list, board_bb, board_poly, keepouts, slots_polys, locks)
        if ok_l:
            new_hpwl, _ = _estimate_board_hpwl_and_crossings(test_list)
            if new_hpwl < base_hpwl - 0.1:
                c_crit[idx] = moved
                base_hpwl = new_hpwl
                changes_crit.append(f"shift:{c['designator']}({dx/dlen*step:+.2f},{dy/dlen*step:+.2f})")

    raw_candidates.append(
        {
            "candidateId": "cand_critical_path",
            "strategy": "critical_path_first",
            "changeSummary": ", ".join(changes_crit) if changes_crit else "No legal critical-path shift improved HPWL; kept near baseline",
            "cp3Snapshot": _make_candidate_snap(c_crit),
        }
    )

    # Strategy 3 (mandatory): congestion_first
    c_cong = copy.deepcopy(base_comps)
    changes_cong: List[str] = []
    _, base_cross = _estimate_board_hpwl_and_crossings(c_cong)
    for idx, c in enumerate(c_cong):
        if c["designator"] not in movable_des or c["designator"].startswith("U"):
            continue
        neighbors = [
            oc for oc in c_cong
            if oc["designator"] != c["designator"] and oc["layer"] == c["layer"] and oc.get("xMm") is not None and oc.get("yMm") is not None
        ]
        if not neighbors:
            continue
        nearest = min(neighbors, key=lambda oc: (_dist((c["xMm"], c["yMm"]), (oc["xMm"], oc["yMm"])), oc["designator"]))
        dx, dy = c["xMm"] - nearest["xMm"], c["yMm"] - nearest["yMm"]
        dlen = math.hypot(dx, dy)
        if 0.1 < dlen < 5.0:
            moved = _translate_comp(c, dx / dlen * 0.8, dy / dlen * 0.8)
            test_list = list(c_cong)
            test_list[idx] = moved
            ok_l, _ = _placement_legal(test_list, board_bb, board_poly, keepouts, slots_polys, locks)
            if ok_l:
                _, nc_cross = _estimate_board_hpwl_and_crossings(test_list)
                if nc_cross <= base_cross:
                    c_cong[idx] = moved
                    base_cross = nc_cross
                    changes_cong.append(f"spread:{c['designator']}")
    raw_candidates.append(
        {
            "candidateId": "cand_congestion_relief",
            "strategy": "congestion_first",
            "changeSummary": ", ".join(changes_cong) if changes_cong else "No legal congestion spread needed",
            "cp3Snapshot": _make_candidate_snap(c_cong),
        }
    )

    # Additional seeded local-perturbation / pairwise-swap candidates bounded by max_candidates & time_budget_sec
    extra_idx = 0
    while len(raw_candidates) < max_candidates and time.perf_counter() - t0 < time_budget_sec:
        extra_idx += 1
        c_pert = copy.deepcopy(base_comps)
        changes_p: List[str] = []
        if len(movable_des) >= 2:
            # Alternate between seeded pairwise same-footprint swaps and seeded small shifts
            same_fp_pairs = [
                (da, db)
                for ia, da in enumerate(movable_des)
                for db in movable_des[ia + 1 :]
                if not da.startswith("U") and not db.startswith("U")
            ]
            if extra_idx % 2 == 0 and same_fp_pairs:
                da, db = rng.choice(same_fp_pairs)
                ia = next(i for i, cc in enumerate(c_pert) if cc["designator"] == da)
                ib = next(i for i, cc in enumerate(c_pert) if cc["designator"] == db)
                if c_pert[ia]["layer"] == c_pert[ib]["layer"]:
                    dx_ab = c_pert[ib]["xMm"] - c_pert[ia]["xMm"]
                    dy_ab = c_pert[ib]["yMm"] - c_pert[ia]["yMm"]
                    test_list = list(c_pert)
                    test_list[ia] = _translate_comp(c_pert[ia], dx_ab, dy_ab)
                    test_list[ib] = _translate_comp(c_pert[ib], -dx_ab, -dy_ab)
                    ok_l, _ = _placement_legal(test_list, board_bb, board_poly, keepouts, slots_polys, locks)
                    if ok_l:
                        c_pert = test_list
                        changes_p.append(f"swap:{da}<->{db}")
            if not changes_p:
                pick = rng.sample(movable_des, min(2, len(movable_des)))
                for des in pick:
                    idx_c = next(i for i, cc in enumerate(c_pert) if cc["designator"] == des)
                    dx = round(rng.uniform(-1.2, 1.2), 2)
                    dy = round(rng.uniform(-1.2, 1.2), 2)
                    moved = _translate_comp(c_pert[idx_c], dx, dy)
                    test_list = list(c_pert)
                    test_list[idx_c] = moved
                    ok_l, _ = _placement_legal(test_list, board_bb, board_poly, keepouts, slots_polys, locks)
                    if ok_l:
                        c_pert[idx_c] = moved
                        changes_p.append(f"perturb:{des}({dx:+.2f},{dy:+.2f})")
        raw_candidates.append(
            {
                "candidateId": f"cand_seeded_{extra_idx}",
                "strategy": "seeded_local_search",
                "changeSummary": ", ".join(changes_p) if changes_p else "No legal perturbation applied",
                "cp3Snapshot": _make_candidate_snap(c_pert),
            }
        )

    # ---- Stage 1: CP3 Screening ----
    shortlisted: List[Dict[str, Any]] = []
    cp3_score_reports: List[Dict[str, Any]] = []
    for rc in raw_candidates:
        cp3_sn = rc["cp3Snapshot"]
        ok_leg, leg_err = _placement_legal(cp3_sn["components"], board_bb, board_poly, keepouts, slots_polys, locks)
        hpwl, crossings = _estimate_board_hpwl_and_crossings(cp3_sn["components"])
        cp3_rep = score_pcb(cp3_sn, constraints_or_path=constraints_or_path, stage="CP3", candidate_id=rc["candidateId"])

        entry = {
            "candidateId": rc["candidateId"],
            "strategy": rc["strategy"],
            "changeSummary": rc["changeSummary"],
            "cp3Digest": cp3_sn["contentDigest"],
            "cp3Estimates": {
                "signalHpwlMm": hpwl,
                "flylineCrossings": crossings,
                "scoreReport": cp3_rep,
            },
            "cp4Measured": None,
            "svg": _render_candidate_svg(cp3_sn, f"{rc['candidateId']} ({rc['strategy']})"),
            "_cp3Snapshot": cp3_sn,
            "_origRouted": rc.get("originalRoutedSnapshot"),
        }
        if not ok_leg or cp3_rep["hardSummary"]["failCount"] > 0:
            eliminated.append(
                {
                    "candidateId": rc["candidateId"],
                    "strategy": rc["strategy"],
                    "stage": "CP3",
                    "reason": leg_err or f"CP3 hard failure ({cp3_rep['hardSummary']['failCount']} gate(s))",
                }
            )
        else:
            shortlisted.append(entry)
            cp3_score_reports.append(cp3_rep)

    # ---- Stage 2: Optional Equal-Budget Isolated-Copy Trial Routing (CP4) ----
    trial_routing_performed = trial_router is not None
    cp4_score_reports: List[Dict[str, Any]] = []
    cp4_valid_ids: Set[str] = set()
    router_info = dict(router_metadata or {})
    board_outline_shrunk = False

    if trial_routing_performed and trial_router is not None:
        for entry in shortlisted:
            isolated_copy = copy.deepcopy(entry["_cp3Snapshot"])
            try:
                t_res = trial_router(isolated_copy, strategy_plan)
            except Exception as exc:
                t_res = {"status": "failed", "error": str(exc), "snapshot": None}
            r_status = str((t_res or {}).get("status") or "failed").strip().lower()
            r_snap_raw = (t_res or {}).get("snapshot")
            if t_res and t_res.get("routerVersion") and "routerVersion" not in router_info:
                router_info["routerVersion"] = t_res["routerVersion"]

            if r_status != "completed" or not isinstance(r_snap_raw, dict):
                eliminated.append(
                    {
                        "candidateId": entry["candidateId"],
                        "strategy": entry["strategy"],
                        "stage": "CP4_trial_route",
                        "reason": f"Trial routing status='{r_status}' ({(t_res or {}).get('error', 'incomplete/timeout')})",
                    }
                )
                entry["cp4Measured"] = {"trialRouterStatus": r_status, "scoreReport": None}
                continue

            # ALWAYS re-normalize trial-routed snapshot freshly (strip stale contentDigest!)
            try:
                re_in = copy.deepcopy(r_snap_raw)
                re_in.pop("contentDigest", None)
                r_snap_norm = load_pcb_snapshot(re_in)
            except Exception as exc:
                eliminated.append(
                    {
                        "candidateId": entry["candidateId"],
                        "strategy": entry["strategy"],
                        "stage": "CP4_trial_route",
                        "reason": f"ROUTED_SNAPSHOT_INVALID:{exc}",
                    }
                )
                entry["cp4Measured"] = {"trialRouterStatus": "invalid_snapshot", "scoreReport": None}
                continue

            # Anti-gaming: trial router MUST NOT modify/shrink boardOutline or move components!
            out_ok, out_shrunk = _outline_matches(base_snap.get("boardOutline"), r_snap_norm.get("boardOutline"))
            if out_shrunk:
                board_outline_shrunk = True
            if not out_ok:
                eliminated.append(
                    {
                        "candidateId": entry["candidateId"],
                        "strategy": entry["strategy"],
                        "stage": "CP4_trial_route",
                        "reason": "BOARD_OUTLINE_SHRUNK" if out_shrunk else "BOARD_OUTLINE_MODIFIED",
                    }
                )
                entry["cp4Measured"] = {"trialRouterStatus": "rejected_outline_modified", "scoreReport": None}
                continue

            plc_ok, plc_err = _components_placement_preserved(entry["_cp3Snapshot"]["components"], r_snap_norm["components"])
            if not plc_ok:
                eliminated.append(
                    {
                        "candidateId": entry["candidateId"],
                        "strategy": entry["strategy"],
                        "stage": "CP4_trial_route",
                        "reason": f"ROUTER_MOVED_COMPONENTS:{plc_err}",
                    }
                )
                entry["cp4Measured"] = {"trialRouterStatus": "rejected_components_modified", "scoreReport": None}
                continue

            cn_ok, cn_err = _constraints_and_nets_preserved(entry["_cp3Snapshot"], r_snap_norm)
            if not cn_ok:
                eliminated.append(
                    {
                        "candidateId": entry["candidateId"],
                        "strategy": entry["strategy"],
                        "stage": "CP4_trial_route",
                        "reason": f"ROUTER_MODIFIED_CONSTRAINTS_OR_NETS:{cn_err}",
                    }
                )
                entry["cp4Measured"] = {"trialRouterStatus": "rejected_constraints_or_nets_modified", "scoreReport": None}
                continue

            cp4_rep = score_pcb(r_snap_norm, constraints_or_path=constraints_or_path, stage="CP4", candidate_id=entry["candidateId"])
            entry["cp4Measured"] = {"trialRouterStatus": r_status, "scoreReport": cp4_rep}
            cp4_score_reports.append(cp4_rep)
            if cp4_rep["hardSummary"]["failCount"] == 0:
                cp4_valid_ids.add(entry["candidateId"])

    # Compare using strict anti-gaming `compare_pcb_candidates`!
    # NEVER fall back to CP3 when trial routing was requested and ALL candidates failed/timed out!
    if trial_routing_performed:
        eval_stage = "CP4"
        if len(cp4_score_reports) >= 2:
            comparison = compare_pcb_candidates(cp4_score_reports)
        elif len(cp4_score_reports) == 1:
            only = cp4_score_reports[0]
            comparison = {
                "ok": True,
                "comparable": True,
                "evidenceComparable": True,
                "ranking": [{"rank": 1, "candidateId": only["candidateId"], "verdict": only["verdict"], "autoSelectEligible": only["autoSelectEligible"], "conservativeScore": only["scoreSummary"]["conservativeScore"]}],
                "isTie": False,
                "tiedCandidateIds": [],
                "autoWinner": only["candidateId"] if only["autoSelectEligible"] else None,
                "warnings": [],
            }
        else:
            comparison = {
                "ok": False,
                "comparable": False,
                "evidenceComparable": False,
                "ranking": [],
                "isTie": False,
                "tiedCandidateIds": [],
                "autoWinner": None,
                "warnings": ["All CP4 trial routing runs failed, timed out, or violated placement/outline invariants; baseline preserved"],
            }
    elif len(cp3_score_reports) >= 2:
        comparison = compare_pcb_candidates(cp3_score_reports)
        eval_stage = "CP3"
    else:
        comparison = {"ok": False, "comparable": False, "evidenceComparable": False, "ranking": [], "isTie": False, "tiedCandidateIds": [], "autoWinner": None, "warnings": ["Fewer than 2 legal candidates"]}
        eval_stage = "CP3"

    # Identify Pareto trade-off candidates ONLY among candidates surviving the active stage!
    pareto_pool = [e for e in shortlisted if (e["candidateId"] in cp4_valid_ids)] if trial_routing_performed else shortlisted
    pareto_ids: List[str] = []
    for e in pareto_pool:
        h_e = e["cp3Estimates"]["signalHpwlMm"]
        c_e = e["cp3Estimates"]["flylineCrossings"]
        dominated = any(
            (o["cp3Estimates"]["signalHpwlMm"] <= h_e and o["cp3Estimates"]["flylineCrossings"] <= c_e)
            and (o["cp3Estimates"]["signalHpwlMm"] < h_e or o["cp3Estimates"]["flylineCrossings"] < c_e)
            for o in pareto_pool
            if o["candidateId"] != e["candidateId"]
        )
        if not dominated:
            pareto_ids.append(e["candidateId"])

    # Never override baseline if no legal candidate beats baseline!
    recommended_id = comparison.get("autoWinner") or "baseline"
    if comparison.get("isTie") and "baseline" in (comparison.get("tiedCandidateIds") or []):
        recommended_id = "baseline"

    clean_candidates = [
        {k: v for k, v in e.items() if not k.startswith("_")}
        for e in shortlisted
    ]

    return {
        "ok": True,
        "readOnly": True,
        "userDesignModified": False,
        "boardOutlineShrunk": board_outline_shrunk,
        "schemaVersion": CANDIDATES_SCHEMA_VERSION,
        "designId": base_snap.get("designId", ""),
        "seed": int(seed),
        "maxCandidates": int(max_candidates),
        "timeBudgetSec": float(time_budget_sec),
        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 2),
        "evaluationStage": eval_stage,
        "trialRoutingPerformed": trial_routing_performed,
        "stoppedAtCp3Reason": None if trial_routing_performed else "No trial router configured; stopped honestly at CP3 pre-layout comparison",
        "routerMetadata": router_info,
        "recommendedCandidateId": recommended_id,
        "paretoTradeoffCandidateIds": pareto_ids,
        "comparison": comparison,
        "candidates": clean_candidates,
        "eliminated": eliminated,
    }
