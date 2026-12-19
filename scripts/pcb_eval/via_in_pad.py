"""
Issue #34: Manufacturing check for standard through/blind vias drilling into
solderable SMT pads (Via-in-Pad / VIP), independent of DRC=0 or zero ratlines.

Hard guarantees:
- Detects same-net AND different-net vias colliding with SMT pads even when
  DRC reports 0 errors and 0 unrouted ratlines.
- Evaluates exact rotated pad contours (rectangle, circle/round, oval/stadium,
  and custom polygon pads), via drill barrel radius, via annular ring radius,
  and active surface layer pair (`top` / `bottom`).
- Reports drill-barrel intersection (`DRILL_IN_SMT_PAD`) separately from
  annular-ring-only overlap (`VIA_RING_OVERLAPS_SMT_PAD`), including exact
  minimum edge clearances (`minDrillToPadClearanceMm`, `minRingToPadClearanceMm`).
- Detects newly added in-pad vias even when external same-net vias already exist
  (e.g., D2.2 GND pad with 2 external GND vias + 1 unwanted pad-centered via).
- Recognizes explicit process exemptions (confirmed filled & capped VIP such as
  IPC-4761 Type VII, or confirmed thermal-pad via arrays); when fabrication
  process is unknown, requires explicit human/fab review.
- Strictly read-only: NEVER auto-deletes a via merely because it shares a net
  (`autoDeleteForbidden = True`); instructs copper pour rebuild + return-path
  and connectivity re-verification after any manual removal.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .snapshot import load_pcb_snapshot
from .trace_graph import _dist, _point_in_polygon, _point_to_segment

VIP_SCHEMA_VERSION = "pcb-via-in-pad/1.0"


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _rotated_rect_polygon(cx: float, cy: float, w: float, h: float, rot_deg: float) -> List[Dict[str, float]]:
    hw, hh = w * 0.5, h * 0.5
    rad = math.radians(rot_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    corners = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    return [
        {"xMm": cx + dx * ca - dy * sa, "yMm": cy + dx * sa + dy * ca}
        for dx, dy in corners
    ]


def _dist_point_to_polygon(pt: Tuple[float, float], poly: Sequence[Dict[str, float]]) -> Tuple[float, bool]:
    """Return (distance_to_boundary_or_0_if_inside, is_inside)."""
    if len(poly) < 3:
        return float("inf"), False
    if _point_in_polygon(pt, poly, tol=1e-6):
        # Compute signed inward depth as 0 external distance
        return 0.0, True
    px, py = pt
    best = float("inf")
    n = len(poly)
    for i in range(n):
        a = poly[i]
        b = poly[(i + 1) % n]
        d, _, _ = _point_to_segment(px, py, a["xMm"], a["yMm"], b["xMm"], b["yMm"])
        if d < best:
            best = d
    return best, False


def _dist_point_to_pad_contour(
    pt: Tuple[float, float],
    pad: Dict[str, Any],
    comp_rot_deg: float,
) -> Tuple[Optional[float], bool, str, float]:
    """
    Compute exact shortest distance from `pt` to the actual rotated SMT pad contour.
    Returns (distance_mm_or_None, center_inside_pad, resolved_shape, effective_rot_deg).
    Supports:
      - `polygon` (custom polygon vertices in mm)
      - `round` / `circle`
      - `oval` / `obround` / `stadium` (rotated capsule)
      - `rect` (default rotated rectangle)
    """
    eff_rot = float(pad["rotationDeg"]) if pad.get("rotationDeg") is not None else float(comp_rot_deg or 0.0)
    shape = str(pad.get("shape") or "").strip().lower()

    # 1) Custom polygon pad
    if isinstance(pad.get("polygon"), list) and len(pad["polygon"]) >= 3:
        d, inside = _dist_point_to_polygon(pt, pad["polygon"])
        return d, inside, "polygon", eff_rot

    px, py = pad.get("xMm"), pad.get("yMm")
    w, h = pad.get("widthMm"), pad.get("heightMm")
    if None in (px, py, w, h) or float(w) <= 0 or float(h) <= 0:
        return None, False, shape or "unknown", eff_rot
    px_f, py_f, w_f, h_f = float(px), float(py), float(w), float(h)

    # 2) Circular pad
    if shape in ("round", "circle"):
        r = 0.5 * max(w_f, h_f)
        dc = _dist(pt, (px_f, py_f))
        if dc <= r + 1e-6:
            return 0.0, True, "round", eff_rot
        return dc - r, False, "round", eff_rot

    # 3) Oval / obround / stadium pad (rotated capsule along longer axis)
    if shape in ("oval", "obround", "stadium"):
        rad = math.radians(-eff_rot)
        dx = pt[0] - px_f
        dy = pt[1] - py_f
        lx = dx * math.cos(rad) - dy * math.sin(rad)
        ly = dx * math.sin(rad) + dy * math.cos(rad)
        if w_f >= h_f:
            cap_r = h_f * 0.5
            seg_half = max(0.0, w_f * 0.5 - cap_r)
            clamped_x = max(-seg_half, min(seg_half, lx))
            d_core = math.hypot(lx - clamped_x, ly)
        else:
            cap_r = w_f * 0.5
            seg_half = max(0.0, h_f * 0.5 - cap_r)
            clamped_y = max(-seg_half, min(seg_half, ly))
            d_core = math.hypot(lx, ly - clamped_y)
        if d_core <= cap_r + 1e-6:
            return 0.0, True, "oval", eff_rot
        return d_core - cap_r, False, "oval", eff_rot

    # 4) Rotated rectangle pad (default)
    poly = _rotated_rect_polygon(px_f, py_f, w_f, h_f, eff_rot)
    d, inside = _dist_point_to_polygon(pt, poly)
    return d, inside, shape or "rect", eff_rot


def _resolve_process_exemption(
    pad: Dict[str, Any],
    via: Dict[str, Any],
    fab_proc: Dict[str, Any],
    *,
    same_net: bool = True,
) -> Tuple[str, str, bool]:
    """
    Determine whether this pad/via intersection has an explicit confirmed fabrication
    process exemption.
    Returns (process_status, process_basis, is_exempt).
    """
    # Cross-net via hitting an SMT pad is ALWAYS a short-circuit defect — NEVER exemptible!
    if not same_net:
        return (
            "different_net_short_forbidden",
            "Via belongs to a DIFFERENT net from the SMT pad; process exemptions NEVER apply to cross-net shorts",
            False,
        )
    v_type = str(via.get("viaType") or "").strip().lower()
    v_ex = via.get("processExemption")
    p_ex = pad.get("processExemption")

    # Explicit per-via confirmed filled & capped VIP exemption
    if isinstance(v_ex, dict) and v_ex.get("confirmed") is True:
        basis = str(v_ex.get("basis") or v_ex.get("type") or "confirmed_via_process_exemption")
        return "exempted_vip_confirmed", basis, True
    if v_type in ("vip_filled_capped", "filled_capped", "filled_and_capped", "ipc4761_type_vii", "pofv"):
        # Requires fabrication process confirmation (or explicit confirmed flag on via)
        if fab_proc.get("viaInPadAllowed") is True or fab_proc.get("vippoAllowed") is True or fab_proc.get("filledAndCappedConfirmed") is True or (isinstance(v_ex, dict) and v_ex.get("confirmed") is True):
            basis = str(fab_proc.get("vipStandard") or "IPC-4761 Type VII (resin filled & copper capped)")
            return "exempted_vip_confirmed", basis, True
        return (
            "vip_declared_but_fab_unconfirmed",
            f"Via tagged '{v_type}' but board fabricationProcess has not confirmed filled & capped VIP capability",
            False,
        )

    # Thermal pad via exemption (e.g., QFN EP with explicit thermal-via process rule)
    if pad.get("thermalPad") is True:
        if fab_proc.get("thermalPadViasAllowed") is True or (isinstance(p_ex, dict) and p_ex.get("confirmed") is True):
            return (
                "exempted_thermal_pad_via",
                str(fab_proc.get("thermalPadViaNote") or "Confirmed thermal-pad via array; verify paste stencil aperture segmentation to prevent solder wicking"),
                True,
            )
        return (
            "thermal_pad_via_review_required",
            "Via inside thermal pad without confirmed stencil/tenting/plugging process rule",
            False,
        )

    # Board-wide confirmed VIP allowance (ONLY when explicitly confirmed filled & capped!)
    if (fab_proc.get("viaInPadAllowed") is True or fab_proc.get("vippoAllowed") is True) and fab_proc.get("filledAndCappedConfirmed") is True:
        return (
            "exempted_vip_confirmed",
            str(fab_proc.get("vipStandard") or "Board fabricationProcess confirms filled & copper-capped via-in-pad"),
            True,
        )

    if fab_proc.get("viaInPadAllowed") is False:
        return (
            "disallowed_by_fab_process",
            str(fab_proc.get("reason") or "Board fabrication process prohibits standard unfilled via-in-pad (solder wicking / tombstoning risk)"),
            False,
        )

    return (
        "unknown_process_review_required",
        "Fabrication process for via-in-pad (filled & capped IPC-4761 Type VII vs standard tented/open via) is unspecified; review required even when DRC=0",
        False,
    )


def audit_via_in_pad(
    snapshot_or_path: Any,
    *,
    fabrication_process: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Inspect all SMT pads against all vias on matching surface copper layers
    (`top` / `bottom`) independently of DRC status.
    """
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    if fabrication_process is not None and not isinstance(fabrication_process, dict):
        raise ValueError("fabrication_process must be a JSON object")
    fab_proc: Dict[str, Any] = dict(snap.get("fabricationProcess") or {})
    if fabrication_process:
        fab_proc.update(fabrication_process)

    vias = snap.get("vias") or []
    comps = [c for c in sorted(snap.get("components") or [], key=lambda x: x["designator"]) if not c.get("dnp")]

    # Pre-index all vias by net for reporting external same-net vias alongside an offending pad via!
    vias_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for vi in vias:
        if vi.get("net"):
            vias_by_net.setdefault(vi["net"], []).append(vi)

    findings: List[Dict[str, Any]] = []
    exempted_vip: List[Dict[str, Any]] = []
    thermal_pad_vias: List[Dict[str, Any]] = []
    checked_pad_count = 0

    # Determine outer copper surface layer IDs (supports both "top"/"bottom" and explicit "l4"/"l6" outer IDs!)
    stack_copper = [
        str(ly.get("id") or "").strip().lower()
        for ly in (((snap.get("stackup") or {}).get("layers") or []))
        if ly.get("type") == "copper" and ly.get("id")
    ]
    top_outer = stack_copper[0] if stack_copper else "top"
    bot_outer = stack_copper[-1] if len(stack_copper) >= 2 else "bottom"
    top_aliases = {"top", "l1", top_outer}
    bot_aliases = {"bottom", bot_outer}
    outer_layers = top_aliases | bot_aliases

    def _same_surface(layer_a: str, layer_b: str) -> bool:
        la, lb = layer_a.lower(), layer_b.lower()
        if la == lb:
            return True
        return (la in top_aliases and lb in top_aliases) or (la in bot_aliases and lb in bot_aliases)

    for c in comps:
        des = c["designator"]
        c_rot = float(c.get("effectiveRotationDeg") if c.get("effectiveRotationDeg") is not None else (c.get("rotationDeg") or 0.0))
        for p in c.get("pads") or []:
            if str(p.get("type") or "smd").strip().lower() != "smd":
                continue
            p_layer = str(p.get("layer") or c.get("layer") or "top").strip().lower()
            if p_layer not in outer_layers:
                continue
            checked_pad_count += 1
            p_net = p.get("net") or ""
            p_ref = f"{des}.{p['pad']}"

            for vi in vias:
                v_layers = {str(ly).strip().lower() for ly in (vi.get("layers") or [vi.get("startLayer", "top"), vi.get("endLayer", "bottom")])}
                # Via must physically reach this SMT pad's outer surface layer (buried/other-side blind vias don't pierce it!)
                if not any(_same_surface(p_layer, vly) for vly in v_layers):
                    continue
                vpt = (float(vi["xMm"]), float(vi["yMm"]))
                d_to_pad, center_inside, resolved_shape, eff_rot = _dist_point_to_pad_contour(vpt, p, c_rot)
                if d_to_pad is None:
                    continue

                drill_mm = float(vi["drillMm"]) if vi.get("drillMm") is not None else None
                outer_mm = float(vi["outerMm"]) if vi.get("outerMm") is not None else None
                drill_r = (drill_mm * 0.5) if (drill_mm is not None and drill_mm > 0) else 0.0
                outer_r = (outer_mm * 0.5) if (outer_mm is not None and outer_mm > 0) else drill_r

                # Signed minimum clearance: negative means overlap/penetration!
                drill_clr = _r4(d_to_pad - drill_r) if drill_mm is not None else None
                ring_clr = _r4(d_to_pad - outer_r) if (outer_mm is not None or drill_mm is not None) else None

                # If via center is inside the pad even when drillMm was omitted, flag drill_in_pad rather than downgrading!
                drill_intersects = ((drill_mm is not None) and (d_to_pad < drill_r - 1e-6)) or center_inside
                ring_intersects = (not drill_intersects) and (outer_r > 0) and (d_to_pad < outer_r - 1e-6)
                if not drill_intersects and not ring_intersects:
                    continue

                # Identify any OTHER external vias on the same net (for engineering context — NEVER auto-delete!)
                ext_same_net: List[str] = []
                if p_net and vi.get("net") == p_net:
                    for ov in vias_by_net.get(p_net, []):
                        if ov["id"] == vi["id"]:
                            continue
                        ov_d, _, _, _ = _dist_point_to_pad_contour((float(ov["xMm"]), float(ov["yMm"])), p, c_rot)
                        ov_or = float(ov.get("outerMm") or ov.get("drillMm") or 0.0) * 0.5
                        if ov_d is not None and ov_d >= ov_or - 1e-6:
                            ext_same_net.append(ov["id"])

                is_same_net = bool(p_net and vi.get("net") == p_net)
                proc_status, proc_basis, is_exempt = _resolve_process_exemption(p, vi, fab_proc, same_net=is_same_net)
                inter_kind = "drill_barrel_in_pad" if drill_intersects else "annular_ring_overlap"
                code = "DRILL_IN_SMT_PAD" if drill_intersects else "VIA_RING_OVERLAPS_SMT_PAD"

                rec: Dict[str, Any] = {
                    "code": code,
                    "intersectionKind": inter_kind,
                    "severity": "info" if is_exempt else ("error" if (drill_intersects or not is_same_net) else "warning"),
                    "designator": des,
                    "pad": p["pad"],
                    "padRef": p_ref,
                    "viaId": vi["id"],
                    "net": p_net,
                    "viaNet": vi.get("net") or "",
                    "sameNet": (p_net == (vi.get("net") or "") and bool(p_net)),
                    "layer": p_layer,
                    "viaLayerPair": [vi.get("startLayer"), vi.get("endLayer")],
                    "padShape": resolved_shape,
                    "padRotationDeg": _r4(eff_rot),
                    "padCoordsMm": {"xMm": p.get("xMm"), "yMm": p.get("yMm")},
                    "viaCoordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]},
                    "coordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]},
                    "viaCenterInsidePad": center_inside,
                    "viaDrillMm": drill_mm,
                    "viaOuterMm": outer_mm,
                    "distanceToPadContourMm": _r4(d_to_pad),
                    "minDrillToPadClearanceMm": drill_clr,
                    "minRingToPadClearanceMm": ring_clr,
                    "processStatus": proc_status,
                    "processBasis": proc_basis,
                    "externalSameNetVias": sorted(ext_same_net),
                    "autoDeleteForbidden": True,
                    "postEditRequirements": [
                        "Do NOT auto-delete solely because via shares the pad's net",
                        "If manually removed or relocated outside the pad, rebuild copper pours and re-verify GND return path & connectivity",
                    ],
                    "message": (
                        f"Via '{vi['id']}' ({vi.get('net')}) at ({vi['xMm']}, {vi['yMm']}) mm "
                        f"{'drill barrel intersects' if drill_intersects else 'annular ring overlaps'} "
                        f"SMT pad {p_ref} ({p_layer}, {resolved_shape}, rot={eff_rot:.1f}deg, "
                        f"drillClr={drill_clr} mm, ringClr={ring_clr} mm) [{proc_status}]"
                    ),
                }

                if is_exempt:
                    if proc_status == "exempted_thermal_pad_via":
                        thermal_pad_vias.append(rec)
                    else:
                        exempted_vip.append(rec)
                else:
                    findings.append(rec)

    drill_hits = sum(1 for f in findings if f["intersectionKind"] == "drill_barrel_in_pad")
    ring_hits = sum(1 for f in findings if f["intersectionKind"] == "annular_ring_overlap")
    return {
        "ok": len(findings) == 0,
        "readOnly": True,
        "autoDeleteForbidden": True,
        "schemaVersion": VIP_SCHEMA_VERSION,
        "contentDigest": snap["contentDigest"],
        "drcIndependent": True,
        "fabricationProcessDeclared": bool(fab_proc),
        "summary": {
            "checkedSmtPadCount": checked_pad_count,
            "findingCount": len(findings),
            "drillInPadCount": drill_hits,
            "annularRingOverlapCount": ring_hits,
            "exemptedVipCount": len(exempted_vip),
            "thermalPadViaCount": len(thermal_pad_vias),
        },
        "findings": findings,
        "exemptedViaInPad": exempted_vip,
        "thermalPadVias": thermal_pad_vias,
    }
