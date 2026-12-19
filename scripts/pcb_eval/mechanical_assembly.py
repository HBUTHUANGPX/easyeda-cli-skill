"""
Issue #19: Mating/plug sweep, cable bend & jumper pull-out clearance, mounting
tool access, silkscreen legibility/relocation suggestions, and optional
hand-solder / SMT / robot-board (IMU axis & harness) assembly checks.

Hard guarantees:
- Distinguishes body footprint, mating sweep zone, cable bend zone, mounting
  hole & screwdriver tool clearance, and 3D height. When height data is absent,
  explicitly marks `3dInterferenceExcluded = "unverified_missing_height_data"`.
- Checks silkscreen vs pad solder-mask windows, board-edge clipping, text-to-text
  collisions, and post-assembly obscured Pin-1/polarity/battery/LED/debug labels.
- Advisory relocation mode suggests safe label positions + before/after SVG
  WITHOUT ever moving locked components or renaming designators.
- Profiles (`hand_solder`, `smt_production`, `robot_board`) loaded on demand.
"""

from __future__ import annotations

import html
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .sensor_layout import audit_sensor_layout
from .snapshot import load_pcb_snapshot
from .trace_graph import _dist
from .via_in_pad import audit_via_in_pad

ASSEMBLY_SCHEMA_VERSION = "pcb-mechanical-assembly/1.0"
VALID_PROFILES = {"standard", "hand_solder", "smt_production", "robot_board"}
IMU_ONLY_RX = re.compile(r"(?:IMU|BMI|ICM|MPU|LSM|GYRO|ACCEL)", re.IGNORECASE)
CRITICAL_SILK_LABEL_RX = re.compile(
    r"(?:^|\b)(?:PIN\s*1|BAT|VBAT|GND|VCC|3V3|5V|SWD|UART|TX|RX|CAN|BOOT|LED|A|K)(?:$|\b)|^\s*[+-]\s*$|[▲●•]",
    re.IGNORECASE,
)
POLARIZED_REF_RX = re.compile(r"^(?:U|IC|LED|D)(?:\d+|_[A-Za-z0-9_]+)?$", re.IGNORECASE)


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _req_finite(val: Any, label: str, *, nonneg: bool = False) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    if nonneg and f < 0:
        raise ValueError(f"{label} must be >= 0 (got {val!r})")
    return f


def _bboxes_overlap(a: Dict[str, float], b: Dict[str, float], margin: float = 0.0) -> bool:
    return not (
        a["xmaxMm"] + margin <= b["xminMm"]
        or b["xmaxMm"] + margin <= a["xminMm"]
        or a["ymaxMm"] + margin <= b["yminMm"]
        or b["ymaxMm"] + margin <= a["yminMm"]
    )


def _norm_zone_bbox(z: Dict[str, Any], label: str = "bbox") -> Optional[Dict[str, float]]:
    if not isinstance(z, dict) or not z:
        return None
    if all(k in z for k in ("xminMm", "yminMm", "xmaxMm", "ymaxMm")):
        xmin = _req_finite(z["xminMm"], f"{label}.xminMm")
        ymin = _req_finite(z["yminMm"], f"{label}.yminMm")
        xmax = _req_finite(z["xmaxMm"], f"{label}.xmaxMm")
        ymax = _req_finite(z["ymaxMm"], f"{label}.ymaxMm")
    elif all(k in z for k in ("xmin", "ymin", "xmax", "ymax")):
        xmin = _req_finite(z["xmin"], f"{label}.xmin")
        ymin = _req_finite(z["ymin"], f"{label}.ymin")
        xmax = _req_finite(z["xmax"], f"{label}.xmax")
        ymax = _req_finite(z["ymax"], f"{label}.ymax")
    else:
        return None
    if xmin > xmax or ymin > ymax:
        raise ValueError(f"{label} requires xmin <= xmax and ymin <= ymax (got [{xmin}, {ymin}, {xmax}, {ymax}])")
    return {"xminMm": _r4(xmin), "yminMm": _r4(ymin), "xmaxMm": _r4(xmax), "ymaxMm": _r4(ymax)}


def _silk_bbox(item: Dict[str, Any]) -> Optional[Dict[str, float]]:
    bb = _norm_zone_bbox(item.get("bboxMm") or item.get("bbox") or {}, label=f"silkscreen[{item.get('id') or item.get('text')}]")
    if bb:
        return bb
    if item.get("xMm") is not None and item.get("yMm") is not None:
        x, y = _req_finite(item["xMm"], "silk.xMm"), _req_finite(item["yMm"], "silk.yMm")
    elif item.get("x") is not None and item.get("y") is not None:
        x, y = _req_finite(item["x"], "silk.x"), _req_finite(item["y"], "silk.y")
    else:
        return None
    raw_w = item["widthMm"] if "widthMm" in item and item["widthMm"] is not None else (
        item["width"] if "width" in item and item["width"] is not None else max(1.2, len(str(item.get("text") or "X")) * 0.7)
    )
    raw_h = item["heightMm"] if "heightMm" in item and item["heightMm"] is not None else (
        item["height"] if "height" in item and item["height"] is not None else 1.0
    )
    w = _req_finite(raw_w, "silk.width", nonneg=True)
    h = _req_finite(raw_h, "silk.height", nonneg=True)
    return {"xminMm": _r4(x - w * 0.5), "yminMm": _r4(y - h * 0.5), "xmaxMm": _r4(x + w * 0.5), "ymaxMm": _r4(y + h * 0.5)}


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs((a - b) % 360.0)
    return min(d, 360.0 - d)


def _suggest_silk_position(
    silk_item: Dict[str, Any],
    sbb: Dict[str, float],
    comp: Optional[Dict[str, Any]],
    board_bb: Optional[Dict[str, float]],
    pad_bboxes: Sequence[Tuple[str, Dict[str, float]]],
    comp_bboxes: Sequence[Tuple[str, Dict[str, float]]],
    other_silk_bboxes: Sequence[Tuple[str, Dict[str, float]]],
) -> Optional[Dict[str, Any]]:
    """Find a collision-free, on-board, un-obscured candidate placement for a silkscreen label (layer-aware)."""
    w = sbb["xmaxMm"] - sbb["xminMm"]
    h = sbb["ymaxMm"] - sbb["yminMm"]
    ly = str(silk_item.get("layer") or "top").lower()
    anchor_bb = (comp or {}).get("bodyBBoxMm") or sbb
    cx = 0.5 * (anchor_bb["xminMm"] + anchor_bb["xmaxMm"])
    cy = 0.5 * (anchor_bb["yminMm"] + anchor_bb["ymaxMm"])
    half_bw = 0.5 * (anchor_bb["xmaxMm"] - anchor_bb["xminMm"])
    half_bh = 0.5 * (anchor_bb["ymaxMm"] - anchor_bb["yminMm"])

    offsets = [
        (0.0, half_bh + h * 0.5 + 0.5, 0.0),
        (0.0, -(half_bh + h * 0.5 + 0.5), 0.0),
        (half_bw + w * 0.5 + 0.5, 0.0, 0.0),
        (-(half_bw + w * 0.5 + 0.5), 0.0, 0.0),
        (0.0, half_bh + h * 0.5 + 1.4, 0.0),
        (0.0, -(half_bh + h * 0.5 + 1.4), 0.0),
        (half_bw + w * 0.5 + 1.4, 0.0, 0.0),
        (-(half_bw + w * 0.5 + 1.4), 0.0, 0.0),
    ]
    for dx, dy, rot in offsets:
        nx, ny = cx + dx, cy + dy
        cand_bb = {"xminMm": _r4(nx - w * 0.5), "yminMm": _r4(ny - h * 0.5), "xmaxMm": _r4(nx + w * 0.5), "ymaxMm": _r4(ny + h * 0.5)}
        if board_bb and (
            cand_bb["xminMm"] < board_bb["xminMm"] + 0.25
            or cand_bb["xmaxMm"] > board_bb["xmaxMm"] - 0.25
            or cand_bb["yminMm"] < board_bb["yminMm"] + 0.25
            or cand_bb["ymaxMm"] > board_bb["ymaxMm"] - 0.25
        ):
            continue
        if any(_bboxes_overlap(cand_bb, pbb, margin=0.15) for ply, pbb in pad_bboxes if ply == ly or ply == "multi"):
            continue
        if any(_bboxes_overlap(cand_bb, cbb, margin=0.1) for cly, cbb in comp_bboxes if cly == ly):
            continue
        if any(_bboxes_overlap(cand_bb, osb, margin=0.15) for oly, osb in other_silk_bboxes if oly == ly):
            continue
        return {
            "id": silk_item.get("id") or silk_item.get("text"),
            "designator": silk_item.get("designator"),
            "text": silk_item.get("text"),
            "layer": ly,
            "beforeBBoxMm": sbb,
            "suggestedCoordsMm": {"xMm": _r4(nx), "yMm": _r4(ny)},
            "suggestedRotationDeg": rot,
            "suggestedBBoxMm": cand_bb,
            "movedLockedPart": False,
            "renamedDesignator": False,
        }
    return None


def _render_silk_preview_svg(
    board_bb: Optional[Dict[str, float]],
    suggestions: Sequence[Dict[str, Any]],
) -> str:
    bb = board_bb or {"xminMm": 0.0, "yminMm": 0.0, "xmaxMm": 50.0, "ymaxMm": 40.0}
    pad, scale = 3.0, 10.0
    w_px = int(max(10.0, bb["xmaxMm"] - bb["xminMm"] + 2 * pad) * scale)
    h_px = int(max(10.0, bb["ymaxMm"] - bb["yminMm"] + 2 * pad) * scale)

    def tx(x: float) -> float:
        return round((x - bb["xminMm"] + pad) * scale, 2)

    def ty(y: float) -> float:
        return round((bb["ymaxMm"] - y + pad) * scale, 2)

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w_px}" height="{h_px}" viewBox="0 0 {w_px} {h_px}">',
        '<rect width="100%" height="100%" fill="#0f172a"/>',
        f'<rect x="{tx(bb["xminMm"])}" y="{ty(bb["ymaxMm"])}" width="{round((bb["xmaxMm"]-bb["xminMm"])*scale,2)}" '
        f'height="{round((bb["ymaxMm"]-bb["yminMm"])*scale,2)}" fill="#1e293b" stroke="#94a3b8" stroke-width="1.5"/>',
    ]
    for sg in suggestions:
        b = sg["beforeBBoxMm"]
        a = sg["suggestedBBoxMm"]
        lines.append(
            f'<rect x="{tx(b["xminMm"])}" y="{ty(b["ymaxMm"])}" width="{max(2,round((b["xmaxMm"]-b["xminMm"])*scale,2))}" '
            f'height="{max(2,round((b["ymaxMm"]-b["yminMm"])*scale,2))}" fill="#ef4444" fill-opacity="0.35" stroke="#ef4444" stroke-dasharray="3,2"/>'
        )
        lines.append(
            f'<rect x="{tx(a["xminMm"])}" y="{ty(a["ymaxMm"])}" width="{max(2,round((a["xmaxMm"]-a["xminMm"])*scale,2))}" '
            f'height="{max(2,round((a["ymaxMm"]-a["yminMm"])*scale,2))}" fill="#22c55e" fill-opacity="0.35" stroke="#22c55e"/>'
        )
        txt = html.escape(str(sg.get("text") or sg.get("designator") or ""))
        lines.append(f'<text x="{tx(sg["suggestedCoordsMm"]["xMm"])}" y="{ty(sg["suggestedCoordsMm"]["yMm"])}" fill="#f8fafc" font-size="8" font-family="monospace" text-anchor="middle">{txt}</text>')
    lines.append("</svg>")
    return "\n".join(lines)


def audit_mechanical_assembly(
    snapshot_or_path: Any,
    *,
    profile: str = "standard",
    mechanical_specs: Optional[Dict[str, Any]] = None,
    silkscreen_items: Optional[Sequence[Dict[str, Any]]] = None,
    suggest_silkscreen_fixes: bool = True,
) -> Dict[str, Any]:
    """
    Audit mechanical interference, connector mating/cable sweep, jumper pull-out
    and rework access, mounting tool clearance, silkscreen collisions/clipping/
    obscured polarity marks, and optional robot-board IMU axis conventions.
    """
    prof = str(profile or "standard").strip().lower()
    if prof not in VALID_PROFILES:
        raise ValueError(f"Unsupported assembly profile '{profile}' (expected one of {sorted(VALID_PROFILES)})")

    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    if mechanical_specs is not None and not isinstance(mechanical_specs, dict):
        raise ValueError("mechanical_specs must be a JSON object")
    specs = mechanical_specs or {}
    comps = sorted(snap.get("components") or [], key=lambda c: c["designator"])
    active_comps = [c for c in comps if not c.get("dnp")]
    comp_map = {c["designator"]: c for c in comps}
    board_bb = (snap.get("boardOutline") or {}).get("bboxMm")

    # 3D height data availability check (NEVER claim 3D clearance without finite height data or when violations exist!)
    raw_heights = specs.get("componentHeightsMm")
    if raw_heights is not None and not isinstance(raw_heights, dict):
        raise ValueError("mechanical_specs.componentHeightsMm must be a JSON object")
    heights_map: Dict[str, float] = {}
    for des, hval in (raw_heights or {}).items():
        if hval is not None:
            heights_map[str(des)] = _req_finite(hval, f"componentHeightsMm[{des}]", nonneg=True)
    raw_ceiling = specs.get("enclosureCeilingMm")
    enclosure_ceiling_mm: Optional[float] = (
        _req_finite(raw_ceiling, "enclosureCeilingMm", nonneg=True) if raw_ceiling is not None else None
    )
    has_complete_3d_heights = (
        len(active_comps) > 0
        and all(c["designator"] in heights_map for c in active_comps)
        and enclosure_ceiling_mm is not None
    )

    findings: List[Dict[str, Any]] = []
    manual_review_items: List[Dict[str, Any]] = []
    if not has_complete_3d_heights:
        manual_review_items.append(
            {
                "code": "MISSING_3D_HEIGHT_DATA",
                "message": "3D component heights and/or enclosure Z-ceiling missing; 3D mechanical interference is NOT excluded (verify STEP assembly in CAD)",
            }
        )

    # Profile-driven rework / body-to-body spacing requirement
    min_rework_gap = 0.8 if prof == "hand_solder" else (0.3 if prof == "smt_production" else 0.5)

    # 1) Mating sweep, cable bend zone, jumper pull-out, and mounting tool clearances
    for zidx, z in enumerate(specs.get("clearances") or []):
        if not isinstance(z, dict):
            raise ValueError(f"mechanical_specs.clearances[{zidx}] must be an object")
        z_des = str(z.get("designator") or "").strip()
        z_kind = str(z.get("kind") or "mating_sweep").strip().lower()
        z_ly = str(z.get("layer") or "top").strip().lower()
        z_bb = _norm_zone_bbox(z.get("bboxMm") or z.get("bbox") or {}, label=f"clearances[{zidx}]")
        if not z_bb:
            continue
        for c in comps:
            if c["designator"] == z_des or c.get("dnp"):
                continue
            if z_ly != "all" and c["layer"] != z_ly:
                continue
            cbb = c.get("bodyBBoxMm")
            if cbb and _bboxes_overlap(z_bb, cbb):
                code_map = {
                    "mating_sweep": "MATING_SWEEP_BLOCKED",
                    "cable_bend": "CABLE_BEND_SPACE_BLOCKED",
                    "jumper_pullout": "JUMPER_PULLOUT_BLOCKED",
                    "tool_clearance": "MOUNTING_TOOL_CLEARANCE_BLOCKED",
                }
                findings.append(
                    {
                        "code": code_map.get(z_kind, "ASSEMBLY_CLEARANCE_BLOCKED"),
                        "severity": "error",
                        "designator": z_des,
                        "blockingDesignator": c["designator"],
                        "layer": c["layer"],
                        "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                        "zoneKind": z_kind,
                        "evidence": f"{z_kind} zone {z_bb} overlaps component '{c['designator']}' body {cbb}",
                        "message": f"Component '{c['designator']}' blocks {z_kind} clearance for '{z_des}' at ({c['xMm']}, {c['yMm']}) mm",
                    }
                )

    # Optional 3D ceiling check when height data IS provided
    height_violation_count = 0
    if enclosure_ceiling_mm is not None:
        ceil_v = enclosure_ceiling_mm
        for des, hv in sorted(heights_map.items()):
            c = comp_map.get(des)
            if c is not None and c.get("dnp"):
                continue
            if hv > ceil_v + 1e-6:
                height_violation_count += 1
                findings.append(
                    {
                        "code": "HEIGHT_EXCEEDS_ENCLOSURE_CEILING",
                        "severity": "error",
                        "designator": des,
                        "layer": c["layer"] if c else None,
                        "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]} if c else None,
                        "measuredHeightMm": hv,
                        "enclosureCeilingMm": ceil_v,
                        "evidence": f"height={hv} mm > ceiling={ceil_v} mm",
                        "message": f"Component '{des}' height {hv} mm exceeds enclosure ceiling {ceil_v} mm",
                    }
                )

    # 2) Profile-driven body-to-body spacing check (`hand_solder` < 0.8 mm, `smt_production` < 0.3 mm, `robot_board` < 0.5 mm)
    if prof in ("hand_solder", "smt_production", "robot_board"):
        spacing_code = {
            "hand_solder": "HAND_SOLDER_REWORK_SPACING_TIGHT",
            "smt_production": "SMT_COMPONENT_SPACING_TIGHT",
            "robot_board": "ROBOT_BOARD_COMPONENT_SPACING_TIGHT",
        }[prof]
        for i in range(len(comps)):
            for j in range(i + 1, len(comps)):
                ca, cb = comps[i], comps[j]
                if ca["layer"] != cb["layer"] or ca.get("dnp") or cb.get("dnp"):
                    continue
                ba, bb = ca.get("bodyBBoxMm"), cb.get("bodyBBoxMm")
                if not ba or not bb:
                    continue
                gap_x = max(0.0, ba["xminMm"] - bb["xmaxMm"], bb["xminMm"] - ba["xmaxMm"])
                gap_y = max(0.0, ba["yminMm"] - bb["ymaxMm"], bb["yminMm"] - ba["ymaxMm"])
                gap = math.hypot(gap_x, gap_y)
                if gap < min_rework_gap - 1e-6:
                    findings.append(
                        {
                            "code": spacing_code,
                            "severity": "warning",
                            "designator": ca["designator"],
                            "neighborDesignator": cb["designator"],
                            "layer": ca["layer"],
                            "coordsMm": {"xMm": ca["xMm"], "yMm": ca["yMm"]},
                            "gapMm": _r4(gap),
                            "minRequiredMm": min_rework_gap,
                            "evidence": f"body gap {gap:.2f} mm < {prof} threshold {min_rework_gap} mm",
                            "message": f"{prof} assembly spacing tight between '{ca['designator']}' and '{cb['designator']}' ({gap:.2f} mm < {min_rework_gap} mm)",
                        }
                    )

    # 3) Robot-board specific checks: IMU body-frame axis convention & unverified IMU detection!
    if prof == "robot_board" or specs.get("imuAxisSpecs"):
        specified_imus: Set[str] = set()
        for imu in specs.get("imuAxisSpecs") or []:
            des = str(imu.get("designator") or "").strip()
            specified_imus.add(des)
            exp_rot = _req_finite(imu["expectedRotationDeg"], f"imuAxisSpecs[{des}].expectedRotationDeg") if imu.get("expectedRotationDeg") is not None else None
            tol_deg = _req_finite(imu.get("tolDeg", 1.0), f"imuAxisSpecs[{des}].tolDeg", nonneg=True)
            c = comp_map.get(des)
            if c is None:
                findings.append(
                    {
                        "code": "IMU_COMPONENT_MISSING",
                        "severity": "error",
                        "designator": des,
                        "coordsMm": None,
                        "evidence": "Declared in imuAxisSpecs but absent from snapshot",
                        "message": f"IMU '{des}' missing from PCB snapshot",
                    }
                )
            elif exp_rot is not None:
                actual_rot = c.get("effectiveRotationDeg") if c.get("effectiveRotationDeg") is not None else c.get("rotationDeg")
                if actual_rot is not None:
                    ang_d = _angle_diff_deg(float(actual_rot), exp_rot)
                    if ang_d > tol_deg + 1e-6:
                        findings.append(
                            {
                                "code": "IMU_AXIS_CONVENTION_VIOLATION",
                                "severity": "error",
                                "designator": des,
                                "layer": c["layer"],
                                "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                                "expectedRotationDeg": exp_rot,
                                "actualRotationDeg": float(actual_rot),
                                "boardAxisConvention": imu.get("boardAxisConvention", "REP-103_FLU"),
                                "evidence": f"actual effectiveRotationDeg={actual_rot} deg vs required {exp_rot} deg (delta={ang_d:.2f} deg)",
                                "message": (
                                    f"IMU '{des}' orientation {actual_rot} deg violates robot body-frame convention "
                                    f"(expected {exp_rot} deg +/- {tol_deg} deg)"
                                ),
                            }
                        )
            manual_review_items.append(
                {
                    "code": "IMU_AXIS_SILKSCREEN_CONFIRM",
                    "designator": des,
                    "message": f"Confirm +X/+Y/+Z axis arrow silkscreen next to IMU '{des}' matches mechanical chassis datum",
                }
            )
        if prof == "robot_board":
            for c in active_comps:
                if c["designator"] in specified_imus:
                    continue
                if IMU_ONLY_RX.search(c["designator"]) or IMU_ONLY_RX.search(c.get("footprint", "")):
                    manual_review_items.append(
                        {
                            "code": "IMU_AXIS_SPEC_MISSING",
                            "designator": c["designator"],
                            "message": f"IMU '{c['designator']}' detected on robot_board without imuAxisSpecs entry; confirm chassis axis convention manually",
                        }
                    )

    # 4) Silkscreen audit: pad/mask overlap, board-edge clipping, text collisions, obscured labels under body!
    raw_silk = list(silkscreen_items) if silkscreen_items is not None else list(specs.get("silkscreen") or [])
    silk_verified = len(raw_silk) > 0
    silk_suggestions: List[Dict[str, Any]] = []

    pad_bboxes: List[Tuple[str, Dict[str, float]]] = []
    comp_bboxes: List[Tuple[str, Dict[str, float]]] = []
    for c in comps:
        if isinstance(c.get("bodyBBoxMm"), dict):
            comp_bboxes.append((c["layer"], c["bodyBBoxMm"]))
        for p in c.get("pads") or []:
            if p.get("xMm") is None or p.get("yMm") is None:
                continue
            pw = float(p.get("widthMm") or 0.8)
            ph = float(p.get("heightMm") or 0.8)
            pbb = {
                "xminMm": _r4(p["xMm"] - pw * 0.5), "yminMm": _r4(p["yMm"] - ph * 0.5),
                "xmaxMm": _r4(p["xMm"] + pw * 0.5), "ymaxMm": _r4(p["yMm"] + ph * 0.5),
            }
            for ply in (p.get("layers") or [p.get("layer") or "top"]):
                pad_bboxes.append((ply, pbb))

    parsed_silk: List[Tuple[Dict[str, Any], Dict[str, float], str]] = []
    for item in raw_silk:
        sbb = _silk_bbox(item)
        if sbb:
            s_ly = str(item.get("layer") or "top").strip().lower()
            parsed_silk.append((item, sbb, s_ly))

    # Pre-scan silkscreen-to-silkscreen collisions so BOTH colliding labels are eligible for relocation if one is boxed in!
    needs_reloc_indices: Set[int] = set()
    for idx in range(len(parsed_silk)):
        sitem, sbb, s_ly = parsed_silk[idx]
        s_des = str(sitem.get("designator") or "").strip()
        s_txt = str(sitem.get("text") or s_des or f"silk_{idx+1}")
        cx, cy = _r4(0.5 * (sbb["xminMm"] + sbb["xmaxMm"])), _r4(0.5 * (sbb["yminMm"] + sbb["ymaxMm"]))
        for jdx in range(idx + 1, len(parsed_silk)):
            oitem, obb, o_ly = parsed_silk[jdx]
            if o_ly == s_ly and _bboxes_overlap(sbb, obb):
                needs_reloc_indices.add(idx)
                needs_reloc_indices.add(jdx)
                findings.append(
                    {
                        "code": "SILKSCREEN_TEXT_COLLISION",
                        "severity": "warning",
                        "designator": s_des or None,
                        "text": f"{s_txt} / {oitem.get('text', '')}",
                        "layer": s_ly,
                        "coordsMm": {"xMm": cx, "yMm": cy},
                        "evidence": f"silkscreen boxes {sbb} and {obb} overlap",
                        "message": f"Silkscreen '{s_txt}' collides with '{oitem.get('text', '')}' on {s_ly}",
                    }
                )

    # Mutable active per-layer silkscreen box list so successive relocation suggestions NEVER collide with each other!
    active_silk_boxes: List[Tuple[str, Dict[str, float]]] = [(s_ly, sbb) for _, sbb, s_ly in parsed_silk]
    polarity_marks_by_des: Set[str] = set()

    for idx, (sitem, sbb, s_ly) in enumerate(parsed_silk):
        s_des = str(sitem.get("designator") or "").strip()
        s_txt = str(sitem.get("text") or s_des or f"silk_{idx+1}")
        is_critical_mark = bool(sitem.get("isPolarityOrPin1") or CRITICAL_SILK_LABEL_RX.search(s_txt))
        if is_critical_mark and s_des:
            polarity_marks_by_des.add(s_des)
        cx, cy = _r4(0.5 * (sbb["xminMm"] + sbb["xmaxMm"])), _r4(0.5 * (sbb["yminMm"] + sbb["ymaxMm"]))
        # Only treat prior text-collision as needing relocation if it STILL collides with an active box!
        still_collides_silk = idx in needs_reloc_indices and any(
            oly == s_ly and _bboxes_overlap(sbb, obb)
            for k, (oly, obb) in enumerate(active_silk_boxes)
            if k != idx
        )
        item_has_issue = still_collides_silk

        # 4a) Silkscreen on exposed pad / solder-mask opening
        for ply, pbb in pad_bboxes:
            if (ply == s_ly or ply == "multi") and _bboxes_overlap(sbb, pbb, margin=0.05):
                item_has_issue = True
                findings.append(
                    {
                        "code": "SILKSCREEN_CLIPPED_BY_PAD",
                        "severity": "error" if is_critical_mark else "warning",
                        "designator": s_des or None,
                        "text": s_txt,
                        "layer": s_ly,
                        "coordsMm": {"xMm": cx, "yMm": cy},
                        "evidence": f"silkscreen '{s_txt}' {sbb} overlaps solder-mask pad opening {pbb}",
                        "message": f"Silkscreen '{s_txt}' ({s_ly}) is clipped/overlapped by pad opening near ({cx}, {cy}) mm",
                    }
                )
                break

        # 4b) Board-edge clipping
        if board_bb and (
            sbb["xminMm"] < board_bb["xminMm"] + 0.15
            or sbb["xmaxMm"] > board_bb["xmaxMm"] - 0.15
            or sbb["yminMm"] < board_bb["yminMm"] + 0.15
            or sbb["ymaxMm"] > board_bb["ymaxMm"] - 0.15
        ):
            item_has_issue = True
            findings.append(
                {
                    "code": "SILKSCREEN_CLIPPED_BY_BOARD_EDGE",
                    "severity": "warning",
                    "designator": s_des or None,
                    "text": s_txt,
                    "layer": s_ly,
                    "coordsMm": {"xMm": cx, "yMm": cy},
                    "evidence": f"silkscreen {sbb} exceeds safe edge margin inside {board_bb}",
                    "message": f"Silkscreen '{s_txt}' ({s_ly}) extends to/past board edge near ({cx}, {cy}) mm",
                }
            )

        # 4c) Obscured under assembled component body (critical for Pin 1 / polarity / battery / LED / debug labels!)
        for c in comps:
            if c["layer"] != s_ly or c.get("dnp") or not isinstance(c.get("bodyBBoxMm"), dict):
                continue
            if _bboxes_overlap(sbb, c["bodyBBoxMm"]):
                item_has_issue = True
                findings.append(
                    {
                        "code": "SILKSCREEN_OBSCURED_BY_COMPONENT",
                        "severity": "error" if is_critical_mark else "warning",
                        "designator": s_des or c["designator"],
                        "text": s_txt,
                        "layer": s_ly,
                        "coordsMm": {"xMm": cx, "yMm": cy},
                        "evidence": f"silkscreen '{s_txt}' sits underneath assembled body of '{c['designator']}'",
                        "message": f"Silkscreen '{s_txt}' ({s_ly}) will be hidden after soldering '{c['designator']}'",
                    }
                )
                break

        if item_has_issue and suggest_silkscreen_fixes:
            others = [entry for k, entry in enumerate(active_silk_boxes) if k != idx]
            sg = _suggest_silk_position(sitem, sbb, comp_map.get(s_des), board_bb, pad_bboxes, comp_bboxes, others)
            if sg is not None:
                silk_suggestions.append(sg)
                # Commit relocated box immediately so subsequent labels NEVER collide with it!
                active_silk_boxes[idx] = (s_ly, sg["suggestedBBoxMm"])

    # 4e) Check for missing Pin-1 / polarity silkscreen on explicitly polarized components when silkscreen is provided
    if silk_verified:
        for c in active_comps:
            if c.get("polaritySensitive") is True or POLARIZED_REF_RX.match(c["designator"]):
                if c["designator"] not in polarity_marks_by_des:
                    findings.append(
                        {
                            "code": "MISSING_POLARITY_OR_PIN1_SILKSCREEN",
                            "severity": "warning",
                            "designator": c["designator"],
                            "layer": c["layer"],
                            "coordsMm": {"xMm": c["xMm"], "yMm": c["yMm"]},
                            "evidence": f"No Pin-1/polarity silkscreen mark associated with polarized component '{c['designator']}'",
                            "message": f"Polarized component '{c['designator']}' has no Pin-1/polarity silkscreen mark in extracted silkscreen",
                        }
                    )

    if not silk_verified:
        manual_review_items.append(
            {
                "code": "SILKSCREEN_NOT_EXTRACTED",
                "message": "No silkscreen primitives supplied; visually verify Pin 1, polarity +/-, LED cathode, and header labels in exported PNG/Gerber",
            }
        )

    # 5) Sensor layout (dual-IMU lever arm & magnetometer material) + DRC-independent Via-in-Pad (#33, #34)
    sensor_rep = audit_sensor_layout(snap, mechanical_specs=specs) if (
        prof == "robot_board"
        or specs.get("imuAxisSpecs")
        or specs.get("imuSensors")
        or specs.get("imus")
        or specs.get("magnetometerSpecs")
        or specs.get("magnetometers")
        or specs.get("motionEnvelope")
        or snap.get("magnetometerSpecs")
        or snap.get("imuSensors")
    ) else None
    if sensor_rep:
        for sf in sensor_rep.get("findings") or []:
            findings.append(sf)
        for smr in sensor_rep.get("manualReviewItems") or []:
            manual_review_items.append(smr)

    vip_rep = audit_via_in_pad(snap, fabrication_process=specs.get("fabricationProcess"))
    for vf in vip_rep.get("findings") or []:
        findings.append(vf)

    error_cnt = sum(1 for f in findings if f.get("severity") == "error")
    warn_cnt = sum(1 for f in findings if f.get("severity") == "warning")
    svg_preview = _render_silk_preview_svg(board_bb, silk_suggestions) if silk_suggestions else None

    if height_violation_count > 0:
        three_d_status: Any = False
    elif has_complete_3d_heights:
        three_d_status = True
    else:
        three_d_status = "unverified_missing_height_data"

    return {
        "ok": error_cnt == 0,
        "readOnly": True,
        "schemaVersion": ASSEMBLY_SCHEMA_VERSION,
        "profile": prof,
        "contentDigest": snap["contentDigest"],
        "3dInterferenceExcluded": three_d_status,
        "silkscreenAuditVerified": silk_verified,
        "summary": {
            "errorCount": error_cnt,
            "warningCount": warn_cnt,
            "heightViolationCount": height_violation_count,
            "viaInPadFindingCount": vip_rep["summary"]["findingCount"],
            "silkscreenSuggestionCount": len(silk_suggestions),
            "manualReviewCount": len(manual_review_items),
        },
        "findings": findings,
        "viaInPadAudit": vip_rep,
        "sensorLayoutAudit": sensor_rep,
        "silkscreenSuggestions": silk_suggestions,
        "silkscreenPreviewSvg": svg_preview,
        "manualReviewItems": manual_review_items,
    }
