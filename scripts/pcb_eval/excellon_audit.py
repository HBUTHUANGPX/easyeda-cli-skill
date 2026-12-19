"""
Issue #36: Read-only Excellon drill-file set parser, physical-hole deduplicator,
Via-subset detector, slot parser, and diameter/plating/layer-span conflict auditor.

Hard guarantees:
- Accurately parses units (`METRIC`/`INCH`/`M71`/`M72`), zero suppression
  (`TZ`/`LZ`), explicit decimal & integer coordinate formats (`;FILE_FORMAT`,
  `000.000`, `FMAT`), tool definitions (`T01C0.30480`), plating (`PTH`/`NPTH`),
  layer spans (`through`, `L1-L2`, `L2-L3`), and routed slots (`G85`).
- Separates raw drill records (`totalDrillRecordCount`, e.g. 225) from unique
  physical holes (`uniquePhysicalHoleCount`, e.g. 117) and duplicate records
  (`duplicateRecordCount`, e.g. 108), explicitly identifying subset containment
  (e.g. `Drill_PTH_Through_Via.DRL` subset of `Drill_PTH_Through.DRL`).
- NEVER blindly merges records with conflicting diameters, conflicting plating
  (`PTH` vs `NPTH`), or different layer spans at the same coordinates — reports
  each conflict explicitly.
- When coordinate format or units are ambiguous/missing, marks the file
  unconfirmed (`formatConfirmed = False`, `camReviewRequired = True`) instead of
  guessing.
- Strictly read-only (`autoDeleteForbidden = True`): NEVER deletes drill files.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

EXCELLON_SCHEMA_VERSION = "pcb-excellon-audit/1.0"

_NUM_PAT = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
_SNUM_PAT = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
TOOL_DEF_RX = re.compile(rf"^T(\d+)(?:[FSH][0-9.+-]*)*C({_NUM_PAT})", re.IGNORECASE)
TOOL_SEL_RX = re.compile(r"^T(\d+)(?:[FSH][0-9.+-]*)*$", re.IGNORECASE)
FILE_FORMAT_RX = re.compile(r"(?:FILE_FORMAT|FORMAT)\s*[=:]\s*\{?\s*(\d+)\s*:\s*(\d+)", re.IGNORECASE)
ZERO_FMT_RX = re.compile(r"\b(0+)\.(0+)\b")
COORD_PAIR_RX = re.compile(rf"^(?:G0[01])?(?:X({_SNUM_PAT}))?(?:Y({_SNUM_PAT}))?$", re.IGNORECASE)
SLOT_G85_RX = re.compile(
    rf"^(?:G0[01])?(?:X({_SNUM_PAT}))?(?:Y({_SNUM_PAT}))?G85(?:X({_SNUM_PAT}))?(?:Y({_SNUM_PAT}))?$",
    re.IGNORECASE,
)
LAYER_SPAN_EXPLICIT_L_RX = re.compile(r"(?:^|[_\-.])L(\d+)[_-]L?(\d+)(?:$|[_\-.])", re.IGNORECASE)
LAYER_SPAN_BLIND_RX = re.compile(r"(?:^|[_\-.])L?(\d+)[_-]L?(\d+)(?:$|[_\-.])", re.IGNORECASE)
X2_FILEFUNC_RX = re.compile(r"%TF\.FileFunction,([^%*]+)\*%", re.IGNORECASE)
COMMENT_UNIT_RX = re.compile(r"^;\s*(?:UNITS?\s*[=:]\s*)?(METRIC|INCH)\b", re.IGNORECASE)
ANY_XY_RX = re.compile(r"[XY][+-]?[0-9.]", re.IGNORECASE)


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _infer_plating_and_span(filename: str, text: str) -> Tuple[str, str, bool]:
    """Infer (plating: PTH|NPTH|unknown, layer_span: through|L1-L2|..., is_via_file) using BASENAME only."""
    # Use basename ONLY so parent folder timestamps (e.g. Gerber_PCB1_2026-12-19/Drill_PTH.DRL) NEVER poison span/plating!
    low = Path(filename.replace("\\", "/")).name.lower()
    head = text[:4096]
    head_low = head.lower()

    # Plating: check NPTH / NonPlated FIRST so 'npth' never matches 'pth'!
    plating = "unknown"
    ff_m = X2_FILEFUNC_RX.search(head)
    ff = ff_m.group(1).lower() if ff_m else ""
    if (
        "nonplated" in ff
        or "non_plated" in head_low
        or "non-plated" in head_low
        or ";type=nonplated" in head_low
        or "npth" in low
        or "nonplated" in low
        or "unplated" in low
    ):
        plating = "NPTH"
    elif "plated" in ff or ";type=plated" in head_low or re.search(r"(?:^|[_\-./])pth(?:$|[_\-./])", low) or re.search(r"(?:^|[_\-.])via(?:s)?(?:$|[_\-.])", low):
        plating = "PTH"

    # Layer span (strictly validate 1 <= a, b <= 32 and a != b so dates/revs never turn into L12-L2026!)
    layer_span = "through"
    m_ff_span = re.search(r"(?:non)?plated,(\d+),(\d+),(pth|npth|blind|buried)", ff)
    if m_ff_span:
        l1, l2, kind_s = int(m_ff_span.group(1)), int(m_ff_span.group(2)), m_ff_span.group(3)
        if kind_s in ("blind", "buried") and 1 <= l1 <= 32 and 1 <= l2 <= 32 and l1 != l2:
            layer_span = f"L{min(l1, l2)}-L{max(l1, l2)}"
        else:
            layer_span = "through"
    else:
        m_lp = re.search(r";\s*(?:LAYER_SPAN|LAYER_PAIR)\s*[=:]\s*L?(\d+)\s*[-_]\s*L?(\d+)", head, re.IGNORECASE)
        if m_lp:
            a, b = int(m_lp.group(1)), int(m_lp.group(2))
            if 1 <= a <= 32 and 1 <= b <= 32 and a != b:
                layer_span = f"L{min(a, b)}-L{max(a, b)}"
        elif "blind" in low or "buried" in low:
            m_nm = LAYER_SPAN_BLIND_RX.search(low)
            if m_nm and 1 <= int(m_nm.group(1)) <= 32 and 1 <= int(m_nm.group(2)) <= 32 and int(m_nm.group(1)) != int(m_nm.group(2)):
                a, b = int(m_nm.group(1)), int(m_nm.group(2))
                layer_span = f"L{min(a, b)}-L{max(a, b)}"
            else:
                layer_span = "blind_or_buried_unspecified"
        else:
            # Require explicit 'L' prefix (e.g. L1-L2, L1_2) to never misparse date stamps like 2026-12!
            m_nm = LAYER_SPAN_EXPLICIT_L_RX.search(low)
            if m_nm and "through" not in low:
                a, b = int(m_nm.group(1)), int(m_nm.group(2))
                if 1 <= a <= 32 and 1 <= b <= 32 and a != b:
                    layer_span = f"L{min(a, b)}-L{max(a, b)}"

    is_via_file = bool(re.search(r"(?:^|[_\-.])via(?:s)?(?:$|[_\-.])", low)) or ("via" in ff)
    return plating, layer_span, is_via_file


def _decode_excellon_coord(
    raw: str,
    *,
    unit_scale: float,
    zero_mode: Optional[str],
    int_digits: Optional[int],
    dec_digits: Optional[int],
) -> Tuple[Optional[float], bool]:
    """
    Decode one Excellon X/Y coordinate to mm.
    Returns (value_mm_or_None, needed_implicit_format).
    Explicit decimal point (e.g. '1.0', '0.3048') is always unambiguous.
    """
    s = raw.strip()
    if not s:
        return None, False
    if "." in s:
        return float(s) * unit_scale, False
    if zero_mode is None or int_digits is None or dec_digits is None:
        return None, True
    sign = -1.0 if s.startswith("-") else 1.0
    digits = s.lstrip("+-")
    total_d = int_digits + dec_digits
    if zero_mode == "LZ":
        # Leading zeros omitted -> pad trailing zeros on the right ONLY? Wait:
        # In Excellon standard:
        #   TZ = Trailing Zeros kept (leading zeros omitted): '1000' with 3:3 means 001.000 -> int(digits) / 10^dec
        #   LZ = Leading Zeros kept (trailing zeros omitted): '001' with 3:3 means 001.000 -> rpad zeros to int+dec!
        digits = digits.ljust(total_d, "0")
    return sign * (int(digits) / (10**dec_digits)) * unit_scale, True


def parse_excellon_file(filename: str, text: str) -> Dict[str, Any]:
    """Parse a single Excellon drill file with strict format/unit ambiguity detection."""
    plating, layer_span, is_via_file = _infer_plating_and_span(filename, text)

    unit: Optional[str] = None
    unit_scale: Optional[float] = None
    zero_mode: Optional[str] = None
    int_digits: Optional[int] = None
    dec_digits: Optional[int] = None
    raw_tools: Dict[str, float] = {}
    tools_mm: Dict[str, float] = {}
    cur_tool: Optional[str] = None
    cur_x: Optional[float] = None
    cur_y: Optional[float] = None

    records: List[Dict[str, Any]] = []
    unparsed_coord_lines: List[str] = []
    format_issues: List[str] = []
    used_implicit_integer = False
    in_header = False

    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith(";"):
            m_ff = FILE_FORMAT_RX.search(ln)
            if m_ff:
                int_digits, dec_digits = int(m_ff.group(1)), int(m_ff.group(2))
            m_cu = COMMENT_UNIT_RX.match(ln)
            if m_cu and unit is None:
                if m_cu.group(1).upper() == "METRIC":
                    unit, unit_scale = "mm", 1.0
                else:
                    unit, unit_scale = "inch", 25.4
            continue

        up = ln.upper()
        if up == "M48":
            in_header = True
            continue
        if up in ("%", "M95"):
            in_header = False
            continue
        if up in ("M30", "M00"):
            break

        if up.startswith("METRIC") or up == "M71":
            unit, unit_scale = "mm", 1.0
            for tid_k, rv in raw_tools.items():
                tools_mm[tid_k] = rv * unit_scale
            if "LZ" in up:
                zero_mode = "LZ"
            elif "TZ" in up:
                zero_mode = "TZ"
            m_zf = ZERO_FMT_RX.search(up)
            if m_zf:
                int_digits, dec_digits = len(m_zf.group(1)), len(m_zf.group(2))
            continue
        if up.startswith("INCH") or up == "M72":
            unit, unit_scale = "inch", 25.4
            for tid_k, rv in raw_tools.items():
                tools_mm[tid_k] = rv * unit_scale
            if "LZ" in up:
                zero_mode = "LZ"
            elif "TZ" in up:
                zero_mode = "TZ"
            m_zf = ZERO_FMT_RX.search(up)
            if m_zf:
                int_digits, dec_digits = len(m_zf.group(1)), len(m_zf.group(2))
            continue
        # Explicitly detect unsupported modal/offset/routed commands -> mark format unconfirmed (CAM review!)
        if up.startswith("ICI,ON") or up == "G91":
            format_issues.append(f"Unsupported incremental coordinate mode '{ln}'; CAM review required")
            continue
        if up.startswith("G93"):
            # Non-zero G93 zero-set offset invalidates raw coordinates
            if re.search(r"[XY][+-]?[0-9]*[1-9]", up):
                format_issues.append(f"Non-zero Excellon origin offset '{ln}'; CAM review required")
            continue
        if up in ("M70", "M15", "M16", "M17"):
            format_issues.append(f"Unsupported Excellon routing/axis-swap command '{ln}' (e.g. M15/M16 routed slot); CAM review required")
            continue
        if up.startswith(("FMAT", "ICI,OFF", "VER", "G90", "G05")):
            continue

        m_td = TOOL_DEF_RX.match(ln)
        if m_td:
            t_id = f"T{int(m_td.group(1)):02d}"
            raw_diam = float(m_td.group(2))
            raw_tools[t_id] = raw_diam
            if unit_scale is not None:
                tools_mm[t_id] = raw_diam * unit_scale
            if not in_header:
                cur_tool = t_id
            continue

        m_ts = TOOL_SEL_RX.match(ln)
        if m_ts:
            t_id = f"T{int(m_ts.group(1)):02d}"
            cur_tool = None if t_id == "T00" else t_id
            continue

        # Routed slot: X..Y..G85X..Y..
        m_slot = SLOT_G85_RX.match(ln)
        if m_slot and (m_slot.group(1) or m_slot.group(2) or m_slot.group(3) or m_slot.group(4)):
            if unit_scale is None:
                unparsed_coord_lines.append(ln)
                continue
            sx, imp1 = _decode_excellon_coord(m_slot.group(1), unit_scale=unit_scale, zero_mode=zero_mode, int_digits=int_digits, dec_digits=dec_digits) if m_slot.group(1) else (cur_x, False)
            sy, imp2 = _decode_excellon_coord(m_slot.group(2), unit_scale=unit_scale, zero_mode=zero_mode, int_digits=int_digits, dec_digits=dec_digits) if m_slot.group(2) else (cur_y, False)
            ex, imp3 = _decode_excellon_coord(m_slot.group(3), unit_scale=unit_scale, zero_mode=zero_mode, int_digits=int_digits, dec_digits=dec_digits) if m_slot.group(3) else (sx, False)
            ey, imp4 = _decode_excellon_coord(m_slot.group(4), unit_scale=unit_scale, zero_mode=zero_mode, int_digits=int_digits, dec_digits=dec_digits) if m_slot.group(4) else (sy, False)
            used_implicit_integer = used_implicit_integer or imp1 or imp2 or imp3 or imp4
            if None in (sx, sy, ex, ey):
                unparsed_coord_lines.append(ln)
                continue
            cur_x, cur_y = ex, ey
            p1, p2 = (_r4(sx), _r4(sy)), (_r4(ex), _r4(ey))
            if p2 < p1:
                p1, p2 = p2, p1
            diam = _r4(tools_mm[cur_tool]) if (cur_tool and cur_tool in tools_mm) else None
            records.append(
                {
                    "file": filename,
                    "kind": "slot",
                    "xMm": p1[0],
                    "yMm": p1[1],
                    "x2Mm": p2[0],
                    "y2Mm": p2[1],
                    "slotLengthMm": _r4(math.hypot(p2[0] - p1[0], p2[1] - p1[1])),
                    "diameterMm": diam,
                    "tool": cur_tool,
                    "plating": plating,
                    "layerSpan": layer_span,
                    "isViaFile": is_via_file,
                }
            )
            continue

        # Standard round hole: X..Y..
        m_xy = COORD_PAIR_RX.match(ln)
        if m_xy and (m_xy.group(1) or m_xy.group(2)):
            if unit_scale is None:
                unparsed_coord_lines.append(ln)
                continue
            x_v, imp_x = _decode_excellon_coord(m_xy.group(1), unit_scale=unit_scale, zero_mode=zero_mode, int_digits=int_digits, dec_digits=dec_digits) if m_xy.group(1) else (cur_x, False)
            y_v, imp_y = _decode_excellon_coord(m_xy.group(2), unit_scale=unit_scale, zero_mode=zero_mode, int_digits=int_digits, dec_digits=dec_digits) if m_xy.group(2) else (cur_y, False)
            used_implicit_integer = used_implicit_integer or imp_x or imp_y
            if x_v is None or y_v is None:
                unparsed_coord_lines.append(ln)
                continue
            cur_x, cur_y = x_v, y_v
            diam = _r4(tools_mm[cur_tool]) if (cur_tool and cur_tool in tools_mm) else None
            records.append(
                {
                    "file": filename,
                    "kind": "hole",
                    "xMm": _r4(x_v),
                    "yMm": _r4(y_v),
                    "diameterMm": diam,
                    "tool": cur_tool,
                    "plating": plating,
                    "layerSpan": layer_span,
                    "isViaFile": is_via_file,
                }
            )
            continue

        # Any other line containing X/Y coordinates (e.g. G02/G03 arcs, T01X..Y.. combined commands) MUST NOT be silently dropped!
        if not in_header and ANY_XY_RX.search(ln):
            unparsed_coord_lines.append(ln)

    if unit is None:
        format_issues.append("Missing unit declaration (METRIC/INCH)")
    if unparsed_coord_lines:
        format_issues.append(
            f"{len(unparsed_coord_lines)} coordinate line(s) could not be unambiguously decoded "
            "(missing unit, zero-suppression TZ/LZ, or integer:decimal FILE_FORMAT)"
        )
    if records and any(r["diameterMm"] is None for r in records):
        format_issues.append("One or more drill hits lacked an active tool diameter definition (TxxC...)")
    if plating == "unknown":
        format_issues.append("Plating type (PTH vs NPTH) could not be confirmed from filename or header")

    format_confirmed = len(format_issues) == 0 and len(unparsed_coord_lines) == 0
    return {
        "file": filename,
        "unit": unit,
        "zeroMode": zero_mode,
        "formatDigits": f"{int_digits}:{dec_digits}" if (int_digits is not None and dec_digits is not None) else None,
        "plating": plating,
        "layerSpan": layer_span,
        "isViaFile": is_via_file,
        "toolsMm": {k: _r4(v) for k, v in sorted(tools_mm.items())},
        "recordCount": len(records),
        "slotCount": sum(1 for r in records if r["kind"] == "slot"),
        "holeCount": sum(1 for r in records if r["kind"] == "hole"),
        "unparsedCoordLineCount": len(unparsed_coord_lines),
        "formatConfirmed": format_confirmed,
        "formatIssues": format_issues,
        "records": records,
    }


def audit_excellon_files(
    drill_files: Sequence[Tuple[str, str]],
    *,
    coord_tol_mm: float = 0.01,
    diam_tol_mm: float = 0.01,
) -> Dict[str, Any]:
    """
    Audit a set of Excellon drill files `(filename, content)`:
      - Computes total drill records, unique physical holes, and duplicate records.
      - Identifies exact Via/PTH subset containment relationships.
      - Detects and refuses to merge diameter, plating, or layer-span conflicts.
      - Flags unconfirmed formats with CAM review prompts.
      - Strictly read-only (never deletes files).
    """
    parsed_files = [parse_excellon_file(name, content) for name, content in sorted(drill_files, key=lambda x: x[0])]
    unconfirmed_files = [
        {"file": pf["file"], "issues": pf["formatIssues"], "camReviewRequired": True}
        for pf in parsed_files
        if not pf["formatConfirmed"]
    ]

    all_records: List[Dict[str, Any]] = []
    for pf in parsed_files:
        all_records.extend(pf["records"])

    # Group physical features conservatively:
    # Two records merge into ONE physical hole ONLY IF:
    #   same kind ('hole' vs 'slot'), coords within coord_tol_mm, diameter within diam_tol_mm,
    #   same plating, AND same layerSpan!
    # Also detect conflicts where coords match within coord_tol_mm but diameter, plating, or layerSpan differ!
    physical_holes: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    seen_conflict_keys: Set[Tuple[Any, ...]] = set()
    duplicate_records: List[Dict[str, Any]] = []

    def _same_geom(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        if a["kind"] != b["kind"]:
            return False
        if math.hypot(a["xMm"] - b["xMm"], a["yMm"] - b["yMm"]) > coord_tol_mm:
            return False
        if a["kind"] == "slot":
            if math.hypot(a["x2Mm"] - b["x2Mm"], a["y2Mm"] - b["y2Mm"]) > coord_tol_mm:
                return False
        return True

    for rec in all_records:
        merged_into: Optional[Dict[str, Any]] = None
        for ph in physical_holes:
            if not _same_geom(rec, ph):
                continue
            same_plating = rec["plating"] == ph["plating"]
            same_span = rec["layerSpan"] == ph["layerSpan"]
            both_diam = rec["diameterMm"] is not None and ph["diameterMm"] is not None
            same_diam = both_diam and abs(rec["diameterMm"] - ph["diameterMm"]) <= diam_tol_mm

            if same_plating and same_span and same_diam:
                merged_into = ph
                break

            # Same coordinates but mismatch -> DO NOT MERGE! Emit explicit conflict!
            if not same_plating:
                ck = ("PLATING", round(rec["xMm"], 2), round(rec["yMm"], 2), tuple(sorted([rec["plating"], ph["plating"]])))
                if ck not in seen_conflict_keys:
                    seen_conflict_keys.add(ck)
                    conflicts.append(
                        {
                            "code": "DRILL_PLATING_CONFLICT",
                            "coordsMm": {"xMm": rec["xMm"], "yMm": rec["yMm"]},
                            "files": sorted(set(ph["sourceFiles"] + [rec["file"]])),
                            "platings": sorted({ph["plating"], rec["plating"]}),
                            "merged": False,
                            "message": (
                                f"Coincident drill at ({rec['xMm']}, {rec['yMm']}) mm has conflicting plating "
                                f"{sorted({ph['plating'], rec['plating']})} across {sorted(set(ph['sourceFiles'] + [rec['file']]))}; NOT merged"
                            ),
                        }
                    )
            if not same_span:
                ck = ("SPAN", round(rec["xMm"], 2), round(rec["yMm"], 2), tuple(sorted([rec["layerSpan"], ph["layerSpan"]])))
                if ck not in seen_conflict_keys:
                    seen_conflict_keys.add(ck)
                    conflicts.append(
                        {
                            "code": "DRILL_LAYER_SPAN_CONFLICT",
                            "coordsMm": {"xMm": rec["xMm"], "yMm": rec["yMm"]},
                            "files": sorted(set(ph["sourceFiles"] + [rec["file"]])),
                            "layerSpans": sorted({ph["layerSpan"], rec["layerSpan"]}),
                            "merged": False,
                            "message": (
                                f"Coincident drill at ({rec['xMm']}, {rec['yMm']}) mm has distinct layer spans "
                                f"{sorted({ph['layerSpan'], rec['layerSpan']})}; NOT merged"
                            ),
                        }
                    )
            if same_plating and same_span and not same_diam:
                ck = ("DIAM", round(rec["xMm"], 2), round(rec["yMm"], 2), tuple(sorted([str(rec["diameterMm"]), str(ph["diameterMm"])])))
                if ck not in seen_conflict_keys:
                    seen_conflict_keys.add(ck)
                    conflicts.append(
                        {
                            "code": "DRILL_DIAMETER_CONFLICT",
                            "coordsMm": {"xMm": rec["xMm"], "yMm": rec["yMm"]},
                            "files": sorted(set(ph["sourceFiles"] + [rec["file"]])),
                            "diametersMm": [ph["diameterMm"], rec["diameterMm"]],
                            "merged": False,
                            "message": (
                                f"Coincident drill at ({rec['xMm']}, {rec['yMm']}) mm has conflicting diameters "
                                f"{ph['diameterMm']} mm vs {rec['diameterMm']} mm; NOT merged"
                            ),
                        }
                    )

        if merged_into is not None:
            merged_into["recordCount"] += 1
            if rec["file"] not in merged_into["sourceFiles"]:
                merged_into["sourceFiles"].append(rec["file"])
            if rec["isViaFile"]:
                merged_into["inViaSubsetFile"] = True
            duplicate_records.append(
                {
                    "file": rec["file"],
                    "duplicateOfFiles": [f for f in merged_into["sourceFiles"] if f != rec["file"]] or [rec["file"]],
                    "kind": rec["kind"],
                    "xMm": rec["xMm"],
                    "yMm": rec["yMm"],
                    "diameterMm": rec["diameterMm"],
                    "plating": rec["plating"],
                    "layerSpan": rec["layerSpan"],
                }
            )
        else:
            physical_holes.append(
                {
                    "kind": rec["kind"],
                    "xMm": rec["xMm"],
                    "yMm": rec["yMm"],
                    "x2Mm": rec.get("x2Mm"),
                    "y2Mm": rec.get("y2Mm"),
                    "slotLengthMm": rec.get("slotLengthMm"),
                    "diameterMm": rec["diameterMm"],
                    "plating": rec["plating"],
                    "layerSpan": rec["layerSpan"],
                    "sourceFiles": [rec["file"]],
                    "recordCount": 1,
                    "inViaSubsetFile": bool(rec["isViaFile"]),
                }
            )

    # Identify subset containment directly from tolerance-matched physical_holes (eliminates grid-quantization boundary mismatch!)
    holes_by_file: Dict[str, Set[int]] = {pf["file"]: set() for pf in parsed_files}
    for h_idx, h in enumerate(physical_holes):
        for sf in h["sourceFiles"]:
            if sf in holes_by_file:
                holes_by_file[sf].add(h_idx)

    conflict_file_pairs: Set[Tuple[str, str]] = set()
    for cf in conflicts:
        fs = cf.get("files") or []
        if len(fs) == 2:
            conflict_file_pairs.add((fs[0], fs[1]))
            conflict_file_pairs.add((fs[1], fs[0]))

    subset_relations: List[Dict[str, Any]] = []
    for pa in parsed_files:
        fa = pa["file"]
        sa = holes_by_file.get(fa, set())
        if not sa or not pa["formatConfirmed"]:
            continue
        for pb in parsed_files:
            fb = pb["file"]
            if fa == fb or not pb["formatConfirmed"]:
                continue
            if (fa, fb) in conflict_file_pairs:
                continue
            sb = holes_by_file.get(fb, set())
            if not sb:
                continue
            if sa <= sb:
                # If identical size, break symmetry deterministically in a single direction (prefer Via file <= main PTH file!)
                if len(sa) == len(sb):
                    if pb["isViaFile"] and not pa["isViaFile"]:
                        continue
                    if (pa["isViaFile"] == pb["isViaFile"]) and fa > fb:
                        continue
                subset_relations.append(
                    {
                        "subsetFile": fa,
                        "supersetFile": fb,
                        "matchedPhysicalHoles": len(sa),
                        "subsetTotalPhysicalHoles": len(sa),
                        "supersetTotalPhysicalHoles": len(sb),
                        "isStrictSubset": len(sa) < len(sb),
                        "reason": (
                            f"All {len(sa)} hole(s) in '{fa}' are contained within '{fb}' "
                            f"({len(sb)} holes) with matching coordinates, diameter, plating, and layer span"
                        ),
                    }
                )

    total_records = len(all_records)
    unique_count = len(physical_holes)
    dup_count = len(duplicate_records)
    pth_unique = sum(1 for h in physical_holes if h["plating"] == "PTH")
    npth_unique = sum(1 for h in physical_holes if h["plating"] == "NPTH")
    via_unique = sum(1 for h in physical_holes if h["inViaSubsetFile"])
    slot_unique = sum(1 for h in physical_holes if h["kind"] == "slot")

    by_file = [
        {
            "file": pf["file"],
            "unit": pf["unit"],
            "zeroMode": pf["zeroMode"],
            "formatDigits": pf["formatDigits"],
            "plating": pf["plating"],
            "layerSpan": pf["layerSpan"],
            "isViaFile": pf["isViaFile"],
            "recordCount": pf["recordCount"],
            "holeCount": pf["holeCount"],
            "slotCount": pf["slotCount"],
            "formatConfirmed": pf["formatConfirmed"],
            "formatIssues": pf["formatIssues"],
        }
        for pf in parsed_files
    ]

    all_confirmed = len(unconfirmed_files) == 0
    return {
        "ok": all_confirmed and len(conflicts) == 0,
        "readOnly": True,
        "autoDeleteForbidden": True,
        "schemaVersion": EXCELLON_SCHEMA_VERSION,
        "formatConfirmed": all_confirmed,
        "camReviewRequired": (not all_confirmed) or len(conflicts) > 0,
        "totalDrillRecordCount": total_records,
        "uniquePhysicalHoleCount": unique_count,
        "duplicateRecordCount": dup_count,
        "pthPhysicalHoleCount": pth_unique,
        "npthPhysicalHoleCount": npth_unique,
        "viaSubsetPhysicalHoleCount": via_unique,
        "slotCount": slot_unique,
        "byFile": by_file,
        "subsetRelationships": subset_relations,
        "conflicts": conflicts,
        "unconfirmedFiles": unconfirmed_files,
        "notes": [
            "Read-only Excellon analysis: NEVER auto-delete duplicate/subset drill files; verify fab CAM drill pairing rules before manufacturing."
        ],
    }
