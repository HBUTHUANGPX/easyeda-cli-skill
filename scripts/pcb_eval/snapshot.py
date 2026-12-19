"""
Issue #8: Versioned, replayable board-level PCB geometry snapshot normalizer
and data-completeness reporter.

- Normalizes mm / mil / in / inch + non-zero origin + rotation & bottom mirror
  conventions to canonical mm.
- 100% idempotent reload (`load_pcb_snapshot(load_pcb_snapshot(x))` preserves
  completeness, missing layers, expectedCounts, and contentDigest).
- Preserves full backward compatibility with legacy v2.1.0 `pcb_baseline` JSON.
- Explicitly distinguishes `filledCopper` (actual filled copper) vs `pourBoundaries`.
- Never fabricates omitted track/arc/via dimensions (`None` stays `None`).
- Records missing sections, missing copper layers, and pagination count mismatches —
  never masquerading unextracted data as an empty complete list `[]`.
- Computes deterministic, order-independent SHA256 `contentDigest` excluding timestamps.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SNAPSHOT_SCHEMA_VERSION = "pcb-geometry-snapshot/1.0"
LEGACY_SCHEMA_VERSION = "legacy-pcb-baseline"
VALID_UNITS = {"mm": 1.0, "mil": 0.0254, "in": 25.4, "inch": 25.4}
VALID_BOTTOM_MIRRORS = {"none", "mirror_180", "negate"}
VALID_ROTATION_CONVENTIONS = {"ccw_deg", "cw_deg"}
VALID_CENTER_MODES = {"component_origin", "pad_bbox_center", "body_bbox_center", "mid"}
VALID_POUR_STATES = {"rebuilt", "stale", "unfilled", "unknown"}

CORE_GEOMETRY_SECTIONS = (
    "boardOutline",
    "slots",
    "stackup",
    "keepouts",
    "mechanicalLocks",
    "components",
    "nets",
    "tracks",
    "arcs",
    "vias",
    "pourBoundaries",
    "filledCopper",
)


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _req_float(val: Any, label: str) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    return f


def _opt_float(val: Any, label: str) -> Optional[float]:
    if val is None:
        return None
    return _req_float(val, label)


def _req_nonneg_float(val: Any, label: str) -> float:
    f = _req_float(val, label)
    if f < 0:
        raise ValueError(f"{label} must be >= 0 (got {val!r})")
    return f


def _opt_nonneg_float(val: Any, label: str) -> Optional[float]:
    if val is None:
        return None
    return _req_nonneg_float(val, label)


def _req_nonneg_int(val: Any, label: str) -> int:
    if val is None or isinstance(val, bool) or isinstance(val, float):
        if isinstance(val, float) and math.isfinite(val) and val.is_integer() and val >= 0:
            return int(val)
        raise ValueError(f"{label} must be a non-negative integer (got {val!r})")
    if not isinstance(val, int):
        raise ValueError(f"{label} must be a non-negative integer (got {val!r})")
    if val < 0:
        raise ValueError(f"{label} must be >= 0 (got {val!r})")
    return val


def _is_valid_drc_dict(drc: Any) -> bool:
    if not isinstance(drc, dict):
        return False
    has_cnt = "errorCount" in drc and drc["errorCount"] is not None
    has_errs = "errors" in drc and drc["errors"] is not None
    if not has_cnt and not has_errs:
        return False
    if has_cnt:
        ec = drc["errorCount"]
        if isinstance(ec, bool) or not isinstance(ec, int) or ec < 0:
            return False
    if has_errs and not isinstance(drc["errors"], list):
        return False
    for opt_k in ("shortCount", "clearanceCount", "unroutedCount"):
        if opt_k in drc:
            v = drc[opt_k]
            if v is None or isinstance(v, bool) or not isinstance(v, int) or v < 0:
                return False
    return True


def _norm_layer(raw: Any, multi_layer_l2_is_inner: bool = False, copper_layer_count: int = 2) -> str:
    s = str(raw or "").strip().lower()
    is_multi = multi_layer_l2_is_inner or copper_layer_count >= 4
    if s in ("t", "top", "toplayer", "top layer", "f.cu", "l1", "1", "顶层"):
        return "top"
    if s in ("b", "bot", "bottom", "bottomlayer", "bottom layer", "b.cu", "底层"):
        return "bottom"
    if s in ("l2", "2", "in1", "inner1", "innerlayer1", "inner layer 1", "in1.cu"):
        return "in1" if is_multi else "bottom"
    if is_multi:
        if s in ("l3", "3", "in2", "inner2", "innerlayer2", "inner layer 2", "in2.cu"):
            return "in2"
        if s in ("l4", "4"):
            return "bottom" if copper_layer_count <= 4 else "in3"
        if s in ("in3", "inner3", "innerlayer3", "inner layer 3", "in3.cu"):
            return "in3"
        if s in ("l5", "5", "in4", "inner4", "innerlayer4", "inner layer 4", "in4.cu"):
            return "in4"
        if s in ("l6", "6"):
            return "bottom" if copper_layer_count <= 6 else "in5"
    return s or "unknown"


def _norm_point(pt: Any, scale: float, ox: float, oy: float, label: str) -> Dict[str, float]:
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        x = _req_float(pt[0], f"{label}[0]") * scale - ox
        y = _req_float(pt[1], f"{label}[1]") * scale - oy
        return {"xMm": _r4(x), "yMm": _r4(y)}
    if isinstance(pt, dict):
        if "xMm" in pt and "yMm" in pt:
            return {
                "xMm": _r4(_req_float(pt["xMm"], f"{label}.xMm")),
                "yMm": _r4(_req_float(pt["yMm"], f"{label}.yMm")),
            }
        xr = pt.get("x")
        yr = pt.get("y")
        return {
            "xMm": _r4(_req_float(xr, f"{label}.x") * scale - ox),
            "yMm": _r4(_req_float(yr, f"{label}.y") * scale - oy),
        }
    raise ValueError(f"{label} must be [x, y] or {{x, y}} (got {pt!r})")


def _norm_bbox(bb: Any, scale: float, ox: float, oy: float, label: str) -> Optional[Dict[str, float]]:
    if bb is None:
        return None
    if not isinstance(bb, dict):
        raise ValueError(f"{label} must be an object")
    if all(k in bb for k in ("xminMm", "yminMm", "xmaxMm", "ymaxMm")):
        xmin = _req_float(bb["xminMm"], f"{label}.xminMm")
        ymin = _req_float(bb["yminMm"], f"{label}.yminMm")
        xmax = _req_float(bb["xmaxMm"], f"{label}.xmaxMm")
        ymax = _req_float(bb["ymaxMm"], f"{label}.ymaxMm")
    else:
        xmin = _req_float(bb.get("xmin"), f"{label}.xmin") * scale - ox
        ymin = _req_float(bb.get("ymin"), f"{label}.ymin") * scale - oy
        xmax = _req_float(bb.get("xmax"), f"{label}.xmax") * scale - ox
        ymax = _req_float(bb.get("ymax"), f"{label}.ymax") * scale - oy
    if xmin > xmax or ymin > ymax:
        raise ValueError(f"{label} inverted bbox ({xmin}..{xmax}, {ymin}..{ymax})")
    # Round corners FIRST before computing width/height so reload is 100% idempotent (0.0001 mm drift-free!)
    xmin_r, ymin_r, xmax_r, ymax_r = _r4(xmin), _r4(ymin), _r4(xmax), _r4(ymax)
    return {
        "xminMm": xmin_r,
        "yminMm": ymin_r,
        "xmaxMm": xmax_r,
        "ymaxMm": ymax_r,
        "widthMm": _r4(xmax_r - xmin_r),
        "heightMm": _r4(ymax_r - ymin_r),
    }


def _polygon_bbox(pts: Sequence[Dict[str, float]]) -> Optional[Dict[str, float]]:
    if not pts:
        return None
    xs = [p["xMm"] for p in pts]
    ys = [p["yMm"] for p in pts]
    return {
        "xminMm": _r4(min(xs)),
        "yminMm": _r4(min(ys)),
        "xmaxMm": _r4(max(xs)),
        "ymaxMm": _r4(max(ys)),
        "widthMm": _r4(max(xs) - min(xs)),
        "heightMm": _r4(max(ys) - min(ys)),
    }


def _norm_polygon(raw_poly: Any, scale: float, ox: float, oy: float, label: str) -> List[Dict[str, float]]:
    if not isinstance(raw_poly, list):
        raise ValueError(f"{label} must be a list of points")
    return [_norm_point(p, scale, ox, oy, f"{label}[{i}]") for i, p in enumerate(raw_poly)]


def _polygon_area_mm2(pts: Sequence[Dict[str, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    acc = 0.0
    n = len(pts)
    for i in range(n):
        j = (i + 1) % n
        acc += pts[i]["xMm"] * pts[j]["yMm"] - pts[j]["xMm"] * pts[i]["yMm"]
    return _r4(abs(acc) * 0.5)


def _canonical_polygon_pts(pts: Sequence[Dict[str, float]]) -> List[Dict[str, float]]:
    """
    Canonicalize a closed polygon's vertex order (rotation + reversal invariant)
    so the same physical polygon produces an identical contentDigest regardless of
    starting vertex or CW/CCW winding.
    """
    if not pts:
        return []
    tuples = [(p["xMm"], p["yMm"]) for p in pts]
    # Drop duplicate closing vertex if last == first
    if len(tuples) > 1 and tuples[-1] == tuples[0]:
        tuples = tuples[:-1]
    n = len(tuples)
    if n <= 1:
        return [{"xMm": t[0], "yMm": t[1]} for t in tuples]

    def _best_rot(seq: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
        min_v = min(seq)
        cands = [seq[i:] + seq[:i] for i, v in enumerate(seq) if v == min_v]
        return min(cands)

    fwd = _best_rot(tuples)
    rev = _best_rot(list(reversed(tuples)))
    chosen = min(fwd, rev)
    return [{"xMm": t[0], "yMm": t[1]} for t in chosen]


def _canonical_arc(a: Dict[str, Any]) -> Dict[str, Any]:
    """Canonicalize arc representation so reversed sweep (start->end vs end->start) hashes identically."""
    s_ang = a["startAngleDeg"] % 360.0
    sweep = a["sweepDeg"]
    if sweep < 0:
        s_ang = (a["endAngleDeg"]) % 360.0
        sweep = abs(sweep)
    e_ang = _r4(s_ang + sweep)
    return {
        "net": a["net"],
        "layer": a["layer"],
        "cxMm": a["cxMm"],
        "cyMm": a["cyMm"],
        "radiusMm": a["radiusMm"],
        "startAngleDeg": _r4(s_ang),
        "endAngleDeg": e_ang,
        "sweepDeg": _r4(sweep),
        "widthMm": a["widthMm"],
    }


def _canonical_digest(norm: Dict[str, Any]) -> str:
    """
    Order-, unit-, origin-, winding-, and convention-independent SHA256 digest of
    normalized millimeter geometry, excluding volatile timestamps.
    """
    def _sort_pts_key(pts: Sequence[Dict[str, float]]) -> Tuple[Tuple[float, float], ...]:
        return tuple((p["xMm"], p["yMm"]) for p in pts)

    def _nf(v: Optional[float]) -> float:
        return -1e18 if v is None else float(v)

    def _canonical_seg(t: Dict[str, Any]) -> Dict[str, Any]:
        p1 = (t["x1Mm"], t["y1Mm"])
        p2 = (t["x2Mm"], t["y2Mm"])
        if p2 < p1:
            p1, p2 = p2, p1
        return {
            "net": t["net"],
            "layer": t["layer"],
            "x1Mm": p1[0],
            "y1Mm": p1[1],
            "x2Mm": p2[0],
            "y2Mm": p2[1],
            "widthMm": t["widthMm"],
        }

    comps_canon = []
    for c in sorted(norm["components"], key=lambda x: x["designator"]):
        pads_c = sorted(
            [
                {
                    "pad": p["pad"],
                    "net": p["net"],
                    "type": p["type"],
                    "layer": p["layer"],
                    "layers": sorted(p["layers"]),
                    "xMm": p["xMm"],
                    "yMm": p["yMm"],
                    "widthMm": p["widthMm"],
                    "heightMm": p["heightMm"],
                    "drillMm": p["drillMm"],
                }
                for p in c["pads"]
            ],
            key=lambda p: (
                p["pad"],
                p["net"],
                p["type"],
                p["layer"],
                _nf(p["xMm"]),
                _nf(p["yMm"]),
                _nf(p["widthMm"]),
                _nf(p["heightMm"]),
                _nf(p["drillMm"]),
            ),
        )
        comps_canon.append(
            {
                "designator": c["designator"],
                "footprint": c["footprint"],
                "layer": c["layer"],
                "xMm": c["xMm"],
                "yMm": c["yMm"],
                # Hash canonical CCW / mirror-resolved angle so cw_deg 270 == ccw_deg 90!
                "effectiveRotationDeg": c["effectiveRotationDeg"],
                "mountType": c["mountType"],
                "dnp": c["dnp"],
                "locked": c["locked"],
                "bodyBBoxMm": c["bodyBBoxMm"],
                "pads": pads_c,
            }
        )

    tracks_canon = sorted(
        [_canonical_seg(t) for t in (norm["tracks"] or [])],
        key=lambda x: (x["layer"], x["net"], x["x1Mm"], x["y1Mm"], x["x2Mm"], x["y2Mm"], _nf(x["widthMm"])),
    )
    arcs_canon = sorted(
        [_canonical_arc(a) for a in (norm["arcs"] or [])],
        key=lambda x: (x["layer"], x["net"], x["cxMm"], x["cyMm"], x["radiusMm"], x["startAngleDeg"], x["sweepDeg"], _nf(x["widthMm"])),
    )
    vias_canon = sorted(
        [
            {
                "net": v["net"],
                "xMm": v["xMm"],
                "yMm": v["yMm"],
                "drillMm": v["drillMm"],
                "outerMm": v["outerMm"],
                "startLayer": v["startLayer"],
                "endLayer": v["endLayer"],
                "layers": sorted(v["layers"]),
            }
            for v in (norm["vias"] or [])
        ],
        key=lambda x: (x["net"], x["xMm"], x["yMm"], x["startLayer"], x["endLayer"], _nf(x["drillMm"]), _nf(x["outerMm"])),
    )
    slots_canon = sorted(
        [{"polygon": _canonical_polygon_pts(s["polygon"]), "bboxMm": s["bboxMm"]} for s in (norm["slots"] or [])],
        key=lambda x: _sort_pts_key(x["polygon"]),
    )
    keepouts_canon = sorted(
        [{"layers": sorted(k["layers"]), "polygon": _canonical_polygon_pts(k["polygon"]), "bboxMm": k["bboxMm"], "reason": k["reason"]} for k in (norm["keepouts"] or [])],
        key=lambda x: (tuple(x["layers"]), _sort_pts_key(x["polygon"]), x["reason"]),
    )
    locks_canon = sorted(
        [
            {
                "designator": lk["designator"],
                "layer": lk["layer"],
                "xMm": lk["xMm"],
                "yMm": lk["yMm"],
                "effectiveRotationDeg": lk["effectiveRotationDeg"],
                "tolMm": lk["tolMm"],
                "tolDeg": lk["tolDeg"],
                "allowOverhangMm": lk["allowOverhangMm"],
            }
            for lk in (norm["mechanicalLocks"] or [])
        ],
        key=lambda x: x["designator"],
    )
    pours_canon = sorted(
        [{"net": p["net"], "layer": p["layer"], "state": p["state"], "polygon": _canonical_polygon_pts(p["polygon"])} for p in (norm["pourBoundaries"] or [])],
        key=lambda x: (x["layer"], x["net"], x["state"], _sort_pts_key(x["polygon"])),
    )
    filled_canon = sorted(
        [
            {
                "net": f["net"],
                "layer": f["layer"],
                "areaMm2": f["areaMm2"],
                "polygon": _canonical_polygon_pts(f["polygon"]),
                **(
                    {"holes": sorted((_canonical_polygon_pts(h) for h in f["holes"]), key=_sort_pts_key)}
                    if f.get("holes")
                    else {}
                ),
            }
            for f in (norm["filledCopper"] or [])
        ],
        key=lambda x: (
            x["layer"],
            x["net"],
            x["areaMm2"],
            _sort_pts_key(x["polygon"]),
            tuple(_sort_pts_key(h) for h in x.get("holes", ())),
        ),
    )
    nets_canon = (
        {k: sorted(v) for k, v in sorted(norm["nets"].items())}
        if isinstance(norm["nets"], dict)
        else None
    )
    bo_canon = None
    if norm["boardOutline"] is not None:
        bo_canon = {
            "polygon": _canonical_polygon_pts(norm["boardOutline"].get("polygon") or []),
            "bboxMm": norm["boardOutline"].get("bboxMm"),
        }

    payload = {
        "schemaVersion": norm["schemaVersion"],
        "centerMode": norm["centerMode"],
        "boardOutline": bo_canon,
        "slots": slots_canon if norm["slots"] is not None else None,
        "stackup": norm["stackup"],
        "keepouts": keepouts_canon if norm["keepouts"] is not None else None,
        "mechanicalLocks": locks_canon if norm["mechanicalLocks"] is not None else None,
        "components": comps_canon,
        "nets": nets_canon,
        "tracks": tracks_canon if norm["tracks"] is not None else None,
        "arcs": arcs_canon if norm["arcs"] is not None else None,
        "vias": vias_canon if norm["vias"] is not None else None,
        "pourBoundaries": pours_canon if norm["pourBoundaries"] is not None else None,
        "filledCopper": filled_canon if norm["filledCopper"] is not None else None,
        "missingSections": sorted(norm["completeness"]["missingSections"]),
        "missingCopperLayers": sorted(norm["completeness"]["missingCopperLayers"]),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_pcb_snapshot(path_or_data: Any) -> Dict[str, Any]:
    """
    Load and normalize a `pcb-geometry-snapshot/1.0` OR legacy `pcb_baseline` JSON
    into a canonical millimeter-unit snapshot with completeness report & contentDigest.
    Idempotent on already-normalized snapshots.
    """
    if isinstance(path_or_data, (str, Path)):
        raw = json.loads(Path(path_or_data).read_text(encoding="utf-8-sig"))
    elif isinstance(path_or_data, dict):
        raw = path_or_data
    else:
        raise ValueError("Snapshot input must be a file path or JSON object")

    if not isinstance(raw, dict):
        raise ValueError("PCB snapshot root must be a JSON object")

    schema_ver = str(raw.get("schemaVersion") or "").strip()
    is_legacy = schema_ver in ("", LEGACY_SCHEMA_VERSION)
    if not is_legacy and schema_ver != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError(f"Unsupported snapshot schemaVersion '{schema_ver}' (expected '{SNAPSHOT_SCHEMA_VERSION}')")

    unit = str(raw.get("unit") or "mm").strip().lower()
    if unit not in VALID_UNITS:
        raise ValueError(f"Unsupported unit '{unit}' (expected one of {sorted(VALID_UNITS)})")
    scale = VALID_UNITS[unit]

    origin = raw.get("origin") if isinstance(raw.get("origin"), dict) else {}
    ox_raw = origin["x"] if "x" in origin else origin.get("offsetX", 0.0)
    oy_raw = origin["y"] if "y" in origin else origin.get("offsetY", 0.0)
    ox = _req_float(ox_raw, "origin.x") * scale
    oy = _req_float(oy_raw, "origin.y") * scale

    rot_conv = str(raw.get("rotationConvention") or "ccw_deg").strip().lower()
    if rot_conv not in VALID_ROTATION_CONVENTIONS:
        raise ValueError(f"Unsupported rotationConvention '{rot_conv}'")
    bottom_mirror = str(raw.get("bottomMirrorConvention") or "none").strip().lower()
    if bottom_mirror not in VALID_BOTTOM_MIRRORS:
        raise ValueError(f"Unsupported bottomMirrorConvention '{bottom_mirror}'")
    center_mode = str(raw.get("centerMode") or "component_origin").strip().lower()
    if center_mode not in VALID_CENTER_MODES:
        raise ValueError(f"Unsupported centerMode '{center_mode}'")

    # Preserve extraction metadata cleanly across normalized reloads!
    extraction = raw.get("extraction") if isinstance(raw.get("extraction"), dict) else {}
    prev_comp = raw.get("completeness") if isinstance(raw.get("completeness"), dict) else {}
    explicit_missing = {
        str(m).strip() for m in (extraction.get("missing") or []) if isinstance(m, str) and m.strip()
    }
    explicit_missing_layers_raw = list(extraction.get("missingLayers") or [])
    if not explicit_missing_layers_raw and isinstance(prev_comp.get("missingCopperLayers"), list):
        explicit_missing_layers_raw = list(prev_comp["missingCopperLayers"])

    extracted_layers_raw = extraction.get("extractedLayers")
    expected_counts = extraction.get("expectedCounts") if isinstance(extraction.get("expectedCounts"), dict) else {}

    missing_sections: List[str] = []
    present_sections: List[str] = []
    incomplete_issues: List[Dict[str, Any]] = []

    def is_section_missing(key: str) -> bool:
        return key in explicit_missing or key not in raw or raw[key] is None

    # Parse stackup FIRST so layer-naming and multi-layer THT/via spans know the copper layers!
    stackup: Optional[Dict[str, Any]] = None
    has_vertical_thickness = False
    multi_layer_l2_is_inner = False
    inferred_copper_count = 2
    stackup_copper_layers: List[str] = ["top", "bottom"]

    if is_section_missing("stackup"):
        missing_sections.append("stackup")
    else:
        present_sections.append("stackup")
        st = raw["stackup"]
        if not isinstance(st, dict):
            raise ValueError("stackup must be an object")
        raw_layers = st.get("layers") or []
        if not isinstance(raw_layers, list):
            raise ValueError("stackup.layers must be an array")
        declared_cnt = _req_nonneg_int(st["copperLayerCount"], "stackup.copperLayerCount") if st.get("copperLayerCount") is not None else 0
        copper_like = sum(1 for ly in raw_layers if isinstance(ly, dict) and str(ly.get("type") or "copper").lower() == "copper")
        inferred_copper_count = max(2, declared_cnt, copper_like)
        if inferred_copper_count >= 4:
            multi_layer_l2_is_inner = True

        layers_norm = []
        for idx, ly in enumerate(raw_layers):
            if not isinstance(ly, dict):
                raise ValueError(f"stackup.layers[{idx}] must be an object")
            thick_mm = _opt_nonneg_float(ly.get("thicknessMm"), f"stackup.layers[{idx}].thicknessMm")
            if thick_mm is None and ly.get("thickness") is not None:
                thick_mm = _req_nonneg_float(ly["thickness"], f"stackup.layers[{idx}].thickness") * scale
            ltype = str(ly.get("type") or "copper").strip().lower()
            lid = _norm_layer(ly.get("id") or ly.get("name"), multi_layer_l2_is_inner, inferred_copper_count) if ltype == "copper" else str(ly.get("id") or ly.get("name") or "").strip().lower()
            layers_norm.append(
                {
                    "id": lid,
                    "name": str(ly.get("name") or ly.get("id") or ""),
                    "type": ltype,
                    "thicknessMm": _r4(thick_mm) if thick_mm is not None else None,
                    "copperOz": _opt_nonneg_float(ly.get("copperOz"), f"stackup.layers[{idx}].copperOz"),
                }
            )
        total_t = _opt_nonneg_float(st.get("totalThicknessMm"), "stackup.totalThicknessMm")
        if total_t is None and st.get("totalThickness") is not None:
            total_t = _req_nonneg_float(st["totalThickness"], "stackup.totalThickness") * scale
        copper_ids = [l["id"] for l in layers_norm if l["type"] == "copper" and l["id"]]
        if len(copper_ids) >= 2:
            stackup_copper_layers = copper_ids
        copper_count = declared_cnt if st.get("copperLayerCount") is not None else len(copper_ids)
        has_vertical_thickness = total_t is not None or (
            len(layers_norm) > 0 and all(l["thicknessMm"] is not None for l in layers_norm)
        )
        stackup = {
            "copperLayerCount": copper_count,
            "totalThicknessMm": _r4(total_t) if total_t is not None else None,
            "layers": layers_norm,
        }

    def nl(v: Any) -> str:
        return _norm_layer(v, multi_layer_l2_is_inner, inferred_copper_count)

    explicit_missing_layers = {nl(ly) for ly in explicit_missing_layers_raw if isinstance(ly, str) and ly.strip()}
    extracted_layers = (
        {nl(ly) for ly in extracted_layers_raw if isinstance(ly, str) and ly.strip()}
        if isinstance(extracted_layers_raw, list)
        else None
    )

    # 1) boardOutline
    board_outline: Optional[Dict[str, Any]] = None
    if is_section_missing("boardOutline"):
        missing_sections.append("boardOutline")
    else:
        present_sections.append("boardOutline")
        bo = raw["boardOutline"]
        if isinstance(bo, list):
            poly = _norm_polygon(bo, scale, ox, oy, "boardOutline")
            board_outline = {"polygon": poly, "bboxMm": _polygon_bbox(poly)}
        elif isinstance(bo, dict):
            poly = _norm_polygon(bo["polygon"], scale, ox, oy, "boardOutline.polygon") if "polygon" in bo and bo["polygon"] is not None else []
            bb = _norm_bbox(bo.get("bboxMm") or bo.get("bbox"), scale, ox, oy, "boardOutline.bbox") or _polygon_bbox(poly)
            if not poly and bb:
                poly = [
                    {"xMm": bb["xminMm"], "yMm": bb["yminMm"]},
                    {"xMm": bb["xmaxMm"], "yMm": bb["yminMm"]},
                    {"xMm": bb["xmaxMm"], "yMm": bb["ymaxMm"]},
                    {"xMm": bb["xminMm"], "yMm": bb["ymaxMm"]},
                ]
            board_outline = {"polygon": poly, "bboxMm": bb}
        else:
            raise ValueError("boardOutline must be a polygon list or object")

    # 2) slots
    slots: Optional[List[Dict[str, Any]]] = None
    if is_section_missing("slots"):
        missing_sections.append("slots")
    else:
        present_sections.append("slots")
        if not isinstance(raw["slots"], list):
            raise ValueError("slots must be an array")
        slots = []
        for i, sl in enumerate(raw["slots"]):
            if not isinstance(sl, dict):
                raise ValueError(f"slots[{i}] must be an object")
            poly = _norm_polygon(sl.get("polygon") or [], scale, ox, oy, f"slots[{i}].polygon") if sl.get("polygon") else []
            bb = _norm_bbox(sl.get("bboxMm") or sl.get("bbox"), scale, ox, oy, f"slots[{i}].bbox") or _polygon_bbox(poly)
            slots.append({"id": str(sl.get("id") or f"slot_{i+1}"), "polygon": poly, "bboxMm": bb})

    # 4) keepouts
    keepouts: Optional[List[Dict[str, Any]]] = None
    if is_section_missing("keepouts"):
        missing_sections.append("keepouts")
    else:
        present_sections.append("keepouts")
        if not isinstance(raw["keepouts"], list):
            raise ValueError("keepouts must be an array")
        keepouts = []
        for i, ko in enumerate(raw["keepouts"]):
            if not isinstance(ko, dict):
                raise ValueError(f"keepouts[{i}] must be an object")
            poly = _norm_polygon(ko.get("polygon") or [], scale, ox, oy, f"keepouts[{i}].polygon") if ko.get("polygon") else []
            bb = _norm_bbox(ko.get("bboxMm") or ko.get("bbox"), scale, ox, oy, f"keepouts[{i}].bbox") or _polygon_bbox(poly)
            raw_ly = ko.get("layers") or ([ko["layer"]] if ko.get("layer") else ["all"])
            keepouts.append(
                {
                    "id": str(ko.get("id") or f"keepout_{i+1}"),
                    "layers": [nl(l) for l in raw_ly],
                    "polygon": poly,
                    "bboxMm": bb,
                    "reason": str(ko.get("reason") or ""),
                }
            )

    # 5) mechanicalLocks
    mech_locks: Optional[List[Dict[str, Any]]] = None
    if is_section_missing("mechanicalLocks"):
        missing_sections.append("mechanicalLocks")
    else:
        present_sections.append("mechanicalLocks")
        if not isinstance(raw["mechanicalLocks"], list):
            raise ValueError("mechanicalLocks must be an array")
        mech_locks = []
        for i, lk in enumerate(raw["mechanicalLocks"]):
            if not isinstance(lk, dict):
                raise ValueError(f"mechanicalLocks[{i}] must be an object")
            des = str(lk.get("designator") or "").strip()
            if not des:
                raise ValueError(f"mechanicalLocks[{i}] missing designator")
            pt = _norm_point(lk, scale, ox, oy, f"mechanicalLocks[{i}]")
            lk_layer = nl(lk.get("layer") or "top")
            rot = _opt_float(lk.get("rotationDeg") if "rotationDeg" in lk else lk.get("rotation"), f"mechanicalLocks[{i}].rotation")
            eff_lk_rot: Optional[float] = None
            if lk.get("effectiveRotationDeg") is not None:
                eff_lk_rot = _r4(_req_float(lk["effectiveRotationDeg"], f"mechanicalLocks[{i}].effectiveRotationDeg") % 360.0)
            elif rot is not None:
                er = (-rot) % 360.0 if rot_conv == "cw_deg" else rot % 360.0
                if lk_layer == "bottom":
                    if bottom_mirror == "mirror_180":
                        er = (180.0 - er) % 360.0
                    elif bottom_mirror == "negate":
                        er = (-er) % 360.0
                eff_lk_rot = _r4(er)
            tol = _opt_nonneg_float(lk.get("tolMm"), f"mechanicalLocks[{i}].tolMm")
            if tol is None and lk.get("tol") is not None:
                tol = _req_nonneg_float(lk["tol"], f"mechanicalLocks[{i}].tol") * scale
            tol_deg = _opt_nonneg_float(lk.get("tolDeg"), f"mechanicalLocks[{i}].tolDeg")
            overhang = _opt_nonneg_float(lk.get("allowOverhangMm"), f"mechanicalLocks[{i}].allowOverhangMm")
            if overhang is None and lk.get("allowOverhang") is not None:
                overhang = _req_nonneg_float(lk["allowOverhang"], f"mechanicalLocks[{i}].allowOverhang") * scale
            mech_locks.append(
                {
                    "designator": des,
                    "layer": lk_layer,
                    "xMm": pt["xMm"],
                    "yMm": pt["yMm"],
                    "rotationDeg": _r4(rot) if rot is not None else None,
                    "effectiveRotationDeg": eff_lk_rot,
                    "tolMm": _r4(tol) if tol is not None else 0.15,
                    "tolDeg": _r4(tol_deg) if tol_deg is not None else 1.0,
                    "allowOverhangMm": _r4(overhang) if overhang is not None else 0.0,
                    "reason": str(lk.get("reason") or ""),
                }
            )

    # 6) components
    components: List[Dict[str, Any]] = []
    pads_missing_coords = 0
    total_pads = 0
    seen_des = set()
    if is_section_missing("components"):
        missing_sections.append("components")
    else:
        present_sections.append("components")
        raw_comps = raw["components"]
        if isinstance(raw_comps, dict):
            comp_iter = [{**v, "designator": v.get("designator") or k} for k, v in raw_comps.items() if isinstance(v, dict)]
            if len(comp_iter) != len(raw_comps):
                raise ValueError("components object contains non-object entry")
        elif isinstance(raw_comps, list):
            if any(not isinstance(c, dict) for c in raw_comps):
                raise ValueError("components array contains non-object entry")
            comp_iter = raw_comps
        else:
            raise ValueError("components must be a list or object")

        for c in comp_iter:
            des = str(c.get("designator") or "").strip()
            if not des:
                raise ValueError("Component entry missing designator")
            if des in seen_des:
                raise ValueError(f"Duplicate component designator '{des}' in snapshot")
            seen_des.add(des)

            x_mm = None
            y_mm = None
            if "xMm" in c and c["xMm"] is not None:
                x_mm = _r4(_req_float(c["xMm"], f"{des}.xMm"))
            elif c.get("x") is not None:
                x_mm = _r4(_req_float(c["x"], f"{des}.x") * scale - ox)
            if "yMm" in c and c["yMm"] is not None:
                y_mm = _r4(_req_float(c["yMm"], f"{des}.yMm"))
            elif c.get("y") is not None:
                y_mm = _r4(_req_float(c["y"], f"{des}.y") * scale - oy)

            rot_raw = c.get("rotationDeg") if "rotationDeg" in c else c.get("rotation")
            rot_deg = _r4(_req_float(rot_raw, f"{des}.rotation")) if rot_raw is not None else None
            c_layer = nl(c.get("layer"))
            eff_rot: Optional[float] = None
            if c.get("effectiveRotationDeg") is not None:
                eff_rot = _r4(_req_float(c["effectiveRotationDeg"], f"{des}.effectiveRotationDeg") % 360.0)
            elif rot_deg is not None:
                eff = (-rot_deg) % 360.0 if rot_conv == "cw_deg" else rot_deg % 360.0
                if c_layer == "bottom":
                    if bottom_mirror == "mirror_180":
                        eff = (180.0 - eff) % 360.0
                    elif bottom_mirror == "negate":
                        eff = (-eff) % 360.0
                eff_rot = _r4(eff)
            body_bb = _norm_bbox(c.get("bodyBBoxMm") or c.get("bodyBBox"), scale, ox, oy, f"{des}.bodyBBox")

            pads_norm = []
            for pidx, p in enumerate(c.get("pads") or []):
                if not isinstance(p, dict):
                    raise ValueError(f"{des}.pads[{pidx}] must be an object")
                pnum = ""
                for pk in ("pad", "number", "pin", "pinNumber"):
                    if p.get(pk) not in (None, "") and not isinstance(p.get(pk), (bool, dict, list)):
                        pnum = str(p[pk]).strip()
                        break
                px = None
                py = None
                if "xMm" in p and p["xMm"] is not None:
                    px = _r4(_req_float(p["xMm"], f"{des}.pads[{pidx}].xMm"))
                elif p.get("x") is not None:
                    px = _r4(_req_float(p["x"], f"{des}.pads[{pidx}].x") * scale - ox)
                if "yMm" in p and p["yMm"] is not None:
                    py = _r4(_req_float(p["yMm"], f"{des}.pads[{pidx}].yMm"))
                elif p.get("y") is not None:
                    py = _r4(_req_float(p["y"], f"{des}.pads[{pidx}].y") * scale - oy)
                total_pads += 1
                if px is None or py is None:
                    pads_missing_coords += 1

                pw = _opt_float(p.get("widthMm"), f"{des}.pads[{pidx}].widthMm")
                if pw is None and p.get("width") is not None:
                    pw = _req_float(p["width"], f"{des}.pads[{pidx}].width") * scale
                ph = _opt_float(p.get("heightMm"), f"{des}.pads[{pidx}].heightMm")
                if ph is None and p.get("height") is not None:
                    ph = _req_float(p["height"], f"{des}.pads[{pidx}].height") * scale
                pd = _opt_float(p.get("drillMm"), f"{des}.pads[{pidx}].drillMm")
                if pd is None and p.get("drill") is not None:
                    pd = _req_float(p["drill"], f"{des}.pads[{pidx}].drill") * scale
                ptype = str(p.get("type") or "smd").strip().lower()
                p_layer = nl(p.get("layer") or ("multi" if ptype in ("tht", "npth") else (c.get("layer") or "top")))
                raw_layers = p.get("layers")
                if isinstance(raw_layers, list) and raw_layers:
                    p_layers = [nl(l) for l in raw_layers]
                elif ptype == "tht" or p_layer == "multi":
                    p_layers = list(stackup_copper_layers)
                else:
                    p_layers = [p_layer]

                pad_rec: Dict[str, Any] = {
                    "pad": pnum,
                    "net": "" if p.get("net") is None else str(p.get("net")).strip(),
                    "type": ptype,
                    "layer": p_layer,
                    "layers": p_layers,
                    "xMm": px,
                    "yMm": py,
                    "widthMm": _r4(pw) if pw is not None else None,
                    "heightMm": _r4(ph) if ph is not None else None,
                    "drillMm": _r4(pd) if pd is not None else None,
                }
                pin_name = p.get("pinName") if p.get("pinName") is not None else p.get("name")
                if pin_name not in (None, "") and not isinstance(pin_name, (bool, dict, list)):
                    pad_rec["pinName"] = str(pin_name).strip()
                pin_role = p.get("pinRole") if p.get("pinRole") is not None else p.get("role")
                if pin_role not in (None, "") and not isinstance(pin_role, (bool, dict, list)):
                    pad_rec["pinRole"] = str(pin_role).strip()
                pad_shape = str(p.get("shape") or "").strip().lower()
                if pad_shape:
                    pad_rec["shape"] = pad_shape
                if "rotationDeg" in p and p.get("rotationDeg") is not None:
                    # Already normalized CCW degrees — preserve idempotently across reloads!
                    pad_rot_val = _req_float(p["rotationDeg"], f"{des}.pads[{pidx}].rotationDeg")
                    pad_rec["rotationDeg"] = _r4(pad_rot_val % 360.0)
                elif p.get("rotation") is not None:
                    pad_rot_val = _req_float(p["rotation"], f"{des}.pads[{pidx}].rotation")
                    pad_rec["rotationDeg"] = _r4(((-pad_rot_val) if rot_conv == "cw_deg" else pad_rot_val) % 360.0)
                if isinstance(p.get("polygon"), list) and len(p["polygon"]) >= 3:
                    pad_rec["polygon"] = _norm_polygon(p["polygon"], scale, ox, oy, f"{des}.pads[{pidx}].polygon")
                if p.get("thermalPad") is True:
                    pad_rec["thermalPad"] = True
                if p.get("processExemption") is not None:
                    pad_rec["processExemption"] = p["processExemption"]
                pads_norm.append(pad_rec)

            # Canonically sort pads so multi-pad same-number disambiguation is 100% order-invariant!
            pads_norm.sort(
                key=lambda p: (
                    p["pad"],
                    -1e18 if p["xMm"] is None else p["xMm"],
                    -1e18 if p["yMm"] is None else p["yMm"],
                    p["layer"],
                    p["type"],
                    p["net"],
                )
            )

            comp_rec: Dict[str, Any] = {
                "designator": des,
                "footprint": str(c.get("footprint") or ""),
                "layer": c_layer,
                "xMm": x_mm,
                "yMm": y_mm,
                "rotationDeg": rot_deg,
                "effectiveRotationDeg": eff_rot,
                "mountType": str(c.get("mountType") or "smd").strip().lower(),
                "dnp": bool(c.get("dnp") is True or c.get("populate") is False),
                "locked": bool(c.get("locked") is True),
                "bodyBBoxMm": body_bb,
                "polaritySensitive": c.get("polaritySensitive"),
                "symmetricModulo": c.get("symmetricModulo"),
                "zeroAngleOffsetDeg": _r4(_req_float(c.get("zeroAngleOffsetDeg", c.get("zeroAngleOffset", 0.0)), f"{des}.zeroAngleOffsetDeg")),
                "pads": pads_norm,
            }
            for opt_ck in (
                "value",
                "mpn",
                "lcsc",
                "material",
                "componentRole",
                "sensingCenterOffsetMm",
                "sensingCenterOffsetSource",
                "nonMagneticVerified",
                "pulseCurrentCapable",
                "seriesRole",
                "bulkCap",
            ):
                if opt_ck in c and c[opt_ck] is not None:
                    comp_rec[opt_ck] = c[opt_ck]
            components.append(comp_rec)
    if pads_missing_coords > 0:
        incomplete_issues.append(
            {
                "code": "PADS_MISSING_ABS_COORDS",
                "count": pads_missing_coords,
                "totalPads": total_pads,
                "message": f"{pads_missing_coords}/{total_pads} pads lack absolute (x, y) coordinates",
            }
        )

    # 7) nets
    nets: Optional[Dict[str, List[str]]] = None
    nets_has_pin_lists = bool(prev_comp.get("netsHasPinLists", True))
    if is_section_missing("nets"):
        missing_sections.append("nets")
        nets_has_pin_lists = False
    else:
        present_sections.append("nets")
        raw_nets = raw["nets"]
        if isinstance(raw_nets, dict):
            nets = {}
            for nname, plist in raw_nets.items():
                if not isinstance(plist, list):
                    raise ValueError(f"nets['{nname}'] must be a list")
                pins_str = []
                for e in plist:
                    if isinstance(e, str):
                        pins_str.append(e.strip())
                    elif isinstance(e, dict) and e.get("designator") and e.get("pad") not in (None, ""):
                        pins_str.append(f"{e['designator']}.{e['pad']}")
                nets[str(nname).strip()] = pins_str
        elif isinstance(raw_nets, list):
            nets = {str(n).strip(): [] for n in raw_nets if str(n).strip()}
            nets_has_pin_lists = False
        else:
            raise ValueError("nets must be an object or list")

    # 8) tracks (NEVER fabricate widthMm when omitted!)
    tracks: Optional[List[Dict[str, Any]]] = None
    if is_section_missing("tracks"):
        missing_sections.append("tracks")
    else:
        present_sections.append("tracks")
        if not isinstance(raw["tracks"], list):
            raise ValueError("tracks must be an array")
        tracks = []
        for i, tr in enumerate(raw["tracks"]):
            if not isinstance(tr, dict):
                raise ValueError(f"tracks[{i}] must be an object")
            if all(k in tr for k in ("x1Mm", "y1Mm", "x2Mm", "y2Mm")):
                x1, y1 = _req_float(tr["x1Mm"], f"tracks[{i}].x1Mm"), _req_float(tr["y1Mm"], f"tracks[{i}].y1Mm")
                x2, y2 = _req_float(tr["x2Mm"], f"tracks[{i}].x2Mm"), _req_float(tr["y2Mm"], f"tracks[{i}].y2Mm")
            else:
                x1 = _req_float(tr.get("x1"), f"tracks[{i}].x1") * scale - ox
                y1 = _req_float(tr.get("y1"), f"tracks[{i}].y1") * scale - oy
                x2 = _req_float(tr.get("x2"), f"tracks[{i}].x2") * scale - ox
                y2 = _req_float(tr.get("y2"), f"tracks[{i}].y2") * scale - oy
            w_mm = _opt_float(tr.get("widthMm"), f"tracks[{i}].widthMm")
            if w_mm is None and tr.get("width") is not None:
                w_mm = _req_float(tr["width"], f"tracks[{i}].width") * scale
            tracks.append(
                {
                    "id": str(tr.get("id") or f"trk_{i+1}"),
                    "net": "" if tr.get("net") is None else str(tr.get("net")).strip(),
                    "layer": nl(tr.get("layer")),
                    "x1Mm": _r4(x1),
                    "y1Mm": _r4(y1),
                    "x2Mm": _r4(x2),
                    "y2Mm": _r4(y2),
                    "widthMm": _r4(w_mm) if w_mm is not None else None,
                }
            )

    # 9) arcs (NEVER fabricate widthMm when omitted!)
    arcs: Optional[List[Dict[str, Any]]] = None
    if is_section_missing("arcs"):
        missing_sections.append("arcs")
    else:
        present_sections.append("arcs")
        if not isinstance(raw["arcs"], list):
            raise ValueError("arcs must be an array")
        arcs = []
        for i, ar in enumerate(raw["arcs"]):
            if not isinstance(ar, dict):
                raise ValueError(f"arcs[{i}] must be an object")
            if "cxMm" in ar and "cyMm" in ar:
                cx, cy = _req_float(ar["cxMm"], f"arcs[{i}].cxMm"), _req_float(ar["cyMm"], f"arcs[{i}].cyMm")
                rad = _req_float(ar.get("radiusMm"), f"arcs[{i}].radiusMm")
            else:
                cx = _req_float(ar.get("cx"), f"arcs[{i}].cx") * scale - ox
                cy = _req_float(ar.get("cy"), f"arcs[{i}].cy") * scale - oy
                rad = _req_float(ar.get("radius"), f"arcs[{i}].radius") * scale
            if rad <= 0:
                raise ValueError(f"arcs[{i}].radius must be > 0")
            a0 = _req_float(ar.get("startAngleDeg"), f"arcs[{i}].startAngleDeg")
            if ar.get("sweepDeg") is not None:
                sweep = _req_float(ar["sweepDeg"], f"arcs[{i}].sweepDeg")
                a1 = a0 + sweep
            else:
                a1 = _req_float(ar.get("endAngleDeg"), f"arcs[{i}].endAngleDeg")
                sweep = a1 - a0
            w_mm = _opt_float(ar.get("widthMm"), f"arcs[{i}].widthMm")
            if w_mm is None and ar.get("width") is not None:
                w_mm = _req_float(ar["width"], f"arcs[{i}].width") * scale
            # Round primary arc parameters FIRST before deriving startMm/endMm/lengthMm so reload is 100% idempotent!
            cx_r, cy_r, rad_r = _r4(cx), _r4(cy), _r4(rad)
            a0_r, sweep_r = _r4(a0), _r4(sweep)
            a1_r = _r4(a0_r + sweep_r)
            sx = cx_r + rad_r * math.cos(math.radians(a0_r))
            sy = cy_r + rad_r * math.sin(math.radians(a0_r))
            ex = cx_r + rad_r * math.cos(math.radians(a1_r))
            ey = cy_r + rad_r * math.sin(math.radians(a1_r))
            arc_len = rad_r * abs(math.radians(sweep_r))
            arcs.append(
                {
                    "id": str(ar.get("id") or f"arc_{i+1}"),
                    "net": "" if ar.get("net") is None else str(ar.get("net")).strip(),
                    "layer": nl(ar.get("layer")),
                    "cxMm": cx_r,
                    "cyMm": cy_r,
                    "radiusMm": rad_r,
                    "startAngleDeg": a0_r,
                    "endAngleDeg": a1_r,
                    "sweepDeg": sweep_r,
                    "startMm": {"xMm": _r4(sx), "yMm": _r4(sy)},
                    "endMm": {"xMm": _r4(ex), "yMm": _r4(ey)},
                    "lengthMm": _r4(arc_len),
                    "widthMm": _r4(w_mm) if w_mm is not None else None,
                }
            )

    # 10) vias (explicit layer pairs; NEVER fabricate drill/outer when omitted!)
    vias: Optional[List[Dict[str, Any]]] = None
    if is_section_missing("vias"):
        missing_sections.append("vias")
    else:
        present_sections.append("vias")
        if not isinstance(raw["vias"], list):
            raise ValueError("vias must be an array")
        vias = []
        for i, vi in enumerate(raw["vias"]):
            if not isinstance(vi, dict):
                raise ValueError(f"vias[{i}] must be an object")
            pt = _norm_point(vi, scale, ox, oy, f"vias[{i}]")
            drill = _opt_float(vi.get("drillMm"), f"vias[{i}].drillMm")
            if drill is None and vi.get("drill") is not None:
                drill = _req_float(vi["drill"], f"vias[{i}].drill") * scale
            outer = _opt_float(vi.get("outerMm") if vi.get("outerMm") is not None else vi.get("diameterMm"), f"vias[{i}].outerMm")
            if outer is None:
                raw_outer = vi.get("outer") if vi.get("outer") is not None else vi.get("diameter")
                if raw_outer is not None:
                    outer = _req_float(raw_outer, f"vias[{i}].outer") * scale
            raw_lys = vi.get("layers")
            default_start = stackup_copper_layers[0] if stackup_copper_layers else "top"
            default_end = stackup_copper_layers[-1] if len(stackup_copper_layers) >= 2 else "bottom"
            if isinstance(raw_lys, list) and len(raw_lys) >= 2:
                norm_lys = [nl(l) for l in raw_lys]
                start_l = nl(vi["startLayer"]) if vi.get("startLayer") else norm_lys[0]
                end_l = nl(vi["endLayer"]) if vi.get("endLayer") else norm_lys[-1]
                if len(norm_lys) == 2 and {norm_lys[0], norm_lys[1]} == {default_start, default_end} and len(stackup_copper_layers) >= 2:
                    via_layers = list(stackup_copper_layers)
                else:
                    via_layers = norm_lys
            else:
                start_l = nl(vi.get("startLayer") or default_start)
                end_l = nl(vi.get("endLayer") or default_end)
                if {start_l, end_l} in ({"top", "bottom"}, {default_start, default_end}) and len(stackup_copper_layers) >= 2:
                    via_layers = list(stackup_copper_layers)
                else:
                    via_layers = sorted({start_l, end_l})
            via_rec: Dict[str, Any] = {
                "id": str(vi.get("id") or f"via_{i+1}"),
                "net": "" if vi.get("net") is None else str(vi.get("net")).strip(),
                "xMm": pt["xMm"],
                "yMm": pt["yMm"],
                "drillMm": _r4(drill) if drill is not None else None,
                "outerMm": _r4(outer) if outer is not None else None,
                "startLayer": start_l,
                "endLayer": end_l,
                "layers": via_layers,
            }
            vtype = str(vi.get("viaType") or vi.get("type") or "").strip().lower()
            if vtype:
                via_rec["viaType"] = vtype
            if vi.get("processExemption") is not None:
                via_rec["processExemption"] = vi["processExemption"]
            vias.append(via_rec)

    # 11) pourBoundaries
    pour_boundaries: Optional[List[Dict[str, Any]]] = None
    stale_pours = 0
    if is_section_missing("pourBoundaries"):
        missing_sections.append("pourBoundaries")
    else:
        present_sections.append("pourBoundaries")
        if not isinstance(raw["pourBoundaries"], list):
            raise ValueError("pourBoundaries must be an array")
        pour_boundaries = []
        for i, pr in enumerate(raw["pourBoundaries"]):
            if not isinstance(pr, dict):
                raise ValueError(f"pourBoundaries[{i}] must be an object")
            poly = _norm_polygon(pr.get("polygon") or [], scale, ox, oy, f"pourBoundaries[{i}].polygon") if pr.get("polygon") else []
            state = str(pr.get("state") or "unknown").strip().lower()
            if state not in VALID_POUR_STATES:
                raise ValueError(f"pourBoundaries[{i}].state '{state}' invalid (expected {sorted(VALID_POUR_STATES)})")
            if state in ("stale", "unfilled", "unknown"):
                stale_pours += 1
            pour_boundaries.append(
                {
                    "id": str(pr.get("id") or f"pour_{i+1}"),
                    "net": "" if pr.get("net") is None else str(pr.get("net")).strip(),
                    "layer": nl(pr.get("layer")),
                    "state": state,
                    "polygon": poly,
                    "bboxMm": _polygon_bbox(poly),
                }
            )
    if stale_pours > 0:
        incomplete_issues.append(
            {
                "code": "POUR_NOT_REBUILT",
                "count": stale_pours,
                "message": f"{stale_pours} copper pour boundary(ies) have state stale/unfilled/unknown",
            }
        )

    # 12) filledCopper (actual filled copper geometry, separate from pourBoundaries!)
    filled_copper: Optional[List[Dict[str, Any]]] = None
    if is_section_missing("filledCopper"):
        missing_sections.append("filledCopper")
    else:
        present_sections.append("filledCopper")
        if not isinstance(raw["filledCopper"], list):
            raise ValueError("filledCopper must be an array")
        filled_copper = []
        for i, fc in enumerate(raw["filledCopper"]):
            if not isinstance(fc, dict):
                raise ValueError(f"filledCopper[{i}] must be an object")
            poly = _norm_polygon(fc.get("polygon") or [], scale, ox, oy, f"filledCopper[{i}].polygon") if fc.get("polygon") else []
            raw_holes = fc.get("holes")
            norm_holes: List[List[Dict[str, float]]] = []
            if isinstance(raw_holes, list):
                for hi, hp in enumerate(raw_holes):
                    if hp:
                        norm_holes.append(_norm_polygon(hp, scale, ox, oy, f"filledCopper[{i}].holes[{hi}]"))
            area = _opt_float(fc.get("areaMm2"), f"filledCopper[{i}].areaMm2")
            if area is None:
                area = max(0.0, _polygon_area_mm2(poly) - sum(_polygon_area_mm2(hp) for hp in norm_holes))
            fc_rec: Dict[str, Any] = {
                "id": str(fc.get("id") or f"fill_{i+1}"),
                "pourId": str(fc.get("pourId") or ""),
                "net": "" if fc.get("net") is None else str(fc.get("net")).strip(),
                "layer": nl(fc.get("layer")),
                "polygon": poly,
                "bboxMm": _polygon_bbox(poly),
                "areaMm2": _r4(area),
            }
            if norm_holes:
                fc_rec["holes"] = norm_holes
            filled_copper.append(fc_rec)

    # Pagination / expectedCounts completeness verification
    actual_counts = {
        "components": len(components),
        "pads": total_pads,
        "nets": len(nets) if nets is not None else None,
        "tracks": len(tracks) if tracks is not None else None,
        "arcs": len(arcs) if arcs is not None else None,
        "vias": len(vias) if vias is not None else None,
        "slots": len(slots) if slots is not None else None,
        "keepouts": len(keepouts) if keepouts is not None else None,
        "mechanicalLocks": len(mech_locks) if mech_locks is not None else None,
        "pourBoundaries": len(pour_boundaries) if pour_boundaries is not None else None,
        "filledCopper": len(filled_copper) if filled_copper is not None else None,
    }

    missing_copper_layers = set(explicit_missing_layers)
    if stackup and extracted_layers is not None:
        for ly in stackup.get("layers") or []:
            if ly.get("type") == "copper" and ly.get("id") and ly["id"] not in extracted_layers:
                missing_copper_layers.add(ly["id"])

    for by_layer_key, items_list in (
        ("tracksByLayer", tracks),
        ("arcsByLayer", arcs),
        ("filledCopperByLayer", filled_copper),
    ):
        exp_map = expected_counts.get(by_layer_key)
        if isinstance(exp_map, dict):
            actual_by_layer: Dict[str, int] = {}
            for it in items_list or []:
                ly_id = it.get("layer", "unknown")
                actual_by_layer[ly_id] = actual_by_layer.get(ly_id, 0) + 1
            for ly_raw, exp_cnt in exp_map.items():
                if exp_cnt is None:
                    continue
                exp_int = _req_nonneg_int(exp_cnt, f"extraction.expectedCounts.{by_layer_key}.{ly_raw}")
                ly_id = nl(ly_raw)
                act_cnt = actual_by_layer.get(ly_id, 0) if items_list is not None else None
                if act_cnt is None or act_cnt != exp_int:
                    incomplete_issues.append(
                        {
                            "code": "PAGINATION_COUNT_MISMATCH",
                            "section": f"{by_layer_key}.{ly_id}",
                            "expected": exp_int,
                            "actual": act_cnt,
                            "message": f"Layer '{ly_id}' in {by_layer_key} expected {exp_int} item(s) but got {act_cnt}",
                        }
                    )
                    if act_cnt in (None, 0) and exp_int > 0:
                        missing_copper_layers.add(ly_id)

    for key, exp_val in expected_counts.items():
        if key in ("tracksByLayer", "arcsByLayer", "filledCopperByLayer") or exp_val is None:
            continue
        exp_int = _req_nonneg_int(exp_val, f"extraction.expectedCounts.{key}")
        act_val = actual_counts.get(key)
        if act_val is None or act_val != exp_int:
            incomplete_issues.append(
                {
                    "code": "PAGINATION_COUNT_MISMATCH",
                    "section": key,
                    "expected": exp_int,
                    "actual": act_val,
                    "message": f"Section '{key}' expected {exp_int} item(s) from pagination metadata but snapshot contains {act_val}",
                }
            )

    if missing_copper_layers:
        incomplete_issues.append(
            {
                "code": "MISSING_COPPER_LAYER",
                "layers": sorted(missing_copper_layers),
                "message": f"Snapshot omits copper layer(s): {sorted(missing_copper_layers)}",
            }
        )

    drc_report = raw.get("drc") if isinstance(raw.get("drc"), dict) else None
    drc_valid_evidence = _is_valid_drc_dict(drc_report)

    supports_analysis = {
        "pcbAudit": len(components) > 0,
        "traceAudit": (
            nets is not None
            and tracks is not None
            and arcs is not None
            and vias is not None
            and len(components) > 0
            and pads_missing_coords == 0
            and len(missing_copper_layers) == 0
            and not any(
                i["code"] == "PAGINATION_COUNT_MISMATCH"
                and (
                    i["section"] in ("tracks", "arcs", "vias", "pads", "components", "nets")
                    or str(i["section"]).startswith(("tracksByLayer.", "arcsByLayer."))
                )
                for i in incomplete_issues
            )
        ),
        "decouplingAudit": len(components) > 0 and pads_missing_coords == 0,
        "keepoutAudit": keepouts is not None and board_outline is not None,
        "copperFillAudit": (
            filled_copper is not None
            and pour_boundaries is not None
            and stale_pours == 0
            and len(missing_copper_layers) == 0
        ),
        "verticalViaLength": bool(stackup and has_vertical_thickness),
        "drcAudit": drc_valid_evidence,
    }

    completeness = {
        "isLegacyBaseline": is_legacy,
        "complete": len(missing_sections) == 0 and len(incomplete_issues) == 0,
        "presentSections": present_sections,
        "missingSections": sorted(set(missing_sections)),
        "missingCopperLayers": sorted(missing_copper_layers),
        "netsHasPinLists": nets_has_pin_lists,
        "incompleteIssues": incomplete_issues,
        "actualCounts": actual_counts,
        "supportsAnalysis": supports_analysis,
    }

    # Preserve normalized extraction metadata so load_pcb_snapshot(norm) is 100% idempotent!
    norm_extraction = {
        "missing": sorted(explicit_missing),
        "missingLayers": sorted(missing_copper_layers),
        "extractedLayers": sorted(extracted_layers) if extracted_layers is not None else None,
        "expectedCounts": dict(expected_counts),
    }

    # Preserve original originMm across normalized reloads when origin is already zeroed!
    prev_origin_mm = raw.get("originMm") if isinstance(raw.get("originMm"), dict) else None
    if ox == 0.0 and oy == 0.0 and prev_origin_mm and "x" in prev_origin_mm and "y" in prev_origin_mm:
        out_origin_mm = {"x": _r4(_req_float(prev_origin_mm["x"], "originMm.x")), "y": _r4(_req_float(prev_origin_mm["y"], "originMm.y"))}
    else:
        out_origin_mm = {"x": _r4(ox), "y": _r4(oy)}

    norm: Dict[str, Any] = {
        "schemaVersion": LEGACY_SCHEMA_VERSION if is_legacy else SNAPSHOT_SCHEMA_VERSION,
        "designId": str(raw.get("designId") or (raw.get("source") or {}).get("designId") or ""),
        "source": raw.get("source") if isinstance(raw.get("source"), dict) else {},
        "originalUnit": str(raw.get("originalUnit") or unit),
        "unit": "mm",
        "origin": {"x": 0.0, "y": 0.0},
        "originMm": out_origin_mm,
        "rotationConvention": rot_conv,
        "bottomMirrorConvention": bottom_mirror,
        "centerMode": center_mode,
        "boardOutline": board_outline,
        "slots": slots,
        "stackup": stackup,
        "keepouts": keepouts,
        "mechanicalLocks": mech_locks,
        "components": components,
        "nets": nets,
        "tracks": tracks,
        "arcs": arcs,
        "vias": vias,
        "pourBoundaries": pour_boundaries,
        "filledCopper": filled_copper,
        "drc": drc_report,
        "extraction": norm_extraction,
        "completeness": completeness,
    }
    for opt_top_k in (
        "netRoles",
        "seriesComponents",
        "signalChains",
        "differentialPairs",
        "decouplingPairs",
        "decouplingConfig",
        "nonSupplyTiePins",
        "fabricationProcess",
        "boardProfile",
        "requiredEvidence",
        "fasteners",
        "magnetometerSpecs",
        "imuSensors",
    ):
        if opt_top_k in raw and raw[opt_top_k] is not None:
            norm[opt_top_k] = raw[opt_top_k]
    norm["contentDigest"] = _canonical_digest(norm)
    return norm


def validate_snapshot(path_or_data: Any, strict: bool = False) -> Dict[str, Any]:
    """Return a structured validation & completeness report for a PCB geometry snapshot."""
    snap = load_pcb_snapshot(path_or_data)
    comp = snap["completeness"]
    fails: List[Dict[str, Any]] = []
    warns: List[Dict[str, Any]] = []

    if len(snap["components"]) == 0:
        fails.append({"code": "EMPTY_SNAPSHOT", "message": "Snapshot contains 0 components"})

    for issue in comp["incompleteIssues"]:
        if issue["code"] in ("PAGINATION_COUNT_MISMATCH", "MISSING_COPPER_LAYER"):
            fails.append(issue)
        elif strict:
            fails.append(issue)
        else:
            warns.append(issue)

    if comp["missingSections"]:
        msg = f"Missing geometry sections (related metrics will be marked unverified): {comp['missingSections']}"
        if strict and not comp["isLegacyBaseline"]:
            fails.append({"code": "MISSING_GEOMETRY_SECTIONS", "sections": comp["missingSections"], "message": msg})
        else:
            warns.append({"code": "MISSING_GEOMETRY_SECTIONS", "sections": comp["missingSections"], "message": msg})

    return {
        "ok": len(fails) == 0,
        "schemaVersion": snap["schemaVersion"],
        "contentDigest": snap["contentDigest"],
        "originalUnit": snap["originalUnit"],
        "originMm": snap["originMm"],
        "completeness": comp,
        "fails": fails,
        "warnings": warns,
        "snapshot": snap,
    }
