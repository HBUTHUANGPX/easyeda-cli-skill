"""
Issue #10: Explainable CP3 / CP4 PCB quality scoring, hard-gate isolation,
coverage-separated conservative vs verified scoring, double-penalty prevention,
and anti-gaming candidate comparison.

Hard guarantees:
- Separates hard constraints (`pass | fail | unknown | not_applicable`) from
  soft quality metrics; CP4 hard failures CANNOT be offset by soft scores.
- Any required `unknown` hard gate (including empty/missing DRC, unverified
  trace geometry, or unresolved constraint `pendingConflicts`) blocks
  `autoSelectEligible`.
- CP3 (placement) never enforces CP4 zero-ratline/DRC/routing gates (marks them
  `not_applicable` with explicit reason).
- Fixed applicable total weight `W`:
    coveragePct       = verifiedWeight / W * 100
    conservativeScore = earnedPoints   / W * 100
    verifiedScore     = earnedPoints   / verifiedWeight * 100
  Unmeasured metrics remain inside `W` (NEVER auto-dropped). `not_applicable`
  requires an explicit reason. If `W == 0` or `verifiedWeight == 0`, sets
  `publishable = False` and scores to `None`.
- Per-pair normalized averaging guarantees disconnecting ANY arbitrarily long
  detoured wire can NEVER improve `conservativeScore` or rank.
- `compare_pcb_candidates` enforces identical `(designId, stage, ruleVersion,
  weightProfile, weights, metricSchema)` and ranks verification completeness
  ahead of score whenever evidence sets differ.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .constraints import _finite as _opt_finite, _norm_layer_str, validate_constraints
from .snapshot import load_pcb_snapshot
from .trace_graph import (
    GND_NET_RX,
    POWER_NET_RX,
    _dist,
    _point_in_polygon,
    _polygon_from_region,
    _polygons_overlap,
    _sample_arc_points,
    _segment_intersects_polygon,
    analyze_traces,
)

SCORING_SCHEMA_VERSION = "pcb-score/1.0"
VALID_STAGES = {"CP3", "CP4"}
HARD_STATUSES = {"pass", "fail", "unknown", "not_applicable"}
VALID_DIRECTIONS = {"lower_is_better", "higher_is_better"}

CRITICAL_SIGNAL_RX = re.compile(
    r"(?:CLK|CLOCK|OSC|XTAL|RST|RESET|USB_D|D[PM]$|CAN_|SPI_|I2C_|SDA|SCL|UART_|SWD|JTAG|CTRL|TRIG|OUT\d*|DIFF|RF|ANT)",
    re.IGNORECASE,
)

DEFAULT_CATEGORY_WEIGHTS: Dict[str, float] = {
    "placement": 20.0,
    "critical_paths": 25.0,
    "return_path": 20.0,
    "general_routing": 15.0,
    "mechanical_assembly": 15.0,
    "silkscreen": 5.0,
}


def _r2(v: float) -> float:
    rv = round(float(v), 2)
    return 0.0 if rv == 0.0 else rv


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _req_finite_num(val: Any, label: str) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    return f


def _piecewise_lower_is_better(val: float, best: float, worst: float) -> float:
    """Linear normalization in [0, 1] where <= best => 1.0 and >= worst => 0.0."""
    if not math.isfinite(val):
        raise ValueError(f"Non-finite metric value {val!r}")
    if val <= best:
        return 1.0
    if val >= worst:
        return 0.0
    if abs(worst - best) <= 1e-12:
        return 0.0
    return (worst - val) / (worst - best)


def _piecewise_higher_is_better(val: float, worst: float, best: float) -> float:
    """Linear normalization in [0, 1] where >= best => 1.0 and <= worst => 0.0."""
    if not math.isfinite(val):
        raise ValueError(f"Non-finite metric value {val!r}")
    if val >= best:
        return 1.0
    if val <= worst:
        return 0.0
    if abs(best - worst) <= 1e-12:
        return 0.0
    return (val - worst) / (best - worst)


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs((a - b) % 360.0)
    return min(d, 360.0 - d)


def _parse_endpoint_ref(ep: Any) -> Optional[Tuple[str, str]]:
    """Parse either 'U1.8' or {'designator': 'U1', 'pad': '8'} into ('U1', '8')."""
    if isinstance(ep, str):
        s = ep.strip()
        if "." in s:
            d, p = s.split(".", 1)
            d, p = d.strip(), p.strip()
            if d and p:
                return (d, p)
        return None
    if isinstance(ep, dict):
        d = str(ep.get("designator") or "").strip()
        p = "" if ep.get("pad") is None else str(ep.get("pad")).strip()
        if d and p:
            return (d, p)
    return None


def _parse_pad_pair_ref(ref: Any) -> Optional[Tuple[Tuple[str, str], Tuple[str, str], Optional[str]]]:
    """Parse dict {'from', 'to', 'net'?} OR 2-item list ['C1.1', 'U1.8'] into (ep_a, ep_b, net_opt)."""
    if isinstance(ref, dict):
        ea = _parse_endpoint_ref(ref.get("from"))
        eb = _parse_endpoint_ref(ref.get("to"))
        if ea and eb:
            net_s = str(ref["net"]).strip() if ref.get("net") else None
            return ea, eb, net_s
    elif isinstance(ref, list) and len(ref) == 2:
        ea = _parse_endpoint_ref(ref[0])
        eb = _parse_endpoint_ref(ref[1])
        if ea and eb:
            return ea, eb, None
    return None


def _parse_drc_evidence(drc: Any) -> Tuple[bool, Optional[int], int, int, List[Any], str]:
    """
    Strictly validate DRC evidence dict.
    Returns (valid, eff_error_count, short_count, unrouted_count, errors_list, invalid_reason).
    Rejects empty dicts, None/bool/negative integer fields, and non-list `errors`.
    """
    if not isinstance(drc, dict):
        return False, None, 0, 0, [], "DRC evidence missing"
    has_cnt = "errorCount" in drc and drc["errorCount"] is not None
    has_errs = "errors" in drc and drc["errors"] is not None
    if not has_cnt and not has_errs:
        return False, None, 0, 0, [], "DRC dict lacks valid non-null 'errorCount' or 'errors' list"

    declared_cnt: Optional[int] = None
    if has_cnt:
        ec = drc["errorCount"]
        if isinstance(ec, bool) or not isinstance(ec, int) or ec < 0:
            return False, None, 0, 0, [], f"DRC 'errorCount' must be a non-negative integer (got {ec!r})"
        declared_cnt = ec

    errors_list: List[Any] = []
    if has_errs:
        if not isinstance(drc["errors"], list):
            return False, None, 0, 0, [], f"DRC 'errors' must be a list (got {type(drc['errors']).__name__})"
        errors_list = list(drc["errors"])

    short_cnt = 0
    if "shortCount" in drc:
        sc = drc["shortCount"]
        if sc is None or isinstance(sc, bool) or not isinstance(sc, int) or sc < 0:
            return False, None, 0, 0, [], f"DRC 'shortCount' must be a non-negative integer (got {sc!r})"
        short_cnt = sc

    if "clearanceCount" in drc:
        cc = drc["clearanceCount"]
        if cc is None or isinstance(cc, bool) or not isinstance(cc, int) or cc < 0:
            return False, None, 0, 0, [], f"DRC 'clearanceCount' must be a non-negative integer (got {cc!r})"

    unrouted_cnt = 0
    if "unroutedCount" in drc:
        uc = drc["unroutedCount"]
        if uc is None or isinstance(uc, bool) or not isinstance(uc, int) or uc < 0:
            return False, None, 0, 0, [], f"DRC 'unroutedCount' must be a non-negative integer (got {uc!r})"
        unrouted_cnt = uc

    eff_cnt = max(declared_cnt if declared_cnt is not None else len(errors_list), len(errors_list))
    return True, eff_cnt, short_cnt, unrouted_cnt, errors_list, ""


def _rect_bbox_to_poly(bb: Dict[str, float]) -> List[Dict[str, float]]:
    return [
        {"xMm": bb["xminMm"], "yMm": bb["yminMm"]},
        {"xMm": bb["xmaxMm"], "yMm": bb["yminMm"]},
        {"xMm": bb["xmaxMm"], "yMm": bb["ymaxMm"]},
        {"xMm": bb["xminMm"], "yMm": bb["ymaxMm"]},
    ]


def _bboxes_overlap(a: Dict[str, float], b: Dict[str, float], clearance_mm: float = 0.0) -> bool:
    return not (
        a["xmaxMm"] + clearance_mm <= b["xminMm"]
        or b["xmaxMm"] + clearance_mm <= a["xminMm"]
        or a["ymaxMm"] + clearance_mm <= b["yminMm"]
        or b["ymaxMm"] + clearance_mm <= a["yminMm"]
    )


def _bbox_outside_board(bb: Dict[str, float], board_bb: Dict[str, float], allow_overhang_mm: float) -> float:
    """Return max protrusion outside board bbox beyond `allow_overhang_mm` (0.0 if within)."""
    over_left = board_bb["xminMm"] - bb["xminMm"] - allow_overhang_mm
    over_right = bb["xmaxMm"] - board_bb["xmaxMm"] - allow_overhang_mm
    over_bot = board_bb["yminMm"] - bb["yminMm"] - allow_overhang_mm
    over_top = bb["ymaxMm"] - board_bb["ymaxMm"] - allow_overhang_mm
    return max(0.0, over_left, over_right, over_bot, over_top)


def _comp_effective_bbox(comp: Dict[str, Any]) -> Optional[Dict[str, float]]:
    if isinstance(comp.get("bodyBBoxMm"), dict):
        return comp["bodyBBoxMm"]
    if comp.get("xMm") is not None and comp.get("yMm") is not None:
        return {
            "xminMm": comp["xMm"],
            "yminMm": comp["yMm"],
            "xmaxMm": comp["xMm"],
            "ymaxMm": comp["yMm"],
            "widthMm": 0.0,
            "heightMm": 0.0,
        }
    return None


def _rect_pad_edge_distance(pa: Dict[str, Any], pb: Dict[str, Any]) -> Optional[float]:
    """
    Exact axis-aligned rectangle edge-to-edge distance between two pads.
    Returns None (unverified) if either pad lacks valid coordinates or width/height.
    """
    if (
        pa.get("xMm") is None or pa.get("yMm") is None
        or pb.get("xMm") is None or pb.get("yMm") is None
        or pa.get("widthMm") is None or pa.get("heightMm") is None
        or pb.get("widthMm") is None or pb.get("heightMm") is None
    ):
        return None
    dx = max(0.0, abs(float(pa["xMm"]) - float(pb["xMm"])) - 0.5 * (float(pa["widthMm"]) + float(pb["widthMm"])))
    dy = max(0.0, abs(float(pa["yMm"]) - float(pb["yMm"])) - 0.5 * (float(pa["heightMm"]) + float(pb["heightMm"])))
    return math.hypot(dx, dy)


def _best_pad_pair_distance(
    comp_by_des: Dict[str, Dict[str, Any]],
    ep_a: Tuple[str, str],
    ep_b: Tuple[str, str],
    edge_to_edge: bool,
) -> Optional[Tuple[float, Dict[str, Any], Dict[str, Any]]]:
    """Deterministic shortest center/edge distance across all matching (possibly duplicate-numbered) pads."""
    da, pa_num = ep_a
    db, pb_num = ep_b
    ca = comp_by_des.get(da)
    cb = comp_by_des.get(db)
    if not ca or not cb:
        return None
    pads_a = [p for p in ca.get("pads", []) if p.get("pad") == pa_num]
    pads_b = [p for p in cb.get("pads", []) if p.get("pad") == pb_num]
    best: Optional[Tuple[float, Dict[str, Any], Dict[str, Any]]] = None
    for pa in pads_a:
        for pb in pads_b:
            if edge_to_edge:
                d = _rect_pad_edge_distance(pa, pb)
            else:
                if pa.get("xMm") is None or pa.get("yMm") is None or pb.get("xMm") is None or pb.get("yMm") is None:
                    d = None
                else:
                    d = _dist((pa["xMm"], pa["yMm"]), (pb["xMm"], pb["yMm"]))
            if d is None:
                continue
            if best is None or d < best[0]:
                best = (d, pa, pb)
    return best


def _collect_overhang_allowances(
    snap: Optional[Dict[str, Any]], constraints_rep: Optional[Dict[str, Any]]
) -> Dict[str, float]:
    allow: Dict[str, float] = {}
    if snap:
        for lk in snap.get("mechanicalLocks") or []:
            des = lk.get("designator")
            ov = float(lk.get("allowOverhangMm") or 0.0)
            if des and ov > 0:
                allow[des] = max(allow.get(des, 0.0), ov)
    if constraints_rep:
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            if not app.get("active") or str(c.get("confirmationStatus") or "").strip().lower() == "waived":
                continue
            if str(c.get("measurementMethod") or "").strip().lower() == "overhang_limit":
                target = c.get("target") or {}
                b = c.get("bounds") or {}
                mx = _opt_finite(b.get("max"))
                if str(target.get("kind") or "").strip().lower() == "component" and isinstance(target.get("ref"), str) and mx is not None:
                    val = mx * (0.0254 if str(c.get("unit") or "").lower() == "mil" else 1.0)
                    allow[target["ref"].strip()] = max(allow.get(target["ref"].strip(), 0.0), val)
    return allow


def _evaluate_hard_gates(
    stage: str,
    snap: Optional[Dict[str, Any]],
    constraints_rep: Optional[Dict[str, Any]],
    trace_rep: Optional[Dict[str, Any]],
    external_metrics: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], Set[str]]:
    """
    Evaluate stage-appropriate hard gates.
    Returns (hard_gates_list, hard_penalized_issue_keys) so soft metrics do not
    double-penalize the exact same hard-gate violation.
    """
    gates: List[Dict[str, Any]] = []
    penalized_keys: Set[str] = set()

    # 1) snapshot_integrity
    if snap is None:
        gates.append(
            {
                "id": "hard.snapshot_integrity",
                "status": "unknown",
                "required": True,
                "reason": "No PCB geometry snapshot supplied",
                "violations": [],
            }
        )
    else:
        comp = snap["completeness"]
        bad_issues = [
            i for i in comp.get("incompleteIssues") or []
            if i.get("code") in ("PAGINATION_COUNT_MISMATCH", "MISSING_COPPER_LAYER")
        ]
        cleared_cnt = int(((trace_rep or {}).get("summary") or {}).get("clearedNetAnomalyCount", 0))
        if bad_issues or cleared_cnt > 0:
            vlist = list(bad_issues)
            if cleared_cnt > 0 and trace_rep:
                vlist.extend(
                    a for a in trace_rep.get("anomalies", [])
                    if a.get("code") in ("EMPTY_NETS_MAP", "DECLARED_NET_PIN_CLEARED", "CLEARED_NET_PIN_LIST", "DECLARED_NET_NO_PADS")
                )
            gates.append(
                {
                    "id": "hard.snapshot_integrity",
                    "status": "fail",
                    "required": True,
                    "reason": "Snapshot has pagination count mismatch, omitted copper layer, or cleared net assignments",
                    "violations": vlist,
                }
            )
        else:
            gates.append(
                {
                    "id": "hard.snapshot_integrity",
                    "status": "pass",
                    "required": True,
                    "reason": "Snapshot geometry counts and copper layers passed integrity checks",
                    "violations": [],
                }
            )

    # 2) constraints_valid (unresolved pendingConflicts MUST block autoSelectEligible as 'unknown'!)
    if constraints_rep is None:
        gates.append(
            {
                "id": "hard.constraints_valid",
                "status": "not_applicable",
                "required": False,
                "reason": "No external constraints file supplied",
                "violations": [],
            }
        )
    else:
        if not constraints_rep.get("ok"):
            gates.append(
                {
                    "id": "hard.constraints_valid",
                    "status": "fail",
                    "required": True,
                    "reason": f"Constraints validation failed with {len(constraints_rep.get('fails', []))} error(s)",
                    "violations": constraints_rep.get("fails", []),
                }
            )
        elif int(constraints_rep.get("pendingConflictCount", 0)) > 0:
            gates.append(
                {
                    "id": "hard.constraints_valid",
                    "status": "unknown",
                    "required": True,
                    "reason": (
                        f"{constraints_rep['pendingConflictCount']} unresolved multi-source constraint conflict(s) "
                        "await human precedence decision"
                    ),
                    "violations": list(constraints_rep.get("pendingConflicts") or []),
                }
            )
        else:
            gates.append(
                {
                    "id": "hard.constraints_valid",
                    "status": "pass",
                    "required": True,
                    "reason": f"All {constraints_rep.get('activeCount', 0)} active constraints passed validation",
                    "violations": [],
                }
            )

    # 3) locked_parts_intact (CP3 & CP4)
    lock_specs: List[Dict[str, Any]] = []
    if snap and snap.get("mechanicalLocks") is not None:
        for lk in snap["mechanicalLocks"]:
            lock_specs.append({**lk, "source": "snapshot.mechanicalLocks"})
    if constraints_rep:
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            if not app.get("active") or str(c.get("confirmationStatus") or "").strip().lower() == "waived":
                continue
            if str(c.get("measurementMethod") or "").strip().lower() == "locked_position" and str(c.get("severity") or "").strip().lower() == "hard":
                t = c.get("target") or {}
                b = c.get("bounds") or {}
                bx = _opt_finite(b.get("xMm"))
                by = _opt_finite(b.get("yMm"))
                if str(t.get("kind") or "").strip().lower() == "component" and isinstance(t.get("ref"), str) and bx is not None and by is not None:
                    t_mm = _opt_finite(b.get("tolMm"))
                    t_deg = _opt_finite(b.get("tolDeg"))
                    lock_specs.append(
                        {
                            "designator": t["ref"].strip(),
                            "layer": _norm_layer_str(b.get("layer")),
                            "xMm": bx,
                            "yMm": by,
                            "rotationDeg": _opt_finite(b.get("rotationDeg")),
                            "tolMm": 0.15 if t_mm is None else t_mm,
                            "tolDeg": 1.0 if t_deg is None else t_deg,
                            "source": f"constraint:{c.get('id')}",
                        }
                    )

    if snap is None:
        gates.append(
            {
                "id": "hard.locked_parts_intact",
                "status": "unknown",
                "required": True,
                "reason": "Cannot verify locked components without snapshot",
                "violations": [],
            }
        )
    elif snap.get("mechanicalLocks") is None and not lock_specs:
        gates.append(
            {
                "id": "hard.locked_parts_intact",
                "status": "unknown",
                "required": True,
                "reason": "Snapshot missing 'mechanicalLocks' section and no locked_position constraints supplied",
                "violations": [],
            }
        )
    elif not lock_specs:
        gates.append(
            {
                "id": "hard.locked_parts_intact",
                "status": "not_applicable",
                "required": False,
                "reason": "No mechanically locked components declared for this board",
                "violations": [],
            }
        )
    else:
        comp_by_des = {c["designator"]: c for c in snap.get("components") or []}
        lock_viols: List[Dict[str, Any]] = []
        for lk in lock_specs:
            des = lk["designator"]
            c = comp_by_des.get(des)
            if c is None:
                lock_viols.append(
                    {
                        "code": "LOCKED_PART_MISSING",
                        "designator": des,
                        "source": lk["source"],
                        "message": f"Locked component '{des}' missing from PCB snapshot",
                    }
                )
                continue
            tol_mm = 0.15 if lk.get("tolMm") is None else float(lk["tolMm"])
            tol_deg = 1.0 if lk.get("tolDeg") is None else float(lk["tolDeg"])
            if c.get("xMm") is None or c.get("yMm") is None:
                lock_viols.append(
                    {
                        "code": "LOCKED_PART_MISSING_COORDS",
                        "designator": des,
                        "source": lk["source"],
                        "message": f"Locked component '{des}' has no coordinates",
                    }
                )
                continue
            delta_mm = _dist((c["xMm"], c["yMm"]), (lk["xMm"], lk["yMm"]))
            if delta_mm > tol_mm + 1e-6:
                lock_viols.append(
                    {
                        "code": "LOCKED_PART_MOVED",
                        "designator": des,
                        "source": lk["source"],
                        "expectedMm": {"xMm": lk["xMm"], "yMm": lk["yMm"]},
                        "actualMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                        "deltaMm": _r4(delta_mm),
                        "tolMm": tol_mm,
                        "message": f"Locked component '{des}' moved by {delta_mm:.3f} mm (tol {tol_mm} mm)",
                    }
                )
            if lk.get("layer") and c.get("layer") != lk["layer"]:
                lock_viols.append(
                    {
                        "code": "LOCKED_PART_LAYER_CHANGED",
                        "designator": des,
                        "source": lk["source"],
                        "expectedLayer": lk["layer"],
                        "actualLayer": c.get("layer"),
                        "message": f"Locked component '{des}' moved to layer '{c.get('layer')}' (expected '{lk['layer']}')",
                    }
                )
            if lk.get("rotationDeg") is not None:
                if c.get("rotationDeg") is None:
                    lock_viols.append(
                        {
                            "code": "LOCKED_PART_MISSING_ROTATION",
                            "designator": des,
                            "source": lk["source"],
                            "expectedDeg": lk["rotationDeg"],
                            "actualDeg": None,
                            "message": f"Locked component '{des}' requires rotation {lk['rotationDeg']} deg but snapshot rotation is missing",
                        }
                    )
                else:
                    ang_d = _angle_diff_deg(float(c["rotationDeg"]), float(lk["rotationDeg"]))
                    if ang_d > tol_deg + 1e-6:
                        lock_viols.append(
                            {
                                "code": "LOCKED_PART_ROTATED",
                                "designator": des,
                                "source": lk["source"],
                                "expectedDeg": lk["rotationDeg"],
                                "actualDeg": c["rotationDeg"],
                                "deltaDeg": _r4(ang_d),
                                "message": f"Locked component '{des}' rotated by {ang_d:.2f} deg (tol {tol_deg} deg)",
                            }
                        )
        gates.append(
            {
                "id": "hard.locked_parts_intact",
                "status": "pass" if not lock_viols else "fail",
                "required": True,
                "reason": "All locked parts intact" if not lock_viols else f"{len(lock_viols)} locked component violation(s)",
                "violations": lock_viols,
            }
        )

    # 4) keepout_and_outline_clear (CP3 & CP4)
    if snap is None or not snap["completeness"]["supportsAnalysis"].get("keepoutAudit"):
        gates.append(
            {
                "id": "hard.keepout_and_outline_clear",
                "status": "unknown",
                "required": True,
                "reason": "Missing boardOutline or keepouts section in snapshot",
                "violations": [],
            }
        )
    else:
        ko_viols: List[Dict[str, Any]] = []
        board_bb = (snap.get("boardOutline") or {}).get("bboxMm")
        board_poly = (snap.get("boardOutline") or {}).get("polygon") or []
        allow_overhang = _collect_overhang_allowances(snap, constraints_rep)

        # Component outline overhang check (honoring legal allowOverhangMm AND non-rectangular board polygons!)
        if board_bb:
            for c in snap.get("components") or []:
                cbb = _comp_effective_bbox(c)
                if not cbb:
                    continue
                ov_allow = allow_overhang.get(c["designator"], 0.0)
                protrusion = _bbox_outside_board(cbb, board_bb, ov_allow)
                outside_notched_poly = False
                if protrusion <= 0.05 and ov_allow <= 1e-6 and len(board_poly) >= 3:
                    # Check corners against exact board polygon (catches L-shaped/notched board cutouts!)
                    corners = [
                        (cbb["xminMm"], cbb["yminMm"]),
                        (cbb["xmaxMm"], cbb["yminMm"]),
                        (cbb["xmaxMm"], cbb["ymaxMm"]),
                        (cbb["xminMm"], cbb["ymaxMm"]),
                    ]
                    if any(not _point_in_polygon(pt, board_poly, tol=0.05) for pt in corners):
                        outside_notched_poly = True
                if protrusion > 0.05 or outside_notched_poly:
                    ko_viols.append(
                        {
                            "code": "COMPONENT_OUTSIDE_BOARD_OUTLINE",
                            "designator": c["designator"],
                            "layer": c["layer"],
                            "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                            "protrusionMm": _r4(protrusion) if protrusion > 0.05 else None,
                            "allowedOverhangMm": ov_allow,
                            "message": (
                                f"Component '{c['designator']}' protrudes beyond board outline "
                                f"(protrusion={protrusion:.2f} mm, allowed overhang={ov_allow} mm)"
                            ),
                        }
                    )
                    penalized_keys.add(f"outline:{c['designator']}")

        # Keepout zone checks (full symmetric polygon overlap catches small enclosed keepouts inside bodyBBox!)
        for ko in snap.get("keepouts") or []:
            kpoly = _polygon_from_region(ko)
            klayers = set(ko.get("layers") or ["all"])
            if len(kpoly) < 3:
                continue
            for c in snap.get("components") or []:
                if "all" not in klayers and c["layer"] not in klayers:
                    continue
                cbb = _comp_effective_bbox(c)
                if not cbb:
                    continue
                if cbb["widthMm"] > 1e-6 and cbb["heightMm"] > 1e-6:
                    c_hits = _polygons_overlap(_rect_bbox_to_poly(cbb), kpoly, tol=1e-4)
                else:
                    c_hits = _point_in_polygon((c["xMm"], c["yMm"]), kpoly, tol=1e-4)
                if c_hits:
                    ko_viols.append(
                        {
                            "code": "COMPONENT_IN_KEEPOUT",
                            "designator": c["designator"],
                            "keepoutId": ko["id"],
                            "layer": c["layer"],
                            "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                            "message": f"Component '{c['designator']}' intrudes into keepout '{ko['id']}'",
                        }
                    )
            if stage == "CP4":
                for t in snap.get("tracks") or []:
                    if "all" not in klayers and t["layer"] not in klayers:
                        continue
                    if _segment_intersects_polygon((t["x1Mm"], t["y1Mm"]), (t["x2Mm"], t["y2Mm"]), kpoly):
                        ko_viols.append(
                            {
                                "code": "TRACK_IN_KEEPOUT",
                                "net": t["net"],
                                "trackId": t["id"],
                                "keepoutId": ko["id"],
                                "layer": t["layer"],
                                "coordsMm": {"xMm": _r4((t["x1Mm"] + t["x2Mm"]) * 0.5), "yMm": _r4((t["y1Mm"] + t["y2Mm"]) * 0.5)},
                                "message": f"Track '{t['id']}' on net '{t['net']}' crosses keepout '{ko['id']}'",
                            }
                        )
                for ar in snap.get("arcs") or []:
                    if "all" not in klayers and ar["layer"] not in klayers:
                        continue
                    apts = _sample_arc_points(ar, step_mm=0.2)
                    if any(_segment_intersects_polygon(apts[k], apts[k + 1], kpoly) for k in range(len(apts) - 1)):
                        mid = apts[len(apts) // 2]
                        ko_viols.append(
                            {
                                "code": "ARC_IN_KEEPOUT",
                                "net": ar["net"],
                                "arcId": ar["id"],
                                "keepoutId": ko["id"],
                                "layer": ar["layer"],
                                "coordsMm": {"xMm": _r4(mid[0]), "yMm": _r4(mid[1])},
                                "message": f"Arc '{ar['id']}' on net '{ar['net']}' crosses keepout '{ko['id']}'",
                            }
                        )
                for vi in snap.get("vias") or []:
                    v_layers = set(vi.get("layers") or [vi["startLayer"], vi["endLayer"]])
                    if "all" not in klayers and not (klayers & v_layers):
                        continue
                    if _point_in_polygon((vi["xMm"], vi["yMm"]), kpoly):
                        ko_viols.append(
                            {
                                "code": "VIA_IN_KEEPOUT",
                                "net": vi["net"],
                                "viaId": vi["id"],
                                "keepoutId": ko["id"],
                                "coordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]},
                                "message": f"Via '{vi['id']}' on net '{vi['net']}' placed inside keepout '{ko['id']}'",
                            }
                        )

        if stage == "CP4" and trace_rep and trace_rep.get("slotCrossings"):
            ko_viols.extend(trace_rep["slotCrossings"])

        gates.append(
            {
                "id": "hard.keepout_and_outline_clear",
                "status": "pass" if not ko_viols else "fail",
                "required": True,
                "reason": "No keepout, slot, or illegal outline violations" if not ko_viols else f"{len(ko_viols)} keepout/outline violation(s)",
                "violations": ko_viols,
            }
        )

    # 5) CP4-only: no_drc_errors (strict non-negative non-bool integer & list validation!)
    drc_raw = external_metrics.get("drc") if "drc" in external_metrics else (snap.get("drc") if snap else None)
    drc_valid, drc_eff_cnt, drc_short_cnt, drc_unrouted_cnt, drc_errors_list, drc_bad_reason = _parse_drc_evidence(drc_raw)
    if stage == "CP3":
        gates.append(
            {
                "id": "hard.no_drc_errors",
                "status": "not_applicable",
                "required": False,
                "reason": "CP3 placement stage precedes final routing DRC",
                "violations": [],
            }
        )
    else:
        if not drc_valid:
            gates.append(
                {
                    "id": "hard.no_drc_errors",
                    "status": "unknown",
                    "required": True,
                    "reason": f"CP4 requires valid DRC evidence ({drc_bad_reason}); blocks auto-selection",
                    "violations": [],
                }
            )
        elif (drc_eff_cnt or 0) > 0 or drc_short_cnt > 0:
            gates.append(
                {
                    "id": "hard.no_drc_errors",
                    "status": "fail",
                    "required": True,
                    "reason": f"DRC reported {drc_eff_cnt} error(s) (shorts={drc_short_cnt})",
                    "violations": list(drc_errors_list) if drc_errors_list else [{"code": "DRC_ERROR", "errorCount": drc_eff_cnt, "shortCount": drc_short_cnt}],
                }
            )
        else:
            gates.append(
                {
                    "id": "hard.no_drc_errors",
                    "status": "pass",
                    "required": True,
                    "reason": "DRC reported 0 errors and 0 shorts",
                    "violations": [],
                }
            )

    # 6) CP4-only: no_unrouted_nets
    if stage == "CP3":
        gates.append(
            {
                "id": "hard.no_unrouted_nets",
                "status": "not_applicable",
                "required": False,
                "reason": "CP3 placement stage precedes routing; zero-ratline gate applies at CP4 only",
                "violations": [],
            }
        )
    else:
        drc_unrouted = drc_unrouted_cnt if drc_valid else 0
        if trace_rep is None or not trace_rep.get("verified"):
            gates.append(
                {
                    "id": "hard.no_unrouted_nets",
                    "status": "unknown",
                    "required": True,
                    "reason": "Trace connectivity could not be verified due to incomplete snapshot geometry",
                    "violations": [],
                }
            )
        else:
            open_cnt = int(trace_rep["summary"].get("openNetCount", 0))
            open_viols = [a for a in trace_rep.get("anomalies", []) if a.get("code") == "OPEN_NET"]
            if drc_unrouted > 0:
                open_viols.append({"code": "DRC_UNROUTED_NETS", "unroutedCount": drc_unrouted, "message": f"DRC reports {drc_unrouted} unrouted connection(s)"})
            if open_cnt > 0 or drc_unrouted > 0:
                gates.append(
                    {
                        "id": "hard.no_unrouted_nets",
                        "status": "fail",
                        "required": True,
                        "reason": f"{open_cnt} open net(s) in copper graph (drc unrouted={drc_unrouted})",
                        "violations": open_viols,
                    }
                )
            else:
                gates.append(
                    {
                        "id": "hard.no_unrouted_nets",
                        "status": "pass",
                        "required": True,
                        "reason": f"All {trace_rep['summary'].get('analyzedNetCount', 0)} net(s) connected with 0 open nets",
                        "violations": [],
                    }
                )

    # 7) hard.datasheet_constraints (active severity='hard' scalar rules beyond locks/overhang)
    extra_hard = []
    if constraints_rep:
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            if not app.get("active") or str(c.get("confirmationStatus") or "").strip().lower() == "waived":
                continue
            if str(c.get("severity") or "").strip().lower() != "hard":
                continue
            if str(c.get("measurementMethod") or "").strip().lower() in ("locked_position", "overhang_limit"):
                continue
            extra_hard.append(c)

    if not extra_hard:
        gates.append(
            {
                "id": "hard.datasheet_constraints",
                "status": "not_applicable",
                "required": False,
                "reason": "No additional active hard datasheet/manufacturing scalar constraints",
                "violations": [],
            }
        )
    else:
        ds_viols: List[Dict[str, Any]] = []
        ds_unknowns: List[str] = []
        evaluated_cnt = 0
        comp_by_des = {c["designator"]: c for c in (snap.get("components") or [])} if snap else {}
        ext_meas = external_metrics.get("constraintMeasurements") if isinstance(external_metrics.get("constraintMeasurements"), dict) else {}

        for c in extra_hard:
            cid = str(c.get("id") or "")
            method = str(c.get("measurementMethod") or "").strip().lower()
            unit = str(c.get("unit") or "").strip().lower()
            scale_len = 0.0254 if unit == "mil" else 1.0
            b = c.get("bounds") or {}
            raw_min = _opt_finite(b.get("min"))
            raw_max = _opt_finite(b.get("max"))
            bmin = raw_min * scale_len if raw_min is not None else None
            bmax = raw_max * scale_len if raw_max is not None else None
            # Skip malformed non-finite bounds already reported in hard.constraints_valid (never crash score_pcb!)
            if (b.get("min") is not None and raw_min is None) or (b.get("max") is not None and raw_max is None):
                continue
            t = c.get("target") or {}
            ref = t.get("ref")

            # Routing-only methods are N/A at CP3
            if stage == "CP3" and method in ("routed_copper_path", "track_width", "via_count", "detour_ratio", "length_mismatch"):
                continue
            evaluated_cnt += 1

            measured: Optional[float] = None
            loc_info: Dict[str, Any] = {"constraintId": cid, "measurementMethod": method}
            parsed_pp = _parse_pad_pair_ref(ref) if str(t.get("kind") or "").lower() == "pad_pair" else None

            if cid in ext_meas and ext_meas[cid] is not None:
                measured = _req_finite_num(ext_meas[cid], f"constraintMeasurements.{cid}") * scale_len
            elif method in ("pad_center_to_center", "pad_edge_to_edge") and parsed_pp is not None:
                ep_a, ep_b, pp_net = parsed_pp
                best_d = _best_pad_pair_distance(comp_by_des, ep_a, ep_b, edge_to_edge=(method == "pad_edge_to_edge"))
                if best_d is not None:
                    measured, pa, pb = best_d
                    loc_info.update({
                        "endpoints": [f"{ep_a[0]}.{ep_a[1]}", f"{ep_b[0]}.{ep_b[1]}"],
                        "net": pp_net,
                        "coordsMm": {"xMm": pa["xMm"], "yMm": pa["yMm"]},
                    })
            elif method in ("routed_copper_path", "detour_ratio") and trace_rep and trace_rep.get("verified") and parsed_pp is not None:
                ep_a, ep_b, _ = parsed_pp
                fa_s, fb_s = f"{ep_a[0]}.{ep_a[1]}", f"{ep_b[0]}.{ep_b[1]}"
                pr = next(
                    (
                        p for p in trace_rep.get("pairs", [])
                        if {p["from"].split("#", 1)[0], p["to"].split("#", 1)[0]} == {fa_s, fb_s}
                    ),
                    None,
                )
                if pr is not None:
                    loc_info.update({"endpoints": [pr["from"], pr["to"]], "net": pr["net"], "coordsMm": pr["fromCoordsMm"]})
                    pair_key = f"decoupling_pair:{'<->'.join(sorted([fa_s, fb_s]))}"
                    if pr["status"] == "open_net":
                        ds_viols.append({**loc_info, "code": "HARD_CONSTRAINT_OPEN_NET", "message": f"{cid}: path {fa_s}->{fb_s} is open"})
                        penalized_keys.add(pair_key)
                        continue
                    if method == "routed_copper_path" and pr.get("shortestConnectedPathMm") is not None:
                        measured = float(pr["shortestConnectedPathMm"])
                    elif method == "detour_ratio" and pr.get("detourRatio") is not None:
                        measured = float(pr["detourRatio"])
            elif method == "track_width" and snap and snap.get("tracks") is not None and str(t.get("kind") or "").lower() == "net" and isinstance(ref, str):
                net_trks = [tr for tr in snap["tracks"] if tr.get("net") == ref.strip()]
                if net_trks:
                    if any(tr.get("widthMm") is None for tr in net_trks):
                        measured = None  # Omitted track width MUST remain 'unknown', NEVER fabricated!
                    else:
                        measured = min(float(tr["widthMm"]) for tr in net_trks)
                        loc_info["net"] = ref.strip()
            elif method == "via_count" and trace_rep and trace_rep.get("verified") and str(t.get("kind") or "").lower() == "net" and isinstance(ref, str):
                nrec = (trace_rep.get("nets") or {}).get(ref.strip())
                if nrec is not None:
                    measured = float(nrec["viaCount"])
                    loc_info["net"] = ref.strip()

            if measured is None:
                ds_unknowns.append(f"{cid} ({method})")
                continue

            violated = (bmin is not None and measured < bmin - 1e-6) or (bmax is not None and measured > bmax + 1e-6)
            if violated:
                if parsed_pp is not None:
                    ep_a, ep_b, _ = parsed_pp
                    penalized_keys.add(f"decoupling_pair:{'<->'.join(sorted([f'{ep_a[0]}.{ep_a[1]}', f'{ep_b[0]}.{ep_b[1]}']))}")
                ds_viols.append(
                    {
                        **loc_info,
                        "code": "HARD_CONSTRAINT_VIOLATION",
                        "measured": _r4(measured),
                        "min": _r4(bmin) if bmin is not None else None,
                        "max": _r4(bmax) if bmax is not None else None,
                        "message": f"Hard constraint {cid} ({method}) measured={measured:.4f} outside [{bmin}, {bmax}]",
                    }
                )

        if evaluated_cnt == 0:
            gates.append(
                {
                    "id": "hard.datasheet_constraints",
                    "status": "not_applicable",
                    "required": False,
                    "reason": f"All active hard scalar constraints are routing-only and do not apply at {stage}",
                    "violations": [],
                }
            )
        elif ds_viols:
            gates.append(
                {
                    "id": "hard.datasheet_constraints",
                    "status": "fail",
                    "required": True,
                    "reason": f"{len(ds_viols)} hard datasheet/manufacturing constraint violation(s)",
                    "violations": ds_viols,
                }
            )
        elif ds_unknowns:
            gates.append(
                {
                    "id": "hard.datasheet_constraints",
                    "status": "unknown",
                    "required": True,
                    "reason": f"Unverified hard constraint(s): {', '.join(ds_unknowns)}",
                    "violations": [],
                }
            )
        else:
            gates.append(
                {
                    "id": "hard.datasheet_constraints",
                    "status": "pass",
                    "required": True,
                    "reason": f"All {evaluated_cnt} applicable active hard datasheet/manufacturing constraints passed",
                    "violations": [],
                }
            )

    return gates, penalized_keys


def _make_metric(
    metric_id: str,
    category: str,
    weight: float,
    unit: str,
    direction: str,
    curve: Dict[str, Any],
    rule_source: str,
    *,
    status: str,
    raw_value: Optional[float] = None,
    normalized_score: Optional[float] = None,
    locations: Optional[List[Dict[str, Any]]] = None,
    unverified_reason: Optional[str] = None,
    not_applicable_reason: Optional[str] = None,
) -> Dict[str, Any]:
    if direction not in VALID_DIRECTIONS:
        raise ValueError(f"Metric '{metric_id}' invalid direction '{direction}' (expected {sorted(VALID_DIRECTIONS)})")
    if status == "not_applicable":
        if not not_applicable_reason:
            raise ValueError(f"Metric '{metric_id}' marked not_applicable without notApplicableReason")
        return {
            "id": metric_id,
            "category": category,
            "rawValue": None,
            "unit": unit,
            "direction": direction,
            "curve": curve,
            "normalizedScore": None,
            "weight": _r4(weight),
            "earnedPoints": 0.0,
            "lostPoints": 0.0,
            "status": "not_applicable",
            "verified": False,
            "notApplicableReason": not_applicable_reason,
            "unverifiedReason": None,
            "ruleSource": rule_source,
            "locations": [],
        }
    if status == "unverified":
        return {
            "id": metric_id,
            "category": category,
            "rawValue": None,
            "unit": unit,
            "direction": direction,
            "curve": curve,
            "normalizedScore": None,
            "weight": _r4(weight),
            "earnedPoints": 0.0,
            "lostPoints": _r4(weight),
            "status": "unverified",
            "verified": False,
            "notApplicableReason": None,
            "unverifiedReason": unverified_reason or "Required measurement evidence unavailable",
            "ruleSource": rule_source,
            "locations": locations or [],
        }
    if normalized_score is None:
        raise ValueError(f"Verified metric '{metric_id}' missing normalizedScore")
    ns_val = _req_finite_num(normalized_score, f"{metric_id}.normalizedScore")
    if ns_val < 0.0 or ns_val > 1.0:
        raise ValueError(f"Metric '{metric_id}' normalizedScore must be in [0, 1] (got {ns_val})")
    rv_val = _req_finite_num(raw_value, f"{metric_id}.rawValue") if raw_value is not None else None
    earned = _r4(ns_val * weight)
    lost = _r4(weight - earned)
    return {
        "id": metric_id,
        "category": category,
        "rawValue": _r4(rv_val) if rv_val is not None else None,
        "unit": unit,
        "direction": direction,
        "curve": curve,
        "normalizedScore": _r4(ns_val),
        "weight": _r4(weight),
        "earnedPoints": earned,
        "lostPoints": lost,
        "status": "verified",
        "verified": True,
        "notApplicableReason": None,
        "unverifiedReason": None,
        "ruleSource": rule_source,
        "locations": locations or [],
    }


def _evaluate_synthetic_metrics(custom_metrics: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Evaluate caller-supplied synthetic/external metrics with strict finite/range/direction checks."""
    out: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    for idx, m in enumerate(custom_metrics):
        if not isinstance(m, dict):
            raise ValueError(f"customMetrics[{idx}] must be an object")
        mid = str(m.get("id") or f"metric_{idx+1}").strip()
        if mid in seen_ids:
            raise ValueError(f"Duplicate metric id '{mid}' in customMetrics")
        seen_ids.add(mid)
        cat = str(m.get("category") or "general_routing").strip()
        weight = _req_finite_num(m.get("weight", 0.0), f"{mid}.weight")
        if weight < 0:
            raise ValueError(f"Metric '{mid}' has negative weight {weight}")
        status = str(m.get("status") or ("verified" if m.get("verified") else "unverified")).strip().lower()
        if status not in ("verified", "unverified", "not_applicable"):
            raise ValueError(f"Metric '{mid}' has invalid status '{status}'")
        unit = str(m.get("unit") or "ratio")
        direction = str(m.get("direction") or "higher_is_better").strip().lower()
        if direction not in VALID_DIRECTIONS:
            raise ValueError(f"Metric '{mid}' invalid direction '{direction}' (expected {sorted(VALID_DIRECTIONS)})")
        curve = m.get("curve") if isinstance(m.get("curve"), dict) else {"type": "direct_normalized"}
        rule_source = str(m.get("ruleSource") or "external_metrics")
        locs = list(m.get("locations") or [])

        if status == "not_applicable":
            out.append(
                _make_metric(
                    mid, cat, weight, unit, direction, curve, rule_source,
                    status="not_applicable",
                    not_applicable_reason=str(m.get("notApplicableReason") or ""),
                )
            )
        elif status == "unverified":
            out.append(
                _make_metric(
                    mid, cat, weight, unit, direction, curve, rule_source,
                    status="unverified",
                    unverified_reason=str(m.get("unverifiedReason") or "Not measured"),
                    locations=locs,
                )
            )
        else:
            raw_val = m.get("rawValue")
            ns = m.get("normalizedScore")
            if ns is None:
                if raw_val is None:
                    raise ValueError(f"Verified metric '{mid}' requires rawValue or normalizedScore")
                rv = _req_finite_num(raw_val, f"{mid}.rawValue")
                best = _req_finite_num(curve.get("best", 1.0 if direction == "higher_is_better" else 0.0), f"{mid}.curve.best")
                worst = _req_finite_num(curve.get("worst", 0.0 if direction == "higher_is_better" else 1.0), f"{mid}.curve.worst")
                ns_num = _piecewise_higher_is_better(rv, worst, best) if direction == "higher_is_better" else _piecewise_lower_is_better(rv, best, worst)
            else:
                ns_num = _req_finite_num(ns, f"{mid}.normalizedScore")
                rv = _req_finite_num(raw_val, f"{mid}.rawValue") if raw_val is not None else ns_num
            out.append(
                _make_metric(
                    mid, cat, weight, unit, direction, curve, rule_source,
                    status="verified",
                    raw_value=rv,
                    normalized_score=ns_num,
                    locations=locs,
                )
            )
    return out


def _evaluate_geometry_soft_metrics(
    stage: str,
    snap: Optional[Dict[str, Any]],
    constraints_rep: Optional[Dict[str, Any]],
    trace_rep: Optional[Dict[str, Any]],
    cat_weights: Dict[str, float],
    external_metrics: Dict[str, Any],
    hard_penalized_keys: Set[str],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Compute the 6-category soft metrics from normalized geometry, trace analysis,
    constraints, and optional external audit evidence with strict single-penalty dedup.
    """
    metrics: List[Dict[str, Any]] = []
    dedup_skipped: List[str] = []
    penalized: Set[str] = set(hard_penalized_keys)

    critical_nets: Set[str] = set()
    if constraints_rep:
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            if not app.get("active") or str(c.get("confirmationStatus") or "").strip().lower() == "waived":
                continue
            t = c.get("target") or {}
            ref = t.get("ref")
            kind = str(t.get("kind") or "").strip().lower()
            if kind == "net" and isinstance(ref, str):
                critical_nets.add(ref.strip())
            elif kind == "net_pair" and isinstance(ref, list):
                for rn in ref:
                    if isinstance(rn, str):
                        critical_nets.add(rn.strip())
            elif kind in ("pad_pair", "loop") and isinstance(ref, dict) and ref.get("net"):
                critical_nets.add(str(ref["net"]).strip())

    # ---- Category 1: placement (default 20) ----
    w_place = float(cat_weights.get("placement", 0.0))
    if w_place > 0:
        if snap is None or not snap.get("components"):
            metrics.append(
                _make_metric(
                    "placement.courtyard_and_compactness", "placement", w_place,
                    "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 5.0},
                    "default_2layer_v1", status="unverified", unverified_reason="Snapshot components missing",
                )
            )
        else:
            comps = [c for c in snap["components"] if not c.get("dnp")]
            overlaps: List[Dict[str, Any]] = []
            comps_with_bb = sorted([c for c in comps if isinstance(c.get("bodyBBoxMm"), dict)], key=lambda c: c["designator"])
            for i in range(len(comps_with_bb)):
                for j in range(i + 1, len(comps_with_bb)):
                    ca, cb = comps_with_bb[i], comps_with_bb[j]
                    if ca["layer"] != cb["layer"]:
                        continue
                    key = f"overlap:{ca['designator']}:{cb['designator']}"
                    if key in penalized:
                        dedup_skipped.append(key)
                        continue
                    if _bboxes_overlap(ca["bodyBBoxMm"], cb["bodyBBoxMm"], clearance_mm=0.0):
                        penalized.add(key)
                        overlaps.append(
                            {
                                "designator": f"{ca['designator']}/{cb['designator']}",
                                "layer": ca["layer"],
                                "coordsMm": {"xMm": ca["xMm"], "yMm": ca["yMm"]},
                                "detail": f"Component bodies {ca['designator']} and {cb['designator']} overlap on {ca['layer']}",
                            }
                        )
            dec_viols: List[Dict[str, Any]] = []
            comp_map = {c["designator"]: c for c in comps}
            if constraints_rep:
                for c in constraints_rep.get("constraints") or []:
                    app = c.get("applicability") or {}
                    if not app.get("active") or str(c.get("confirmationStatus") or "").strip().lower() == "waived":
                        continue
                    method = str(c.get("measurementMethod") or "").strip().lower()
                    if method in ("pad_center_to_center", "pad_edge_to_edge"):
                        t = c.get("target") or {}
                        ref = t.get("ref")
                        b = c.get("bounds") or {}
                        bmax = _opt_finite(b.get("max"))
                        parsed_pp = _parse_pad_pair_ref(ref) if str(t.get("kind") or "").lower() == "pad_pair" else None
                        if parsed_pp is not None and bmax is not None:
                            ep_a, ep_b, pp_net = parsed_pp
                            fa_s, fb_s = f"{ep_a[0]}.{ep_a[1]}", f"{ep_b[0]}.{ep_b[1]}"
                            pair_key = f"decoupling_pair:{'<->'.join(sorted([fa_s, fb_s]))}"
                            best_d = _best_pad_pair_distance(comp_map, ep_a, ep_b, edge_to_edge=(method == "pad_edge_to_edge"))
                            if best_d is not None:
                                d_mm, pa, _ = best_d
                                lim_mm = bmax * (0.0254 if str(c.get("unit") or "").lower() == "mil" else 1.0)
                                if d_mm > lim_mm + 1e-6:
                                    if pair_key in penalized:
                                        dedup_skipped.append(f"{pair_key}:{c.get('id')}")
                                    else:
                                        penalized.add(pair_key)
                                        dec_viols.append(
                                            {
                                                "designator": f"{ep_a[0]}->{ep_b[0]}",
                                                "net": pp_net,
                                                "coordsMm": {"xMm": pa["xMm"], "yMm": pa["yMm"]},
                                                "detail": f"{c['id']} ({method}): {fa_s}->{fb_s} = {d_mm:.2f} mm > limit {lim_mm:.2f} mm",
                                            }
                                        )

            if not comps_with_bb and not dec_viols:
                metrics.append(
                    _make_metric(
                        "placement.courtyard_and_compactness", "placement", w_place,
                        "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 5.0},
                        "default_2layer_v1", status="unverified",
                        unverified_reason="Components lack bodyBBoxMm geometry for courtyard overlap analysis",
                    )
                )
            else:
                issue_cnt = len(overlaps) + len(dec_viols)
                ns = _piecewise_lower_is_better(float(issue_cnt), 0.0, 5.0)
                metrics.append(
                    _make_metric(
                        "placement.courtyard_and_compactness", "placement", w_place,
                        "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 5.0},
                        "default_2layer_v1", status="verified",
                        raw_value=float(issue_cnt), normalized_score=ns,
                        locations=overlaps + dec_viols,
                    )
                )

    # ---- Category 2: critical_paths (default 25) ----
    w_crit = float(cat_weights.get("critical_paths", 0.0))
    crit_nets_scored: Set[str] = set()
    if w_crit > 0:
        if stage == "CP3":
            metrics.append(
                _make_metric(
                    "critical_paths.routed_quality", "critical_paths", w_crit,
                    "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                    "default_2layer_v1", status="not_applicable",
                    not_applicable_reason="CP3 placement stage precedes copper routing of critical paths",
                )
            )
        elif trace_rep is None or not trace_rep.get("verified"):
            metrics.append(
                _make_metric(
                    "critical_paths.routed_quality", "critical_paths", w_crit,
                    "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                    "default_2layer_v1", status="unverified",
                    unverified_reason="Trace graph unverified due to incomplete snapshot geometry",
                )
            )
        else:
            all_pairs = trace_rep.get("pairs") or []
            if critical_nets:
                crit_pairs = [p for p in all_pairs if p["net"] in critical_nets]
            else:
                crit_pairs = [
                    p for p in all_pairs
                    if not POWER_NET_RX.match(p["net"])
                    and not GND_NET_RX.match(p["net"])
                    and CRITICAL_SIGNAL_RX.search(p["net"])
                ]

            if not crit_pairs:
                metrics.append(
                    _make_metric(
                        "critical_paths.routed_quality", "critical_paths", w_crit,
                        "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                        "default_2layer_v1", status="not_applicable",
                        not_applicable_reason="No critical signal endpoint pairs present in this design",
                    )
                )
            else:
                pair_scores: List[float] = []
                raw_ratios: List[float] = []
                locs: List[Dict[str, Any]] = []
                plane_unmeasured = 0
                zero_straight = 0
                for pr in crit_pairs:
                    pkey = f"pair:{pr['net']}:{pr['from']}:{pr['to']}"
                    penalized.add(pkey)
                    crit_nets_scored.add(pr["net"])
                    if pr["status"] == "open_net":
                        pair_scores.append(0.0)
                        raw_ratios.append(2.5)
                        locs.append(
                            {
                                "net": pr["net"],
                                "endpoints": [pr["from"], pr["to"]],
                                "coordsMm": pr["toCoordsMm"],
                                "detail": f"Critical path {pr['from']}->{pr['to']} on '{pr['net']}' is OPEN (unrouted)",
                            }
                        )
                    elif pr["status"] == "plane_connected_no_exact_path":
                        plane_unmeasured += 1
                    elif pr["status"] == "zero_straight_distance":
                        zero_straight += 1
                    elif pr["status"] == "ok" and pr["detourRatio"] is not None:
                        if pr.get("exceptions"):
                            pair_scores.append(1.0)
                            raw_ratios.append(1.0)
                        else:
                            r = float(pr["detourRatio"])
                            raw_ratios.append(r)
                            pair_scores.append(_piecewise_lower_is_better(r, 1.0, 2.5))
                            if r > 1.25:
                                locs.append(
                                    {
                                        "net": pr["net"],
                                        "endpoints": [pr["from"], pr["to"]],
                                        "layer": pr["pathLayers"][0] if pr.get("pathLayers") else None,
                                        "coordsMm": pr["fromCoordsMm"],
                                        "detail": (
                                            f"Critical path {pr['from']}->{pr['to']} on '{pr['net']}' "
                                            f"detour={pr['detourRatio']}x ({pr['shortestConnectedPathMm']} mm / {pr['straightLineMm']} mm)"
                                        ),
                                    }
                                )
                if not pair_scores:
                    if plane_unmeasured > 0:
                        metrics.append(
                            _make_metric(
                                "critical_paths.routed_quality", "critical_paths", w_crit,
                                "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                                "default_2layer_v1", status="unverified",
                                unverified_reason=f"{plane_unmeasured} critical pair(s) connect via copper plane without deterministic single-track path",
                            )
                        )
                    else:
                        metrics.append(
                            _make_metric(
                                "critical_paths.routed_quality", "critical_paths", w_crit,
                                "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                                "default_2layer_v1", status="not_applicable",
                                not_applicable_reason=f"All {zero_straight} critical pair(s) have zero straight-line distance (detour ratio undefined)",
                            )
                        )
                else:
                    ns = sum(pair_scores) / len(pair_scores)
                    avg_ratio = sum(raw_ratios) / len(raw_ratios)
                    metrics.append(
                        _make_metric(
                            "critical_paths.routed_quality", "critical_paths", w_crit,
                            "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                            "default_2layer_v1", status="verified",
                            raw_value=avg_ratio, normalized_score=ns, locations=locs,
                        )
                    )

    # ---- Category 3: return_path (default 20) ----
    w_ret = float(cat_weights.get("return_path", 0.0))
    if w_ret > 0:
        if stage == "CP3":
            metrics.append(
                _make_metric(
                    "return_path.reference_continuity", "return_path", w_ret,
                    "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 3.0},
                    "default_2layer_v1", status="not_applicable",
                    not_applicable_reason="CP3 placement stage precedes copper pours and return-path routing",
                )
            )
        elif trace_rep is None or not trace_rep.get("verified") or not trace_rep["summary"].get("groundSplitAuditVerified"):
            metrics.append(
                _make_metric(
                    "return_path.reference_continuity", "return_path", w_ret,
                    "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 3.0},
                    "default_2layer_v1", status="unverified",
                    unverified_reason="Rebuilt GND filledCopper reference plane geometry missing or stale",
                )
            )
        else:
            splits = trace_rep.get("groundSplitCrossings") or []
            locs = []
            counted = 0
            for sp in splits:
                skey = f"gnd_split:{sp.get('net')}:{sp.get('trackId')}"
                if skey in penalized:
                    dedup_skipped.append(skey)
                    continue
                penalized.add(skey)
                counted += 1
                locs.append(
                    {
                        "net": sp.get("net"),
                        "layer": sp.get("layer"),
                        "coordsMm": sp.get("coordsMm"),
                        "detail": sp.get("message"),
                    }
                )
            # Anti-gaming (B6.1): disconnecting a signal trace crossing a GND split MUST NOT improve return_path!
            # Any open non-GND signal net lacks a complete return path loop and counts at least as severely as a split crossing!
            for nname, nrec in sorted((trace_rep.get("nets") or {}).items()):
                if nrec.get("openNet") and not GND_NET_RX.match(nname):
                    counted += 1
                    locs.append(
                        {
                            "net": nname,
                            "detail": f"Open signal net '{nname}' has broken forward/return path loop",
                        }
                    )
            ns = _piecewise_lower_is_better(float(counted), 0.0, 3.0)
            metrics.append(
                _make_metric(
                    "return_path.reference_continuity", "return_path", w_ret,
                    "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 3.0},
                    "default_2layer_v1", status="verified",
                    raw_value=float(counted), normalized_score=ns, locations=locs,
                )
            )

    # ---- Category 4: general_routing (default 15) ----
    w_gen = float(cat_weights.get("general_routing", 0.0))
    if w_gen > 0:
        if stage == "CP3":
            metrics.append(
                _make_metric(
                    "general_routing.detour_and_vias", "general_routing", w_gen,
                    "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                    "default_2layer_v1", status="not_applicable",
                    not_applicable_reason="CP3 placement stage precedes copper routing",
                )
            )
        elif trace_rep is None or not trace_rep.get("verified"):
            metrics.append(
                _make_metric(
                    "general_routing.detour_and_vias", "general_routing", w_gen,
                    "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                    "default_2layer_v1", status="unverified",
                    unverified_reason="Trace graph unverified due to incomplete snapshot geometry",
                )
            )
        else:
            gen_pairs = [
                pr for pr in (trace_rep.get("pairs") or [])
                if f"pair:{pr['net']}:{pr['from']}:{pr['to']}" not in penalized
            ]
            if not gen_pairs:
                # Exclude nets already scored under critical_paths to prevent double-penalizing or free credit!
                rem_nets = [
                    nrec for nname, nrec in sorted((trace_rep.get("nets") or {}).items())
                    if nname not in crit_nets_scored and int(nrec.get("padCount", 0)) >= 2 and not GND_NET_RX.match(nname)
                ]
                if not rem_nets:
                    metrics.append(
                        _make_metric(
                            "general_routing.detour_and_vias", "general_routing", w_gen,
                            "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                            "default_2layer_v1", status="not_applicable",
                            not_applicable_reason="All multi-pad signal routes are covered under critical_paths; no separate general routes remain",
                        )
                    )
                else:
                    open_rem = sum(1 for n in rem_nets if n.get("openNet"))
                    ns = _piecewise_lower_is_better(1.0 + open_rem * 2.0, 1.0, 3.0)
                    metrics.append(
                        _make_metric(
                            "general_routing.detour_and_vias", "general_routing", w_gen,
                            "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                            "default_2layer_v1", status="verified",
                            raw_value=1.0 + open_rem * 2.0, normalized_score=ns,
                        )
                    )
            else:
                pair_scores: List[float] = []
                eff_ratios: List[float] = []
                locs: List[Dict[str, Any]] = []
                plane_unmeasured = 0
                zero_straight = 0
                for pr in gen_pairs:
                    pkey = f"pair:{pr['net']}:{pr['from']}:{pr['to']}"
                    penalized.add(pkey)
                    if pr["status"] == "open_net":
                        pair_scores.append(0.0)
                        eff_ratios.append(3.0)
                        locs.append(
                            {
                                "net": pr["net"],
                                "endpoints": [pr["from"], pr["to"]],
                                "coordsMm": pr["toCoordsMm"],
                                "detail": f"General route {pr['from']}->{pr['to']} on '{pr['net']}' is OPEN (unrouted)",
                            }
                        )
                    elif pr["status"] == "plane_connected_no_exact_path":
                        plane_unmeasured += 1
                    elif pr["status"] == "zero_straight_distance":
                        zero_straight += 1
                    elif pr["status"] == "ok" and pr["detourRatio"] is not None:
                        if pr.get("exceptions"):
                            pair_scores.append(1.0)
                            eff_ratios.append(1.0)
                        else:
                            extra_vias = max(0, int(pr.get("pathViaCount") or 0) - 2)
                            r_eff = float(pr["detourRatio"]) + 0.05 * extra_vias
                            eff_ratios.append(r_eff)
                            pair_scores.append(_piecewise_lower_is_better(r_eff, 1.0, 3.0))
                            if r_eff > 1.35:
                                locs.append(
                                    {
                                        "net": pr["net"],
                                        "endpoints": [pr["from"], pr["to"]],
                                        "layer": pr["pathLayers"][0] if pr.get("pathLayers") else None,
                                        "coordsMm": pr["fromCoordsMm"],
                                        "detail": (
                                            f"Route {pr['from']}->{pr['to']} on '{pr['net']}' detour={pr['detourRatio']}x "
                                            f"(vias={pr.get('pathViaCount', 0)})"
                                        ),
                                    }
                                )
                if not pair_scores:
                    if plane_unmeasured > 0:
                        metrics.append(
                            _make_metric(
                                "general_routing.detour_and_vias", "general_routing", w_gen,
                                "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                                "default_2layer_v1", status="unverified",
                                unverified_reason=f"{plane_unmeasured} general pair(s) connect via copper plane without deterministic single-track path",
                            )
                        )
                    else:
                        metrics.append(
                            _make_metric(
                                "general_routing.detour_and_vias", "general_routing", w_gen,
                                "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                                "default_2layer_v1", status="not_applicable",
                                not_applicable_reason=f"All {zero_straight} general pair(s) have zero straight-line distance",
                            )
                        )
                else:
                    ns = sum(pair_scores) / len(pair_scores)
                    avg_r = sum(eff_ratios) / len(eff_ratios)
                    metrics.append(
                        _make_metric(
                            "general_routing.detour_and_vias", "general_routing", w_gen,
                            "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                            "default_2layer_v1", status="verified",
                            raw_value=avg_r, normalized_score=ns, locations=locs,
                        )
                    )

    # ---- Category 5: mechanical_assembly (default 15) ----
    w_mech = float(cat_weights.get("mechanical_assembly", 0.0))
    if w_mech > 0:
        asm_ext = external_metrics.get("mechanical_assembly")
        if isinstance(asm_ext, dict) and asm_ext.get("status") in ("verified", "unverified", "not_applicable"):
            m_ext = _evaluate_synthetic_metrics([{**asm_ext, "id": "mechanical_assembly.edge_and_parity", "category": "mechanical_assembly", "weight": w_mech}])[0]
            metrics.append(m_ext)
        elif snap is None or not snap.get("boardOutline") or not (snap["boardOutline"].get("bboxMm")):
            metrics.append(
                _make_metric(
                    "mechanical_assembly.edge_and_parity", "mechanical_assembly", w_mech,
                    "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 5.0},
                    "default_2layer_v1", status="unverified",
                    unverified_reason="Board outline missing for edge-clearance assembly verification",
                )
            )
        else:
            board_bb = snap["boardOutline"]["bboxMm"]
            allow_overhang = _collect_overhang_allowances(snap, constraints_rep)
            edge_warns: List[Dict[str, Any]] = []
            min_edge_clearance = 0.5
            for c in snap.get("components") or []:
                if c.get("dnp"):
                    continue
                if allow_overhang.get(c["designator"], 0.0) > 0:
                    continue
                if f"outline:{c['designator']}" in penalized:
                    dedup_skipped.append(f"edge_margin:{c['designator']}")
                    continue
                cbb = _comp_effective_bbox(c)
                if not cbb:
                    continue
                margin = min(
                    cbb["xminMm"] - board_bb["xminMm"],
                    board_bb["xmaxMm"] - cbb["xmaxMm"],
                    cbb["yminMm"] - board_bb["yminMm"],
                    board_bb["ymaxMm"] - cbb["ymaxMm"],
                )
                if 0.0 <= margin < min_edge_clearance:
                    edge_warns.append(
                        {
                            "designator": c["designator"],
                            "layer": c["layer"],
                            "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                            "detail": f"Component '{c['designator']}' is only {margin:.2f} mm from board edge (< {min_edge_clearance} mm)",
                        }
                    )
            ns = _piecewise_lower_is_better(float(len(edge_warns)), 0.0, 5.0)
            metrics.append(
                _make_metric(
                    "mechanical_assembly.edge_and_parity", "mechanical_assembly", w_mech,
                    "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 5.0},
                    "default_2layer_v1", status="verified",
                    raw_value=float(len(edge_warns)), normalized_score=ns, locations=edge_warns,
                )
            )

    # ---- Category 6: silkscreen (default 5) ----
    w_silk = float(cat_weights.get("silkscreen", 0.0))
    if w_silk > 0:
        silk_ext = external_metrics.get("silkscreen")
        if isinstance(silk_ext, dict):
            m_silk = _evaluate_synthetic_metrics([{**silk_ext, "id": "silkscreen.legibility", "category": "silkscreen", "weight": w_silk}])[0]
            metrics.append(m_silk)
        else:
            metrics.append(
                _make_metric(
                    "silkscreen.legibility", "silkscreen", w_silk,
                    "count", "lower_is_better", {"type": "piecewise_linear", "best": 0.0, "worst": 5.0},
                    "default_2layer_v1", status="unverified",
                    unverified_reason="Silkscreen text/pad overlap metrics not supplied in snapshot or external metrics",
                )
            )

    return metrics, dedup_skipped


def score_pcb(
    snapshot_or_path: Any = None,
    *,
    constraints_or_path: Any = None,
    stage: str = "CP4",
    external_metrics: Optional[Dict[str, Any]] = None,
    weights: Optional[Dict[str, float]] = None,
    weight_profile: str = "default_2layer_v1",
    rule_version: Optional[str] = None,
    design_id: Optional[str] = None,
    candidate_id: str = "candidate",
) -> Dict[str, Any]:
    """
    Score a CP3 or CP4 PCB candidate with separate hard constraints, soft metrics,
    coverage, conservativeScore, verifiedScore, metricSchema, and publishability flag.
    """
    st = str(stage or "CP4").strip().upper()
    if st not in VALID_STAGES:
        raise ValueError(f"Unsupported scoring stage '{stage}' (expected one of {sorted(VALID_STAGES)})")

    ext = external_metrics if isinstance(external_metrics, dict) else {}
    snap = None
    if snapshot_or_path is not None:
        snap = (
            snapshot_or_path
            if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
            else load_pcb_snapshot(snapshot_or_path)
        )

    constraints_rep = None
    constraints_raw = None
    if constraints_or_path is not None:
        constraints_rep = validate_constraints(constraints_or_path, snapshot=snap)
        constraints_raw = {"constraints": constraints_rep["constraints"]}

    trace_rep = None
    if snap is not None and st == "CP4":
        trace_rep = analyze_traces(snap, constraints_data=constraints_raw)

    cat_weights = dict(DEFAULT_CATEGORY_WEIGHTS)
    using_custom_metrics = isinstance(ext.get("customMetrics"), list)
    if isinstance(weights, dict):
        for k, v in weights.items():
            sk = str(k)
            if not using_custom_metrics and sk not in DEFAULT_CATEGORY_WEIGHTS:
                raise ValueError(f"Unknown category weight '{sk}' (expected one of {sorted(DEFAULT_CATEGORY_WEIGHTS)})")
            fv = _req_finite_num(v, f"weights.{sk}")
            if fv < 0:
                raise ValueError(f"Weight for '{sk}' must be >= 0 (got {v})")
            cat_weights[sk] = fv

    if isinstance(ext.get("hardGates"), list):
        hard_gates = []
        hard_penalized: Set[str] = set()
        for idx, hg in enumerate(ext["hardGates"]):
            if not isinstance(hg, dict):
                raise ValueError(f"external_metrics.hardGates[{idx}] must be an object")
            hst = str(hg.get("status") or "").strip().lower()
            if hst not in HARD_STATUSES:
                raise ValueError(f"Invalid hard gate status '{hst}' (expected {sorted(HARD_STATUSES)})")
            if hst == "not_applicable" and not str(hg.get("reason") or "").strip():
                raise ValueError(f"Hard gate '{hg.get('id')}' marked not_applicable without reason")
            hard_gates.append(
                {
                    "id": str(hg.get("id") or f"hard_{idx+1}"),
                    "status": hst,
                    "required": bool(hg.get("required", hst != "not_applicable")),
                    "reason": str(hg.get("reason") or ""),
                    "violations": list(hg.get("violations") or []),
                }
            )
    else:
        hard_gates, hard_penalized = _evaluate_hard_gates(st, snap, constraints_rep, trace_rep, ext)

    if isinstance(ext.get("customMetrics"), list):
        soft_metrics = _evaluate_synthetic_metrics(ext["customMetrics"])
        dedup_skipped: List[str] = []
        # Reflect actual customMetrics category weights so weight tampering is ALWAYS caught!
        actual_cat_w: Dict[str, float] = {}
        for m in soft_metrics:
            if m["status"] != "not_applicable":
                actual_cat_w[m["category"]] = _r4(actual_cat_w.get(m["category"], 0.0) + m["weight"])
        reported_weights = {k: _r4(v) for k, v in sorted(actual_cat_w.items())}
    else:
        soft_metrics, dedup_skipped = _evaluate_geometry_soft_metrics(
            st, snap, constraints_rep, trace_rep, cat_weights, ext, hard_penalized
        )
        reported_weights = {k: _r4(v) for k, v in sorted(cat_weights.items())}

    hard_pass = sum(1 for g in hard_gates if g["status"] == "pass")
    hard_fail = sum(1 for g in hard_gates if g["status"] == "fail")
    hard_unknown = sum(1 for g in hard_gates if g["status"] == "unknown" and g.get("required", True))
    hard_na = sum(1 for g in hard_gates if g["status"] == "not_applicable")

    applicable_weight = sum(m["weight"] for m in soft_metrics if m["status"] != "not_applicable")
    verified_weight = sum(m["weight"] for m in soft_metrics if m["status"] == "verified")
    unverified_weight = sum(m["weight"] for m in soft_metrics if m["status"] == "unverified")
    earned_points = sum(m["earnedPoints"] for m in soft_metrics if m["status"] == "verified")

    publishable = applicable_weight > 1e-9 and verified_weight > 1e-9
    if publishable:
        coverage_pct = _r2(verified_weight / applicable_weight * 100.0)
        conservative_score: Optional[float] = _r2(earned_points / applicable_weight * 100.0)
        verified_score: Optional[float] = _r2(earned_points / verified_weight * 100.0)
    else:
        coverage_pct = 0.0
        conservative_score = None
        verified_score = None

    auto_select_eligible = hard_fail == 0 and hard_unknown == 0 and publishable
    if hard_fail > 0:
        verdict = "HARD_FAIL"
    elif hard_unknown > 0:
        verdict = "INCOMPLETE_HARD_EVIDENCE"
    elif not publishable:
        verdict = "UNPUBLISHABLE"
    else:
        verdict = "ELIGIBLE"

    resolved_design_id = str(design_id or (snap.get("designId") if snap else "") or "unknown-design")
    resolved_rule_ver = str(rule_version or (constraints_rep.get("ruleVersion") if constraints_rep else "") or "builtin-1.0")
    evidence_set = sorted(
        [f"metric:{m['id']}" for m in soft_metrics if m["status"] == "verified"]
        + [f"hard:{g['id']}" for g in hard_gates if g["status"] in ("pass", "fail")]
    )
    metric_schema = sorted(
        [
            {
                "id": m["id"],
                "category": m["category"],
                "weight": m["weight"],
                "applicable": m["status"] != "not_applicable",
            }
            for m in soft_metrics
        ],
        key=lambda x: x["id"],
    )
    hard_gate_schema = sorted(
        [
            {
                "id": g["id"],
                "applicable": g["status"] != "not_applicable",
            }
            for g in hard_gates
        ],
        key=lambda x: x["id"],
    )
    missing_verification = (
        [{"kind": "hard_gate", "id": g["id"], "reason": g["reason"]} for g in hard_gates if g["status"] == "unknown"]
        + [{"kind": "soft_metric", "id": m["id"], "weight": m["weight"], "reason": m["unverifiedReason"]} for m in soft_metrics if m["status"] == "unverified"]
    )
    deductions = []
    for m in soft_metrics:
        if m["status"] == "verified" and m["lostPoints"] > 1e-6:
            deductions.append(
                {
                    "metricId": m["id"],
                    "category": m["category"],
                    "lostPoints": m["lostPoints"],
                    "earnedPoints": m["earnedPoints"],
                    "weight": m["weight"],
                    "ruleSource": m["ruleSource"],
                    "locations": m["locations"],
                }
            )
    deductions.sort(key=lambda d: (-d["lostPoints"], d["metricId"]))

    return {
        "ok": verdict == "ELIGIBLE",
        "schemaVersion": SCORING_SCHEMA_VERSION,
        "candidateId": str(candidate_id),
        "designId": resolved_design_id,
        "stage": st,
        "ruleVersion": resolved_rule_ver,
        "weightProfile": str(weight_profile),
        "weights": reported_weights,
        "metricSchema": metric_schema,
        "hardGateSchema": hard_gate_schema,
        "contentDigest": snap["contentDigest"] if snap else None,
        "verdict": verdict,
        "publishable": publishable,
        "autoSelectEligible": auto_select_eligible,
        "hardSummary": {
            "passCount": hard_pass,
            "failCount": hard_fail,
            "unknownCount": hard_unknown,
            "notApplicableCount": hard_na,
            "allHardPassed": hard_fail == 0 and hard_unknown == 0,
        },
        "hardGates": hard_gates,
        "scoreSummary": {
            "applicableWeight": _r4(applicable_weight),
            "verifiedWeight": _r4(verified_weight),
            "unverifiedWeight": _r4(unverified_weight),
            "earnedPoints": _r4(earned_points),
            "coveragePct": coverage_pct,
            "conservativeScore": conservative_score,
            "verifiedScore": verified_score,
        },
        "softMetrics": soft_metrics,
        "deductions": deductions,
        "missingVerification": missing_verification,
        "deduplicatedIssuesSkipped": dedup_skipped,
        "comparableEvidenceSet": evidence_set,
    }


def compare_pcb_candidates(candidates: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Compare multiple `score_pcb` reports under strict comparability and anti-gaming rules.

    Invariants:
    - Only candidates sharing identical `(designId, stage, ruleVersion, weightProfile,
      weights, metricSchema)` may be compared; ANY weight tampering, dummy metric
      injection, or `not_applicable` denominator-shrinking aborts as `comparable = False`.
    - When `metricSchema` matches but verified evidence sets differ (e.g., dropping a
      low-scoring metric into `unverified` or omitting a copper layer), flags
      `evidenceComparable = False`, blocks `autoWinner`, and ranks verification depth
      (`len(es)`, `verifiedWeight`) strictly ahead of `conservativeScore` so a strictly
      less-verified candidate can NEVER leapfrog a fuller-evidence peer (even among 3+ candidates).
    - Hard failures can NEVER be overcome by soft scores.
    - Exact ties are reported explicitly (`isTie = True`, `autoWinner = None`).
    """
    if len(candidates) < 2:
        raise ValueError("compare_pcb_candidates requires at least 2 score reports")

    ref = candidates[0]
    incomp_reasons: List[str] = []

    def _schema_of(c: Dict[str, Any]) -> Any:
        if "metricSchema" in c:
            return c["metricSchema"]
        return sorted(
            [
                {
                    "id": m["id"],
                    "category": m["category"],
                    "weight": m["weight"],
                    "applicable": m["status"] != "not_applicable",
                }
                for m in (c.get("softMetrics") or [])
            ],
            key=lambda x: x["id"],
        )

    def _hg_schema_of(c: Dict[str, Any]) -> Any:
        if "hardGateSchema" in c:
            return c["hardGateSchema"]
        return sorted(
            [{"id": g["id"], "applicable": g["status"] != "not_applicable"} for g in (c.get("hardGates") or [])],
            key=lambda x: x["id"],
        )

    ref_schema = _schema_of(ref)
    ref_hg_schema = _hg_schema_of(ref)
    for c in candidates[1:]:
        cid = c.get("candidateId", "?")
        if c.get("designId") != ref.get("designId"):
            incomp_reasons.append(f"designId mismatch: '{ref.get('designId')}' vs '{c.get('designId')}' ({cid})")
        if c.get("stage") != ref.get("stage"):
            incomp_reasons.append(f"stage mismatch: '{ref.get('stage')}' vs '{c.get('stage')}' ({cid})")
        if c.get("ruleVersion") != ref.get("ruleVersion"):
            incomp_reasons.append(f"ruleVersion mismatch: '{ref.get('ruleVersion')}' vs '{c.get('ruleVersion')}' ({cid})")
        if c.get("weightProfile") != ref.get("weightProfile"):
            incomp_reasons.append(f"weightProfile mismatch: '{ref.get('weightProfile')}' vs '{c.get('weightProfile')}' ({cid})")
        if c.get("weights") != ref.get("weights"):
            incomp_reasons.append(f"weights mismatch between '{ref.get('candidateId')}' and '{cid}'")
        if _schema_of(c) != ref_schema:
            incomp_reasons.append(
                f"metricSchema mismatch (different metric IDs, weights, or not_applicable applicability) between '{ref.get('candidateId')}' and '{cid}'"
            )
        if _hg_schema_of(c) != ref_hg_schema:
            incomp_reasons.append(
                f"hardGateSchema mismatch (different hard gate IDs or not_applicable applicability) between '{ref.get('candidateId')}' and '{cid}'"
            )

    if incomp_reasons:
        return {
            "ok": False,
            "comparable": False,
            "evidenceComparable": False,
            "incomparabilityReasons": incomp_reasons,
            "ranking": [],
            "isTie": False,
            "tiedCandidateIds": [],
            "autoWinner": None,
            "warnings": ["Candidates do not share identical designId/stage/ruleVersion/weightProfile/weights/metricSchema; ranking aborted"],
        }

    evidence_sets = [set(c.get("comparableEvidenceSet") or []) for c in candidates]
    union_evidence = set().union(*evidence_sets)
    evidence_comparable = all(es == evidence_sets[0] for es in evidence_sets[1:])
    ev_warnings: List[str] = []
    if not evidence_comparable:
        for c, es in zip(candidates, evidence_sets):
            missing_ev = sorted(union_evidence - es)
            if missing_ev:
                ev_warnings.append(
                    f"Candidate '{c.get('candidateId')}' is missing comparable evidence present in peer(s): {missing_ev}"
                )

    def _rank_key(c: Dict[str, Any]) -> Tuple[Any, ...]:
        hs = c["hardSummary"]
        ss = c["scoreSummary"]
        es = set(c.get("comparableEvidenceSet") or [])
        has_full_peer_evidence = int(es == union_evidence)
        hard_no_fail = int(hs["failCount"] == 0)
        hard_no_unknown = int(hs["unknownCount"] == 0)
        total_hard_viols = sum(len(g.get("violations") or []) for g in (c.get("hardGates") or []) if g.get("status") == "fail")
        pub = int(bool(c["publishable"]))
        cons = float(ss["conservativeScore"]) if ss["conservativeScore"] is not None else -1.0
        cov = float(ss["coveragePct"])
        ver_w = float(ss.get("verifiedWeight", 0.0))
        ver = float(ss["verifiedScore"]) if ss["verifiedScore"] is not None else -1.0
        return (
            hard_no_fail,
            -int(hs["failCount"]),
            -total_hard_viols,
            hard_no_unknown,
            -int(hs["unknownCount"]),
            has_full_peer_evidence,
            len(es),
            round(ver_w, 4),
            pub,
            round(cons, 4),
            round(cov, 4),
            round(ver, 4),
        )

    scored = [(_rank_key(c), c) for c in candidates]
    scored.sort(key=lambda pair: pair[0], reverse=True)

    top_key = scored[0][0]
    tied_top = [c["candidateId"] for k, c in scored if k == top_key]
    is_tie = len(tied_top) > 1

    ranking = []
    for idx, (rk, c) in enumerate(scored):
        es = set(c.get("comparableEvidenceSet") or [])
        missing_ev = sorted(union_evidence - es)
        ranking.append(
            {
                "rank": idx + 1,
                "candidateId": c["candidateId"],
                "verdict": c["verdict"],
                "autoSelectEligible": c["autoSelectEligible"],
                "hardFailCount": c["hardSummary"]["failCount"],
                "hardUnknownCount": c["hardSummary"]["unknownCount"],
                "publishable": c["publishable"],
                "coveragePct": c["scoreSummary"]["coveragePct"],
                "conservativeScore": c["scoreSummary"]["conservativeScore"],
                "verifiedScore": c["scoreSummary"]["verifiedScore"],
                "missingPeerEvidence": missing_ev,
            }
        )

    top_cand = scored[0][1]
    auto_winner: Optional[str] = None
    if evidence_comparable and not is_tie and top_cand["autoSelectEligible"]:
        auto_winner = top_cand["candidateId"]

    return {
        "ok": evidence_comparable,
        "comparable": True,
        "evidenceComparable": evidence_comparable,
        "incomparabilityReasons": [],
        "designId": ref.get("designId"),
        "stage": ref.get("stage"),
        "ruleVersion": ref.get("ruleVersion"),
        "weightProfile": ref.get("weightProfile"),
        "ranking": ranking,
        "isTie": is_tie,
        "tiedCandidateIds": tied_top if is_tie else [],
        "autoWinner": auto_winner,
        "warnings": ev_warnings,
    }


def format_score_text(rep: Dict[str, Any]) -> List[str]:
    ss = rep["scoreSummary"]
    hs = rep["hardSummary"]
    cons_s = f"{ss['conservativeScore']}/100" if ss["conservativeScore"] is not None else "N/A (unpublishable)"
    ver_s = f"{ss['verifiedScore']}/100" if ss["verifiedScore"] is not None else "N/A"
    lines = [
        f"PCB Score [{rep['stage']}] {rep['candidateId']} ({rep['designId']}): {rep['verdict']} (autoSelectEligible={rep['autoSelectEligible']})",
        f"  Hard Gates : pass={hs['passCount']} fail={hs['failCount']} unknown={hs['unknownCount']} n/a={hs['notApplicableCount']}",
        f"  Soft Score : conservative={cons_s}, verified={ver_s}, coverage={ss['coveragePct']}% ({ss['verifiedWeight']}/{ss['applicableWeight']})",
    ]
    for g in rep["hardGates"]:
        if g["status"] in ("fail", "unknown"):
            lines.append(f"  [HARD {g['status'].upper()}] {g['id']}: {g['reason']}")
            for v in g["violations"][:5]:
                lines.append(f"    - {v.get('message') or v}")
    if rep["deductions"]:
        lines.append("  Top Soft Deductions:")
        for d in rep["deductions"][:6]:
            lines.append(f"    - {d['metricId']} (-{d['lostPoints']} pts, source={d['ruleSource']})")
            for loc in d["locations"][:3]:
                lines.append(f"      * {loc.get('detail') or loc}")
    if rep["missingVerification"]:
        lines.append("  Missing Verification:")
        for mv in rep["missingVerification"]:
            lines.append(f"    - [{mv['kind']}] {mv['id']}: {mv['reason']}")
    return lines


def format_compare_text(cmp_rep: Dict[str, Any]) -> List[str]:
    if not cmp_rep["comparable"]:
        return ["PCB Compare: NON-COMPARABLE"] + [f"  [BLOCK] {r}" for r in cmp_rep["incomparabilityReasons"]]
    lines = [
        f"PCB Compare [{cmp_rep['stage']}] {cmp_rep['designId']} (evidenceComparable={cmp_rep['evidenceComparable']}): "
        f"autoWinner={cmp_rep['autoWinner'] or 'NONE'}"
    ]
    if cmp_rep["isTie"]:
        lines.append(f"  [TIE] Top candidates tied: {cmp_rep['tiedCandidateIds']}")
    for r in cmp_rep["ranking"]:
        lines.append(
            f"  #{r['rank']} {r['candidateId']}: {r['verdict']} | cons={r['conservativeScore']} | "
            f"ver={r['verifiedScore']} | cov={r['coveragePct']}% | hardFail={r['hardFailCount']} hardUnk={r['hardUnknownCount']}"
        )
    for w in cmp_rep["warnings"]:
        lines.append(f"  [WARN] {w}")
    return lines
