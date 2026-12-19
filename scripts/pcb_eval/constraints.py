"""
Issue #9: Traceable datasheet & board-level layout/routing constraint registry.

- Every constraint records target, applicability, unit, measurementMethod, bounds,
  category (user_mechanical_lock > manufacturing_limit > datasheet_requirement > engineering_guideline),
  severity (hard/advisory), source citation (origin/title/url/page), confirmationStatus,
  and exceptionRationale.
- Never silently overrides conflicting constraints: surfaces explicit `pendingConflicts`.
- Prohibits unverified auto-extracted values from becoming `hard` constraints.
- Canonicalizes undirected `net_pair` and `pad_pair` targets so reversed orders still
  detect conflicts; checks layer & rotation conflicts on `locked_position`; checks
  `bounds.target` conflicts; detects stale designators, pad numbers, and nets.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

CONSTRAINTS_SCHEMA_VERSION = "pcb-constraints/1.0"

CATEGORY_PRECEDENCE = {
    "user_mechanical_lock": 4,
    "manufacturing_limit": 3,
    "datasheet_requirement": 2,
    "engineering_guideline": 1,
}
VALID_SEVERITIES = {"hard", "advisory"}
VALID_CONFIRMATION_STATES = {"confirmed", "unverified", "pending_review", "waived"}
VALID_SOURCE_ORIGINS = {"user_spec", "datasheet", "jlc_process", "auto_extracted", "app_note", "standard"}
VALID_TARGET_KINDS = {"component", "net", "net_pair", "pad_pair", "loop", "board", "region"}

VALID_UNITS = {
    "mm", "mil", "deg", "ohm", "pct", "ratio", "count", "amp", "volt", "mw", "mm2", "bool",
}
VALID_MEASUREMENT_METHODS = {
    "pad_center_to_center",
    "pad_edge_to_edge",
    "routed_copper_path",
    "loop_perimeter",
    "manhattan_distance",
    "euclidean_distance",
    "track_width",
    "clearance",
    "differential_impedance",
    "single_ended_impedance",
    "length_mismatch",
    "via_count",
    "detour_ratio",
    "locked_position",
    "overhang_limit",
    "boolean_check",
}


def _finite(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _to_mm_if_length(val: float, unit: str) -> Optional[float]:
    if unit == "mm":
        return val
    if unit == "mil":
        return val * 0.0254
    return None


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs((a - b) % 360.0)
    return min(d, 360.0 - d)


def _norm_layer_str(raw: Any, copper_layer_count: Optional[int] = None) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if s in ("t", "top", "toplayer", "top_layer", "f.cu", "l1", "1"):
        return "top"
    if s in ("b", "bot", "bottom", "bottomlayer", "bottom_layer", "b.cu"):
        return "bottom"
    n_cu = copper_layer_count if (isinstance(copper_layer_count, int) and copper_layer_count >= 1) else 2
    if s in ("l2", "2"):
        return "in1" if n_cu >= 3 else "bottom"
    if s in ("in1", "inner1", "innerlayer1", "in1.cu"):
        return "in1"
    if s in ("in2", "inner2", "innerlayer2", "in2.cu"):
        return "in2"
    m_l = re.match(r"^l?(\d+)$", s)
    if m_l:
        idx = int(m_l.group(1))
        if idx == 1:
            return "top"
        if n_cu >= 2 and idx == n_cu:
            return "bottom"
        if 2 <= idx < n_cu:
            return f"in{idx - 1}"
    return s


def _norm_endpoint_str(ep: Any) -> str:
    if isinstance(ep, str):
        return ep.strip()
    if isinstance(ep, dict):
        d = str(ep.get("designator") or "").strip()
        p = "" if ep.get("pad") is None else str(ep.get("pad")).strip()
        if d and p:
            return f"{d}.{p}"
        return d
    return str(ep or "").strip()


def load_constraints(path_or_data: Any) -> Dict[str, Any]:
    if isinstance(path_or_data, (str, Path)):
        raw = json.loads(Path(path_or_data).read_text(encoding="utf-8-sig"))
    elif isinstance(path_or_data, dict):
        raw = path_or_data
    else:
        raise ValueError("Constraints input must be a file path or JSON object")
    if not isinstance(raw, dict):
        raise ValueError("Constraints root must be a JSON object")
    return raw


def _target_canonical_key(target: Dict[str, Any]) -> str:
    """Canonicalize targets (undirected `net_pair` & `pad_pair` order-independent!)."""
    kind = str(target.get("kind") or "").strip().lower()
    ref = target.get("ref")
    if kind == "net_pair" and isinstance(ref, list):
        ref_s = ",".join(sorted(str(x).strip() for x in ref))
    elif kind == "pad_pair" and isinstance(ref, dict):
        fa = _norm_endpoint_str(ref.get("from"))
        fb = _norm_endpoint_str(ref.get("to"))
        # Key purely on sorted undirected endpoint pair so optional "net" never hides collisions!
        ref_s = "<->".join(sorted([fa, fb]))
    elif kind == "pad_pair" and isinstance(ref, list):
        ref_s = "<->".join(sorted(_norm_endpoint_str(x) for x in ref))
    elif isinstance(ref, list):
        ref_s = ",".join(str(x).strip() for x in ref)
    elif isinstance(ref, dict):
        ref_s = json.dumps(ref, sort_keys=True, ensure_ascii=False)
    else:
        ref_s = str(ref or "").strip()
    return f"{kind}:{ref_s}"


def _extract_referenced_entities(target: Dict[str, Any]) -> Tuple[Set[str], Set[Tuple[str, str]], Set[str]]:
    """Return (designators, (designator, pad) pairs, nets) referenced by a constraint target."""
    kind = str(target.get("kind") or "").strip().lower()
    ref = target.get("ref")
    des_set: Set[str] = set()
    pad_set: Set[Tuple[str, str]] = set()
    net_set: Set[str] = set()

    def parse_endpoint(ep: Any) -> None:
        if isinstance(ep, str):
            tok = ep.strip()
            if "." in tok:
                d, p = tok.split(".", 1)
                d, p = d.strip(), p.strip()
                if d:
                    des_set.add(d)
                if d and p:
                    pad_set.add((d, p))
            elif tok:
                des_set.add(tok)
        elif isinstance(ep, dict):
            d = str(ep.get("designator") or "").strip()
            p = "" if ep.get("pad") is None else str(ep.get("pad")).strip()
            if d:
                des_set.add(d)
            if d and p:
                pad_set.add((d, p))

    if kind == "component":
        if isinstance(ref, str) and ref.strip():
            des_set.add(ref.strip())
        elif isinstance(ref, list):
            for r in ref:
                if isinstance(r, str) and r.strip():
                    des_set.add(r.strip())
    elif kind == "net":
        if isinstance(ref, str) and ref.strip():
            net_set.add(ref.strip())
    elif kind == "net_pair":
        if isinstance(ref, list):
            for r in ref:
                if isinstance(r, str) and r.strip():
                    net_set.add(r.strip())
    elif kind in ("pad_pair", "loop"):
        if isinstance(ref, dict):
            if ref.get("net"):
                net_set.add(str(ref["net"]).strip())
            for k in ("from", "to"):
                if k in ref:
                    parse_endpoint(ref[k])
            for ep in ref.get("endpoints") or []:
                parse_endpoint(ep)
        elif isinstance(ref, list):
            for ep in ref:
                parse_endpoint(ep)
    return des_set, pad_set, net_set


def validate_constraints(
    path_or_data: Any,
    snapshot: Optional[Dict[str, Any]] = None,
    known_designators: Optional[Set[str]] = None,
    known_nets: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """
    Validate a traceable PCB constraints specification, detect stale designator/pad/net
    references and inter-source conflicts (never silently overriding!), and return a
    structured report with `pendingConflicts`.
    """
    raw = load_constraints(path_or_data)
    fails: List[Dict[str, Any]] = []
    warns: List[Dict[str, Any]] = []
    pending_conflicts: List[Dict[str, Any]] = []

    schema_ver = str(raw.get("schemaVersion") or "").strip()
    if schema_ver != CONSTRAINTS_SCHEMA_VERSION:
        fails.append(
            {
                "code": "INVALID_SCHEMA_VERSION",
                "got": schema_ver,
                "expected": CONSTRAINTS_SCHEMA_VERSION,
            }
        )

    raw_list = raw.get("constraints")
    if not isinstance(raw_list, list):
        fails.append({"code": "MISSING_CONSTRAINTS_ARRAY", "message": "'constraints' must be a JSON array"})
        return {
            "ok": False,
            "schemaVersion": schema_ver,
            "ruleVersion": str(raw.get("ruleVersion") or ""),
            "boardProfile": str(raw.get("boardProfile") or ""),
            "activeCount": 0,
            "notApplicableCount": 0,
            "pendingConflictCount": 0,
            "pendingConflicts": [],
            "fails": fails,
            "warnings": warns,
            "constraints": [],
        }

    # Gather known designators, (designator, pad) pairs & nets from optional snapshot
    des_pool: Optional[Set[str]] = set(known_designators) if known_designators is not None else None
    net_pool: Optional[Set[str]] = set(known_nets) if known_nets is not None else None
    pad_pool: Optional[Dict[str, Set[str]]] = None
    if snapshot is not None:
        des_pool = (des_pool or set()) | {c["designator"] for c in snapshot.get("components", []) if c.get("designator")}
        pad_pool = {}
        sn_nets = set()
        if isinstance(snapshot.get("nets"), dict):
            sn_nets.update(snapshot["nets"].keys())
        for c in snapshot.get("components", []):
            d = c.get("designator")
            if d:
                pad_pool[d] = {str(p.get("pad") or "").strip() for p in c.get("pads", []) if str(p.get("pad") or "").strip()}
            for p in c.get("pads", []):
                if p.get("net"):
                    sn_nets.add(p["net"])
        for t in snapshot.get("tracks") or []:
            if t.get("net"):
                sn_nets.add(t["net"])
        net_pool = (net_pool or set()) | sn_nets

    seen_ids: Set[str] = set()
    validated: List[Dict[str, Any]] = []
    active_count = 0
    na_count = 0

    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            fails.append({"code": "MALFORMED_CONSTRAINT", "index": idx, "message": "Constraint entry must be an object"})
            continue

        cid = str(item.get("id") or "").strip()
        if not cid:
            fails.append({"code": "MISSING_ID", "index": idx})
            cid = f"row_{idx}"
        elif cid in seen_ids:
            fails.append({"code": "DUPLICATE_ID", "id": cid})
        seen_ids.add(cid)

        # Target check (reject None, "", [], AND empty {}!)
        target = item.get("target")
        if (
            not isinstance(target, dict)
            or str(target.get("kind") or "").strip().lower() not in VALID_TARGET_KINDS
            or target.get("ref") in (None, "", [], {})
        ):
            fails.append({"code": "INVALID_TARGET", "id": cid, "target": target})
            target = {"kind": "unknown", "ref": ""}

        # Applicability check
        app = item.get("applicability")
        if not isinstance(app, dict) or not isinstance(app.get("active"), bool) or not str(app.get("when") or "").strip():
            fails.append({"code": "INVALID_APPLICABILITY", "id": cid, "applicability": app})
            is_active = True
        else:
            is_active = app["active"]
            if not is_active and not str(app.get("notApplicableReason") or "").strip():
                fails.append({"code": "MISSING_NA_REASON", "id": cid, "message": "Inactive constraint must state notApplicableReason"})

        # Category & severity (normalized case so 'HARD'/'Auto_Extracted' can NEVER bypass checks!)
        cat = str(item.get("category") or "").strip().lower()
        if cat not in CATEGORY_PRECEDENCE:
            fails.append({"code": "INVALID_CATEGORY", "id": cid, "category": cat, "allowed": sorted(CATEGORY_PRECEDENCE)})
        sev = str(item.get("severity") or "").strip().lower()
        if sev not in VALID_SEVERITIES:
            fails.append({"code": "INVALID_SEVERITY", "id": cid, "severity": sev})

        # Unit & measurement method
        unit = str(item.get("unit") or "").strip().lower()
        if unit not in VALID_UNITS:
            fails.append({"code": "UNKNOWN_UNIT", "id": cid, "unit": unit, "allowed": sorted(VALID_UNITS)})
        method = str(item.get("measurementMethod") or "").strip().lower()
        if method not in VALID_MEASUREMENT_METHODS:
            fails.append({"code": "INVALID_MEASUREMENT_METHOD", "id": cid, "measurementMethod": method})

        # Source provenance check
        src = item.get("source")
        if not isinstance(src, dict) or str(src.get("origin") or "").strip().lower() not in VALID_SOURCE_ORIGINS or not str(src.get("title") or "").strip():
            fails.append({"code": "MISSING_SOURCE_PROVENANCE", "id": cid, "source": src})
            src_origin = "unknown"
        else:
            src_origin = str(src["origin"]).strip().lower()
            if src_origin == "datasheet" and not (src.get("url") or src.get("document") or src.get("page")):
                warns.append({"code": "DATASHEET_CITATION_INCOMPLETE", "id": cid, "message": "Datasheet constraint should include url/document and page"})

        # Confirmation status & unverified auto-extract hard-gate blocker!
        conf = str(item.get("confirmationStatus") or "").strip().lower()
        if conf not in VALID_CONFIRMATION_STATES:
            fails.append({"code": "INVALID_CONFIRMATION_STATUS", "id": cid, "confirmationStatus": conf})
        if src_origin == "auto_extracted" and conf != "confirmed" and sev == "hard":
            fails.append(
                {
                    "code": "UNVERIFIED_AUTO_EXTRACTED_HARD_CONSTRAINT",
                    "id": cid,
                    "message": "Auto-extracted constraints MUST be confirmed by a human before becoming severity='hard'",
                }
            )
        if conf == "waived" and not str(item.get("exceptionRationale") or "").strip():
            fails.append({"code": "WAIVED_WITHOUT_RATIONALE", "id": cid, "message": "Waived constraint requires exceptionRationale"})

        # Bounds check (strict: non-empty with at least 1 non-None value, non-negative tols, target inside [min, max]!)
        bounds = item.get("bounds")
        if is_active:
            active_count += 1
            if not isinstance(bounds, dict) or not any(v is not None for v in bounds.values()):
                fails.append({"code": "MISSING_BOUNDS", "id": cid})
                bounds = {}
            else:
                bmin = _finite(bounds.get("min")) if "min" in bounds and bounds["min"] is not None else None
                bmax = _finite(bounds.get("max")) if "max" in bounds and bounds["max"] is not None else None
                btgt = _finite(bounds.get("target")) if "target" in bounds and bounds["target"] is not None else None
                for bk in ("min", "max", "target", "xMm", "yMm", "rotationDeg", "tolMm", "tolDeg"):
                    if bk in bounds and bounds[bk] is not None and _finite(bounds[bk]) is None:
                        fails.append({"code": "NON_FINITE_BOUND", "id": cid, "field": bk, "value": bounds[bk]})
                for tk in ("tolMm", "tolDeg"):
                    tv = _finite(bounds.get(tk))
                    if tv is not None and tv < 0:
                        fails.append({"code": "NEGATIVE_TOLERANCE", "id": cid, "field": tk, "value": tv})
                if bmin is not None and bmax is not None and bmin > bmax:
                    fails.append({"code": "INVERTED_BOUNDS", "id": cid, "min": bmin, "max": bmax})
                if btgt is not None and ((bmin is not None and btgt < bmin - 1e-9) or (bmax is not None and btgt > bmax + 1e-9)):
                    fails.append({"code": "TARGET_OUTSIDE_BOUNDS", "id": cid, "target": btgt, "min": bmin, "max": bmax})
                if method == "locked_position" and (_finite(bounds.get("xMm")) is None or _finite(bounds.get("yMm")) is None):
                    fails.append({"code": "LOCKED_POSITION_MISSING_XY", "id": cid})
        else:
            na_count += 1

        # Cross-reference designators, pad numbers & nets against snapshot/netlist (only for active constraints)
        if is_active and (des_pool is not None or net_pool is not None):
            ref_des, ref_pads, ref_nets = _extract_referenced_entities(target)
            if des_pool is not None:
                for d in sorted(ref_des):
                    if d not in des_pool:
                        fails.append({"code": "STALE_DESIGNATOR_REFERENCE", "id": cid, "designator": d})
            if pad_pool is not None:
                for d, pnum in sorted(ref_pads):
                    if d in pad_pool and pnum not in pad_pool[d]:
                        fails.append(
                            {
                                "code": "STALE_PAD_REFERENCE",
                                "id": cid,
                                "designator": d,
                                "pad": pnum,
                                "message": f"Component '{d}' exists in snapshot but has no pad '{pnum}'",
                            }
                        )
            if net_pool is not None:
                for n in sorted(ref_nets):
                    if n not in net_pool:
                        fails.append({"code": "STALE_NET_REFERENCE", "id": cid, "net": n})

        validated.append(item)

    # Conflict detection across active constraints targeting the same (canonical_target, measurementMethod)
    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for c in validated:
        app = c.get("applicability") or {}
        if not app.get("active") or str(c.get("confirmationStatus") or "").strip().lower() == "waived":
            continue
        key = (_target_canonical_key(c.get("target") or {}), str(c.get("measurementMethod") or "").strip().lower())
        grouped.setdefault(key, []).append(c)

    for (tkey, method), group in sorted(grouped.items()):
        if len(group) < 2:
            continue

        # 1) Mutually contradictory locked_position constraints (x/y, layer, AND rotation!)
        if method == "locked_position":
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    a, b = group[i], group[j]
                    ba, bb = a.get("bounds") or {}, b.get("bounds") or {}
                    ax, ay = _finite(ba.get("xMm")), _finite(ba.get("yMm"))
                    bx, by = _finite(bb.get("xMm")), _finite(bb.get("yMm"))
                    ta = _finite(ba.get("tolMm"))
                    tb = _finite(bb.get("tolMm"))
                    tol_mm = max(0.05 if ta is None else ta, 0.05 if tb is None else tb)
                    tda = _finite(ba.get("tolDeg"))
                    tdb = _finite(bb.get("tolDeg"))
                    tol_deg = max(1.0 if tda is None else tda, 1.0 if tdb is None else tdb)

                    reasons: List[str] = []
                    dist = None
                    if None not in (ax, ay, bx, by):
                        dist = math.hypot(ax - bx, ay - by)
                        if dist > tol_mm + 1e-9:
                            reasons.append(f"XY delta={dist:.3f} mm > tol {tol_mm} mm")
                    cu_cnt = None
                    if isinstance(snapshot, dict):
                        st_obj = snapshot.get("stackup") or {}
                        st_layers = st_obj.get("layers") or []
                        cu_layers = [ly for ly in st_layers if str(ly.get("type") or "").lower() == "copper"]
                        if cu_layers:
                            cu_cnt = len(cu_layers)
                        elif isinstance(st_obj.get("copperLayerCount"), int) and int(st_obj["copperLayerCount"]) >= 1:
                            cu_cnt = int(st_obj["copperLayerCount"])
                    la = _norm_layer_str(ba.get("layer"), cu_cnt)
                    lb = _norm_layer_str(bb.get("layer"), cu_cnt)
                    if la and lb and la != lb:
                        reasons.append(f"layer '{la}' vs '{lb}'")
                    ra = _finite(ba.get("rotationDeg"))
                    rb = _finite(bb.get("rotationDeg"))
                    if ra is not None and rb is not None:
                        ang_d = _angle_diff_deg(ra, rb)
                        if ang_d > tol_deg + 1e-9:
                            reasons.append(f"rotation delta={ang_d:.2f} deg > tol {tol_deg} deg")

                    if reasons:
                        conflict = {
                            "code": "CONFLICTING_LOCKED_POSITIONS",
                            "target": tkey,
                            "measurementMethod": method,
                            "constraintIds": [a.get("id"), b.get("id")],
                            "categories": [a.get("category"), b.get("category")],
                            "deltaMm": round(dist, 4) if dist is not None else None,
                            "resolution": "PENDING_HUMAN_DECISION",
                            "message": f"Contradictory locked positions for {tkey} ({a.get('id')} vs {b.get('id')}): {'; '.join(reasons)}",
                        }
                        pending_conflicts.append(conflict)
                        fails.append(conflict)
            continue

        # 2) Scalar min/max/target bound conflicts across sources (never silently overwrite!)
        comparable = []
        for c in group:
            u = str(c.get("unit") or "").strip().lower()
            b = c.get("bounds") or {}
            bmin = _finite(b.get("min"))
            bmax = _finite(b.get("max"))
            btgt = _finite(b.get("target"))
            if u in ("mm", "mil"):
                bmin = _to_mm_if_length(bmin, u) if bmin is not None else None
                bmax = _to_mm_if_length(bmax, u) if bmax is not None else None
                btgt = _to_mm_if_length(btgt, u) if btgt is not None else None
                norm_u = "mm"
            else:
                norm_u = u
            comparable.append((c, norm_u, bmin, bmax, btgt))

        for i in range(len(comparable)):
            for j in range(i + 1, len(comparable)):
                ca, ua, amin, amax, atgt = comparable[i]
                cb, ub, bmin, bmax, btgt = comparable[j]
                if ua != ub:
                    continue
                # Disjoint range or target outside peer's allowed interval => hard conflict
                disjoint = (
                    (amin is not None and bmax is not None and amin > bmax + 1e-9)
                    or (bmin is not None and amax is not None and bmin > amax + 1e-9)
                    or (atgt is not None and ((bmin is not None and atgt < bmin - 1e-9) or (bmax is not None and atgt > bmax + 1e-9)))
                    or (btgt is not None and ((amin is not None and btgt < amin - 1e-9) or (amax is not None and btgt > amax + 1e-9)))
                )
                if disjoint:
                    conflict = {
                        "code": "CONFLICTING_CONSTRAINT_BOUNDS",
                        "target": tkey,
                        "measurementMethod": method,
                        "unit": ua,
                        "constraintIds": [ca.get("id"), cb.get("id")],
                        "categories": [ca.get("category"), cb.get("category")],
                        "resolution": "PENDING_HUMAN_DECISION",
                        "message": (
                            f"Disjoint bounds on {tkey} ({method}): {ca.get('id')} [{amin},{amax},tgt={atgt}] "
                            f"vs {cb.get('id')} [{bmin},{bmax},tgt={btgt}] {ua}"
                        ),
                    }
                    pending_conflicts.append(conflict)
                    fails.append(conflict)
                elif (
                    (amax is not None and bmax is not None and abs(amax - bmax) > 1e-6)
                    or (amin is not None and bmin is not None and abs(amin - bmin) > 1e-6)
                    or (atgt is not None and btgt is not None and abs(atgt - btgt) > 1e-6)
                ):
                    pending_conflicts.append(
                        {
                            "code": "SOURCE_PRECEDENCE_REVIEW",
                            "target": tkey,
                            "measurementMethod": method,
                            "unit": ua,
                            "constraintIds": [ca.get("id"), cb.get("id")],
                            "categories": [ca.get("category"), cb.get("category")],
                            "recommendedOrder": sorted(
                                [ca.get("id"), cb.get("id")],
                                key=lambda cid_: CATEGORY_PRECEDENCE.get(
                                    str((ca if cid_ == ca.get("id") else cb).get("category") or "").strip().lower(), 0
                                ),
                                reverse=True,
                            ),
                            "resolution": "PENDING_HUMAN_DECISION",
                            "message": (
                                f"Multiple sources set different bounds on {tkey} ({method}); "
                                "confirm precedence explicitly instead of silent override"
                            ),
                        }
                    )

    return {
        "ok": len(fails) == 0,
        "schemaVersion": schema_ver,
        "ruleVersion": str(raw.get("ruleVersion") or ""),
        "boardProfile": str(raw.get("boardProfile") or ""),
        "netRoles": raw.get("netRoles"),
        "requiredEvidence": raw.get("requiredEvidence"),
        "activeCount": active_count,
        "notApplicableCount": na_count,
        "pendingConflictCount": len(pending_conflicts),
        "pendingConflicts": pending_conflicts,
        "fails": fails,
        "warnings": warns,
        "constraints": validated,
    }
