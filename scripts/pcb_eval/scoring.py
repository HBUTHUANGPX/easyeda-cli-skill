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
from .decoupling import analyze_decoupling_pairing
from .net_roles import classify_pcb_nets
from .snapshot import CORE_GEOMETRY_SECTIONS, load_pcb_snapshot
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
DEFAULT_RULE_VERSION = "builtin-2.0"
LEGACY_RULE_VERSION = "builtin-1.0"
VALID_STAGES = {"CP3", "CP4"}
HARD_STATUSES = {"pass", "fail", "unknown", "not_applicable"}
VALID_DIRECTIONS = {"lower_is_better", "higher_is_better"}
VALID_APPLICABILITY_STATES = {
    "verified_pass",
    "verified_fail",
    "undeclared",
    "required_missing_evidence",
    "explicitly_not_applicable",
    "waived",
}

BOARD_PROFILE_SPECS: Dict[str, Dict[str, Any]] = {
    "robot_board_4layer": {
        "expectedMinLayers": 4,
        "recommendedWeightProfile": "default_4layer_v1",
        "requiredEvidence": [
            {"id": "datasheet_constraints", "description": "Traceable datasheet/board constraints file"},
            {"id": "mounting_tolerance", "description": "Mechanical mounting hole & enclosure tolerance evidence"},
            {"id": "sync_timing_budget", "description": "Sensor/bus synchronization timing or skew budget"},
            {"id": "non_magnetic_bom_evidence", "description": "Non-magnetic material evidence for magnetometer-adjacent BOM items"},
        ],
    },
    "mocap_imu_4layer": {
        "expectedMinLayers": 4,
        "recommendedWeightProfile": "default_4layer_v1",
        "requiredEvidence": [
            {"id": "datasheet_constraints", "description": "Traceable datasheet/board constraints file"},
            {"id": "mounting_tolerance", "description": "Mechanical mounting hole & enclosure tolerance evidence"},
            {"id": "sync_timing_budget", "description": "Dual-IMU FSYNC / SPI / CAN timing budget"},
            {"id": "non_magnetic_bom_evidence", "description": "Non-magnetic capacitor & fastener material evidence"},
        ],
    },
    "production_4layer": {
        "expectedMinLayers": 4,
        "recommendedWeightProfile": "default_4layer_v1",
        "requiredEvidence": [
            {"id": "datasheet_constraints", "description": "Traceable datasheet/board constraints file"},
            {"id": "mounting_tolerance", "description": "Mechanical mounting & fabrication clearance specification"},
        ],
    },
}

DEFAULT_CATEGORY_WEIGHTS: Dict[str, float] = {
    "placement": 20.0,
    "critical_paths": 25.0,
    "return_path": 20.0,
    "general_routing": 15.0,
    "mechanical_assembly": 15.0,
    "silkscreen": 5.0,
}

DEFAULT_4LAYER_WEIGHTS: Dict[str, float] = {
    "placement": 20.0,
    "critical_paths": 25.0,
    "return_path": 22.0,
    "general_routing": 13.0,
    "mechanical_assembly": 15.0,
    "silkscreen": 5.0,
}

RETURN_EVENT_SEVERITY_WEIGHT: Dict[str, float] = {
    "slot_crossing": 1.0,
    "copper_break": 0.85,
    "remote_reference_only": 0.75,
    "adjacent_antipad": 0.35,
    "same_net_via_exit": 0.0,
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


def _rational_decay_lower_is_better(val: float, half_scale: float) -> Tuple[float, float, bool, Optional[str]]:
    """
    Issue #29 smooth non-saturating decay curve for count/risk-load metrics:
      S(x) = 1 / (1 + x / half_scale)   for x >= 0
      |dS/dx| = (1 / half_scale) / (1 + x / half_scale)^2
    Preserves monotonic discrimination across wide board-level issue counts
    (e.g., 41 -> 35 -> 10 -> 3 -> 1 -> 0) without collapsing to 0 at 3 or 5!
    Returns (normalized_score, abs_derivative, low_slope_tail, saturation_reason).
    """
    if not math.isfinite(val):
        raise ValueError(f"Non-finite metric value {val!r}")
    k = max(1e-6, float(half_scale))
    if val <= 0.0:
        return 1.0, 1.0 / k, False, None
    denom = 1.0 + (val / k)
    score = 1.0 / denom
    deriv = (1.0 / k) / (denom * denom)
    tail_sat = score < 0.05
    sat_reason = f"Value {val:.2f} entered low-slope tail (<5% normalized score); use secondary risk-load tie-breaker" if tail_sat else None
    return score, deriv, tail_sat, sat_reason


def _score_count_metric(
    val: float,
    weight: float,
    *,
    legacy_worst: float,
    half_scale: float,
    use_legacy_curve: bool,
) -> Tuple[float, Dict[str, Any], float, bool, Optional[str]]:
    """
    Evaluate a lower-is-better count/risk-load metric under either v2 rational decay
    (default, Issue #29) or legacy v1 piecewise linear (replay mode).
    Returns (normalized_score, curve_dict, marginal_pts_per_unit, saturated, saturation_reason).
    """
    if use_legacy_curve:
        ns = _piecewise_lower_is_better(val, 0.0, legacy_worst)
        sat = val >= legacy_worst
        deriv = 0.0 if (sat or val < 0.0) else (1.0 / max(legacy_worst, 1e-6))
        curve = {
            "type": "piecewise_linear",
            "curveVersion": "legacy_linear_v1",
            "best": 0.0,
            "worst": legacy_worst,
        }
        sat_reason = f"Reached legacy linear saturation cap (val={val:.2f} >= worst={legacy_worst})" if sat else None
        return ns, curve, _r4(deriv * weight), sat, sat_reason

    ns, deriv, sat, sat_reason = _rational_decay_lower_is_better(val, half_scale)
    curve = {
        "type": "rational_decay",
        "curveVersion": "rational_decay_v2",
        "best": 0.0,
        "halfScale": _r4(half_scale),
        "formula": "1 / (1 + x / halfScale)",
    }
    return ns, curve, _r4(deriv * weight), sat, sat_reason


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
    *,
    board_profile: Optional[str] = None,
    required_evidence: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Set[str], Dict[str, Any]]:
    """
    Evaluate stage-appropriate hard gates with Issue #30 four-state applicability
    tracking (`undeclared`, `required_missing_evidence`, `explicitly_not_applicable`,
    `waived`, plus `verified_pass`/`verified_fail`).
    Returns (hard_gates_list, hard_penalized_issue_keys, evidence_audit_summary).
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
    # Check whether board profile or explicit required_evidence requires a constraints file!
    eff_profile = str(
        board_profile
        or (constraints_rep.get("boardProfile") if isinstance(constraints_rep, dict) else "")
        or (snap.get("boardProfile") if isinstance(snap, dict) else "")
        or ""
    ).strip().lower()
    profile_spec = BOARD_PROFILE_SPECS.get(eff_profile)

    # Merge required_evidence declarations from profile + snapshot + constraints + caller arg
    ev_items_map: Dict[str, Dict[str, Any]] = {}
    if profile_spec:
        for req_it in profile_spec.get("requiredEvidence") or []:
            eid = str(req_it["id"]).strip()
            ev_items_map[eid] = {
                "id": eid,
                "description": req_it.get("description", ""),
                "status": "missing",
                "source": f"board_profile:{eff_profile}",
                "reason": f"Required by board profile '{eff_profile}'",
            }

    def _ingest_req_evidence(items: Any, default_src: str) -> None:
        if not items:
            return
        if isinstance(items, dict):
            for k, v in items.items():
                eid = str(k).strip()
                if not eid:
                    continue
                if isinstance(v, dict):
                    ev_items_map[eid] = {
                        "id": eid,
                        "description": str(v.get("description") or ev_items_map.get(eid, {}).get("description") or ""),
                        "status": str(v.get("status") or "missing").strip().lower(),
                        "source": str(v.get("source") or default_src),
                        "reason": str(v.get("reason") or v.get("exceptionRationale") or ""),
                    }
                elif isinstance(v, str):
                    ev_items_map[eid] = {
                        "id": eid,
                        "description": ev_items_map.get(eid, {}).get("description", ""),
                        "status": v.strip().lower(),
                        "source": default_src,
                        "reason": "",
                    }
            return
        if isinstance(items, list):
            for it in items:
                if isinstance(it, str) and it.strip():
                    eid = it.strip()
                    ev_items_map.setdefault(
                        eid,
                        {"id": eid, "description": "", "status": "missing", "source": default_src, "reason": "Declared required evidence"},
                    )
                elif isinstance(it, dict) and it.get("id"):
                    eid = str(it["id"]).strip()
                    ev_items_map[eid] = {
                        "id": eid,
                        "description": str(it.get("description") or ev_items_map.get(eid, {}).get("description") or ""),
                        "status": str(it.get("status") or "missing").strip().lower(),
                        "source": str(it.get("source") or default_src),
                        "reason": str(it.get("reason") or it.get("exceptionRationale") or ""),
                    }

    if isinstance(snap, dict):
        _ingest_req_evidence(snap.get("requiredEvidence"), "snapshot.requiredEvidence")
    if isinstance(constraints_rep, dict):
        _ingest_req_evidence(constraints_rep.get("requiredEvidence"), "constraints.requiredEvidence")
    _ingest_req_evidence(required_evidence, "caller.requiredEvidence")
    if isinstance(external_metrics.get("requiredEvidence"), (list, dict)):
        _ingest_req_evidence(external_metrics.get("requiredEvidence"), "external_metrics.requiredEvidence")

    # Auto-satisfy datasheet_constraints evidence item if a valid constraints file was supplied
    if "datasheet_constraints" in ev_items_map:
        cur_ds_st = ev_items_map["datasheet_constraints"]["status"]
        if cur_ds_st == "missing" and constraints_rep is not None and constraints_rep.get("ok") and int(constraints_rep.get("pendingConflictCount", 0)) == 0:
            ev_items_map["datasheet_constraints"]["status"] = "provided"
            ev_items_map["datasheet_constraints"]["source"] = "constraints_file_verified"
            ev_items_map["datasheet_constraints"]["reason"] = f"{constraints_rep.get('activeCount', 0)} active constraints verified"

    def _has_reason(it: Dict[str, Any]) -> bool:
        return bool(str(it.get("reason") or it.get("exceptionRationale") or "").strip())

    ds_ev = ev_items_map.get("datasheet_constraints")
    ds_st = str((ds_ev or {}).get("status") or "").strip().lower()
    constraints_explicitly_na = bool(ds_ev and ds_st in ("explicitly_not_applicable", "not_applicable") and _has_reason(ds_ev))
    constraints_explicitly_waived = bool(ds_ev and ds_st == "waived" and _has_reason(ds_ev))
    constraints_explicitly_required = bool(ds_ev and not constraints_explicitly_na and not constraints_explicitly_waived)

    if constraints_rep is None:
        if constraints_explicitly_required:
            gates.append(
                {
                    "id": "hard.constraints_valid",
                    "status": "unknown",
                    "required": True,
                    "applicabilityState": "required_missing_evidence",
                    "applicabilitySource": ev_items_map["datasheet_constraints"]["source"],
                    "reason": (
                        f"Required board/datasheet constraints missing "
                        f"(declared by {ev_items_map['datasheet_constraints']['source']}); blocks auto-release"
                    ),
                    "violations": [],
                }
            )
        elif constraints_explicitly_waived:
            gates.append(
                {
                    "id": "hard.constraints_valid",
                    "status": "not_applicable",
                    "required": False,
                    "applicabilityState": "waived",
                    "applicabilitySource": ev_items_map["datasheet_constraints"]["source"],
                    "reason": ev_items_map["datasheet_constraints"].get("reason") or "Constraints waived with documented rationale",
                    "violations": [],
                }
            )
        elif constraints_explicitly_na:
            gates.append(
                {
                    "id": "hard.constraints_valid",
                    "status": "not_applicable",
                    "required": False,
                    "applicabilityState": "explicitly_not_applicable",
                    "applicabilitySource": ev_items_map["datasheet_constraints"]["source"],
                    "reason": ev_items_map["datasheet_constraints"].get("reason") or "Constraints explicitly confirmed not applicable",
                    "violations": [],
                }
            )
        else:
            gates.append(
                {
                    "id": "hard.constraints_valid",
                    "status": "not_applicable",
                    "required": False,
                    "applicabilityState": "undeclared",
                    "applicabilitySource": "caller_omitted_constraints",
                    "reason": "No external constraints file supplied (offline geometric-only comparison; engineering release unverified)",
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
                    "applicabilityState": "verified_fail",
                    "applicabilitySource": "constraints_file",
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
                    "applicabilityState": "required_missing_evidence",
                    "applicabilitySource": "constraints_pending_conflicts",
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
                    "applicabilityState": "verified_pass",
                    "applicabilitySource": "constraints_file",
                    "reason": f"All {constraints_rep.get('activeCount', 0)} active constraints passed validation",
                    "violations": [],
                }
            )

    # 3) locked_parts_intact (CP3 & CP4)
    lock_specs: List[Dict[str, Any]] = []
    if snap and snap.get("mechanicalLocks") is not None:
        for lk in snap["mechanicalLocks"]:
            lock_specs.append({**lk, "source": "snapshot.mechanicalLocks"})
    cu_cnt_for_locks = None
    if isinstance(snap, dict):
        st_obj_lks = snap.get("stackup") or {}
        st_lks = st_obj_lks.get("layers") or []
        cu_lks = [ly for ly in st_lks if str(ly.get("type") or "").lower() == "copper"]
        if cu_lks:
            cu_cnt_for_locks = len(cu_lks)
        elif isinstance(st_obj_lks.get("copperLayerCount"), int) and int(st_obj_lks["copperLayerCount"]) >= 1:
            cu_cnt_for_locks = int(st_obj_lks["copperLayerCount"])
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
                            "layer": _norm_layer_str(b.get("layer"), cu_cnt_for_locks),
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
        if constraints_rep is None:
            ds_app_state = (
                "required_missing_evidence"
                if constraints_explicitly_required
                else (
                    "waived"
                    if constraints_explicitly_waived
                    else ("explicitly_not_applicable" if constraints_explicitly_na else "undeclared")
                )
            )
            ds_status = "unknown" if constraints_explicitly_required else "not_applicable"
            gates.append(
                {
                    "id": "hard.datasheet_constraints",
                    "status": ds_status,
                    "required": constraints_explicitly_required,
                    "applicabilityState": ds_app_state,
                    "applicabilitySource": (
                        ev_items_map["datasheet_constraints"]["source"]
                        if "datasheet_constraints" in ev_items_map
                        else "caller_omitted_constraints"
                    ),
                    "reason": (
                        "Required datasheet constraints file missing; cannot verify datasheet rules"
                        if constraints_explicitly_required
                        else (
                            ev_items_map["datasheet_constraints"].get("reason") or "Datasheet constraints waived with documented rationale"
                            if constraints_explicitly_waived
                            else (
                                ev_items_map["datasheet_constraints"].get("reason") or "Datasheet constraints confirmed not applicable"
                                if constraints_explicitly_na
                                else "No external datasheet constraints supplied (undeclared; engineering release unverified)"
                            )
                        )
                    ),
                    "violations": [],
                }
            )
        else:
            gates.append(
                {
                    "id": "hard.datasheet_constraints",
                    "status": "not_applicable",
                    "required": False,
                    "applicabilityState": "explicitly_not_applicable",
                    "applicabilitySource": "constraints_file",
                    "reason": "No additional active hard datasheet/manufacturing scalar constraints in supplied constraints file",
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

    # 8) Board-profile / declared required engineering evidence gate (Issue #30!)
    # Only emit when board profile or caller explicitly declared required engineering evidence items!
    ev_verified: List[Dict[str, Any]] = []
    ev_missing: List[Dict[str, Any]] = []
    ev_na: List[Dict[str, Any]] = []
    ev_waived: List[Dict[str, Any]] = []
    for eid, item in sorted(ev_items_map.items()):
        st_ev = item["status"]
        if st_ev in ("provided", "verified", "pass", "confirmed"):
            ev_verified.append({**item, "applicabilityState": "verified_pass"})
        elif st_ev in ("explicitly_not_applicable", "not_applicable", "n/a", "na"):
            if not str(item.get("reason") or "").strip():
                ev_missing.append(
                    {
                        **item,
                        "applicabilityState": "required_missing_evidence",
                        "reason": f"Evidence '{eid}' marked not_applicable without explicit rationale/source",
                    }
                )
            else:
                ev_na.append({**item, "applicabilityState": "explicitly_not_applicable"})
        elif st_ev == "waived":
            if not str(item.get("reason") or "").strip():
                ev_missing.append(
                    {
                        **item,
                        "applicabilityState": "required_missing_evidence",
                        "reason": f"Evidence '{eid}' waived without rationale",
                    }
                )
            else:
                ev_waived.append({**item, "applicabilityState": "waived"})
        else:
            ev_missing.append({**item, "applicabilityState": "required_missing_evidence"})

    if ev_items_map:
        if ev_missing:
            gates.append(
                {
                    "id": "hard.required_engineering_evidence",
                    "status": "unknown",
                    "required": True,
                    "applicabilityState": "required_missing_evidence",
                    "applicabilitySource": f"board_profile:{eff_profile}" if eff_profile else "declared_required_evidence",
                    "reason": (
                        f"Missing {len(ev_missing)} required engineering evidence item(s): "
                        f"{[x['id'] for x in ev_missing]}"
                    ),
                    "violations": ev_missing,
                }
            )
        elif not ev_verified and ev_na and not ev_waived:
            gates.append(
                {
                    "id": "hard.required_engineering_evidence",
                    "status": "not_applicable",
                    "required": False,
                    "applicabilityState": "explicitly_not_applicable",
                    "applicabilitySource": f"board_profile:{eff_profile}" if eff_profile else "declared_required_evidence",
                    "reason": f"All {len(ev_na)} declared evidence item(s) explicitly confirmed not applicable",
                    "violations": [],
                }
            )
        else:
            gates.append(
                {
                    "id": "hard.required_engineering_evidence",
                    "status": "pass",
                    "required": True,
                    "applicabilityState": "waived" if (ev_waived and not ev_verified) else "verified_pass",
                    "applicabilitySource": f"board_profile:{eff_profile}" if eff_profile else "declared_required_evidence",
                    "reason": (
                        f"Required engineering evidence satisfied (verified={len(ev_verified)}, "
                        f"waived={len(ev_waived)}, explicitly_n/a={len(ev_na)})"
                    ),
                    "violations": [],
                }
            )

    # Backfill default applicabilityState / applicabilitySource on every gate that did not set them explicitly
    for g in gates:
        if "applicabilityState" not in g:
            gst = g["status"]
            if gst == "pass":
                g["applicabilityState"] = "verified_pass"
            elif gst == "fail":
                g["applicabilityState"] = "verified_fail"
            elif gst == "unknown":
                g["applicabilityState"] = "required_missing_evidence"
            else:
                g["applicabilityState"] = "explicitly_not_applicable"
        if "applicabilitySource" not in g:
            g["applicabilitySource"] = f"stage:{stage}" if g["status"] == "not_applicable" else "builtin_gate"

    evidence_summary = {
        "boardProfile": eff_profile or None,
        "declaredCount": len(ev_items_map),
        "verifiedItems": ev_verified,
        "missingItems": ev_missing,
        "notApplicableItems": ev_na,
        "waivedItems": ev_waived,
    }
    return gates, penalized_keys, evidence_summary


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
    marginal_deduction: Optional[float] = None,
    saturated: bool = False,
    saturation_reason: Optional[str] = None,
    effective_sample_count: Optional[int] = None,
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
            "marginalDeductionPerUnit": None,
            "saturated": False,
            "saturationReason": None,
            "effectiveSampleCount": effective_sample_count,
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
            "marginalDeductionPerUnit": None,
            "saturated": False,
            "saturationReason": None,
            "effectiveSampleCount": effective_sample_count,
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
        "marginalDeductionPerUnit": _r4(marginal_deduction) if marginal_deduction is not None else None,
        "saturated": bool(saturated),
        "saturationReason": saturation_reason,
        "effectiveSampleCount": effective_sample_count,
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
    *,
    roles_table: Optional[Dict[str, Any]] = None,
    decoupling_rep: Optional[Dict[str, Any]] = None,
    weight_profile: str = "default_2layer_v1",
    use_legacy_curve: bool = False,
) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any]]:
    """
    Compute the 6-category soft metrics from normalized geometry, trace analysis,
    shared net-role table (#25), signal chains (#26), unified return-path events
    (#28), non-saturating smooth decay curves (#29), decoupling pairings (#32),
    constraints, and optional external audit evidence with strict single-penalty dedup.
    """
    metrics: List[Dict[str, Any]] = []
    dedup_skipped: List[str] = []
    penalized: Set[str] = set(hard_penalized_keys)
    rule_src_lbl = str(weight_profile or "default_2layer_v1")

    # Issue #25: UNION of shared net-role critical signals + explicitly constrained nets!
    # Adding 1 explicit net constraint NEVER drops other identified critical nets!
    constrained_nets: Set[str] = set()
    constrained_pair_nets: Set[str] = set()
    inactive_nets: Set[str] = set()
    if constraints_rep:
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            t = c.get("target") or {}
            ref = t.get("ref")
            kind = str(t.get("kind") or "").strip().lower()
            target_nets_c: List[str] = []
            if kind == "net" and isinstance(ref, str) and ref.strip():
                target_nets_c.append(ref.strip())
            elif kind == "net_pair" and isinstance(ref, list):
                target_nets_c.extend(str(rn).strip() for rn in ref if isinstance(rn, str) and rn.strip())
            elif kind in ("pad_pair", "loop") and isinstance(ref, dict) and ref.get("net"):
                target_nets_c.append(str(ref["net"]).strip())
            if not app.get("active"):
                inactive_nets.update(target_nets_c)
                continue
            if str(c.get("confirmationStatus") or "").strip().lower() == "waived":
                continue
            constrained_nets.update(target_nets_c)
            if kind in ("pad_pair", "loop"):
                constrained_pair_nets.update(target_nets_c)

    role_critical_nets: Set[str] = set((roles_table or {}).get("criticalSignalNets") or [])
    effective_critical_nets: Set[str] = (role_critical_nets - inactive_nets) | constrained_nets
    roles_by_net = (roles_table or {}).get("nets") or {}

    risk_loads: Dict[str, float] = {
        "placementRiskLoad": 0.0,
        "returnPathRiskLoad": 0.0,
        "mechanicalRiskLoad": 0.0,
        "totalRiskLoad": 0.0,
    }

    # ---- Category 1: placement (default 20) ----
    w_place = float(cat_weights.get("placement", 0.0))
    if w_place > 0:
        if snap is None or not snap.get("components"):
            metrics.append(
                _make_metric(
                    "placement.courtyard_and_compactness", "placement", w_place,
                    "count", "lower_is_better",
                    {"type": "piecewise_linear" if use_legacy_curve else "rational_decay", "best": 0.0, "worst": 5.0 if use_legacy_curve else None, "halfScale": None if use_legacy_curve else 5.0},
                    rule_src_lbl, status="unverified", unverified_reason="Snapshot components missing",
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

            # Issue #32: Fixed static placement schema whenever board contains active ICs (`U*`/`IC*`),
            # so `metricSchema` is 100% invariant across fault injections & candidate comparisons,
            # while unpaired multi-supply-pin boards NEVER claim full 20/20 placement perfection!
            has_ic_comp = any(re.match(r"^(?:U|IC)\d*[A-Z0-9_]*$", c["designator"], re.IGNORECASE) for c in comps)
            w_court = _r4(w_place * 0.75) if has_ic_comp else w_place
            w_dec = _r4(w_place - w_court) if has_ic_comp else 0.0

            if not comps_with_bb and not dec_viols:
                metrics.append(
                    _make_metric(
                        "placement.courtyard_and_compactness", "placement", w_court,
                        "count", "lower_is_better",
                        {"type": "piecewise_linear" if use_legacy_curve else "rational_decay", "best": 0.0, "halfScale": 5.0},
                        rule_src_lbl, status="unverified",
                        unverified_reason="Components lack bodyBBoxMm geometry for courtyard overlap analysis",
                    )
                )
            else:
                issue_cnt = float(len(overlaps) + len(dec_viols))
                risk_loads["placementRiskLoad"] = _r4(issue_cnt)
                ns, curve_p, marg_p, sat_p, sat_r_p = _score_count_metric(
                    issue_cnt, w_court, legacy_worst=5.0, half_scale=5.0, use_legacy_curve=use_legacy_curve
                )
                metrics.append(
                    _make_metric(
                        "placement.courtyard_and_compactness", "placement", w_court,
                        "count", "lower_is_better", curve_p, rule_src_lbl,
                        status="verified", raw_value=issue_cnt, normalized_score=ns,
                        locations=overlaps + dec_viols,
                        marginal_deduction=marg_p, saturated=sat_p, saturation_reason=sat_r_p,
                        effective_sample_count=max(1, len(comps_with_bb)),
                    )
                )

            if w_dec > 0:
                dec_req_pins = int((decoupling_rep or {}).get("requiredPowerPinCount") or 0)
                dec_conf_cnt = int((decoupling_rep or {}).get("confirmedPairCount") or 0)
                dec_status = str((decoupling_rep or {}).get("decouplingStatus") or "not_applicable")
                dec_unpaired = list((decoupling_rep or {}).get("unpairedPins") or [])
                dec_ambig = list((decoupling_rep or {}).get("ambiguousItems") or [])
                if decoupling_rep is None or (dec_req_pins == 0 and dec_conf_cnt == 0 and not (decoupling_rep.get("conflicts"))):
                    metrics.append(
                        _make_metric(
                            "placement.decoupling_pairing", "placement", w_dec,
                            "count", "lower_is_better",
                            {"type": "rational_decay", "best": 0.0, "halfScale": 3.0},
                            rule_src_lbl, status="unverified",
                            unverified_reason="No IC power supply pins identified on power rails (possible cleared nets or missing net assignments)",
                        )
                    )
                elif dec_conf_cnt == 0 or len(dec_unpaired) > 0:
                    metrics.append(
                        _make_metric(
                            "placement.decoupling_pairing", "placement", w_dec,
                            "count", "lower_is_better",
                            {"type": "rational_decay", "best": 0.0, "halfScale": 3.0},
                            rule_src_lbl, status="unverified",
                            unverified_reason=(
                                f"Decoupling pairing unconfirmed ({max(0, dec_req_pins - len(dec_unpaired))}/{dec_req_pins} supply pins paired, "
                                f"{len(dec_unpaired)} unpaired, status={dec_status}); cannot award full 20/20 placement score"
                            ),
                            locations=[
                                {"detail": f"Unpaired supply pin {u['ref']} ({u['powerNet']})"}
                                for u in dec_unpaired
                            ]
                            + [{"detail": a.get("reason")} for a in dec_ambig],
                        )
                    )
                else:
                    dec_issue_list = list(decoupling_rep.get("conflicts") or []) + list(decoupling_rep.get("cp4Findings") or []) + dec_ambig
                    d_load = float(len(dec_issue_list))
                    risk_loads["placementRiskLoad"] = _r4(risk_loads["placementRiskLoad"] + d_load)
                    ns_d, curve_d, marg_d, sat_d, sat_rd = _score_count_metric(
                        d_load, w_dec, legacy_worst=3.0, half_scale=3.0, use_legacy_curve=use_legacy_curve
                    )
                    metrics.append(
                        _make_metric(
                            "placement.decoupling_pairing", "placement", w_dec,
                            "count", "lower_is_better", curve_d, rule_src_lbl,
                            status="verified", raw_value=d_load, normalized_score=ns_d,
                            locations=[{"detail": x.get("message") or x.get("reason") or str(x)} for x in dec_issue_list],
                            marginal_deduction=marg_d, saturated=sat_d, saturation_reason=sat_rd,
                            effective_sample_count=max(1, dec_req_pins),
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
                    rule_src_lbl, status="not_applicable",
                    not_applicable_reason="CP3 placement stage precedes copper routing of critical paths",
                )
            )
        elif trace_rep is None or not trace_rep.get("verified"):
            metrics.append(
                _make_metric(
                    "critical_paths.routed_quality", "critical_paths", w_crit,
                    "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                    rule_src_lbl, status="unverified",
                    unverified_reason="Trace graph unverified due to incomplete snapshot geometry",
                )
            )
        else:
            all_pairs = trace_rep.get("pairs") or []
            # Issue #26: Score logical signal chains as unified end-to-end paths and avoid double-scoring their member nets!
            chains_info = (trace_rep.get("signalChains") or {}).get("chains") or []
            chain_covered_nets: Set[str] = set()
            pair_scores: List[float] = []
            raw_ratios: List[float] = []
            locs: List[Dict[str, Any]] = []
            plane_unmeasured = 0
            zero_straight = 0

            for ch in chains_info:
                ch_nets = set(ch.get("physicalNets") or [])
                if not (ch_nets & effective_critical_nets):
                    continue
                chain_covered_nets.update(ch_nets)
                crit_nets_scored.update(ch_nets)
                for pth in ch.get("paths") or []:
                    if pth.get("openChain"):
                        pair_scores.append(0.0)
                        raw_ratios.append(2.5)
                        locs.append(
                            {
                                "chainId": ch["chainId"],
                                "physicalNets": pth.get("physicalNets", []),
                                "endpoints": [pth["source"], pth["sink"]],
                                "detail": f"Critical signal chain '{ch['chainId']}' ({pth['source']}->{pth['sink']}) is OPEN ({pth.get('status')})",
                            }
                        )
                    elif pth.get("detourRatio") is not None:
                        r = float(pth["detourRatio"])
                        raw_ratios.append(r)
                        pair_scores.append(_piecewise_lower_is_better(r, 1.0, 2.5))
                        if r > 1.25:
                            locs.append(
                                {
                                    "chainId": ch["chainId"],
                                    "physicalNets": pth.get("physicalNets", []),
                                    "endpoints": [pth["source"], pth["sink"]],
                                    "detail": (
                                        f"Critical signal chain '{ch['chainId']}' {pth['source']}->{pth['sink']} "
                                        f"detour={r}x (copper={pth['planarCopperMm']} mm, compSpan={pth['componentSpanMm']} mm)"
                                    ),
                                }
                            )

            # Mark member physical pairs of already-scored chains as penalized so general_routing won't double-score them!
            for pr in all_pairs:
                if pr["net"] in chain_covered_nets:
                    penalized.add(f"pair:{pr['net']}:{pr['from']}:{pr['to']}")

            # Select remaining critical physical pairs (from shared net-role table UNION active constraints!)
            crit_pairs = []
            for p in all_pairs:
                pn = p["net"]
                if pn in chain_covered_nets:
                    continue
                if pn in effective_critical_nets:
                    # For power/ground rails, include ONLY when explicitly targeted as a constrained pad_pair/loop!
                    # Honor resolved net role strictly WITHOUT regex fallthrough (fixes alias invariance!)
                    if pn in roles_by_net:
                        is_pwr_or_gnd = bool(roles_by_net[pn].get("isPowerOrGround"))
                    else:
                        is_pwr_or_gnd = bool(POWER_NET_RX.match(pn) or GND_NET_RX.match(pn))
                    if is_pwr_or_gnd and pn not in constrained_pair_nets:
                        continue
                    crit_pairs.append(p)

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
                            rule_src_lbl, status="unverified",
                            unverified_reason=f"{plane_unmeasured} critical pair(s) connect via copper plane without deterministic single-track path",
                        )
                    )
                elif zero_straight > 0:
                    metrics.append(
                        _make_metric(
                            "critical_paths.routed_quality", "critical_paths", w_crit,
                            "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                            rule_src_lbl, status="not_applicable",
                            not_applicable_reason=f"All {zero_straight} critical pair(s) have zero straight-line distance (detour ratio undefined)",
                        )
                    )
                else:
                    metrics.append(
                        _make_metric(
                            "critical_paths.routed_quality", "critical_paths", w_crit,
                            "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                            rule_src_lbl, status="not_applicable",
                            not_applicable_reason="No critical signal endpoint pairs present in this design",
                        )
                    )
            else:
                ns = sum(pair_scores) / len(pair_scores)
                avg_ratio = sum(raw_ratios) / len(raw_ratios)
                sat_c = ns <= 1e-6 and avg_ratio >= 2.5 - 1e-6
                marg_c = 0.0 if sat_c else _r4(w_crit / (1.5 * max(1, len(pair_scores))))
                metrics.append(
                    _make_metric(
                        "critical_paths.routed_quality", "critical_paths", w_crit,
                        "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 2.5},
                        rule_src_lbl, status="verified",
                        raw_value=avg_ratio, normalized_score=ns, locations=locs,
                        marginal_deduction=marg_c,
                        saturated=sat_c,
                        saturation_reason="All critical paths reached worst detour ceiling (>=2.5x)" if sat_c else None,
                        effective_sample_count=len(pair_scores),
                    )
                )

    # ---- Category 3: return_path (default 20) ----
    # Issue #28 & #29: consume unified deduplicated physical eventIds, weight by criticality & span length,
    # normalize by effective routed signal net count, and use smooth non-saturating decay!
    w_ret = float(cat_weights.get("return_path", 0.0))
    if w_ret > 0:
        if stage == "CP3":
            metrics.append(
                _make_metric(
                    "return_path.reference_continuity", "return_path", w_ret,
                    "risk_load", "lower_is_better",
                    {"type": "piecewise_linear" if use_legacy_curve else "rational_decay", "best": 0.0, "halfScale": 5.0},
                    rule_src_lbl, status="not_applicable",
                    not_applicable_reason="CP3 placement stage precedes copper pours and return-path routing",
                )
            )
        elif trace_rep is None or not trace_rep.get("verified") or not trace_rep["summary"].get("groundSplitAuditVerified"):
            metrics.append(
                _make_metric(
                    "return_path.reference_continuity", "return_path", w_ret,
                    "risk_load", "lower_is_better",
                    {"type": "piecewise_linear" if use_legacy_curve else "rational_decay", "best": 0.0, "halfScale": 5.0},
                    rule_src_lbl, status="unverified",
                    unverified_reason="Rebuilt GND filledCopper reference plane geometry missing or stale",
                )
            )
        else:
            splits = trace_rep.get("groundSplitCrossings") or []
            locs = []
            event_count = 0
            weighted_risk_load = 0.0
            for sp in splits:
                ev_id = sp.get("eventId") or f"gnd_split:{sp.get('net')}:{sp.get('trackId')}"
                if ev_id in penalized:
                    dedup_skipped.append(ev_id)
                    continue
                penalized.add(ev_id)
                ekind = str(sp.get("eventKind") or "slot_crossing")
                base_sev_w = RETURN_EVENT_SEVERITY_WEIGHT.get(ekind, 1.0)
                if base_sev_w <= 0.0:
                    continue
                event_count += 1
                gap_mm = float(sp.get("gapLengthMm") or 1.0)
                len_factor = min(2.5, max(0.6, 0.5 + gap_mm / 4.0))
                crit_factor = 1.25 if (sp.get("net") in effective_critical_nets) else 1.0
                ev_weight = base_sev_w * len_factor * crit_factor
                weighted_risk_load += ev_weight
                locs.append(
                    {
                        "eventId": sp.get("eventId"),
                        "eventKind": ekind,
                        "net": sp.get("net"),
                        "layer": sp.get("layer"),
                        "referenceLayer": sp.get("referenceLayer"),
                        "adjacency": sp.get("adjacency"),
                        "dielectricDistanceMm": sp.get("dielectricDistanceMm"),
                        "gapLengthMm": sp.get("gapLengthMm"),
                        "riskWeight": _r4(ev_weight),
                        "coordsMm": sp.get("coordsMm"),
                        "detail": sp.get("message"),
                    }
                )
            def _is_gnd_resolved(nname: str) -> bool:
                if nname in roles_by_net:
                    return roles_by_net[nname].get("role") == "ground"
                return bool(GND_NET_RX.match(nname))

            # Anti-gaming (B6.1): disconnecting a signal trace crossing a GND split MUST NOT improve return_path!
            for nname, nrec in sorted((trace_rep.get("nets") or {}).items()):
                if nrec.get("openNet") and not _is_gnd_resolved(nname):
                    event_count += 1
                    weighted_risk_load += 3.0
                    locs.append(
                        {
                            "eventId": f"OPEN-{nname}",
                            "eventKind": "open_signal_net",
                            "net": nname,
                            "riskWeight": 3.0,
                            "detail": f"Open signal net '{nname}' has broken forward/return path loop",
                        }
                    )
            # Effective sample count = number of distinct non-GND routed signal nets (invariant to segment splitting!)
            routed_sig_nets = sum(
                1 for nname, nrec in (trace_rep.get("nets") or {}).items()
                if not _is_gnd_resolved(nname) and (int(nrec.get("trackSegmentCount", 0)) > 0 or int(nrec.get("arcCount", 0)) > 0 or nrec.get("openNet"))
            )
            eff_samples = max(1, routed_sig_nets)
            risk_loads["returnPathRiskLoad"] = _r4(weighted_risk_load)
            if use_legacy_curve:
                ns, curve_r, marg_r, sat_r, sat_rr = _score_count_metric(
                    float(event_count), w_ret, legacy_worst=3.0, half_scale=5.0, use_legacy_curve=True
                )
                raw_ret_val = float(event_count)
            else:
                # Half-scale scales mildly with board net count (min 5.0) so dense 4-layer boards preserve resolution across 3..45 events!
                half_sc = max(5.0, min(12.0, 4.0 + 0.25 * eff_samples))
                ns, curve_r, marg_r, sat_r, sat_rr = _score_count_metric(
                    weighted_risk_load, w_ret, legacy_worst=3.0, half_scale=half_sc, use_legacy_curve=False
                )
                raw_ret_val = weighted_risk_load
            metrics.append(
                _make_metric(
                    "return_path.reference_continuity", "return_path", w_ret,
                    "count" if use_legacy_curve else "risk_load",
                    "lower_is_better", curve_r, rule_src_lbl, status="verified",
                    raw_value=raw_ret_val, normalized_score=ns, locations=locs,
                    marginal_deduction=marg_r, saturated=sat_r, saturation_reason=sat_rr,
                    effective_sample_count=eff_samples,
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
                    rule_src_lbl, status="not_applicable",
                    not_applicable_reason="CP3 placement stage precedes copper routing",
                )
            )
        elif trace_rep is None or not trace_rep.get("verified"):
            metrics.append(
                _make_metric(
                    "general_routing.detour_and_vias", "general_routing", w_gen,
                    "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                    rule_src_lbl, status="unverified",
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
                    if nname not in crit_nets_scored and int(nrec.get("padCount", 0)) >= 2
                    and not (roles_by_net[nname].get("role") == "ground" if nname in roles_by_net else bool(GND_NET_RX.match(nname)))
                ]
                if not rem_nets:
                    metrics.append(
                        _make_metric(
                            "general_routing.detour_and_vias", "general_routing", w_gen,
                            "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                            rule_src_lbl, status="not_applicable",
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
                            rule_src_lbl, status="verified",
                            raw_value=1.0 + open_rem * 2.0, normalized_score=ns,
                            effective_sample_count=len(rem_nets),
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
                                rule_src_lbl, status="unverified",
                                unverified_reason=f"{plane_unmeasured} general pair(s) connect via copper plane without deterministic single-track path",
                            )
                        )
                    else:
                        metrics.append(
                            _make_metric(
                                "general_routing.detour_and_vias", "general_routing", w_gen,
                                "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                                rule_src_lbl, status="not_applicable",
                                not_applicable_reason=f"All {zero_straight} general pair(s) have zero straight-line distance",
                            )
                        )
                else:
                    ns = sum(pair_scores) / len(pair_scores)
                    avg_r = sum(eff_ratios) / len(eff_ratios)
                    sat_g = ns <= 1e-6 and avg_r >= 3.0 - 1e-6
                    marg_g = 0.0 if sat_g else _r4(w_gen / (2.0 * max(1, len(pair_scores))))
                    metrics.append(
                        _make_metric(
                            "general_routing.detour_and_vias", "general_routing", w_gen,
                            "ratio", "lower_is_better", {"type": "piecewise_linear", "best": 1.0, "worst": 3.0},
                            rule_src_lbl, status="verified",
                            raw_value=avg_r, normalized_score=ns, locations=locs,
                            marginal_deduction=marg_g,
                            saturated=sat_g,
                            saturation_reason="All general routes reached worst detour ceiling (>=3.0x)" if sat_g else None,
                            effective_sample_count=len(pair_scores),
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
                    rule_src_lbl, status="unverified",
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
            edge_cnt = float(len(edge_warns))
            risk_loads["mechanicalRiskLoad"] = _r4(edge_cnt)
            ns_m, curve_m, marg_m, sat_m, sat_rm = _score_count_metric(
                edge_cnt, w_mech, legacy_worst=5.0, half_scale=5.0, use_legacy_curve=use_legacy_curve
            )
            metrics.append(
                _make_metric(
                    "mechanical_assembly.edge_and_parity", "mechanical_assembly", w_mech,
                    "count", "lower_is_better", curve_m, rule_src_lbl, status="verified",
                    raw_value=edge_cnt, normalized_score=ns_m, locations=edge_warns,
                    marginal_deduction=marg_m, saturated=sat_m, saturation_reason=sat_rm,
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
                    rule_src_lbl, status="unverified",
                    unverified_reason="Silkscreen text/pad overlap metrics not supplied in snapshot or external metrics",
                )
            )

    risk_loads["totalRiskLoad"] = _r4(
        risk_loads["placementRiskLoad"] + risk_loads["returnPathRiskLoad"] + risk_loads["mechanicalRiskLoad"]
    )
    return metrics, dedup_skipped, risk_loads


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
    board_profile: Optional[str] = None,
    required_evidence: Optional[Sequence[Dict[str, Any]]] = None,
    declared_roles: Optional[Any] = None,
    declared_decoupling_pairs: Optional[Sequence[Dict[str, Any]]] = None,
    allow_shared_decoupling_caps: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Score a CP3 or CP4 PCB candidate with separate hard constraints, soft metrics,
    non-saturating smooth decay curves (or legacy v1 replay), shared net-role table
    (#25), signal chains (#26), unified 4-layer return-path events (#28), geometric
    vs engineering-release gating (#30), and multi-pin decoupling verification (#32).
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

    roles_table = classify_pcb_nets(snap, constraints_rep=constraints_rep, declared_roles=declared_roles) if snap is not None else None
    trace_rep = None
    if snap is not None and st == "CP4":
        trace_rep = analyze_traces(
            snap,
            constraints_data=constraints_raw,
            declared_roles=(roles_table or {}).get("nets") if roles_table else declared_roles,
        )
    decoupling_rep = (
        analyze_decoupling_pairing(
            snap,
            constraints_rep=constraints_rep,
            declared_pairs=declared_decoupling_pairs,
            allow_shared_caps=allow_shared_decoupling_caps,
            declared_roles={k: v["role"] for k, v in (roles_table or {}).get("nets", {}).items()} if roles_table else None,
            stage=st,
        )
        if snap is not None
        else None
    )

    resolved_rule_ver = str(rule_version or (constraints_rep.get("ruleVersion") if constraints_rep else "") or DEFAULT_RULE_VERSION)
    use_legacy_curve = resolved_rule_ver.strip().lower() in ("builtin-1.0", "legacy-1.0", "legacy_linear_v1")

    base_weights = DEFAULT_4LAYER_WEIGHTS if str(weight_profile) == "default_4layer_v1" else DEFAULT_CATEGORY_WEIGHTS
    cat_weights = dict(base_weights)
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

    # Detect 4+ layer board using default_2layer_v1 weight profile (Issue #30!)
    st_obj = (snap or {}).get("stackup") or {}
    copper_layers = [ly["id"] for ly in (st_obj.get("layers") or []) if ly.get("type") == "copper"]
    extracted_ly = ((snap or {}).get("extraction") or {}).get("extractedLayers") or []
    copper_layer_count: Optional[int] = (
        len(copper_layers)
        if copper_layers
        else (
            int(st_obj["copperLayerCount"])
            if st_obj.get("copperLayerCount")
            else (len(extracted_ly) if len(extracted_ly) >= 2 else None)
        )
    )
    weight_profile_notice: Optional[Dict[str, Any]] = None
    if copper_layer_count is not None and copper_layer_count >= 4 and str(weight_profile) == "default_2layer_v1":
        weight_profile_notice = {
            "code": "FOUR_LAYER_USING_2LAYER_WEIGHT_PROFILE",
            "weightProfile": str(weight_profile),
            "copperLayerCount": copper_layer_count,
            "weightSource": "builtin:default_2layer_v1",
            "limitations": (
                f"Board has {copper_layer_count} copper layers but is scored with 'default_2layer_v1'; "
                "inner-plane return-path and stackup weighting are calibrated for 2-layer boards (consider 'default_4layer_v1' consistently across all candidates)"
            ),
        }

    evidence_summary: Dict[str, Any] = {
        "boardProfile": board_profile or None,
        "declaredCount": 0,
        "verifiedItems": [],
        "missingItems": [],
        "notApplicableItems": [],
        "waivedItems": [],
    }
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
            app_st = hg.get("applicabilityState") or (
                "verified_pass" if hst == "pass" else ("verified_fail" if hst == "fail" else ("required_missing_evidence" if hst == "unknown" else "explicitly_not_applicable"))
            )
            hard_gates.append(
                {
                    "id": str(hg.get("id") or f"hard_{idx+1}"),
                    "status": hst,
                    "required": bool(hg.get("required", hst != "not_applicable")),
                    "applicabilityState": str(app_st),
                    "applicabilitySource": str(hg.get("applicabilitySource") or "external_metrics"),
                    "reason": str(hg.get("reason") or ""),
                    "violations": list(hg.get("violations") or []),
                }
            )
    else:
        hard_gates, hard_penalized, evidence_summary = _evaluate_hard_gates(
            st, snap, constraints_rep, trace_rep, ext,
            board_profile=board_profile,
            required_evidence=required_evidence,
        )

    risk_loads: Dict[str, float] = {
        "placementRiskLoad": 0.0,
        "returnPathRiskLoad": 0.0,
        "mechanicalRiskLoad": 0.0,
        "totalRiskLoad": 0.0,
    }
    if isinstance(ext.get("customMetrics"), list):
        soft_metrics = _evaluate_synthetic_metrics(ext["customMetrics"])
        dedup_skipped: List[str] = []
        actual_cat_w: Dict[str, float] = {}
        for m in soft_metrics:
            if m["status"] != "not_applicable":
                actual_cat_w[m["category"]] = _r4(actual_cat_w.get(m["category"], 0.0) + m["weight"])
        reported_weights = {k: _r4(v) for k, v in sorted(actual_cat_w.items())}
    else:
        soft_metrics, dedup_skipped, risk_loads = _evaluate_geometry_soft_metrics(
            st, snap, constraints_rep, trace_rep, cat_weights, ext, hard_penalized,
            roles_table=roles_table,
            decoupling_rep=decoupling_rep,
            weight_profile=str(weight_profile),
            use_legacy_curve=use_legacy_curve,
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

    # Issue #30: Separate geometric comparability vs engineering release eligibility + 3 side-by-side coverage ratios!
    undeclared_gates = [g["id"] for g in hard_gates if g.get("applicabilityState") == "undeclared"]
    missing_req_gates = [g["id"] for g in hard_gates if g.get("applicabilityState") == "required_missing_evidence"]
    waived_gates = [g["id"] for g in hard_gates if g.get("applicabilityState") == "waived"]
    explicit_na_gates = [g["id"] for g in hard_gates if g.get("applicabilityState") == "explicitly_not_applicable"]
    verified_gates = [g["id"] for g in hard_gates if g.get("applicabilityState") in ("verified_pass", "verified_fail")]

    # Engineering rule verification denominator = all applicable engineering gates/evidence items (excluding explicitly N/A)
    eng_verified_items = list(verified_gates) + [f"evidence:{x['id']}" for x in evidence_summary["verifiedItems"]]
    eng_uncovered_items = (
        list(missing_req_gates)
        + list(undeclared_gates)
        + [f"evidence:{x['id']}" for x in evidence_summary["missingItems"]]
    )
    eng_waived_items = list(waived_gates) + [f"evidence:{x['id']}" for x in evidence_summary["waivedItems"]]
    eng_na_items = list(explicit_na_gates) + [f"evidence:{x['id']}" for x in evidence_summary["notApplicableItems"]]
    eng_denom_items = sorted(set(eng_verified_items) | set(eng_uncovered_items) | set(eng_waived_items))
    # Separate genuinely verified count from waived count (never report 100% verified when all items are waived!)
    eng_ver_only_cnt = len(set(eng_verified_items))
    eng_waived_only_cnt = len(set(eng_waived_items) - set(eng_verified_items))
    eng_ver_pct = _r2((eng_ver_only_cnt / len(eng_denom_items)) * 100.0) if eng_denom_items else 0.0

    # Geometric completeness percentage
    if snap is not None:
        comp_snap = snap["completeness"]
        tot_sec = len(CORE_GEOMETRY_SECTIONS)
        pres_sec = len(comp_snap.get("presentSections") or [])
        geom_pct = _r2((pres_sec / tot_sec) * 100.0) if tot_sec > 0 else 0.0
        geom_complete = bool(comp_snap.get("complete"))
        geom_missing_sec = list(comp_snap.get("missingSections") or [])
        geom_missing_ly = list(comp_snap.get("missingCopperLayers") or [])
    else:
        geom_pct = 0.0
        geom_complete = False
        geom_missing_sec = []
        geom_missing_ly = []

    geometric_comparability = "comparable" if (publishable and hard_fail == 0 and hard_unknown == 0) else "incomplete_or_failed"
    if hard_fail > 0:
        eng_release_status = "BLOCKED_HARD_FAIL"
        eng_release_eligible = False
    elif hard_unknown > 0 or missing_req_gates or evidence_summary["missingItems"]:
        eng_release_status = "BLOCKED_MISSING_REQUIRED_EVIDENCE"
        eng_release_eligible = False
    elif undeclared_gates:
        eng_release_status = "GEOMETRIC_ONLY_UNVERIFIED_FOR_RELEASE"
        eng_release_eligible = False
    elif not publishable:
        eng_release_status = "UNPUBLISHABLE"
        eng_release_eligible = False
    else:
        eng_release_status = "RELEASE_ELIGIBLE"
        eng_release_eligible = True

    coverage_breakdown = {
        "geometricCompleteness": {
            "pct": geom_pct,
            "complete": geom_complete,
            "denominator": len(CORE_GEOMETRY_SECTIONS) if snap is not None else 0,
            "presentSectionCount": len(snap["completeness"].get("presentSections") or []) if snap is not None else 0,
            "missingSections": geom_missing_sec,
            "missingCopperLayers": geom_missing_ly,
        },
        "scoredWeightCoverage": {
            "pct": coverage_pct,
            "verifiedWeight": _r4(verified_weight),
            "applicableWeight": _r4(applicable_weight),
            "unverifiedWeight": _r4(unverified_weight),
            "uncoveredItems": [m["id"] for m in soft_metrics if m["status"] == "unverified"],
        },
        "engineeringRuleVerification": {
            "pct": eng_ver_pct,
            "verifiedCount": eng_ver_only_cnt,
            "waivedCount": eng_waived_only_cnt,
            "denominatorCount": len(eng_denom_items),
            "denominatorItems": eng_denom_items,
            "verifiedItems": sorted(set(eng_verified_items)),
            "uncoveredItems": sorted(set(eng_uncovered_items)),
            "undeclaredItems": sorted(set(undeclared_gates)),
            "waivedItems": sorted(set(eng_waived_items)),
            "notApplicableItems": sorted(set(eng_na_items)),
        },
    }

    resolved_design_id = str(design_id or (snap.get("designId") if snap else "") or "unknown-design")
    evidence_set = sorted(
        [f"metric:{m['id']}" for m in soft_metrics if m["status"] == "verified"]
        + [f"hard:{g['id']}" for g in hard_gates if g["status"] in ("pass", "fail")]
        + [f"evidence:{x['id']}" for x in evidence_summary["verifiedItems"]]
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
                "applicabilityState": (
                    "applicable"
                    if g.get("applicabilityState") in ("verified_pass", "verified_fail", "required_missing_evidence", None)
                    else g.get("applicabilityState")
                ),
            }
            for g in hard_gates
        ],
        key=lambda x: x["id"],
    )
    # Anti-gaming evidenceSchema: per-item applicability (required vs explicitly_not_applicable vs waived)
    # prevents a candidate from weakening profile-required evidence to N/A or waived to outrank an honest peer!
    ev_schema_rows: List[Dict[str, str]] = []
    for bucket_lbl, items_b in (
        ("required", list(evidence_summary["verifiedItems"]) + list(evidence_summary["missingItems"])),
        ("explicitly_not_applicable", list(evidence_summary["notApplicableItems"])),
        ("waived", list(evidence_summary["waivedItems"])),
    ):
        for it_e in items_b:
            ev_schema_rows.append({"id": str(it_e["id"]), "applicability": bucket_lbl})
    evidence_schema = sorted(ev_schema_rows, key=lambda x: (x["id"], x["applicability"]))
    missing_verification = (
        [{"kind": "hard_gate", "id": g["id"], "applicabilityState": g.get("applicabilityState"), "reason": g["reason"]} for g in hard_gates if g["status"] == "unknown"]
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
                    "marginalDeductionPerUnit": m.get("marginalDeductionPerUnit"),
                    "saturated": m.get("saturated", False),
                    "saturationReason": m.get("saturationReason"),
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
        "curveVersion": "legacy_linear_v1" if use_legacy_curve else "rational_decay_v2",
        "boardProfile": evidence_summary["boardProfile"],
        "weightProfile": str(weight_profile),
        "weightProfileNotice": weight_profile_notice,
        "weights": reported_weights,
        "metricSchema": metric_schema,
        "hardGateSchema": hard_gate_schema,
        "evidenceSchema": evidence_schema,
        "contentDigest": snap["contentDigest"] if snap else None,
        "verdict": verdict,
        "publishable": publishable,
        "autoSelectEligible": auto_select_eligible,
        "geometricComparability": geometric_comparability,
        "engineeringReleaseStatus": eng_release_status,
        "engineeringReleaseEligible": eng_release_eligible,
        "hardSummary": {
            "passCount": hard_pass,
            "failCount": hard_fail,
            "unknownCount": hard_unknown,
            "notApplicableCount": hard_na,
            "undeclaredCount": len(undeclared_gates),
            "requiredMissingEvidenceCount": len(missing_req_gates),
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
            **risk_loads,
        },
        "coverageBreakdown": coverage_breakdown,
        "softMetrics": soft_metrics,
        "deductions": deductions,
        "missingVerification": missing_verification,
        "deduplicatedIssuesSkipped": dedup_skipped,
        "comparableEvidenceSet": evidence_set,
        "referenceLayerSelections": (trace_rep or {}).get("referenceLayerSelections") or {},
        "netRolesSummary": (
            {
                "criticalSignalNets": roles_table["criticalSignalNets"],
                "unknownNets": roles_table["unknownNets"],
                "conflictCount": roles_table["conflictCount"],
            }
            if roles_table
            else None
        ),
        "decouplingAudit": decoupling_rep,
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
    ref_ev_schema = ref.get("evidenceSchema") or []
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
        if c.get("boardProfile") != ref.get("boardProfile"):
            incomp_reasons.append(f"boardProfile mismatch: '{ref.get('boardProfile')}' vs '{c.get('boardProfile')}' ({cid})")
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
        if (c.get("evidenceSchema") or []) != ref_ev_schema:
            incomp_reasons.append(
                f"evidenceSchema mismatch (different required vs N/A vs waived engineering evidence applicability) between '{ref.get('candidateId')}' and '{cid}'"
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
        risk_load = float(ss.get("totalRiskLoad", 0.0))
        eng_rel = int(bool(c.get("engineeringReleaseEligible", False)))
        return (
            hard_no_fail,
            -int(hs["failCount"]),
            -total_hard_viols,
            hard_no_unknown,
            -int(hs["unknownCount"]),
            has_full_peer_evidence,
            len(es),
            eng_rel,
            round(ver_w, 4),
            pub,
            round(cons, 4),
            -round(risk_load, 4),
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
