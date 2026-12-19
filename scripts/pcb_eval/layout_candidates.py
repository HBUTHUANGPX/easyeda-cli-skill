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
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .decoupling import analyze_decoupling_pairing
from .orientation_opt import FIXED_ORIENT_REF_RX, IMU_FP_OR_REF_RX, _rotate_bbox, _rotate_pt, _to_eff_ccw, optimize_orientations
from .return_path import analyze_return_path
from .routing_strategy import _net_geometry_digest, build_routing_strategy
from .scoring import compare_pcb_candidates, score_pcb
from .snapshot import load_pcb_snapshot
from .trace_graph import GND_NET_RX, POWER_NET_RX, _dist, _point_in_polygon, _polygon_from_region, _polygons_overlap, analyze_traces

CANDIDATES_SCHEMA_VERSION = "pcb-layout-candidates/1.0"
COOPT_SCHEMA_VERSION = "pcb-cp4-coopt/1.0"

RESISTOR_MOVABLE_RX = re.compile(r"^R\d+[A-Z]?$", re.IGNORECASE)
CAP_MOVABLE_RX = re.compile(r"^C\d+[A-Z]?$", re.IGNORECASE)
BUS_TRACK_NET_RX = re.compile(r"(?:SCL|SDA|I2C|SPI|SCK|MISO|MOSI|CAN|FS\d*|FSYNC|SYNC)", re.IGNORECASE)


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
    cp4_feedback: Optional[Dict[str, Any]] = None,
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

    coopt_report: Optional[Dict[str, Any]] = None
    if cp4_feedback is not None:
        coopt_report = co_optimize_from_cp4_feedback(
            base_snap,
            cp4_evidence=cp4_feedback,
            constraints_or_path=constraints_or_path,
            seed=seed,
            trial_router=trial_router,
        )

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
        "cp4CoOptimization": coopt_report,
    }


# ---------------------------------------------------------------------------
# Issue #31: CP4 blockage feedback -> movable passives & local co-optimization
# ---------------------------------------------------------------------------

def _is_protected_component(comp: Dict[str, Any], locks: Set[str]) -> bool:
    des = comp["designator"]
    if des in locks or comp.get("locked"):
        return True
    if FIXED_ORIENT_REF_RX.match(des):
        return True
    if IMU_FP_OR_REF_RX.search(des) or IMU_FP_OR_REF_RX.search(comp.get("footprint", "")):
        return True
    if re.match(r"^(?:U|IC)\d*[A-Z0-9_]*$", des, re.IGNORECASE):
        return True
    return False


def analyze_cp4_blockage_feedback(
    snapshot_or_path: Any,
    *,
    cp4_evidence: Optional[Dict[str, Any]] = None,
    search_radius_mm: float = 6.5,
    region_margin_mm: float = 3.0,
) -> Dict[str, Any]:
    """
    Issue #31: Consume concrete CP4 trial-routing failure / detour / excess-via
    locations and infer:
      - `movableResistors` (with explicit geometric rationale)
      - `coupledCapacitors` (adjacent passives needing coordinated shift)
      - `localRerouteRegionMm` (tight bounding box; unrelated areas stay untouched)
      - `protectedObjects` (locked parts, IMUs, ICs, connectors & untouched net digests)
    """
    if isinstance(search_radius_mm, bool) or not isinstance(search_radius_mm, (int, float)) or not math.isfinite(float(search_radius_mm)) or float(search_radius_mm) <= 0:
        raise ValueError(f"search_radius_mm must be finite and > 0 (got {search_radius_mm!r})")
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    comps = sorted(snap.get("components") or [], key=lambda c: c["designator"])
    locks = {lk["designator"] for lk in (snap.get("mechanicalLocks") or [])}
    locks |= {c["designator"] for c in comps if c.get("locked")}

    ev = cp4_evidence if isinstance(cp4_evidence, dict) else {}
    affected_nets: Set[str] = {str(n).strip() for n in (ev.get("affectedNets") or []) if str(n).strip()}
    hot_points: List[Tuple[float, float, str]] = []

    for bp in ev.get("blockedEndpoints") or []:
        if isinstance(bp, dict) and bp.get("xMm") is not None and bp.get("yMm") is not None:
            hot_points.append((float(bp["xMm"]), float(bp["yMm"]), str(bp.get("reason") or bp.get("net") or "blocked_endpoint")))
            if bp.get("net"):
                affected_nets.add(str(bp["net"]).strip())
    for vp in list(ev.get("layerChangePoints") or []) + list(ev.get("viaHops") or []) + list(ev.get("obstacles") or []):
        if isinstance(vp, dict) and vp.get("xMm") is not None and vp.get("yMm") is not None:
            hot_points.append((float(vp["xMm"]), float(vp["yMm"]), str(vp.get("reason") or vp.get("net") or "excess_via_or_obstacle")))
            if vp.get("net"):
                affected_nets.add(str(vp["net"]).strip())

    # Also auto-extract CP4 trace anomalies (open nets, detours, excess vias on non-power nets) from snapshot!
    tr_rep = analyze_traces(snap) if snap["completeness"]["supportsAnalysis"].get("traceAudit") else None
    if tr_rep and tr_rep.get("verified"):
        for pr in tr_rep.get("pairs") or []:
            pn = pr["net"]
            if POWER_NET_RX.match(pn) or GND_NET_RX.match(pn):
                continue
            bad_pair = (
                pr["status"] == "open_net"
                or pr.get("flaggedDetour")
                or (int(pr.get("pathViaCount") or 0) >= 2)
                or (pn in affected_nets)
            )
            if bad_pair:
                affected_nets.add(pn)
                for ck in ("fromCoordsMm", "toCoordsMm"):
                    co = pr.get(ck)
                    if isinstance(co, dict) and co.get("xMm") is not None and co.get("yMm") is not None:
                        hot_points.append((float(co["xMm"]), float(co["yMm"]), f"{pn}:{pr['status']}:vias={pr.get('pathViaCount')}"))
        for vi in snap.get("vias") or []:
            if vi.get("net") in affected_nets:
                hot_points.append((float(vi["xMm"]), float(vi["yMm"]), f"via:{vi['id']}:{vi['net']}"))

    if not hot_points:
        return {
            "ok": True,
            "schemaVersion": COOPT_SCHEMA_VERSION,
            "hasBlockageFeedback": False,
            "affectedNets": sorted(affected_nets),
            "hotPoints": [],
            "localRerouteRegionMm": None,
            "movableResistors": [],
            "coupledCapacitors": [],
            "protectedComponents": sorted(c["designator"] for c in comps if _is_protected_component(c, locks)),
            "untouchedUnrelatedNets": sorted((snap.get("nets") or {}).keys()),
            "protectedNetDigests": {n: _net_geometry_digest(snap, n) for n in sorted((snap.get("nets") or {}).keys())},
        }

    # Build local reroute bounding box tightly enclosing hot points + margin (clamped to board)
    board_bb = (snap.get("boardOutline") or {}).get("bboxMm")
    xs = [p[0] for p in hot_points]
    ys = [p[1] for p in hot_points]
    r_xmin = min(xs) - region_margin_mm
    r_xmax = max(xs) + region_margin_mm
    r_ymin = min(ys) - region_margin_mm
    r_ymax = max(ys) + region_margin_mm
    if board_bb:
        r_xmin = max(board_bb["xminMm"], r_xmin)
        r_xmax = min(board_bb["xmaxMm"], r_xmax)
        r_ymin = max(board_bb["yminMm"], r_ymin)
        r_ymax = min(board_bb["ymaxMm"], r_ymax)
    local_region = {
        "xminMm": _r4(r_xmin),
        "yminMm": _r4(r_ymin),
        "xmaxMm": _r4(r_xmax),
        "ymaxMm": _r4(r_ymax),
    }

    movable_resistors: List[Dict[str, Any]] = []
    coupled_caps: List[Dict[str, Any]] = []
    protected_comps: List[str] = []

    # Step 1: Identify movable resistors directly attached to affected nets or sitting within search_radius of hot points
    res_coords: List[Tuple[str, float, float]] = []
    for c in comps:
        des = c["designator"]
        if _is_protected_component(c, locks):
            protected_comps.append(des)
            continue
        if c.get("dnp") or c.get("xMm") is None or c.get("yMm") is None:
            continue
        cx, cy = float(c["xMm"]), float(c["yMm"])
        c_nets = {p.get("net") or "" for p in (c.get("pads") or []) if p.get("net")}
        min_d_hot = min(_dist((cx, cy), (hx, hy)) for hx, hy, _ in hot_points)
        touches_aff = bool(c_nets & affected_nets)

        if RESISTOR_MOVABLE_RX.match(des) and (touches_aff or min_d_hot <= search_radius_mm):
            # Find anchor target endpoint (e.g., locked IMU FSYNC pad) on the shared affected net
            anchor_pts: List[Tuple[str, float, float]] = []
            for anet in sorted(c_nets & affected_nets):
                for oc in comps:
                    if oc["designator"] == des:
                        continue
                    for op in oc.get("pads") or []:
                        if op.get("net") == anet and op.get("xMm") is not None and op.get("yMm") is not None:
                            if _is_protected_component(oc, locks):
                                anchor_pts.append((f"{oc['designator']}.{op['pad']}", float(op["xMm"]), float(op["yMm"])))
            reasons: List[str] = []
            if touches_aff:
                reasons.append(f"directly connected to affected net(s) {sorted(c_nets & affected_nets)}")
            if min_d_hot <= search_radius_mm:
                reasons.append(f"within {min_d_hot:.2f} mm of CP4 blockage/via point")
            target_xy = None
            if anchor_pts:
                ax = sum(p[1] for p in anchor_pts) / len(anchor_pts)
                ay = sum(p[2] for p in anchor_pts) / len(anchor_pts)
                target_xy = {"xMm": _r4(ax), "yMm": _r4(ay), "anchorPads": [p[0] for p in anchor_pts]}
            movable_resistors.append(
                {
                    "designator": des,
                    "currentCoordsMm": {"xMm": cx, "yMm": cy},
                    "currentRotationDeg": c.get("rotationDeg"),
                    "nets": sorted(c_nets),
                    "affectedNets": sorted(c_nets & affected_nets),
                    "distanceToBlockageMm": _r4(min_d_hot),
                    "targetAnchor": target_xy,
                    "reason": "; ".join(reasons),
                }
            )
            res_coords.append((des, cx, cy))
            # Expand local reroute region to include movable resistor + its anchor
            local_region["xminMm"] = _r4(min(local_region["xminMm"], cx - 2.0))
            local_region["xmaxMm"] = _r4(max(local_region["xmaxMm"], cx + 2.0))
            local_region["yminMm"] = _r4(min(local_region["yminMm"], cy - 2.0))
            local_region["ymaxMm"] = _r4(max(local_region["ymaxMm"], cy + 2.0))

    # Step 2: Identify coupled adjacent capacitors (e.g., C25/C28) inside the local corridor / near movable resistors!
    for c in comps:
        des = c["designator"]
        if _is_protected_component(c, locks) or c.get("dnp") or c.get("xMm") is None or c.get("yMm") is None:
            continue
        if not CAP_MOVABLE_RX.match(des):
            continue
        cx, cy = float(c["xMm"]), float(c["yMm"])
        in_region = (
            local_region["xminMm"] - 1.5 <= cx <= local_region["xmaxMm"] + 1.5
            and local_region["yminMm"] - 1.5 <= cy <= local_region["ymaxMm"] + 1.5
        )
        near_res = [rdes for rdes, rx, ry in res_coords if _dist((cx, cy), (rx, ry)) <= search_radius_mm]
        min_d_hot = min(_dist((cx, cy), (hx, hy)) for hx, hy, _ in hot_points)
        if in_region or near_res or min_d_hot <= search_radius_mm * 0.75:
            coupled_caps.append(
                {
                    "designator": des,
                    "currentCoordsMm": {"xMm": cx, "yMm": cy},
                    "currentRotationDeg": c.get("rotationDeg"),
                    "nearMovableResistors": sorted(near_res),
                    "distanceToBlockageMm": _r4(min_d_hot),
                    "reason": f"Adjacent passive capacitor in local routing corridor (near {sorted(near_res) or 'blockage'}); eligible for coordinated shift",
                }
            )

    # Identify unrelated nets OUTSIDE the local reroute region so they are strictly protected from rip-up!
    all_nets = sorted((snap.get("nets") or {}).keys())
    local_nets: Set[str] = set(affected_nets)
    for mitem in movable_resistors:
        local_nets.update(mitem["nets"])
    for citem in coupled_caps:
        cc = next((x for x in comps if x["designator"] == citem["designator"]), None)
        if cc:
            for p in cc.get("pads") or []:
                if p.get("net") and not POWER_NET_RX.match(p["net"]) and not GND_NET_RX.match(p["net"]):
                    local_nets.add(p["net"])

    def _seg_intersects_box(x1: float, y1: float, x2: float, y2: float, bb: Dict[str, float]) -> bool:
        xlo, xhi = bb["xminMm"], bb["xmaxMm"]
        ylo, yhi = bb["yminMm"], bb["ymaxMm"]
        if max(x1, x2) < xlo or min(x1, x2) > xhi or max(y1, y2) < ylo or min(y1, y2) > yhi:
            return False
        if (xlo <= x1 <= xhi and ylo <= y1 <= yhi) or (xlo <= x2 <= xhi and ylo <= y2 <= yhi):
            return True
        # Liang-Barsky clip test for segment passing straight through box without endpoints inside
        dx, dy = x2 - x1, y2 - y1
        t0, t1 = 0.0, 1.0
        for p_v, q_v in ((-dx, x1 - xlo), (dx, xhi - x1), (-dy, y1 - ylo), (dy, yhi - y1)):
            if abs(p_v) < 1e-12:
                if q_v < 0:
                    return False
            else:
                r = q_v / p_v
                if p_v < 0:
                    if r > t1:
                        return False
                    t0 = max(t0, r)
                else:
                    if r < t0:
                        return False
                    t1 = min(t1, r)
        return t0 <= t1

    unrelated_nets: List[str] = []
    for n in all_nets:
        if n in local_nets or POWER_NET_RX.match(n) or GND_NET_RX.match(n):
            continue
        # If no track, arc, or via of net `n` enters/crosses local_region, it is 100% outside local reroute scope!
        ntrks = [t for t in (snap.get("tracks") or []) if t.get("net") == n]
        narcs = [a for a in (snap.get("arcs") or []) if a.get("net") == n]
        nvias = [v for v in (snap.get("vias") or []) if v.get("net") == n]
        touches_region = (
            any(_seg_intersects_box(t["x1Mm"], t["y1Mm"], t["x2Mm"], t["y2Mm"], local_region) for t in ntrks)
            or any(
                local_region["xminMm"] <= v["xMm"] <= local_region["xmaxMm"]
                and local_region["yminMm"] <= v["yMm"] <= local_region["ymaxMm"]
                for v in nvias
            )
            or any(
                local_region["xminMm"] <= (a.get("cxMm", 0.0) + a.get("radiusMm", 0.0))
                and (a.get("cxMm", 0.0) - a.get("radiusMm", 0.0)) <= local_region["xmaxMm"]
                and local_region["yminMm"] <= (a.get("cyMm", 0.0) + a.get("radiusMm", 0.0))
                and (a.get("cyMm", 0.0) - a.get("radiusMm", 0.0)) <= local_region["ymaxMm"]
                for a in narcs
            )
        )
        if not touches_region:
            unrelated_nets.append(n)

    return {
        "ok": True,
        "schemaVersion": COOPT_SCHEMA_VERSION,
        "hasBlockageFeedback": True,
        "affectedNets": sorted(affected_nets),
        "hotPoints": [{"xMm": _r4(x), "yMm": _r4(y), "reason": r} for x, y, r in hot_points],
        "localRerouteRegionMm": local_region,
        "movableResistors": movable_resistors,
        "coupledCapacitors": coupled_caps,
        "protectedComponents": sorted(set(protected_comps)),
        "untouchedUnrelatedNets": sorted(unrelated_nets),
        "protectedNetDigests": {n: _net_geometry_digest(snap, n) for n in sorted(unrelated_nets)},
    }


def _collect_multidim_metrics(
    snap: Dict[str, Any],
    constraints_or_path: Any,
    target_nets: Sequence[str],
) -> Dict[str, Any]:
    """Collect target signals, peripheral bus nets (I2C/SPI/CAN), decoupling & return path metrics."""
    from .constraints import validate_constraints

    c_rep = validate_constraints(constraints_or_path, snapshot=snap) if constraints_or_path is not None else None
    c_raw = {"constraints": c_rep["constraints"]} if isinstance(c_rep, dict) else None
    tr = analyze_traces(snap, constraints_data=c_raw) if snap["completeness"]["supportsAnalysis"].get("traceAudit") else None
    rp = analyze_return_path(snap) if snap["completeness"]["supportsAnalysis"].get("copperFillAudit") else None
    dec = analyze_decoupling_pairing(snap, constraints_rep=c_rep, stage="CP4")
    nets_map = (tr or {}).get("nets") or {}

    def _net_stat(n: str) -> Dict[str, Any]:
        rec = nets_map.get(n) or {}
        return {
            "planarCopperMm": rec.get("totalPlanarCopperMm"),
            "viaCount": rec.get("viaCount"),
            "openNet": bool(rec.get("openNet")),
        }

    target_stats = {n: _net_stat(n) for n in sorted(set(target_nets)) if n in nets_map}
    bus_stats = {
        n: _net_stat(n)
        for n in sorted(nets_map.keys())
        if n not in target_stats and BUS_TRACK_NET_RX.search(n)
    }
    return {
        "targetSignals": target_stats,
        "busSignals": bus_stats,
        "returnPathInterruptionCount": int((rp or {}).get("summary", {}).get("referenceInterruptionCount", 0)) if rp and rp.get("verified") else None,
        "decouplingStatus": dec.get("decouplingStatus"),
        "decouplingCp4IssueCount": len(dec.get("cp4Findings") or []),
        "openNetCount": int((tr or {}).get("summary", {}).get("openNetCount", 0)) if tr and tr.get("verified") else None,
        "drcErrorCount": ((snap.get("drc") or {}).get("errorCount") if isinstance(snap.get("drc"), dict) else None),
    }


def _compute_multidim_regressions(base_m: Dict[str, Any], cand_m: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (improvements, regressions) comparing candidate against baseline across ALL tracked domains."""
    improvements: List[Dict[str, Any]] = []
    regressions: List[Dict[str, Any]] = []

    for group_k in ("targetSignals", "busSignals"):
        b_map = base_m.get(group_k) or {}
        c_map = cand_m.get(group_k) or {}
        for net in sorted(set(b_map.keys()) & set(c_map.keys())):
            b_open, c_open = bool(b_map[net].get("openNet")), bool(c_map[net].get("openNet"))
            if b_open and not c_open:
                improvements.append(
                    {
                        "domain": group_k,
                        "net": net,
                        "before": b_map[net],
                        "after": c_map[net],
                        "message": f"{net} improved: open net routed cleanly ({c_map[net].get('planarCopperMm')} mm)",
                    }
                )
                continue
            if not b_open and c_open:
                regressions.append(
                    {
                        "domain": group_k,
                        "net": net,
                        "before": b_map[net],
                        "after": c_map[net],
                        "message": f"{net} degraded: became OPEN/unrouted",
                    }
                )
                continue
            b_len, c_len = b_map[net].get("planarCopperMm"), c_map[net].get("planarCopperMm")
            b_via, c_via = b_map[net].get("viaCount"), c_map[net].get("viaCount")
            if b_len is not None and c_len is not None:
                d_len = _r4(c_len - b_len)
                d_via = (int(c_via) - int(b_via)) if (b_via is not None and c_via is not None) else 0
                if d_len > 0.05 or d_via > 0:
                    regressions.append(
                        {
                            "domain": group_k,
                            "net": net,
                            "deltaLengthMm": d_len,
                            "deltaViaCount": d_via,
                            "before": b_map[net],
                            "after": c_map[net],
                            "message": f"{net} degraded: length {b_len} -> {c_len} mm ({d_len:+.2f} mm), vias {b_via} -> {c_via} ({d_via:+d})",
                        }
                    )
                elif d_len < -0.05 or d_via < 0:
                    improvements.append(
                        {
                            "domain": group_k,
                            "net": net,
                            "deltaLengthMm": d_len,
                            "deltaViaCount": d_via,
                            "before": b_map[net],
                            "after": c_map[net],
                            "message": f"{net} improved: length {b_len} -> {c_len} mm ({d_len:+.2f} mm), vias {b_via} -> {c_via} ({d_via:+d})",
                        }
                    )

    b_on, c_on = base_m.get("openNetCount"), cand_m.get("openNetCount")
    if b_on is not None and c_on is not None:
        if c_on > b_on:
            regressions.append({"domain": "connectivity", "deltaOpenNets": c_on - b_on, "message": f"Open nets increased {b_on} -> {c_on}"})
        elif c_on < b_on:
            improvements.append({"domain": "connectivity", "deltaOpenNets": c_on - b_on, "message": f"Open nets reduced {b_on} -> {c_on}"})

    b_rp, c_rp = base_m.get("returnPathInterruptionCount"), cand_m.get("returnPathInterruptionCount")
    if b_rp is not None and c_rp is not None:
        if c_rp > b_rp:
            regressions.append({"domain": "return_path", "deltaInterruptions": c_rp - b_rp, "message": f"Return-path interruptions increased {b_rp} -> {c_rp}"})
        elif c_rp < b_rp:
            improvements.append({"domain": "return_path", "deltaInterruptions": c_rp - b_rp, "message": f"Return-path interruptions reduced {b_rp} -> {c_rp}"})

    b_dc, c_dc = base_m.get("decouplingCp4IssueCount", 0), cand_m.get("decouplingCp4IssueCount", 0)
    if c_dc > b_dc:
        regressions.append({"domain": "decoupling", "deltaIssues": c_dc - b_dc, "message": f"Decoupling CP4 issues increased {b_dc} -> {c_dc}"})
    elif c_dc < b_dc:
        improvements.append({"domain": "decoupling", "deltaIssues": c_dc - b_dc, "message": f"Decoupling CP4 issues reduced {b_dc} -> {c_dc}"})

    return improvements, regressions


def co_optimize_from_cp4_feedback(
    snapshot_or_path: Any,
    *,
    cp4_evidence: Optional[Dict[str, Any]] = None,
    constraints_or_path: Any = None,
    seed: int = 42,
    trial_router: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Issue #31: Feedback-driven placement+routing co-optimization on isolated copies.

    Compares 4 controlled variants against preserved `baseline`:
      1. `baseline` (original placement & routing preserved verbatim)
      2. `move_resistors_only` (align/shift only inferred movable resistors)
      3. `move_resistors_and_caps` (co-shift adjacent capacitors + movable resistors)
      4. `reroute_only` (zero component moves; local reroute only inside localRerouteRegionMm)

    Strictly verifies rebuilt copper pours, DRC=0, 0 open nets, and intact
    protected components + untouched unrelated net digests before accepting any
    candidate. Falls back to advisory-only mode when `trial_router` is None.
    """
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"seed must be an integer (got {seed!r})")
    base_snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    feedback = analyze_cp4_blockage_feedback(base_snap, cp4_evidence=cp4_evidence)
    base_comps = sorted(copy.deepcopy(base_snap.get("components") or []), key=lambda c: c["designator"])
    rot_conv = str(base_snap.get("rotationConvention") or "ccw_deg")
    bottom_mirror = str(base_snap.get("bottomMirrorConvention") or "none")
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

    rng = random.Random(int(seed))
    mov_res_by_des = {m["designator"]: m for m in feedback["movableResistors"]}
    coup_cap_des = [m["designator"] for m in feedback["coupledCapacitors"]]

    def _try_move_resistors(comps_in: List[Dict[str, Any]], allow_shift_caps: bool) -> Tuple[List[Dict[str, Any]], List[str]]:
        cur = copy.deepcopy(comps_in)
        changes: List[str] = []

        # If coordinated cap shift allowed, gently nudge coupled caps away from target resistor corridors first
        if allow_shift_caps:
            for cdes in coup_cap_des:
                idx_c = next((i for i, cc in enumerate(cur) if cc["designator"] == cdes), None)
                if idx_c is None:
                    continue
                cap = cur[idx_c]
                # Try deterministic seeded escape offsets (left/up/down/right) to clear corridor
                offsets = [(-2.0, 0.0), (0.0, 2.0), (0.0, -2.0), (-1.5, 1.5), (-1.5, -1.5), (2.0, 0.0)]
                rng.shuffle(offsets)
                for dx, dy in offsets:
                    trial = _translate_comp(cap, dx, dy)
                    test_l = list(cur)
                    test_l[idx_c] = trial
                    ok_l, _ = _placement_legal(test_l, board_bb, board_poly, keepouts, slots_polys, locks)
                    if ok_l:
                        cur[idx_c] = trial
                        changes.append(f"cap_shift:{cdes}({dx:+.2f},{dy:+.2f})")
                        break

        for rdes in sorted(mov_res_by_des.keys()):
            idx_r = next((i for i, cc in enumerate(cur) if cc["designator"] == rdes), None)
            if idx_r is None:
                continue
            rmeta = mov_res_by_des[rdes]
            rcomp = cur[idx_r]
            target = rmeta.get("targetAnchor")

            best_comp = rcomp
            best_note: Optional[str] = None
            cur_rot = float(rcomp.get("rotationDeg") or 0.0) % 360.0
            cand_rots = [0.0, 90.0] if abs(cur_rot) > 1e-3 else [0.0, 90.0, 180.0]

            for trot in cand_rots:
                base_r = _apply_rotation_to_comp(rcomp, trot, rot_conv=rot_conv, bottom_mirror=bottom_mirror)
                if target is not None:
                    # Step along the actual resistor->anchor approach side (not hardcoded -X!)
                    vx = base_r["xMm"] - float(target["xMm"])
                    vy = base_r["yMm"] - float(target["yMm"])
                    vnorm = math.hypot(vx, vy)
                    ux = (vx / vnorm) if vnorm > 1e-4 else -1.0
                    uy = (vy / vnorm) if vnorm > 1e-4 else 0.0
                    tx = float(target["xMm"]) + (ux * 2.0 if abs(ux) >= 0.35 else (-2.0 if vx <= 0 else 2.0))
                    ty = float(target["yMm"])
                    dx_full = tx - base_r["xMm"]
                    dy_full = ty - base_r["yMm"]
                    cand_steps = [
                        (dx_full, dy_full),
                        (dx_full, dy_full + 1.2),
                        (dx_full, dy_full - 1.2),
                        (dx_full * 0.7, dy_full * 0.7),
                        (dx_full * 0.4, dy_full * 0.4),
                        (0.0, 0.0),
                    ]
                else:
                    cand_steps = [(0.0, 0.0)]

                for dx, dy in cand_steps:
                    moved = _translate_comp(base_r, dx, dy)
                    test_l = list(cur)
                    test_l[idx_r] = moved
                    ok_l, _ = _placement_legal(test_l, board_bb, board_poly, keepouts, slots_polys, locks)
                    if ok_l:
                        moved_dist = math.hypot(moved["xMm"] - rcomp["xMm"], moved["yMm"] - rcomp["yMm"])
                        rot_changed = abs((float(moved.get("rotationDeg") or 0.0) - cur_rot) % 360.0) > 1e-3
                        if moved_dist > 0.05 or rot_changed:
                            best_comp = moved
                            best_note = (
                                f"res_move:{rdes}({rcomp['xMm']:.2f},{rcomp['yMm']:.2f}@{cur_rot:.0f}deg"
                                f"->{moved['xMm']:.2f},{moved['yMm']:.2f}@{float(moved.get('rotationDeg') or 0.0):.0f}deg)"
                            )
                            break
                if best_note:
                    break
            if best_note:
                cur[idx_r] = best_comp
                changes.append(best_note)
        return cur, changes

    def _make_copy(comps_new: List[Dict[str, Any]]) -> Dict[str, Any]:
        s = copy.deepcopy(base_snap)
        s.pop("contentDigest", None)
        s["components"] = comps_new
        return load_pcb_snapshot(s)

    comps_res_only, ch_res_only = _try_move_resistors(base_comps, allow_shift_caps=False)
    comps_res_caps, ch_res_caps = _try_move_resistors(base_comps, allow_shift_caps=True)

    variants = [
        {
            "candidateId": "baseline",
            "mode": "baseline",
            "changes": [],
            "snapshot": copy.deepcopy(base_snap),
        },
        {
            "candidateId": "move_resistors_only",
            "mode": "move_resistors_only",
            "changes": ch_res_only,
            "snapshot": _make_copy(comps_res_only),
        },
        {
            "candidateId": "move_resistors_and_caps",
            "mode": "move_resistors_and_caps",
            "changes": ch_res_caps,
            "snapshot": _make_copy(comps_res_caps),
        },
        {
            "candidateId": "reroute_only",
            "mode": "reroute_only",
            "changes": ["local_reroute_only_fixed_placement"],
            "snapshot": copy.deepcopy(base_snap),
        },
    ]

    base_metrics = _collect_multidim_metrics(base_snap, constraints_or_path, feedback["affectedNets"])
    base_score_cp4 = score_pcb(base_snap, constraints_or_path=constraints_or_path, stage="CP4", candidate_id="baseline")
    has_base_pours = bool(base_snap.get("filledCopper") or base_snap.get("pourBoundaries"))

    # Advisory-only mode when no router is supplied!
    if trial_router is None:
        advisory_variants = []
        for v in variants:
            hpwl, cross = _estimate_board_hpwl_and_crossings(v["snapshot"]["components"])
            advisory_variants.append(
                {
                    "candidateId": v["candidateId"],
                    "mode": v["mode"],
                    "changes": v["changes"],
                    "cp3SignalHpwlMm": hpwl,
                    "cp3FlylineCrossings": cross,
                    "routedVerificationPerformed": False,
                }
            )
        return {
            "ok": True,
            "readOnly": True,
            "userDesignModified": False,
            "mode": "advisory_only_no_router",
            "schemaVersion": COOPT_SCHEMA_VERSION,
            "seed": int(seed),
            "feedback": feedback,
            "baselineMetrics": base_metrics,
            "recommendedCandidateId": "baseline",
            "variants": advisory_variants,
            "note": "No trial_router supplied; emitted movable passives, local reroute scope, and CP3 suggestions only.",
        }

    # Execute isolated-copy trial routing for non-baseline variants and enforce strict acceptance gates!
    strategy_plan = build_routing_strategy(base_snap, constraints_or_path=constraints_or_path)
    strategy_with_scope = {
        **strategy_plan,
        "localRerouteRegionMm": feedback["localRerouteRegionMm"],
        "affectedNets": feedback["affectedNets"],
        "untouchedUnrelatedNets": feedback["untouchedUnrelatedNets"],
    }

    evaluated_variants: List[Dict[str, Any]] = []
    cp4_reports: List[Dict[str, Any]] = [base_score_cp4]
    accepted_ids: Set[str] = {"baseline"}

    evaluated_variants.append(
        {
            "candidateId": "baseline",
            "mode": "baseline",
            "changes": [],
            "accepted": True,
            "rejectionReasons": [],
            "metrics": base_metrics,
            "improvements": [],
            "regressions": [],
            "scoreReport": base_score_cp4,
        }
    )

    for v in variants[1:]:
        iso_copy = copy.deepcopy(v["snapshot"])
        try:
            t_res = trial_router(iso_copy, {**strategy_with_scope, "cooptMode": v["mode"]})
        except Exception as exc:
            t_res = {"status": "failed", "error": str(exc), "snapshot": None}

        r_status = str((t_res or {}).get("status") or "failed").strip().lower()
        r_raw = (t_res or {}).get("snapshot")
        rej_reasons: List[str] = []

        if r_status != "completed" or not isinstance(r_raw, dict):
            rej_reasons.append(f"TRIAL_ROUTER_STATUS:{r_status}")
            evaluated_variants.append(
                {
                    "candidateId": v["candidateId"],
                    "mode": v["mode"],
                    "changes": v["changes"],
                    "accepted": False,
                    "rejectionReasons": rej_reasons,
                    "metrics": None,
                    "improvements": [],
                    "regressions": [],
                    "scoreReport": None,
                }
            )
            continue

        re_in = copy.deepcopy(r_raw)
        re_in.pop("contentDigest", None)
        try:
            routed_snap = load_pcb_snapshot(re_in)
        except Exception as exc:
            rej_reasons.append(f"MALFORMED_ROUTER_SNAPSHOT:{exc}")
            evaluated_variants.append(
                {
                    "candidateId": v["candidateId"],
                    "mode": v["mode"],
                    "changes": v["changes"],
                    "accepted": False,
                    "rejectionReasons": rej_reasons,
                    "metrics": None,
                    "improvements": [],
                    "regressions": [],
                    "scoreReport": None,
                }
            )
            continue

        # Gate 1: Outline, constraints/nets/keepouts/locks, & expected component placement preserved
        out_ok, _ = _outline_matches(base_snap.get("boardOutline"), routed_snap.get("boardOutline"))
        if not out_ok:
            rej_reasons.append("BOARD_OUTLINE_MODIFIED")
        plc_ok, plc_err = _components_placement_preserved(v["snapshot"]["components"], routed_snap["components"])
        if not plc_ok:
            rej_reasons.append(f"PLACEMENT_MUTATED_BY_ROUTER:{plc_err}")
        cn_ok, cn_err = _constraints_and_nets_preserved(v["snapshot"], routed_snap)
        if not cn_ok:
            rej_reasons.append(f"CONSTRAINTS_OR_NETS_MUTATED_BY_ROUTER:{cn_err}")

        # Gate 2: Untouched unrelated nets outside local region MUST keep identical geometry digest!
        for unet, exp_dig in (feedback.get("protectedNetDigests") or {}).items():
            act_dig = _net_geometry_digest(routed_snap, unet)
            if act_dig != exp_dig:
                rej_reasons.append(f"UNRELATED_NET_RIPPED_UP:{unet}")

        # Gate 3: Rebuilt copper pours (including non-empty filledCopper if baseline had fills), DRC=0, 0 open nets
        if has_base_pours and (
            not routed_snap["completeness"]["supportsAnalysis"].get("copperFillAudit")
            or (bool(base_snap.get("filledCopper")) and not bool(routed_snap.get("filledCopper")))
        ):
            rej_reasons.append("COPPER_POURS_NOT_REBUILT")
        c_metrics = _collect_multidim_metrics(routed_snap, constraints_or_path, feedback["affectedNets"])
        if c_metrics.get("drcErrorCount") != 0:
            rej_reasons.append(f"DRC_NONZERO_OR_MISSING:{c_metrics.get('drcErrorCount')}")
        if c_metrics.get("openNetCount") != 0:
            rej_reasons.append(f"OPEN_NETS_REMAINING:{c_metrics.get('openNetCount')}")

        c_score = score_pcb(routed_snap, constraints_or_path=constraints_or_path, stage="CP4", candidate_id=v["candidateId"])
        if c_score["hardSummary"]["failCount"] > 0 or c_score["hardSummary"]["unknownCount"] > 0:
            rej_reasons.append(f"CP4_HARD_GATE_BLOCKED:{c_score['verdict']}")

        impr, regr = _compute_multidim_regressions(base_metrics, c_metrics)
        is_accepted = len(rej_reasons) == 0
        if is_accepted:
            accepted_ids.add(v["candidateId"])
            cp4_reports.append(c_score)

        evaluated_variants.append(
            {
                "candidateId": v["candidateId"],
                "mode": v["mode"],
                "changes": v["changes"],
                "accepted": is_accepted,
                "rejectionReasons": rej_reasons,
                "metrics": c_metrics,
                "improvements": impr,
                "regressions": regr,
                "scoreReport": c_score,
            }
        )

    comparison = compare_pcb_candidates(cp4_reports) if len(cp4_reports) >= 2 else None
    recommended_id = "baseline"
    if comparison and comparison.get("autoWinner") and comparison["autoWinner"] in accepted_ids:
        # Only replace baseline if the winner strictly improves over baseline (not a tie or regression-only!)
        if comparison["autoWinner"] != "baseline":
            win_entry = next(x for x in evaluated_variants if x["candidateId"] == comparison["autoWinner"])
            if win_entry["improvements"]:
                recommended_id = comparison["autoWinner"]
    elif comparison and comparison.get("comparable") and comparison.get("evidenceComparable") and comparison.get("isTie"):
        # ONLY break genuine evidence-comparable ties computed by compare_pcb_candidates (strictly preserving anti-gaming!).
        # If multiple passing variants tied for #1 while strictly beating baseline (e.g. baseline was HARD_FAIL),
        # deterministically prefer the minimal-perturbation passing variant instead of keeping a failing baseline!
        eligible_ids = {
            r["candidateId"]
            for r in (comparison.get("ranking") or [])
            if r.get("autoSelectEligible") and r.get("candidateId") in accepted_ids
        }
        tied_top = [cid for cid in (comparison.get("tiedCandidateIds") or []) if cid in eligible_ids]
        if tied_top and "baseline" not in tied_top:
            improved_top = [
                x
                for x in evaluated_variants
                if x["candidateId"] in tied_top and x["improvements"] and not x["regressions"]
            ]
            if improved_top:
                improved_top.sort(
                    key=lambda x: (
                        len(x.get("changes") or []),
                        0 if x["candidateId"] == "reroute_only" else 1,
                        x["candidateId"],
                    )
                )
                recommended_id = improved_top[0]["candidateId"]

    return {
        "ok": True,
        "readOnly": True,
        "userDesignModified": False,
        "mode": "cp4_verified_co_optimization",
        "schemaVersion": COOPT_SCHEMA_VERSION,
        "seed": int(seed),
        "feedback": feedback,
        "baselineMetrics": base_metrics,
        "recommendedCandidateId": recommended_id,
        "comparison": comparison,
        "variants": evaluated_variants,
    }
