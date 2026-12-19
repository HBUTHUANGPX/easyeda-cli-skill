#!/usr/bin/env python3
"""
audit_artifacts.py — Optional Python 3.8+ stdlib-only offline EDA artifact auditor
for EasyEDA Pro / JLCEDA Pro workflows.

Zero third-party packages required.
Subcommands:
  netlist              Semantic audit of EasyEDA JSON (pinInfoMap / pins), Protel2 .net, or canonical JSON
  bom-cpl              Strict BOM + CPL cross-check (UTF-16LE/UTF-8/GB18030, optional --pcb-ref orientation check)
  pcb-audit            Verify Schematic<->PCB pad-net parity and PCB<->CPL position/layer/orientation baseline
  component-integrity  Pre/post Source update check preventing silent Device/Symbol/Footprint/LCSC/net loss
  gerber               Verify Gerber ZIP/dir layers, drills, and board outline dimensions (MM/INCH)
  diff                 Semantic hardware diff across .eprj3 V3 logs (handles |||, multi-DOCHEAD, ATTR join)
  pinmap               Export MCU pin assignments to JSON, C header (board_pins.h), or Markdown
  manifest             Generate deterministic SHA256 release_manifest.json for a release folder
  snapshot-check       Normalize & validate a pcb-geometry-snapshot/1.0 (or legacy pcb_baseline) JSON
  constraints-check    Validate traceable PCB constraints (pcb-constraints/1.0) & detect conflicts/stale refs
  trace-audit          Analyze per-layer copper connectivity, real trace length, detour ratio, vias & branches
  pcb-score            Compute CP3/CP4 hard gates, coverage-separated conservative/verified scores & deductions
  pcb-compare          Compare multiple pcb-score/1.0 reports with strict anti-gaming comparability gates
  routing-strategy     Topology-aware critical-net routing order, lock policy & Buck/Boost hot-loop checks
  return-path-audit    Audit rebuilt filledCopper continuity, narrow bridges, floating islands & layer-change returns
  power-pdn-audit      Compute piecewise DC R=rho*L/(w*t), IR drop, shared-trunk load sums & via/neck bottlenecks
  trace-optimize       Dry-run (or authorized-copy) local trace straightening & redundant via cleanup with rollback
  layout-partition     Netlist functional partitioning (power-downweighted), lock/plug checks & offline SVG
  orientation-opt      Pad-accurate component rotation optimization, flyline crossings & escape-corridor estimate
  assembly-audit       Mating/cable/jumper/tool clearances, silkscreen relocation & robot-board IMU axis audit
  layout-explore       Seeded multi-strategy legal placement explorer (CP3 pre-filter + optional CP4 trial route)
  pcb-review           Read-only unified review (JSON/Markdown/SVG) & anti-gaming revision-to-revision diff
  template-check       Validate reusable circuit templates & isolated-namespace instantiation with review triggers
  spice-report         Optional SPICE op/transient/sweep waveform verifier (never substitutes analytical formulas)
  via-in-pad           DRC-independent SMT via-in-pad drill/ring audit & fab process exemption check (#34)
  sensor-audit         Dual-IMU lever-arm kinematics & magnetometer CRST/material audit (#33)
  decoupling-audit     Multi-supply-pin decoupling capacitor pairing & CP3/CP4 return audit (#32)
  project-audit        Project open-path guard, post-save .eprj3 persistence & reopen stackup check (#35)
"""

from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import io
import json
import math
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from pcb_eval import (  # noqa: E402
    analyze_cp4_blockage_feedback,
    analyze_decoupling_pairing,
    analyze_differential_pairs,
    analyze_layout_partitions,
    analyze_power_pdn,
    analyze_return_path,
    analyze_signal_chains,
    analyze_spice_simulation,
    analyze_traces,
    apply_trace_optimizations,
    audit_excellon_files,
    audit_mechanical_assembly,
    audit_project_persistence,
    audit_sensor_layout,
    audit_via_in_pad,
    build_routing_strategy,
    classify_pcb_nets,
    co_optimize_from_cp4_feedback,
    compare_pcb_candidates,
    compare_pcb_revisions,
    compare_sensor_revisions,
    explore_layout_candidates,
    format_compare_text,
    format_score_text,
    generate_pcb_review,
    instantiate_template,
    load_constraints,
    load_pcb_snapshot,
    optimize_orientations,
    plan_trace_optimizations,
    score_pcb,
    validate_constraints,
    validate_open_project_path,
    validate_snapshot,
    validate_template,
    verify_reopen_consistency,
)

MAX_ZIP_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB safety cap against zip bombs

# ----------------------------------------------------------------- helpers ---


def emit(payload: Dict[str, Any], as_text: bool, text_lines: Optional[List[str]] = None) -> int:
    if as_text:
        if text_lines:
            print("\n".join(text_lines))
        else:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0 if payload.get("ok") else 1


def read_text_auto(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def read_eda_table(path: Path) -> Tuple[List[str], List[Tuple[int, Dict[str, str]]]]:
    """
    Read EasyEDA Pro BOM/CPL CSV/TSV (UTF-16LE + TAB, UTF-8-SIG, GB18030, multiline quoted cells).
    Returns (headers, [(1_based_start_row_num, row_dict), ...]).
    """
    text = read_text_auto(path)
    first_non_empty = next((ln for ln in text.splitlines() if ln.strip()), "")
    if not first_non_empty:
        return [], []
    counts = {d: first_non_empty.count(d) for d in ("\t", ",", ";")}
    delim = max(counts, key=counts.get)
    if counts[delim] == 0:
        delim = ","

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    headers: List[str] = []
    rows: List[Tuple[int, Dict[str, str]]] = []
    prev_line_num = 0
    for rec in reader:
        start_row = prev_line_num + 1
        prev_line_num = reader.line_num
        if not any(cell.strip() for cell in rec):
            continue
        if not headers:
            headers = [h.strip() for h in rec]
            continue
        clean: Dict[str, str] = {}
        for i, h in enumerate(headers):
            if not h:
                continue
            clean[h] = rec[i].strip() if i < len(rec) else ""
        if any(clean.values()):
            rows.append((start_row, clean))
    return headers, rows


def pick_col(headers: Sequence[str], patterns: Sequence[str]) -> Optional[str]:
    norm = [(h, re.sub(r"[\s_\-()（）]+", "", h).lower()) for h in headers]
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for orig, low in norm:
            if rx.search(orig) or rx.search(low):
                return orig
    return None


def _parse_strict_float(s: str) -> Optional[float]:
    if not s or "_" in s:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


def _header_length_factor(header_name: str) -> float:
    h = (header_name or "").strip().lower()
    if not h:
        return 1.0
    # Check explicit mm / millimeter FIRST so "millimeter" never matches "mil" and "in mm" never matches "in"!
    if re.search(r"(?:^|[\s_\-(\[（/])(mm|millimeters?|millimetres?)(?:$|[\s_\-)\]）/])", h):
        return 1.0
    if re.search(r"(?:^|[\s_\-(\[（/])mils?(?:$|[\s_\-)\]）/])", h):
        return 0.0254
    if re.search(r"(?:[\(\[_（/-]\s*(?:in|inch|inches)\s*[\)\]）]?$|\binch(?:es)?\b)", h):
        return 25.4
    return 1.0


def parse_length_mm(raw: Any, header_name: str = "") -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    factor: Optional[float] = None
    if re.search(r"(millimeters?|millimetres?)$", s):
        factor = 1.0
        s = re.sub(r"(millimeters?|millimetres?)$", "", s).strip()
    elif s.endswith("mils"):
        factor = 0.0254
        s = s[:-4].strip()
    elif s.endswith("mil"):
        factor = 0.0254
        s = s[:-3].strip()
    elif s.endswith("mm"):
        factor = 1.0
        s = s[:-2].strip()
    elif s.endswith("inches"):
        factor = 25.4
        s = s[:-6].strip()
    elif s.endswith("inch"):
        factor = 25.4
        s = s[:-4].strip()
    elif s.endswith("in"):
        factor = 25.4
        s = s[:-2].strip()
    else:
        factor = _header_length_factor(header_name)

    val = _parse_strict_float(s)
    if val is None:
        return None
    return val * factor


def parse_rotation_deg(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    s = re.sub(r"(°|deg|degrees?)$", "", s).strip()
    return _parse_strict_float(s)


def normalize_layer(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("t", "top", "toplayer", "top layer", "顶层", "正面", "f.cu", "1"):
        return "top"
    if s in ("b", "bot", "bottom", "bottomlayer", "bottom layer", "底层", "背面", "b.cu", "2"):
        return "bottom"
    return s or "unknown"


def split_designators(raw: str) -> List[str]:
    return [tok.strip() for tok in re.split(r"[,，;\s]+", raw.strip()) if tok.strip()]


def natural_pin_sort_key(pin: str) -> Tuple[int, int, str]:
    p = str(pin if pin is not None else "").strip()
    if p.isdigit():
        return (0, int(p), "")
    m = re.match(r"^([A-Za-z]+)(\d+)$", p)
    if m:
        return (1, int(m.group(2)), m.group(1).upper())
    return (2, 0, p.upper())


def _non_empty_str(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return ""
    return str(val).strip()


# --------------------------------------------------------------- netlists ---

POWER_NET_RX = re.compile(
    r"^(\+?\d+(\.\d+)?V\d*|VCC|VDD|VBUS|VIN|VBAT|VOUT|VREF|AVDD|DVDD|V3V3|3V3|5V|12V|24V|SYS_\d+V).*$",
    re.IGNORECASE,
)
GND_NET_RX = re.compile(r"^(GND|AGND|DGND|PGND|SGND|VSS|AVSS|DVSS|EARTH|PE|0V)(_.*)?$", re.IGNORECASE)
AUTO_NET_RX = re.compile(r"^(\$?\d*N\d+|Net-\(.*\)|UNCONNECTED.*)$", re.IGNORECASE)
UNCONNECTED_NET_VALUES = {"", "nc", "n/c", "no_connect", "noconnect", "unconnected"}
COMPLEMENT_SUFFIXES = [
    ("_DP", "_DM"), ("_P", "_N"), ("_POS", "_NEG"), ("_H", "_L"), ("_HI", "_LO"),
    ("+", "-"), ("_TX", "_RX"), ("TXD", "RXD"), ("_IN", "_OUT"), ("_SDA", "_SCL"),
    ("SDA", "SCL"), ("MISO", "MOSI"), ("_MISO", "_MOSI"), ("_CLK", "_DAT"),
    ("_CS", "_CLK"), ("_A", "_B"),
]
KNOWN_PIN_KEYS = {"number", "pin", "pinNumber", "name", "pinName", "net", "netName"}


def _normalize_indexed(name: str) -> str:
    return re.sub(r"\d+", "#", name.upper())


def _is_complementary_pair(a: str, b: str) -> bool:
    ua, ub = a.upper(), b.upper()
    if _normalize_indexed(ua) == _normalize_indexed(ub):
        return True
    for s1, s2 in COMPLEMENT_SUFFIXES:
        if (ua.endswith(s1) and ub.endswith(s2) and ua[: -len(s1)] == ub[: -len(s2)]) or (
            ua.endswith(s2) and ub.endswith(s1) and ua[: -len(s2)] == ub[: -len(s1)]
        ):
            return True
    return False


def _is_unconnected_net(net_name: Optional[str]) -> bool:
    if net_name is None:
        return True
    return str(net_name).strip().lower() in UNCONNECTED_NET_VALUES


def _extract_pin_str(obj: Dict[str, Any], keys: Sequence[str], fallback: Any = "") -> str:
    for k in keys:
        if k in obj and obj[k] is not None and not isinstance(obj[k], (bool, dict, list)):
            s = str(obj[k]).strip()
            if s != "":
                return s
    if fallback is not None and not isinstance(fallback, (bool, dict, list)):
        return str(fallback).strip()
    return ""


def _validate_net_scalar(raw: Any) -> Tuple[bool, str]:
    if raw is None:
        return True, ""
    if not isinstance(raw, str):
        return False, ""
    return True, raw.strip()


def parse_netlist(path: Path) -> Dict[str, Any]:
    """
    Parse EasyEDA Pro JSON (native components.*.pinInfoMap AND components.*.pins),
    Protel2 .net, or canonical JSON into:
      {
        format, components, nets,
        parsedPinCount, connectedPinCount, unconnectedPinCount,
        skippedComponentCount, skippedEntryCount, parseErrors
      }
    """
    text = read_text_auto(path).strip()
    components: Dict[str, Dict[str, Any]] = {}
    nets: Dict[str, List[Dict[str, str]]] = {}
    parsed_pins = 0
    connected_pins = 0
    unconnected_pins = 0
    skipped_components = 0
    skipped_entries = 0
    parse_errors: List[str] = []

    if not text:
        raise ValueError(f"Empty netlist file: {path}")

    # Guard against JSON arrays (starts with '[') accidentally falling into Protel2 parser
    if text.startswith("["):
        try:
            json.loads(text)
            raise ValueError(f"Unsupported JSON array root in netlist {path} (expected JSON object)")
        except json.JSONDecodeError:
            pass  # Not JSON — proceed to Protel2 bracketed parser

    if text.startswith("{"):
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError(f"Netlist JSON root must be an object in {path}")

        # Format A: Canonical JSON {components, nets}
        if "nets" in data:
            if not isinstance(data["nets"], dict):
                raise ValueError(f"Canonical netlist field 'nets' must be an object in {path}")
            fmt = "canonical-json"
            raw_comps = data.get("components")
            if isinstance(raw_comps, dict):
                for des, info in raw_comps.items():
                    components[str(des)] = info if isinstance(info, dict) else {"value": str(info)}
            elif isinstance(raw_comps, list):
                for idx, c in enumerate(raw_comps):
                    if isinstance(c, dict) and _non_empty_str(c.get("designator")):
                        components[_non_empty_str(c["designator"])] = c
                    else:
                        skipped_components += 1
                        parse_errors.append(f"Canonical component entry #{idx} missing designator")
            elif raw_comps is not None:
                skipped_components += 1
                parse_errors.append("Canonical components field has unsupported type")

            for net_name, pins in data["nets"].items():
                if not isinstance(pins, list):
                    skipped_entries += 1
                    parse_errors.append(f"Canonical net '{net_name}' pin list is not an array")
                    continue
                if len(pins) == 0:
                    skipped_entries += 1
                    parse_errors.append(f"Canonical net '{net_name}' has empty pin array")
                    continue
                entries: List[Dict[str, str]] = []
                for p in pins:
                    if isinstance(p, dict):
                        des = _extract_pin_str(p, ("designator", "component"))
                        pin = _extract_pin_str(p, ("pin", "pinNumber", "number"))
                        pname = _extract_pin_str(p, ("pinName", "name"))
                        if not des or not pin:
                            skipped_entries += 1
                            parse_errors.append(f"Canonical net '{net_name}' has malformed pin entry: {p}")
                            continue
                        entries.append({"designator": des, "pin": pin, "pinName": pname})
                        components.setdefault(des, {"designator": des})
                        parsed_pins += 1
                        if _is_unconnected_net(net_name):
                            unconnected_pins += 1
                        else:
                            connected_pins += 1
                    elif isinstance(p, str) and "-" in p:
                        des, pin = p.rsplit("-", 1)
                        des, pin = des.strip(), pin.strip()
                        if not des or not pin:
                            skipped_entries += 1
                            parse_errors.append(f"Canonical net '{net_name}' has malformed pin token '{p}'")
                            continue
                        entries.append({"designator": des, "pin": pin, "pinName": ""})
                        components.setdefault(des, {"designator": des})
                        parsed_pins += 1
                        if _is_unconnected_net(net_name):
                            unconnected_pins += 1
                        else:
                            connected_pins += 1
                    else:
                        skipped_entries += 1
                        parse_errors.append(f"Canonical net '{net_name}' has unrecognized entry: {p}")
                if entries and not _is_unconnected_net(net_name):
                    nets.setdefault(str(net_name).strip(), []).extend(entries)

            return {
                "format": fmt,
                "components": components,
                "nets": nets,
                "parsedPinCount": parsed_pins,
                "connectedPinCount": connected_pins,
                "unconnectedPinCount": unconnected_pins,
                "skippedComponentCount": skipped_components,
                "skippedEntryCount": skipped_entries,
                "parseErrors": parse_errors,
            }

        # Format B: EasyEDA Pro JLCEDA / EasyEDA JSON (components.*.pinInfoMap AND/OR components.*.pins)
        raw_comps = data.get("components")
        if raw_comps is not None:
            if not isinstance(raw_comps, (dict, list)):
                raise ValueError(f"Unsupported 'components' container type in {path}")
            fmt = "easyeda-json"
            items = list(raw_comps.items()) if isinstance(raw_comps, dict) else list(enumerate(raw_comps))

            for comp_key, c in items:
                if not isinstance(c, dict):
                    skipped_components += 1
                    parse_errors.append(f"Component '{comp_key}' is not an object")
                    continue
                props = c.get("props") if isinstance(c.get("props"), dict) else (
                    c.get("properties") if isinstance(c.get("properties"), dict) else c
                )
                des = _extract_pin_str(props, ("Designator", "designator", "name"), c.get("designator"))
                if not des:
                    skipped_components += 1
                    parse_errors.append(f"Component '{comp_key}' missing Designator")
                    continue
                components[des] = {
                    "designator": des,
                    "value": _extract_pin_str(props, ("Value", "Name", "value")),
                    "footprint": _extract_pin_str(props, ("Footprint", "footprint")),
                    "lcsc": _extract_pin_str(props, ("Supplier Part", "LCSC", "lcsc")),
                    "device": _extract_pin_str(props, ("Device", "device")),
                    "symbol": _extract_pin_str(props, ("Symbol", "symbol")),
                }

                pin_info = c.get("pinInfoMap")
                pins_val = c.get("pins")
                has_pin_info = "pinInfoMap" in c and pin_info is not None
                has_pins = "pins" in c and pins_val is not None

                if not has_pin_info and not has_pins:
                    skipped_entries += 1
                    parse_errors.append(f"Component '{des}' has neither 'pinInfoMap' nor 'pins'")
                    continue

                # If pinInfoMap is empty ({} / []) and pins is non-empty, fall back to pins!
                src_name = "pinInfoMap"
                pin_container: Any = pin_info
                if has_pin_info:
                    if isinstance(pin_info, (dict, list)) and len(pin_info) == 0 and has_pins and isinstance(pins_val, (dict, list)) and len(pins_val) > 0:
                        src_name, pin_container = "pins", pins_val
                else:
                    src_name, pin_container = "pins", pins_val

                if isinstance(pin_container, dict):
                    for pin_key, pin_val in pin_container.items():
                        if isinstance(pin_val, dict):
                            if not any(k in pin_val for k in KNOWN_PIN_KEYS):
                                skipped_entries += 1
                                parse_errors.append(f"Component '{des}' {src_name}['{pin_key}'] has unrecognized object keys: {sorted(pin_val.keys())}")
                                continue
                            pin_num = _extract_pin_str(pin_val, ("number", "pin", "pinNumber"), pin_key)
                            pname = _extract_pin_str(pin_val, ("name", "pinName"))
                            net_raw = pin_val["net"] if "net" in pin_val else pin_val.get("netName")
                            net_ok, net_name = _validate_net_scalar(net_raw)
                            if not net_ok:
                                skipped_entries += 1
                                parse_errors.append(f"Component '{des}' {src_name}['{pin_key}'] has non-scalar net: {type(net_raw).__name__}")
                                continue
                            if not net_name and "netName" in pin_val:
                                nn_ok, nn_val = _validate_net_scalar(pin_val.get("netName"))
                                if not nn_ok:
                                    skipped_entries += 1
                                    parse_errors.append(f"Component '{des}' {src_name}['{pin_key}'] has non-scalar netName")
                                    continue
                                net_name = nn_val
                        elif pin_val is None or isinstance(pin_val, str):
                            pin_num = str(pin_key).strip()
                            pname = ""
                            net_name = "" if pin_val is None else pin_val.strip()
                        else:
                            skipped_entries += 1
                            parse_errors.append(f"Component '{des}' {src_name}['{pin_key}'] has unsupported type: {type(pin_val).__name__}")
                            continue
                        if not pin_num:
                            skipped_entries += 1
                            parse_errors.append(f"Component '{des}' {src_name} entry missing pin number")
                            continue
                        parsed_pins += 1
                        if _is_unconnected_net(net_name):
                            unconnected_pins += 1
                        else:
                            connected_pins += 1
                            nets.setdefault(net_name, []).append(
                                {"designator": des, "pin": pin_num, "pinName": pname}
                            )
                elif isinstance(pin_container, list):
                    for pidx, p in enumerate(pin_container):
                        if not isinstance(p, dict):
                            skipped_entries += 1
                            parse_errors.append(f"Component '{des}' {src_name}[{pidx}] is not an object")
                            continue
                        if not any(k in p for k in KNOWN_PIN_KEYS):
                            skipped_entries += 1
                            parse_errors.append(f"Component '{des}' {src_name}[{pidx}] has unrecognized keys")
                            continue
                        pin_num = _extract_pin_str(p, ("number", "pin", "pinNumber"))
                        pname = _extract_pin_str(p, ("name", "pinName"))
                        net_raw = p["net"] if "net" in p else p.get("netName")
                        net_ok, net_name = _validate_net_scalar(net_raw)
                        if not net_ok:
                            skipped_entries += 1
                            parse_errors.append(f"Component '{des}' {src_name}[{pidx}] has non-scalar net")
                            continue
                        if not net_name and "netName" in p:
                            nn_ok, nn_val = _validate_net_scalar(p.get("netName"))
                            if not nn_ok:
                                skipped_entries += 1
                                parse_errors.append(f"Component '{des}' {src_name}[{pidx}] has non-scalar netName")
                                continue
                            net_name = nn_val
                        if not pin_num:
                            skipped_entries += 1
                            parse_errors.append(f"Component '{des}' {src_name}[{pidx}] missing pin number")
                            continue
                        parsed_pins += 1
                        if _is_unconnected_net(net_name):
                            unconnected_pins += 1
                        else:
                            connected_pins += 1
                            nets.setdefault(net_name, []).append(
                                {"designator": des, "pin": pin_num, "pinName": pname}
                            )
                else:
                    skipped_entries += 1
                    parse_errors.append(f"Component '{des}' field '{src_name}' must be an object or array")

            return {
                "format": fmt,
                "components": components,
                "nets": nets,
                "parsedPinCount": parsed_pins,
                "connectedPinCount": connected_pins,
                "unconnectedPinCount": unconnected_pins,
                "skippedComponentCount": skipped_components,
                "skippedEntryCount": skipped_entries,
                "parseErrors": parse_errors,
            }

        raise ValueError(f"Unsupported JSON netlist structure in {path} (expected 'components' or 'nets')")

    # Format C: Protel2 / Altium bracketed netlist ([comp] ... (net ...))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    i = 0
    while i < len(lines):
        if lines[i] == "[":
            block: List[str] = []
            i += 1
            while i < len(lines) and lines[i] != "]":
                block.append(lines[i])
                i += 1
            if i >= len(lines) or lines[i] != "]":
                skipped_components += 1
                parse_errors.append("Unclosed Protel2 component block '[' at EOF")
                break
            if block:
                des = block[0]
                components[des] = {
                    "designator": des,
                    "footprint": block[1] if len(block) > 1 else "",
                    "value": block[2] if len(block) > 2 else "",
                }
            else:
                skipped_components += 1
                parse_errors.append("Empty Protel2 component block '[]'")
        elif lines[i] == "(":
            block = []
            i += 1
            while i < len(lines) and lines[i] != ")":
                block.append(lines[i])
                i += 1
            if i >= len(lines) or lines[i] != ")":
                skipped_entries += 1
                parse_errors.append("Unclosed Protel2 net block '(' at EOF")
                break
            if block:
                net_name = block[0].strip()
                for entry in block[1:]:
                    tok = entry.split()[0]
                    if "-" in tok:
                        des, pin = tok.rsplit("-", 1)
                        des, pin = des.strip(), pin.strip()
                        if not des or not pin:
                            skipped_entries += 1
                            parse_errors.append(f"Protel2 net '{net_name}' has incomplete pin token '{tok}'")
                            continue
                        parsed_pins += 1
                        if _is_unconnected_net(net_name):
                            unconnected_pins += 1
                        else:
                            connected_pins += 1
                            nets.setdefault(net_name, []).append({"designator": des, "pin": pin, "pinName": ""})
                    else:
                        skipped_entries += 1
                        parse_errors.append(f"Protel2 net '{net_name}' has malformed entry '{entry}'")
            else:
                skipped_entries += 1
                parse_errors.append("Empty Protel2 net block '()'")
        i += 1

    if components or nets or parse_errors:
        return {
            "format": "protel2",
            "components": components,
            "nets": nets,
            "parsedPinCount": parsed_pins,
            "connectedPinCount": connected_pins,
            "unconnectedPinCount": unconnected_pins,
            "skippedComponentCount": skipped_components,
            "skippedEntryCount": skipped_entries,
            "parseErrors": parse_errors,
        }
    raise ValueError(f"Unrecognized netlist format in {path}")


def cmd_netlist(args: argparse.Namespace) -> int:
    parsed = parse_netlist(Path(args.file))
    nets: Dict[str, List[Dict[str, str]]] = parsed["nets"]
    fails: List[Dict[str, Any]] = []
    warns: List[Dict[str, Any]] = []
    exempted_mech = False

    if parsed["skippedComponentCount"] > 0 or parsed["skippedEntryCount"] > 0 or parsed["parseErrors"]:
        fails.append(
            {
                "code": "PARTIAL_PARSE_FAILURE",
                "skippedComponentCount": parsed["skippedComponentCount"],
                "skippedEntryCount": parsed["skippedEntryCount"],
                "details": parsed["parseErrors"][:20],
            }
        )

    if len(parsed["components"]) == 0 and len(nets) == 0:
        if args.allow_mechanical_only:
            exempted_mech = True
            warns.append({"code": "EMPTY_NETLIST_EXEMPTED", "message": "Empty netlist exempted via --allow-mechanical-only"})
        else:
            fails.append({"code": "EMPTY_NETLIST", "message": "Netlist contains 0 components and 0 nets"})
    elif len(parsed["components"]) > 0 and len(nets) == 0:
        if args.allow_mechanical_only:
            exempted_mech = True
            warns.append(
                {
                    "code": "ZERO_VALID_NETS_EXEMPTED",
                    "message": "Design has components but 0 nets; exempted via --allow-mechanical-only",
                }
            )
        else:
            fails.append(
                {
                    "code": "ZERO_VALID_NETS",
                    "message": (
                        f"Parsed {len(parsed['components'])} component(s) but 0 valid nets "
                        "(check netlist schema/pinInfoMap or pass --allow-mechanical-only for pure mechanical boards)"
                    ),
                }
            )

    named_nets: List[str] = []
    for net_name, pins in sorted(nets.items()):
        if not AUTO_NET_RX.match(net_name):
            named_nets.append(net_name)

        if len(pins) == 1:
            des = pins[0]["designator"]
            if SINGLE_PIN_EXEMPT_REF_RX.match(des):
                continue
            if AUTO_NET_RX.match(net_name):
                warns.append({"code": "SINGLE_PIN_AUTO_NET", "net": net_name, "pin": pins[0]})
            else:
                fails.append({"code": "SINGLE_PIN_NAMED_NET", "net": net_name, "pin": pins[0]})

        if POWER_NET_RX.match(net_name) and GND_NET_RX.match(net_name):
            fails.append({"code": "POWER_GND_SHORT_NAME", "net": net_name})

    for idx, a in enumerate(named_nets):
        for b in named_nets[idx + 1 :]:
            if a.upper() == b.upper():
                fails.append({"code": "CASE_ONLY_NET_COLLISION", "nets": [a, b]})
                continue
            if abs(len(a) - len(b)) > 2 or min(len(a), len(b)) < 4:
                continue
            if _is_complementary_pair(a, b):
                continue
            ratio = difflib.SequenceMatcher(None, a.upper(), b.upper()).ratio()
            if ratio >= 0.85:
                warns.append({"code": "POSSIBLE_NET_TYPO", "nets": [a, b], "similarity": round(ratio, 3)})

    ok = len(fails) == 0
    payload = {
        "ok": ok,
        "command": "netlist",
        "format": parsed["format"],
        "componentCount": len(parsed["components"]),
        "netCount": len(nets),
        "parsedPinCount": parsed["parsedPinCount"],
        "connectedPinCount": parsed["connectedPinCount"],
        "unconnectedPinCount": parsed["unconnectedPinCount"],
        "skippedComponentCount": parsed["skippedComponentCount"],
        "skippedEntryCount": parsed["skippedEntryCount"],
        "exemptedMechanicalOnly": exempted_mech,
        "failCount": len(fails),
        "warnCount": len(warns),
        "fails": fails,
        "warnings": warns,
    }
    text_lines = [
        f"Netlist Audit ({parsed['format']}): {'PASS' if ok else 'FAIL'}",
        (
            f"  Components: {len(parsed['components'])}, Nets: {len(nets)}, "
            f"ParsedPins: {parsed['parsedPinCount']} (connected={parsed['connectedPinCount']}, "
            f"unconnected={parsed['unconnectedPinCount']}), "
            f"Skipped: comp={parsed['skippedComponentCount']}/entry={parsed['skippedEntryCount']}"
        ),
        f"  Fails: {len(fails)}, Warnings: {len(warns)}",
    ]
    for f in fails:
        text_lines.append(f"  [FAIL] {f}")
    for w in warns:
        text_lines.append(f"  [WARN] {w}")
    return emit(payload, args.text, text_lines)


# --------------------------------------------------------------- gerber -----

LAYER_RULES: List[Tuple[str, List[str], List[str]]] = [
    ("top_copper", [r"\.gtl$", r"toplayer", r"f[_.-]?cu"], [r"copper,l1,top"]),
    ("bottom_copper", [r"\.gbl$", r"bottomlayer", r"b[_.-]?cu"], [r"copper,l\d+,bot"]),
    ("top_mask", [r"\.gts$", r"topsoldermask", r"f[_.-]?mask"], [r"soldermask,top"]),
    ("bottom_mask", [r"\.gbs$", r"bottomsoldermask", r"b[_.-]?mask"], [r"soldermask,bot"]),
    ("top_silk", [r"\.gto$", r"topsilkscreen", r"f[_.-]?silks"], [r"legend,top"]),
    ("bottom_silk", [r"\.gbo$", r"bottomsilkscreen", r"b[_.-]?silks"], [r"legend,bot"]),
    ("top_paste", [r"\.gtp$", r"toppastemask", r"f[_.-]?paste"], [r"paste,top"]),
    ("bottom_paste", [r"\.gbp$", r"bottompastemask", r"b[_.-]?paste"], [r"paste,bot"]),
    ("outline", [r"\.(gko|gm1)$", r"boardoutline", r"edge[_.-]?cuts"], [r"profile"]),
    ("drill", [r"\.(drl|xln|txt)$", r"drill_"], [r"(plated|nonplated).*drill"]),
]


def _classify_gerber_member(name: str, head_text: str) -> Optional[str]:
    low = name.lower()
    m_in = re.search(r"(\.g([1-9]\d*)$|innerlayer([1-9]\d*)|in([1-9]\d*)[_.-]?cu)", low)
    if m_in:
        idx = m_in.group(2) or m_in.group(3) or m_in.group(4)
        return f"inner_copper_{idx}"
    ff_match = re.search(r"%TF\.FileFunction,([^*]+)\*%", head_text, re.IGNORECASE)
    ff = ff_match.group(1).lower() if ff_match else ""
    if ff:
        m_ff_in = re.search(r"copper,l(\d+),inr", ff)
        if m_ff_in:
            return f"inner_copper_{int(m_ff_in.group(1)) - 1}"
    for key, name_pats, ff_pats in LAYER_RULES:
        if any(re.search(p, low) for p in name_pats):
            if key == "drill" and low.endswith(".txt"):
                has_excellon_hdr = ("M48" in head_text) or bool(re.search(r"(?m)^\s*T\d+C[0-9.]", head_text))
                if not has_excellon_hdr:
                    continue
            return key
        if ff and any(re.search(p, ff) for p in ff_pats):
            return key
    return None


def _parse_gerber_bbox_mm(text: str) -> Optional[Dict[str, float]]:
    unit_scale = 1.0
    if re.search(r"%MOIN\*%", text):
        unit_scale = 25.4
    elif re.search(r"%MOMM\*%", text):
        unit_scale = 1.0

    fs = re.search(r"%FS([LT])([AI])X(\d)(\d)Y(\d)(\d)\*%", text)
    zero_mode = fs.group(1) if fs else "L"
    xi, xd = (int(fs.group(3)), int(fs.group(4))) if fs else (4, 5)
    yi, yd = (int(fs.group(5)), int(fs.group(6))) if fs else (4, 5)

    def decode(raw: str, int_d: int, dec_d: int) -> float:
        sign = -1.0 if raw.startswith("-") else 1.0
        digits = raw.lstrip("+-")
        if zero_mode == "T":
            digits = digits.ljust(int_d + dec_d, "0")
        return sign * (int(digits) / (10**dec_d)) * unit_scale

    xs: List[float] = []
    ys: List[float] = []
    cur_x: Optional[float] = None
    cur_y: Optional[float] = None

    for stmt in text.split("*"):
        s = stmt.strip()
        if not s or s.startswith("%") or s.startswith("G04"):
            continue
        mx = re.search(r"X([+-]?\d+)", s)
        my = re.search(r"Y([+-]?\d+)", s)
        md = re.search(r"D0([123])", s)
        if mx:
            cur_x = decode(mx.group(1), xi, xd)
        if my:
            cur_y = decode(my.group(1), yi, yd)
        if (mx or my) and (md is None or md.group(1) in ("1", "2", "3")):
            if cur_x is not None:
                xs.append(cur_x)
            if cur_y is not None:
                ys.append(cur_y)

    if not xs or not ys:
        return None
    return {
        "xminMm": round(min(xs), 3),
        "yminMm": round(min(ys), 3),
        "xmaxMm": round(max(xs), 3),
        "ymaxMm": round(max(ys), 3),
        "widthMm": round(max(xs) - min(xs), 3),
        "heightMm": round(max(ys) - min(ys), 3),
    }


def _inspect_gerber(path: Path, layers: int, smt: bool) -> Dict[str, Any]:
    members: Dict[str, Tuple[int, str]] = {}
    if path.is_file() and path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm_name = info.filename.replace("\\", "/")
                if norm_name.startswith("/") or ".." in Path(norm_name).parts:
                    continue
                if info.file_size > MAX_ZIP_MEMBER_BYTES:
                    raise ValueError(f"ZIP member exceeds 64 MiB safety limit: {norm_name}")
                raw = zf.read(info)
                members[norm_name] = (len(raw), raw.decode("utf-8", errors="replace"))
    elif path.is_dir():
        for p in sorted(path.rglob("*")):
            if p.is_file():
                rel = p.relative_to(path).as_posix()
                raw = p.read_bytes()
                members[rel] = (len(raw), raw.decode("utf-8", errors="replace"))
    else:
        raise ValueError(f"Gerber target must be a .zip file or directory: {path}")

    found: Dict[str, List[str]] = {}
    empty_files: List[str] = []
    outline_bbox: Optional[Dict[str, float]] = None
    drill_hits = 0
    drill_files_raw: List[Tuple[str, str]] = []

    for name, (sz, content) in members.items():
        if sz == 0:
            empty_files.append(name)
        cls = _classify_gerber_member(name, content[:2048])
        if cls:
            found.setdefault(cls, []).append(name)
            if cls == "outline" and outline_bbox is None:
                outline_bbox = _parse_gerber_bbox_mm(content)
            if cls == "drill":
                drill_hits += len(re.findall(r"(?m)^X[+-]?[\d.]+Y[+-]?[\d.]+", content))
                drill_files_raw.append((name, content))

    drill_audit = audit_excellon_files(drill_files_raw) if drill_files_raw else None

    required = ["top_copper", "bottom_copper", "top_mask", "bottom_mask", "outline", "drill"]
    for idx in range(1, max(0, layers - 2) + 1):
        required.append(f"inner_copper_{idx}")

    fails: List[str] = []
    warns: List[str] = []
    for req in required:
        if req not in found:
            fails.append(f"Missing required Gerber layer: {req}")

    if smt:
        if "top_paste" not in found and "bottom_paste" not in found:
            fails.append("Missing both top_paste and bottom_paste layers under --smt")
        elif "top_paste" not in found or "bottom_paste" not in found:
            warns.append("Only one paste-mask layer present (OK for single-sided SMT; verify if double-sided)")
    else:
        if "top_paste" not in found and "bottom_paste" not in found:
            warns.append("No paste-mask layers (GTP/GBP) present (OK for bare PCB; needed for SMT stencil)")

    if "top_silk" not in found and "bottom_silk" not in found:
        warns.append("No silkscreen layers (GTO/GBO) found")
    if empty_files:
        fails.append(f"Empty files in Gerber bundle: {empty_files}")
    if "drill" in found and drill_hits == 0 and (drill_audit is None or drill_audit["totalDrillRecordCount"] == 0):
        warns.append("Drill file present but 0 X/Y drill hits parsed (verify Excellon format)")
    if drill_audit is not None:
        for cf in drill_audit.get("conflicts") or []:
            warns.append(f"[DRILL CONFLICT] {cf['message']}")
        for uf in drill_audit.get("unconfirmedFiles") or []:
            warns.append(
                f"[CAM REVIEW REQUIRED] Drill file '{uf['file']}' format unconfirmed: {'; '.join(uf['issues'])}"
            )
    if outline_bbox is None:
        warns.append("Could not parse board outline bounding box from outline layer")
    else:
        if outline_bbox["widthMm"] > 100.0 or outline_bbox["heightMm"] > 100.0:
            warns.append(
                f"Board size {outline_bbox['widthMm']}x{outline_bbox['heightMm']} mm exceeds typical 100x100 mm "
                "promotional tier threshold (confirm live pricing on JLCPCB / 嘉立创下单助手)"
            )

    drill_record_cnt = drill_audit["totalDrillRecordCount"] if (drill_audit and drill_audit["totalDrillRecordCount"] > 0) else drill_hits
    unique_hole_cnt = drill_audit["uniquePhysicalHoleCount"] if (drill_audit and drill_audit["formatConfirmed"]) else None
    dup_record_cnt = drill_audit["duplicateRecordCount"] if (drill_audit and drill_audit["formatConfirmed"]) else None

    return {
        "ok": len(fails) == 0,
        "readOnly": True,
        "autoDeleteForbidden": True,
        "command": "gerber",
        "expectedLayers": layers,
        "smt": smt,
        "memberCount": len(members),
        "detectedLayers": found,
        "drillHits": drill_record_cnt,
        "drillRecordCount": drill_record_cnt,
        "uniquePhysicalHoleCount": unique_hole_cnt,
        "duplicateRecordCount": dup_record_cnt,
        "drillAudit": drill_audit,
        "outlineBBox": outline_bbox,
        "fails": fails,
        "warnings": warns,
    }


def cmd_gerber(args: argparse.Namespace) -> int:
    res = _inspect_gerber(Path(args.path), args.layers, args.smt)
    da = res.get("drillAudit")
    if da and da.get("formatConfirmed"):
        drill_summary = (
            f"{da['totalDrillRecordCount']} records "
            f"(unique physical holes={da['uniquePhysicalHoleCount']}, duplicates={da['duplicateRecordCount']}, "
            f"PTH={da['pthPhysicalHoleCount']}, NPTH={da['npthPhysicalHoleCount']}, slots={da['slotCount']})"
        )
    elif da:
        drill_summary = f"{res['drillRecordCount']} raw records (format UNCONFIRMED — CAM review required)"
    else:
        drill_summary = str(res["drillHits"])
    text_lines = [
        f"Gerber Audit ({args.layers}-layer, smt={args.smt}): {'PASS' if res['ok'] else 'FAIL'}",
        f"  Members: {res['memberCount']}, Layers: {sorted(res['detectedLayers'].keys())}, Drills: {drill_summary}",
    ]
    if da:
        for sr in da.get("subsetRelationships") or []:
            text_lines.append(
                f"  [SUBSET] {sr['subsetFile']} <= {sr['supersetFile']} "
                f"({sr['matchedPhysicalHoles']}/{sr['subsetTotalPhysicalHoles']} holes)"
            )
    if res["outlineBBox"]:
        b = res["outlineBBox"]
        text_lines.append(
            f"  Outline: {b['widthMm']} x {b['heightMm']} mm (bbox {b['xminMm']}..{b['xmaxMm']}, {b['yminMm']}..{b['ymaxMm']})"
        )
    for f in res["fails"]:
        text_lines.append(f"  [FAIL] {f}")
    for w in res["warnings"]:
        text_lines.append(f"  [WARN] {w}")
    return emit(res, args.text, text_lines)


# ---------------------------------------------- PCB baseline & CPL helpers ---

MECH_REF_RX = re.compile(
    r"^(?:(?:H|MH|FID|TP|NT)(?:\d+|[_-][A-Za-z0-9_.-]+)|(?:LOGO|QR|SHIELD|MOUNT)(?:\d*|[_-][A-Za-z0-9_.-]+))$",
    re.IGNORECASE,
)
SINGLE_PIN_EXEMPT_REF_RX = re.compile(r"^(?:TP|MH|H|FID|NT)(?:\d+|[_-][A-Za-z0-9_.-]+)$", re.IGNORECASE)
DNP_VAL_RX = re.compile(r"^(DNP|DNI|NC|NM|NO[\s_-]?POP|不贴|空贴)$", re.IGNORECASE)
LCSC_RX = re.compile(r"^C\d{4,}$", re.IGNORECASE)
ROTATION_WATCH_FP_RX = re.compile(
    r"(QFN|DFN|BGA|SOT-?23|SOT-?223|SOT-?89|SOD|SMA|SMB|SMC|LED|QFP|LQFP|TQFP|TSSOP|SSOP|SOIC|SOP|USB|TYPE-?C|ELEC|TANT)",
    re.IGNORECASE,
)
SYMMETRIC_PASSIVE_REF_RX = re.compile(r"^(R|C|L|FB|F)\d+$", re.IGNORECASE)
SYMMETRIC_PASSIVE_FP_RX = re.compile(r"(?:^|[_-])([RCL]?)(0201|0402|0603|0805|1206|1210)(?=$|[^0-9])", re.IGNORECASE)
POLARIZED_FP_RX = re.compile(r"(ELEC|TANT|POL|LED|DIODE|SOD|SMA|SMB|SMC|SOT|QFN|QFP|SOIC|USB)", re.IGNORECASE)

VALID_PCB_UNITS = {"mm": 1.0, "mil": 0.0254, "in": 25.4, "inch": 25.4}
VALID_BOTTOM_MIRRORS = {"none", "mirror_180", "negate"}
VALID_CENTER_MODES = {"component_origin", "pad_bbox_center", "body_bbox_center", "mid"}


def _norm_deg_360(deg: float) -> float:
    return deg % 360.0


def _angular_diff_deg(a: float, b: float, modulo: float = 360.0) -> float:
    d = abs((a - b) % modulo)
    return min(d, modulo - d)


def _require_finite_float(val: Any, label: str) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    return f


def _load_pcb_baseline(path: Path) -> Dict[str, Any]:
    raw = json.loads(read_text_auto(path))
    if not isinstance(raw, dict):
        raise ValueError(f"PCB baseline must be a JSON object: {path}")

    unit = str(raw.get("unit") or "mm").strip().lower()
    if unit not in VALID_PCB_UNITS:
        raise ValueError(f"Unsupported PCB baseline unit '{unit}' (expected one of {sorted(VALID_PCB_UNITS)})")
    scale = VALID_PCB_UNITS[unit]

    origin = raw.get("origin") if isinstance(raw.get("origin"), dict) else {}
    ox_raw = origin["x"] if "x" in origin else origin.get("offsetX", 0.0)
    oy_raw = origin["y"] if "y" in origin else origin.get("offsetY", 0.0)
    ox = _require_finite_float(ox_raw, "origin.x") * scale
    oy = _require_finite_float(oy_raw, "origin.y") * scale

    rot_conv = str(raw.get("rotationConvention") or "ccw_deg").strip().lower()
    if rot_conv not in ("ccw_deg", "cw_deg"):
        raise ValueError(f"Unsupported PCB baseline rotationConvention '{rot_conv}' (expected 'ccw_deg' or 'cw_deg')")
    bottom_mirror = str(raw.get("bottomMirrorConvention") or "none").strip().lower()
    if bottom_mirror not in VALID_BOTTOM_MIRRORS:
        raise ValueError(
            f"Unsupported bottomMirrorConvention '{bottom_mirror}' (expected one of {sorted(VALID_BOTTOM_MIRRORS)})"
        )
    center_mode = str(raw.get("centerMode") or "component_origin").strip().lower()
    if center_mode not in VALID_CENTER_MODES:
        raise ValueError(f"Unsupported centerMode '{center_mode}' (expected one of {sorted(VALID_CENTER_MODES)})")

    raw_comps = raw.get("components")
    if isinstance(raw_comps, dict):
        comp_iter = []
        for k, v in raw_comps.items():
            if not isinstance(v, dict):
                raise ValueError(f"PCB baseline component '{k}' must be a JSON object")
            comp_iter.append({**v, "designator": v.get("designator") or k})
    elif isinstance(raw_comps, list):
        comp_iter = []
        for idx, c in enumerate(raw_comps):
            if not isinstance(c, dict):
                raise ValueError(f"PCB baseline components[{idx}] must be a JSON object")
            comp_iter.append(c)
    else:
        raise ValueError(f"PCB baseline missing 'components' list/object: {path}")

    comps: Dict[str, Dict[str, Any]] = {}
    for c in comp_iter:
        des = _non_empty_str(c.get("designator"))
        if not des:
            raise ValueError(f"PCB baseline component missing designator in {path}")
        if des in comps:
            raise ValueError(f"Duplicate component designator '{des}' in PCB baseline {path}")
        x_mm: Optional[float] = None
        y_mm: Optional[float] = None
        rot_deg: Optional[float] = None
        if c.get("xMm") is not None:
            x_mm = _require_finite_float(c["xMm"], f"{des}.xMm")
        elif c.get("x") is not None:
            x_mm = _require_finite_float(c["x"], f"{des}.x") * scale - ox
        if c.get("yMm") is not None:
            y_mm = _require_finite_float(c["yMm"], f"{des}.yMm")
        elif c.get("y") is not None:
            y_mm = _require_finite_float(c["y"], f"{des}.y") * scale - oy
        if c.get("rotationDeg") is not None:
            rot_deg = _require_finite_float(c["rotationDeg"], f"{des}.rotationDeg")
        elif c.get("rotation") is not None:
            rot_deg = _require_finite_float(c["rotation"], f"{des}.rotation")
        if rot_deg is not None and rot_conv == "cw_deg":
            rot_deg = (-rot_deg) % 360.0
        zero_off = _require_finite_float(
            c.get("zeroAngleOffsetDeg") if c.get("zeroAngleOffsetDeg") is not None else c.get("zeroAngleOffset", 0.0),
            f"{des}.zeroAngleOffsetDeg",
        )
        is_dnp = bool(c.get("dnp") is True or c.get("populate") is False)

        pads_raw = c.get("pads") if "pads" in c and c.get("pads") is not None else []
        if not isinstance(pads_raw, list):
            raise ValueError(f"PCB baseline {des}.pads must be an array")
        pads: List[Dict[str, Any]] = []
        for pidx, p in enumerate(pads_raw):
            if not isinstance(p, dict):
                raise ValueError(f"PCB baseline {des}.pads[{pidx}] must be a JSON object")
            pnum = _extract_pin_str(p, ("pad", "number", "pin", "pinNumber"))
            net_raw = p.get("net")
            pnet = "" if net_raw is None else str(net_raw).strip()
            ptype = str(p.get("type") or "smd").strip().lower()
            pads.append({"pad": pnum, "net": pnet, "type": ptype})

        comps[des] = {
            "designator": des,
            "footprint": str(c.get("footprint") or ""),
            "layer": normalize_layer(c.get("layer")),
            "xMm": x_mm,
            "yMm": y_mm,
            "rotationDeg": rot_deg,
            "mountType": str(c.get("mountType") or "smd").strip().lower(),
            "dnp": is_dnp,
            "polaritySensitive": c.get("polaritySensitive"),
            "symmetricModulo": c.get("symmetricModulo"),
            "zeroAngleOffsetDeg": zero_off,
            "pads": pads,
        }
    if not comps:
        raise ValueError(f"PCB baseline parsed 0 components: {path}")
    return {
        "unit": unit,
        "originMm": {"x": ox, "y": oy},
        "centerMode": center_mode,
        "bottomMirrorConvention": bottom_mirror,
        "components": comps,
    }


def _load_offset_config(path: Optional[str]) -> Dict[str, Dict[str, float]]:
    if not path:
        return {"byDesignator": {}, "byFootprint": {}}
    d = json.loads(read_text_auto(Path(path)))
    if not isinstance(d, dict):
        raise ValueError(f"--offset-config must be a JSON object: {path}")
    return {
        "byDesignator": {str(k): _require_finite_float(v, f"offset.byDesignator.{k}") for k, v in (d.get("byDesignator") or {}).items()},
        "byFootprint": {str(k): _require_finite_float(v, f"offset.byFootprint.{k}") for k, v in (d.get("byFootprint") or {}).items()},
    }


def _is_symmetric_180_exempt(comp: Dict[str, Any], allow_sym: bool) -> bool:
    if not allow_sym:
        return False
    if comp.get("polaritySensitive") is True:
        return False
    if comp.get("symmetricModulo") == 180:
        return True
    des = comp["designator"]
    fp = comp.get("footprint", "")
    if POLARIZED_FP_RX.search(fp):
        return False
    return bool(SYMMETRIC_PASSIVE_REF_RX.match(des) and (not fp or SYMMETRIC_PASSIVE_FP_RX.search(fp)))


def _compare_pcb_to_cpl(
    pcb: Dict[str, Any],
    cpl_parts: Dict[str, Dict[str, Any]],
    offsets: Dict[str, Dict[str, float]],
    pos_tol_mm: float,
    angle_tol_deg: float,
    allow_sym_180: bool,
    excluded_dnp: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    if not math.isfinite(pos_tol_mm) or pos_tol_mm < 0:
        raise ValueError(f"--pos-tol-mm must be finite and >= 0 (got {pos_tol_mm})")
    if not math.isfinite(angle_tol_deg) or angle_tol_deg < 0:
        raise ValueError(f"--angle-tol-deg must be finite and >= 0 (got {angle_tol_deg})")

    dnp_set = excluded_dnp or set()
    mismatches: List[Dict[str, Any]] = []
    skipped_tht_or_mech: List[str] = []
    manual_confirm: List[Dict[str, Any]] = []
    checked = 0

    bottom_mirror = pcb["bottomMirrorConvention"]
    for des, ref_c in sorted(pcb["components"].items()):
        mtype = ref_c["mountType"]
        if mtype == "mechanical" or MECH_REF_RX.match(des):
            skipped_tht_or_mech.append(des)
            continue
        if (mtype == "tht" or ref_c.get("dnp") or des in dnp_set) and des not in cpl_parts:
            skipped_tht_or_mech.append(des)
            continue
        if des not in cpl_parts:
            mismatches.append(
                {
                    "designator": des,
                    "field": "presence",
                    "baselineValue": ref_c["layer"],
                    "exportedValue": None,
                    "delta": None,
                    "reason": f"PCB {mtype} component missing from CPL",
                }
            )
            continue

        exp = cpl_parts[des]
        checked += 1

        if ref_c["layer"] not in ("top", "bottom"):
            mismatches.append(
                {
                    "designator": des,
                    "field": "layer",
                    "baselineValue": ref_c["layer"],
                    "exportedValue": exp["layer"],
                    "delta": None,
                    "reason": f"PCB baseline missing valid top/bottom layer for {des}",
                }
            )
        elif exp["layer"] != ref_c["layer"]:
            mismatches.append(
                {
                    "designator": des,
                    "field": "layer",
                    "baselineValue": ref_c["layer"],
                    "exportedValue": exp["layer"],
                    "delta": None,
                    "reason": "Layer mismatch between PCB baseline and CPL",
                }
            )

        # Require finite baseline x/y/rotation on every checked component (never silently skip!)
        for fld_key, exp_key, tol, unit_lbl in [
            ("xMm", "xMm", pos_tol_mm, "mm"),
            ("yMm", "yMm", pos_tol_mm, "mm"),
        ]:
            if ref_c[fld_key] is None:
                mismatches.append(
                    {
                        "designator": des,
                        "field": fld_key,
                        "baselineValue": None,
                        "exportedValue": exp[exp_key],
                        "delta": None,
                        "reason": f"PCB baseline missing required finite '{fld_key}' for {des}",
                    }
                )
            elif exp[exp_key] is not None:
                delta = round(exp[exp_key] - ref_c[fld_key], 4)
                if abs(delta) > tol:
                    mismatches.append(
                        {
                            "designator": des,
                            "field": fld_key,
                            "baselineValue": round(ref_c[fld_key], 4),
                            "exportedValue": round(exp[exp_key], 4),
                            "delta": delta,
                            "reason": f"|delta|={abs(delta):.3f} {unit_lbl} exceeds tolerance {tol} {unit_lbl}",
                        }
                    )

        if ref_c["rotationDeg"] is None:
            mismatches.append(
                {
                    "designator": des,
                    "field": "rotationDeg",
                    "baselineValue": None,
                    "exportedValue": exp["rotationDeg"],
                    "delta": None,
                    "reason": f"PCB baseline missing required finite 'rotation' for {des}",
                }
            )
        elif exp["rotationDeg"] is not None:
            base_rot = ref_c["rotationDeg"]
            if ref_c["layer"] == "bottom":
                if bottom_mirror == "mirror_180":
                    base_rot = (180.0 - base_rot) % 360.0
                elif bottom_mirror == "negate":
                    base_rot = (-base_rot) % 360.0
            extra_off = ref_c["zeroAngleOffsetDeg"]
            extra_off += offsets["byFootprint"].get(ref_c["footprint"], 0.0)
            extra_off += offsets["byDesignator"].get(des, 0.0)
            expected_rot = _norm_deg_360(base_rot + extra_off)
            actual_rot = _norm_deg_360(exp["rotationDeg"])

            modulo = 180.0 if _is_symmetric_180_exempt(ref_c, allow_sym_180) else 360.0
            ang_delta = round(_angular_diff_deg(actual_rot, expected_rot, modulo=modulo), 4)
            if ang_delta > angle_tol_deg:
                mismatches.append(
                    {
                        "designator": des,
                        "field": "rotationDeg",
                        "baselineValue": round(expected_rot, 3),
                        "exportedValue": round(actual_rot, 3),
                        "delta": ang_delta,
                        "reason": f"Rotation mismatch ({ang_delta}° > {angle_tol_deg}°, modulo={int(modulo)}°)",
                    }
                )

        if ref_c.get("polaritySensitive") is True or ROTATION_WATCH_FP_RX.search(ref_c["footprint"]) or re.match(
            r"^(U|D|LED|Q|J)\d+", des, re.IGNORECASE
        ):
            manual_confirm.append(
                {
                    "designator": des,
                    "footprint": ref_c["footprint"],
                    "layer": ref_c["layer"],
                    "exportedRotationDeg": exp["rotationDeg"],
                    "note": "Confirm pin-1 / polarity in SMT factory 3D preview (automated PCB<->CPL check cannot verify vendor library 0-deg reference)",
                }
            )

    for des in sorted(set(cpl_parts) - set(pcb["components"])):
        if MECH_REF_RX.match(des):
            continue
        mismatches.append(
            {
                "designator": des,
                "field": "extraInCpl",
                "baselineValue": None,
                "exportedValue": cpl_parts[des]["layer"],
                "delta": None,
                "reason": "Component present in CPL but absent from PCB baseline",
            }
        )

    return {
        "checkedCount": checked,
        "skippedThtOrMechanical": skipped_tht_or_mech,
        "mismatches": mismatches,
        "manualAssemblyCheckRequired": manual_confirm,
    }


def _compare_netlist_to_pcb_pads(parsed_nl: Dict[str, Any], pcb: Dict[str, Any]) -> Dict[str, Any]:
    sch_pads: Dict[str, Dict[str, Set[str]]] = {}
    for des in parsed_nl["components"]:
        if MECH_REF_RX.match(des):
            continue
        sch_pads.setdefault(des, {})
    for net_name, entries in parsed_nl["nets"].items():
        if _is_unconnected_net(net_name):
            continue
        for e in entries:
            des = e["designator"]
            if MECH_REF_RX.match(des):
                continue
            pnum = str(e["pin"]).strip().upper()
            sch_pads.setdefault(des, {}).setdefault(pnum, set()).add(net_name)

    pcb_pads: Dict[str, Dict[str, Set[str]]] = {}
    mismatches: List[Dict[str, Any]] = []
    skipped_mech_pads = 0

    for des, comp in sorted(pcb["components"].items()):
        if comp["mountType"] == "mechanical" or MECH_REF_RX.match(des):
            continue
        pad_states: Dict[str, Set[str]] = {}  # includes "NC" sentinel so connected+floating duplicate pads conflict!
        pad_nets: Dict[str, Set[str]] = {}
        for pad in comp["pads"]:
            ptype = pad["type"]
            pnum = pad["pad"].strip().upper()
            pnet = pad["net"]
            is_unconn = _is_unconnected_net(pnet)

            if ptype in ("npth", "mech", "mechanical"):
                if not is_unconn:
                    mismatches.append(
                        {
                            "designator": des,
                            "pad": pnum or "(unnumbered)",
                            "field": "mechanicalPadHasNet",
                            "baselineValue": ["NC"],
                            "exportedValue": [pnet],
                            "reason": f"Mechanical/NPTH pad on {des} unexpectedly carries net '{pnet}'",
                        }
                    )
                else:
                    skipped_mech_pads += 1
                continue

            if not pnum:
                mismatches.append(
                    {
                        "designator": des,
                        "pad": "(unnumbered)",
                        "field": "unnumberedCopperPad",
                        "baselineValue": None,
                        "exportedValue": [pnet or "NC"],
                        "reason": f"Copper pad (type={ptype}) on {des} is missing pad number",
                    }
                )
                continue

            pad_states.setdefault(pnum, set()).add("NC" if is_unconn else pnet)
            nets_for_pad = pad_nets.setdefault(pnum, set())
            if not is_unconn:
                nets_for_pad.add(pnet)

        for pnum, states in pad_states.items():
            if len(states) > 1:
                mismatches.append(
                    {
                        "designator": des,
                        "pad": pnum,
                        "field": "duplicatePadConflict",
                        "baselineValue": sorted(states),
                        "exportedValue": None,
                        "reason": f"Duplicate pads numbered '{pnum}' on {des} have conflicting net states: {sorted(states)}",
                    }
                )
        pcb_pads[des] = pad_nets

    for des in sorted(set(sch_pads) - set(pcb_pads)):
        mismatches.append(
            {
                "designator": des,
                "pad": None,
                "field": "missingInPcb",
                "baselineValue": sorted(sch_pads[des].keys(), key=natural_pin_sort_key),
                "exportedValue": None,
                "reason": f"Schematic component {des} not found in PCB baseline",
            }
        )
    for des in sorted(set(pcb_pads) - set(sch_pads)):
        mismatches.append(
            {
                "designator": des,
                "pad": None,
                "field": "extraInPcb",
                "baselineValue": None,
                "exportedValue": sorted(pcb_pads[des].keys(), key=natural_pin_sort_key),
                "reason": f"PCB component {des} not found in schematic netlist",
            }
        )

    checked_pads = 0
    for des in sorted(set(sch_pads) & set(pcb_pads)):
        s_map = sch_pads[des]
        p_map = pcb_pads[des]
        all_pnums = sorted(set(s_map) | set(p_map), key=natural_pin_sort_key)
        for pnum in all_pnums:
            checked_pads += 1
            s_nets = s_map.get(pnum, set())
            p_nets = p_map.get(pnum, set())
            if s_nets != p_nets:
                mismatches.append(
                    {
                        "designator": des,
                        "pad": pnum,
                        "field": "padNet",
                        "baselineValue": sorted(s_nets) if s_nets else ["NC"],
                        "exportedValue": sorted(p_nets) if p_nets else ["NC"],
                        "reason": f"Pad net mismatch on {des}.{pnum}: schematic={sorted(s_nets) or ['NC']} vs pcb={sorted(p_nets) or ['NC']}",
                    }
                )

    return {
        "checkedComponents": len(set(sch_pads) & set(pcb_pads)),
        "checkedPads": checked_pads,
        "skippedMechanicalPads": skipped_mech_pads,
        "mismatches": mismatches,
    }


def _parse_cpl_rows(
    cpl_path: Path, excluded_refs: Set[str]
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    cpl_headers, cpl_rows = read_eda_table(cpl_path)
    c_des_col = pick_col(cpl_headers, [r"^designator", r"位号", r"refdes", r"reference"])
    c_x_col = pick_col(cpl_headers, [r"mid\s*x", r"center\s*x", r"pos\s*x", r"中心\s*x", r"^x(\s*[\(\[（\s_-]|$)"])
    c_y_col = pick_col(cpl_headers, [r"mid\s*y", r"center\s*y", r"pos\s*y", r"中心\s*y", r"^y(\s*[\(\[（\s_-]|$)"])
    c_layer_col = pick_col(cpl_headers, [r"layer", r"side", r"图层", r"面"])
    c_rot_col = pick_col(cpl_headers, [r"rot", r"angle", r"旋转", r"角度"])

    fails: List[Dict[str, Any]] = []
    warns: List[str] = []
    for req_label, col in [
        ("Designator", c_des_col),
        ("Mid X", c_x_col),
        ("Mid Y", c_y_col),
        ("Rotation", c_rot_col),
        ("Layer", c_layer_col),
    ]:
        if not col:
            fails.append({"code": "MISSING_REQUIRED_COLUMN", "file": "cpl", "column": req_label, "headers": cpl_headers})

    cpl_parts: Dict[str, Dict[str, Any]] = {}
    if c_des_col:
        for row_num, row in cpl_rows:
            ref = row.get(c_des_col, "").strip()
            if not ref:
                fails.append({"code": "MISSING_DESIGNATOR", "row": row_num, "column": c_des_col})
                continue
            if MECH_REF_RX.match(ref) or ref in excluded_refs:
                continue

            raw_x = row.get(c_x_col, "") if c_x_col else ""
            raw_y = row.get(c_y_col, "") if c_y_col else ""
            raw_rot = row.get(c_rot_col, "") if c_rot_col else ""
            raw_layer = row.get(c_layer_col, "") if c_layer_col else ""

            x_mm = parse_length_mm(raw_x, c_x_col or "") if c_x_col else None
            y_mm = parse_length_mm(raw_y, c_y_col or "") if c_y_col else None
            rot_deg = parse_rotation_deg(raw_rot) if c_rot_col else None
            layer = normalize_layer(raw_layer) if c_layer_col else "unknown"

            if c_x_col and x_mm is None:
                fails.append(
                    {
                        "code": "INVALID_CPL_VALUE",
                        "row": row_num,
                        "designator": ref,
                        "column": c_x_col,
                        "rawValue": raw_x,
                        "reason": "X coordinate is empty, non-numeric, or non-finite",
                    }
                )
            if c_y_col and y_mm is None:
                fails.append(
                    {
                        "code": "INVALID_CPL_VALUE",
                        "row": row_num,
                        "designator": ref,
                        "column": c_y_col,
                        "rawValue": raw_y,
                        "reason": "Y coordinate is empty, non-numeric, or non-finite",
                    }
                )
            if c_rot_col and rot_deg is None:
                fails.append(
                    {
                        "code": "INVALID_CPL_VALUE",
                        "row": row_num,
                        "designator": ref,
                        "column": c_rot_col,
                        "rawValue": raw_rot,
                        "reason": "Rotation angle is empty, non-numeric, or non-finite",
                    }
                )
            if c_layer_col and layer not in ("top", "bottom"):
                fails.append(
                    {
                        "code": "INVALID_CPL_VALUE",
                        "row": row_num,
                        "designator": ref,
                        "column": c_layer_col,
                        "rawValue": raw_layer,
                        "reason": "Layer must resolve to top or bottom",
                    }
                )

            if ref in cpl_parts:
                fails.append({"code": "DUPLICATE_CPL_DESIGNATOR", "row": row_num, "designator": ref})
            cpl_parts[ref] = {
                "row": row_num,
                "designator": ref,
                "xMm": x_mm,
                "yMm": y_mm,
                "layer": layer,
                "rotationDeg": rot_deg,
                "rotationRaw": raw_rot,
            }
    return cpl_parts, fails, warns


def _is_bom_row_dnp(val: str, dnp_col: Optional[str], dnp_raw: str) -> bool:
    if DNP_VAL_RX.match(val):
        return True
    if not dnp_col or not dnp_raw:
        return False
    col_low = re.sub(r"[\s_\-]+", " ", dnp_col.lower()).strip()
    raw_low = dnp_raw.strip().lower()
    # Negative-meaning columns (e.g. "DNP", "Do Not Populate", "Do_Not_Populate", "Exclude from BOM", "不贴")
    if any(k in col_low for k in ("dnp", "not populate", "exclude", "不贴")):
        return raw_low in ("yes", "true", "1", "y", "dnp", "是", "不贴")
    # Positive-meaning columns (e.g. "Populate", "Add into BOM", "是否贴片", "贴片", "BOM")
    if any(k in col_low for k in ("populate", "bom", "贴片")):
        return raw_low in ("no", "false", "0", "n", "dnp", "否", "不贴", "空贴")
    return False


# -------------------------------------------------------------- bom-cpl -----


def cmd_bom_cpl(args: argparse.Namespace) -> int:
    bom_headers, bom_rows = read_eda_table(Path(args.bom))

    b_des_col = pick_col(bom_headers, [r"^designator", r"位号", r"refdes", r"reference"])
    b_lcsc_col = pick_col(bom_headers, [r"lcsc", r"supplier\s*part", r"立创.*编号", r"商品编号"])
    b_fp_col = pick_col(bom_headers, [r"footprint", r"package", r"封装"])
    b_val_col = pick_col(bom_headers, [r"comment", r"^value$", r"^name$", r"值", r"型号", r"名称"])
    b_qty_col = pick_col(bom_headers, [r"quantity", r"^qty$", r"数量"])
    b_dnp_col = pick_col(bom_headers, [r"^dnp$", r"populate", r"exclude.*bom", r"不贴", r"是否贴片", r"贴片", r"add.*bom", r"^bom$"])

    bom_format_fails: List[Dict[str, Any]] = []
    fails: List[Any] = []
    warns: List[str] = []
    rotation_watchlist: List[Dict[str, str]] = []

    if not b_des_col:
        bom_format_fails.append({"code": "MISSING_REQUIRED_COLUMN", "file": "bom", "column": "Designator", "headers": bom_headers})
    if not b_lcsc_col:
        bom_format_fails.append({"code": "MISSING_REQUIRED_COLUMN", "file": "bom", "column": "LCSC / Supplier Part", "headers": bom_headers})
    fails.extend(bom_format_fails)

    bom_parts: Dict[str, Dict[str, str]] = {}
    bom_dnp_or_mech: Set[str] = set()
    if b_des_col:
        for row_num, row in bom_rows:
            refs = split_designators(row.get(b_des_col, ""))
            if not refs:
                continue
            val = row.get(b_val_col, "") if b_val_col else ""
            fp = row.get(b_fp_col, "") if b_fp_col else ""
            lcsc = row.get(b_lcsc_col, "") if b_lcsc_col else ""
            dnp_raw = row.get(b_dnp_col, "") if b_dnp_col else ""
            if b_qty_col and row.get(b_qty_col, "").isdigit():
                q = int(row[b_qty_col])
                if q != len(refs):
                    warns.append(
                        f"BOM row {row_num} '{','.join(refs)}' Quantity={q} differs from expanded designator count={len(refs)}"
                    )
            is_dnp = _is_bom_row_dnp(val, b_dnp_col, dnp_raw)

            for ref in refs:
                if is_dnp or MECH_REF_RX.match(ref):
                    bom_dnp_or_mech.add(ref)
                    continue
                if ref in bom_parts:
                    fails.append({"code": "DUPLICATE_BOM_DESIGNATOR", "row": row_num, "designator": ref})
                bom_parts[ref] = {"designator": ref, "value": val, "footprint": fp, "lcsc": lcsc}
                if b_lcsc_col and not LCSC_RX.match(lcsc):
                    fails.append(
                        {
                            "code": "INVALID_LCSC_PART",
                            "row": row_num,
                            "designator": ref,
                            "value": val,
                            "footprint": fp,
                            "rawValue": lcsc,
                        }
                    )
                if ROTATION_WATCH_FP_RX.search(fp) or re.match(r"^(U|D|LED|Q|J)\d+", ref, re.IGNORECASE):
                    rotation_watchlist.append({"designator": ref, "footprint": fp, "lcsc": lcsc})

    cpl_parts, cpl_fails, cpl_warns = _parse_cpl_rows(Path(args.cpl), bom_dnp_or_mech)
    fails.extend(cpl_fails)
    warns.extend(cpl_warns)

    # Load optional --pcb-ref BEFORE computing in_bom_only so PCB-declared THT/DNP/mech parts are exempt cleanly!
    pcb: Optional[Dict[str, Any]] = _load_pcb_baseline(Path(args.pcb_ref)) if args.pcb_ref else None
    pcb_non_smt_absent: Set[str] = set()
    if pcb is not None:
        for des, comp in pcb["components"].items():
            if (comp["mountType"] in ("tht", "mechanical") or comp.get("dnp")) and des not in cpl_parts:
                pcb_non_smt_absent.add(des)

    bom_set = set(bom_parts.keys()) - pcb_non_smt_absent
    cpl_set = set(cpl_parts.keys())
    in_bom_only = sorted(bom_set - cpl_set)
    in_cpl_only = sorted(cpl_set - set(bom_parts.keys()))
    if in_bom_only:
        fails.append({"code": "MISSING_IN_CPL", "count": len(in_bom_only), "designators": in_bom_only[:20]})
    if in_cpl_only:
        warns.append(f"Parts in CPL but not in active BOM ({len(in_cpl_only)}, verify THT/QR/PCB-only): {in_cpl_only[:20]}")

    if len(bom_parts) == 0 and len(cpl_parts) == 0:
        fails.append({"code": "EMPTY_BOM_OR_CPL", "message": "BOM and CPL contain 0 active components"})

    # Coordinate bounds check — INDEPENDENTLY per valid axis so invalid X never skips Y out-of-bounds!
    bbox: Optional[Tuple[float, float, float, float]] = None
    if args.gerber:
        g = _inspect_gerber(Path(args.gerber), layers=2, smt=False)
        ob = g.get("outlineBBox")
        if ob:
            bbox = (ob["xminMm"], ob["yminMm"], ob["xmaxMm"], ob["ymaxMm"])
        else:
            fails.append({"code": "GERBER_OUTLINE_UNPARSEABLE", "gerber": args.gerber, "reason": "Could not extract board outline bbox from --gerber"})
    elif args.board_bbox:
        raw_parts = [v.strip() for v in args.board_bbox.split(",")]
        if len(raw_parts) != 4:
            raise ValueError("--board-bbox must be xmin,ymin,xmax,ymax")
        vals = [_require_finite_float(v, f"board-bbox[{idx}]") for idx, v in enumerate(raw_parts)]
        if vals[0] >= vals[2] or vals[1] >= vals[3]:
            raise ValueError(f"--board-bbox requires xmin < xmax and ymin < ymax (got {vals})")
        bbox = (vals[0], vals[1], vals[2], vals[3])

    if bbox and cpl_parts:
        xmin, ymin, xmax, ymax = bbox
        tol = 1.0
        for ref, p in sorted(cpl_parts.items()):
            if p["xMm"] is not None and not (xmin - tol <= p["xMm"] <= xmax + tol):
                fails.append(
                    {
                        "code": "CPL_OUT_OF_BOUNDS",
                        "row": p["row"],
                        "designator": ref,
                        "axis": "X",
                        "valueMm": round(p["xMm"], 3),
                        "boundsMm": [xmin - tol, xmax + tol],
                    }
                )
            if p["yMm"] is not None and not (ymin - tol <= p["yMm"] <= ymax + tol):
                fails.append(
                    {
                        "code": "CPL_OUT_OF_BOUNDS",
                        "row": p["row"],
                        "designator": ref,
                        "axis": "Y",
                        "valueMm": round(p["yMm"], 3),
                        "boundsMm": [ymin - tol, ymax + tol],
                    }
                )
    elif args.board_mm and cpl_parts:
        m = re.match(r"^\s*([\d.]+)\s*[xX×,]\s*([\d.]+)\s*$", args.board_mm)
        if not m:
            raise ValueError("--board-mm must look like WxH (e.g. 96.5x49.5)")
        w = _require_finite_float(m.group(1), "board-mm width")
        h = _require_finite_float(m.group(2), "board-mm height")
        if w <= 0 or h <= 0:
            raise ValueError("--board-mm dimensions must be > 0")
        xs = [p["xMm"] for p in cpl_parts.values() if p["xMm"] is not None]
        ys = [p["yMm"] for p in cpl_parts.values() if p["yMm"] is not None]
        if xs and (max(xs) - min(xs)) > w + 2.0:
            fails.append({"code": "CPL_SPAN_EXCEEDS_BOARD", "axis": "X", "spanMm": round(max(xs) - min(xs), 3), "limitMm": w})
        if ys and (max(ys) - min(ys)) > h + 2.0:
            fails.append({"code": "CPL_SPAN_EXCEEDS_BOARD", "axis": "Y", "spanMm": round(max(ys) - min(ys), 3), "limitMm": h})
        if (xs and (min(xs) < -1.0 or max(xs) > w + 1.0)) or (ys and (min(ys) < -1.0 or max(ys) > h + 1.0)):
            warns.append(
                "CPL coordinates lie outside [0,W]x[0,H] — pass --gerber or --board-bbox for exact origin bounds check"
            )

    pcb_compare: Optional[Dict[str, Any]] = None
    orientation_status = "unverified_no_pcb_baseline"
    if pcb is not None:
        offsets = _load_offset_config(args.offset_config)
        pcb_compare = _compare_pcb_to_cpl(
            pcb, cpl_parts, offsets, args.pos_tol_mm, args.angle_tol_deg, args.allow_symmetric_180, excluded_dnp=bom_dnp_or_mech
        )
        if pcb_compare["mismatches"]:
            orientation_status = "failed_against_pcb_baseline"
            for mm in pcb_compare["mismatches"]:
                fails.append({"code": "PCB_CPL_MISMATCH", **mm})
        elif len(cpl_fails) > 0:
            orientation_status = "failed_cpl_format"
        elif pcb_compare["checkedCount"] == 0:
            orientation_status = "unverified_no_checked_parts"
        else:
            orientation_status = "verified_against_pcb_baseline"
    else:
        warns.append(
            "Orientation/polarity NOT verified (no --pcb-ref baseline provided; numeric format check alone cannot prove 0° vs 180° correctness)"
        )

    bom_fmt_ok = len(bom_format_fails) == 0
    cpl_fmt_ok = len(cpl_fails) == 0
    ok = len(fails) == 0
    payload: Dict[str, Any] = {
        "ok": ok,
        "command": "bom-cpl",
        "activeBomCount": len(bom_parts),
        "dnpOrMechanicalExcluded": sorted(bom_dnp_or_mech),
        "skippedPcbThtOrDnp": sorted(pcb_non_smt_absent),
        "activeCplCount": len(cpl_parts),
        "inBomOnly": in_bom_only,
        "inCplOnly": in_cpl_only,
        "bomFormatValidationPassed": bom_fmt_ok,
        "cplFormatValidationPassed": cpl_fmt_ok,
        "formatValidationPassed": bom_fmt_ok and cpl_fmt_ok,
        "orientationVerification": orientation_status,
        "pcbBaselineComparison": pcb_compare,
        "smtRotationWatchlistCount": len(rotation_watchlist),
        "smtRotationWatchlist": rotation_watchlist[:50],
        "fails": fails,
        "warnings": warns,
    }
    text_lines = [
        f"BOM / CPL Cross-Audit: {'PASS' if ok else 'FAIL'}",
        f"  Active BOM: {len(bom_parts)}, Active CPL: {len(cpl_parts)}, Excluded DNP/Mech: {len(bom_dnp_or_mech)}, Skipped PCB THT/DNP: {len(pcb_non_smt_absent)}",
        f"  Format Validation: BOM={'PASS' if bom_fmt_ok else 'FAIL'} CPL={'PASS' if cpl_fmt_ok else 'FAIL'} | Orientation Verification: {orientation_status}",
        f"  SMT 3D-Preview Rotation Watchlist: {len(rotation_watchlist)} part(s)",
    ]
    for f in fails:
        text_lines.append(f"  [FAIL] {f}")
    for w in warns:
        text_lines.append(f"  [WARN] {w}")
    return emit(payload, args.text, text_lines)


# ------------------------------------------------------------ pcb-audit -----


def cmd_pcb_audit(args: argparse.Namespace) -> int:
    if not args.netlist and not args.cpl:
        raise ValueError("pcb-audit requires at least one of --netlist or --cpl alongside --pcb-ref")

    pcb = _load_pcb_baseline(Path(args.pcb_ref))
    offsets = _load_offset_config(args.offset_config)
    fails: List[Dict[str, Any]] = []
    warns: List[str] = []

    pad_net_result: Optional[Dict[str, Any]] = None
    if args.netlist:
        parsed_nl = parse_netlist(Path(args.netlist))
        if parsed_nl["skippedComponentCount"] > 0 or parsed_nl["skippedEntryCount"] > 0 or parsed_nl["parseErrors"]:
            fails.append(
                {
                    "code": "NETLIST_PARTIAL_PARSE",
                    "skippedComponentCount": parsed_nl["skippedComponentCount"],
                    "skippedEntryCount": parsed_nl["skippedEntryCount"],
                    "details": parsed_nl["parseErrors"][:20],
                }
            )
        if len(parsed_nl["components"]) > 0 and len(parsed_nl["nets"]) == 0:
            fails.append({"code": "NETLIST_ZERO_VALID_NETS", "message": "Schematic netlist parsed 0 valid nets"})
        pad_net_result = _compare_netlist_to_pcb_pads(parsed_nl, pcb)
        for mm in pad_net_result["mismatches"]:
            fails.append({"code": "SCH_PCB_PAD_MISMATCH", **mm})

    cpl_result: Optional[Dict[str, Any]] = None
    orientation_status = "unverified_no_cpl"
    if args.cpl:
        cpl_parts, cpl_fails, cpl_warns = _parse_cpl_rows(Path(args.cpl), set())
        fails.extend(cpl_fails)
        warns.extend(cpl_warns)
        cpl_result = _compare_pcb_to_cpl(
            pcb, cpl_parts, offsets, args.pos_tol_mm, args.angle_tol_deg, args.allow_symmetric_180
        )
        if cpl_result["mismatches"]:
            orientation_status = "failed_against_pcb_baseline"
            for mm in cpl_result["mismatches"]:
                fails.append({"code": "PCB_CPL_MISMATCH", **mm})
        elif len(cpl_fails) > 0:
            orientation_status = "failed_cpl_format"
        elif cpl_result["checkedCount"] == 0:
            orientation_status = "unverified_no_checked_parts"
        else:
            orientation_status = "verified_against_pcb_baseline"

    ok = len(fails) == 0
    payload = {
        "ok": ok,
        "command": "pcb-audit",
        "pcbUnit": pcb["unit"],
        "pcbOriginMm": pcb["originMm"],
        "centerMode": pcb["centerMode"],
        "bottomMirrorConvention": pcb["bottomMirrorConvention"],
        "orientationVerification": orientation_status,
        "padNetAudit": pad_net_result,
        "cplAudit": cpl_result,
        "fails": fails,
        "warnings": warns,
    }
    text_lines = [
        f"PCB Baseline Audit: {'PASS' if ok else 'FAIL'}",
        f"  CenterMode: {pcb['centerMode']}, BottomMirror: {pcb['bottomMirrorConvention']}, Orientation: {orientation_status}",
    ]
    if pad_net_result:
        text_lines.append(
            f"  Pad-Net Check: components={pad_net_result['checkedComponents']}, pads={pad_net_result['checkedPads']}, "
            f"mismatches={len(pad_net_result['mismatches'])}"
        )
    if cpl_result:
        text_lines.append(
            f"  PCB<->CPL Check: checked={cpl_result['checkedCount']}, skippedThtMech={len(cpl_result['skippedThtOrMechanical'])}, "
            f"mismatches={len(cpl_result['mismatches'])}, manualFactoryConfirm={len(cpl_result['manualAssemblyCheckRequired'])}"
        )
    for f in fails:
        text_lines.append(f"  [FAIL] {f}")
    for w in warns:
        text_lines.append(f"  [WARN] {w}")
    return emit(payload, args.text, text_lines)


# --------------------------------------------------- component-integrity ----


def _norm_assoc_val(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return ""
    if isinstance(val, dict):
        if not val:
            return ""
        for k in ("uuid", "id", "name", "displayTitle", "title", "value"):
            v = val.get(k)
            if v is not None and not isinstance(v, (bool, dict, list)):
                s = str(v).strip()
                if s:
                    return s
        return ""
    if isinstance(val, list):
        return "" if not val else str(val)
    return str(val).strip()


def _load_comp_snapshot(path: Path) -> Dict[str, Dict[str, Any]]:
    raw = json.loads(read_text_auto(path))
    # Unwrap nested CLI / Source `{ ok, value }` envelopes (e.g. invoke wrapping SCH_SourcePrimitiveComponent.get)
    for _ in range(4):
        if isinstance(raw, dict) and "ok" in raw and ("value" in raw or "error" in raw):
            if raw.get("ok") is not True:
                raise ValueError(f"Snapshot {path} contains failed envelope: {raw.get('error')}")
            raw = raw.get("value")
        else:
            break

    if isinstance(raw, dict) and "components" in raw:
        items = raw["components"]
    elif isinstance(raw, dict) and any(k in raw for k in ("designator", "Designator", "properties", "props")):
        items = [raw]
    else:
        items = raw

    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(items, dict):
        iterable = [({**v, "designator": v.get("designator") or k} if isinstance(v, dict) else {"designator": k}) for k, v in items.items()]
    elif isinstance(items, list):
        iterable = [c for c in items if isinstance(c, dict)]
    else:
        raise ValueError(f"Unsupported component snapshot structure in {path}")

    for c in iterable:
        props = c.get("props") if isinstance(c.get("props"), dict) else (
            c.get("properties") if isinstance(c.get("properties"), dict) else c
        )
        des = _extract_pin_str(props, ("Designator", "designator"), c.get("designator"))
        if not des:
            continue

        pin_nets: Dict[str, str] = {}
        pmap = c.get("pinInfoMap")
        if pmap is None or (isinstance(pmap, (dict, list)) and len(pmap) == 0):
            pmap = c.get("pins") if c.get("pins") is not None else c.get("pinNets")
        if isinstance(pmap, dict):
            for pk, pv in pmap.items():
                if isinstance(pv, dict):
                    pnum = _extract_pin_str(pv, ("number", "pinNumber", "pin"), pk)
                    pnet = "" if pv.get("net") is None else str(pv.get("net")).strip()
                    if not pnet and pv.get("netName") is not None:
                        pnet = str(pv.get("netName")).strip()
                else:
                    pnum = str(pk).strip()
                    pnet = "" if pv is None else str(pv).strip()
                if pnum:
                    pin_nets[pnum.upper()] = "" if _is_unconnected_net(pnet) else pnet
        elif isinstance(pmap, list):
            for pv in pmap:
                if not isinstance(pv, dict):
                    continue
                pnum = _extract_pin_str(pv, ("pinNumber", "number", "pin"))
                pnet = "" if pv.get("net") is None else str(pv.get("net")).strip()
                if not pnet and pv.get("netName") is not None:
                    pnet = str(pv.get("netName")).strip()
                if pnum:
                    pin_nets[pnum.upper()] = "" if _is_unconnected_net(pnet) else pnet

        def pick_assoc(keys: Sequence[str]) -> str:
            for src in (props, c):
                for k in keys:
                    if k in src:
                        nv = _norm_assoc_val(src[k])
                        if nv:
                            return nv
            return ""

        rec = {
            "designator": des,
            "device": pick_assoc(("Device", "device")),
            "symbol": pick_assoc(("Symbol", "symbol")),
            "footprint": pick_assoc(("Footprint", "footprint")),
            "supplierPart": pick_assoc(("Supplier Part", "LCSC", "supplierPart", "supplierId", "lcsc")),
            "pinNets": pin_nets,
        }
        # Merge multi-unit IC entries sharing the same Designator (e.g. U1A + U1B) instead of overwriting!
        if des in out:
            existing = out[des]
            existing["pinNets"].update(rec["pinNets"])
            for fld in ("device", "symbol", "footprint", "supplierPart"):
                if not existing[fld] and rec[fld]:
                    existing[fld] = rec[fld]
        else:
            out[des] = rec
    return out


def cmd_component_integrity(args: argparse.Namespace) -> int:
    before = _load_comp_snapshot(Path(args.before))
    after = _load_comp_snapshot(Path(args.after))
    if len(before) == 0:
        raise ValueError(f"Pre-update snapshot '{args.before}' parsed 0 components; refusing to silently pass")

    expected_swaps = {s.strip().upper() for s in (args.expected_swap or "").split(",") if s.strip()}
    allowed_added = {s.strip().upper() for s in (args.allow_added or "").split(",") if s.strip()}

    fails: List[Dict[str, Any]] = []
    warns: List[Dict[str, Any]] = []
    assoc_fields = ("device", "symbol", "footprint", "supplierPart")

    for des in sorted(set(before) - set(after)):
        fails.append(
            {
                "code": "COMPONENT_DELETED",
                "designator": des,
                "reason": "Component disappeared after Source update; do NOT auto-delete user parts — restore from snapshot",
            }
        )

    for des in sorted(set(after) - set(before)):
        if des.upper() in allowed_added:
            warns.append({"code": "ALLOWED_COMPONENT_ADDED", "designator": des})
        else:
            fails.append(
                {
                    "code": "UNEXPECTED_COMPONENT_ADDED",
                    "designator": des,
                    "reason": f"Unexpected component '{des}' appeared after update (pass --allow-added {des} if intentional)",
                }
            )

    for des in sorted(set(before) & set(after)):
        b = before[des]
        a = after[des]
        is_swap = des.upper() in expected_swaps
        for fld in assoc_fields:
            bv, av = b[fld], a[fld]
            if bv and not av:
                fails.append(
                    {
                        "code": "ASSOCIATION_LOST",
                        "designator": des,
                        "field": fld,
                        "before": bv,
                        "after": av,
                        "reason": f"{fld} was cleared during Source update (blocks ECO; restore snapshot or re-add verified library part)",
                    }
                )
            elif bv and av and bv != av:
                if is_swap:
                    warns.append({"code": "EXPECTED_SWAP_CHANGED", "designator": des, "field": fld, "before": bv, "after": av})
                else:
                    fails.append(
                        {
                            "code": "UNEXPECTED_ASSOCIATION_CHANGE",
                            "designator": des,
                            "field": fld,
                            "before": bv,
                            "after": av,
                            "reason": f"{fld} changed unexpectedly (pass --expected-swap {des} if intentional part replacement)",
                        }
                    )

        # Full symmetric pin net check (catches BOTH connected->NC AND NC->connected unintended shorts!)
        all_pins = sorted(set(b["pinNets"]) | set(a["pinNets"]), key=natural_pin_sort_key)
        for pnum in all_pins:
            bnet = b["pinNets"].get(pnum, "")
            anet = a["pinNets"].get(pnum, "")
            if bnet != anet:
                fails.append(
                    {
                        "code": "PIN_NET_CHANGED",
                        "designator": des,
                        "pin": pnum,
                        "before": bnet or "NC",
                        "after": anet or "NC",
                        "reason": f"Pin {des}.{pnum} net changed ({bnet or 'NC'} -> {anet or 'NC'}) after update",
                    }
                )

    ok = len(fails) == 0
    payload = {
        "ok": ok,
        "blockEco": not ok,
        "command": "component-integrity",
        "beforeCount": len(before),
        "afterCount": len(after),
        "expectedSwaps": sorted(expected_swaps),
        "fails": fails,
        "warnings": warns,
    }
    text_lines = [
        f"Source Component Integrity Check: {'PASS' if ok else 'FAIL (BLOCK ECO)'}",
        f"  Before: {len(before)}, After: {len(after)}, Fails: {len(fails)}, Warnings: {len(warns)}",
    ]
    for f in fails:
        text_lines.append(f"  [FAIL] {f}")
    for w in warns:
        text_lines.append(f"  [WARN] {w}")
    return emit(payload, args.text, text_lines)


# --------------------------------------------------------------- diff -------


def _parse_v3_log_file(path: Path) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    text = read_text_auto(path)
    deleted_docs: Set[str] = set()
    state: Dict[Tuple[str, str, str], Tuple[int, str, int, Optional[Dict[str, Any]]]] = {}
    cur_doc_id = path.name
    cur_client = ""

    for line_idx, raw_line in enumerate(text.splitlines()):
        line = raw_line.strip()
        if not line or "||" not in line:
            continue
        hdr_s, rest = line.split("||", 1)
        body_s = rest[:-1] if rest.endswith("|") else rest
        try:
            hdr = json.loads(hdr_s)
        except json.JSONDecodeError:
            continue
        if not isinstance(hdr, dict):
            continue
        rec_type = str(hdr.get("type") or "")
        rec_id = str(hdr.get("id") or "")
        ticket = int(hdr.get("ticket") or 0)

        is_deleted = False
        body_obj: Any = None
        bs = body_s.strip()
        if bs == "" or bs == '""' or bs == "null":
            is_deleted = True
        else:
            try:
                body_obj = json.loads(bs)
                if body_obj is None or body_obj == "":
                    is_deleted = True
            except json.JSONDecodeError:
                continue

        if rec_type in ("DOCHEAD", "DOCTYPE"):
            cur_doc_id = rec_id or (str(body_obj.get("uuid") or "") if isinstance(body_obj, dict) else path.name) or path.name
            cur_client = str(body_obj.get("client") or "") if isinstance(body_obj, dict) else ""
            continue
        if rec_type == "DELETE_DOC":
            deleted_docs.add(rec_id or cur_doc_id)
            continue

        key = (cur_doc_id, rec_type, rec_id)
        prev = state.get(key)
        replace = False
        if prev is None or ticket > prev[0]:
            replace = True
        elif ticket == prev[0]:
            if cur_client and prev[1] and cur_client < prev[1]:
                replace = True
            elif cur_client == prev[1] and line_idx >= prev[2]:
                replace = True
        if replace:
            state[key] = (
                ticket,
                cur_client,
                line_idx,
                None if is_deleted else (body_obj if isinstance(body_obj, dict) else {"value": body_obj}),
            )

    live: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for key, (_, _, _, payload) in state.items():
        if key[0] in deleted_docs or payload is None:
            continue
        live[key] = payload
    return live


def _extract_project_snapshot(target: Path) -> Dict[str, Any]:
    if target.is_file() and target.suffix.lower() == ".eprj3":
        target = target.parent

    if target.is_file() and target.suffix.lower() in (".net", ".json"):
        nl = parse_netlist(target)
        return {
            "kind": f"netlist:{nl['format']}",
            "components": nl["components"],
            "nets": {k: sorted(f"{p['designator']}-{p['pin']}" for p in v) for k, v in nl["nets"].items()},
        }

    v3_files: List[Path] = []
    if target.is_dir():
        for ext in ("*.esch2", "*.epcb2", "*.epan2"):
            v3_files.extend(p for p in target.rglob(ext) if "tmp" not in p.parts and ".git" not in p.parts)
        v3_files.sort()
    elif target.is_file():
        v3_files = [target]
    else:
        raise ValueError(f"Diff target not found: {target}")

    comps_by_id: Dict[Tuple[str, str], Dict[str, Any]] = {}
    attrs_by_parent: Dict[Tuple[str, str], Dict[str, str]] = {}
    nets_seen: Set[str] = set()

    for vf in v3_files:
        live = _parse_v3_log_file(vf)
        for (doc_id, rtype, rid), body in live.items():
            utype = rtype.upper()
            if utype in ("COMPONENT", "SCH_COMPONENT", "PCB_COMPONENT"):
                comps_by_id[(doc_id, rid)] = {
                    "id": rid,
                    "doc": doc_id,
                    "type": rtype,
                    "attrs": {},
                    "pos": [body.get("x"), body.get("y")],
                    "rotation": body.get("rotation"),
                }
            elif utype == "ATTR":
                parent = str(body.get("parentId") or body.get("parent") or "")
                k = str(body.get("key") or body.get("name") or "")
                v = str(body.get("value") or body.get("val") or "")
                if parent and k:
                    attrs_by_parent.setdefault((doc_id, parent), {})[k] = v
                if k.upper() == "NET" and v:
                    nets_seen.add(v)
            elif isinstance(body.get("net"), str) and body["net"]:
                nets_seen.add(body["net"])

    named_components: Dict[str, Dict[str, Any]] = {}
    for key, comp in comps_by_id.items():
        attrs = attrs_by_parent.get(key, {})
        comp["attrs"] = attrs
        des = attrs.get("Designator") or attrs.get("designator") or attrs.get("Name") or comp["id"]
        label = des
        idx = 2
        while label in named_components:
            label = f"{des}#{idx}"
            idx += 1
        named_components[label] = {
            "value": attrs.get("Value") or attrs.get("Name") or "",
            "footprint": attrs.get("Footprint") or "",
            "lcsc": attrs.get("Supplier Part") or attrs.get("LCSC") or "",
            "attrs": {k: v for k, v in sorted(attrs.items()) if k not in ("Unique ID",)},
        }

    return {
        "kind": "eprj3-v3",
        "filesScanned": len(v3_files),
        "components": named_components,
        "nets": {n: [] for n in sorted(nets_seen)},
    }


def cmd_diff(args: argparse.Namespace) -> int:
    old_snap = _extract_project_snapshot(Path(args.old))
    new_snap = _extract_project_snapshot(Path(args.new))

    old_c, new_c = old_snap["components"], new_snap["components"]
    added_c = sorted(set(new_c) - set(old_c))
    removed_c = sorted(set(old_c) - set(new_c))
    changed_c: List[Dict[str, Any]] = []
    for k in sorted(set(old_c) & set(new_c)):
        if old_c[k] != new_c[k]:
            changed_c.append({"designator": k, "old": old_c[k], "new": new_c[k]})

    old_n, new_n = old_snap["nets"], new_snap["nets"]
    added_n = sorted(set(new_n) - set(old_n))
    removed_n = sorted(set(old_n) - set(new_n))
    changed_n: List[Dict[str, Any]] = []
    for n in sorted(set(old_n) & set(new_n)):
        if old_n[n] != new_n[n]:
            changed_n.append(
                {
                    "net": n,
                    "addedPins": sorted(set(new_n[n]) - set(old_n[n])),
                    "removedPins": sorted(set(old_n[n]) - set(new_n[n])),
                }
            )

    payload = {
        "ok": True,
        "command": "diff",
        "oldKind": old_snap["kind"],
        "newKind": new_snap["kind"],
        "components": {"added": added_c, "removed": removed_c, "changed": changed_c},
        "nets": {"added": added_n, "removed": removed_n, "changed": changed_n},
    }
    text_lines = [
        f"Semantic Hardware Diff ({old_snap['kind']} -> {new_snap['kind']})",
        f"  Components: +{len(added_c)} / -{len(removed_c)} / ~{len(changed_c)}",
        f"  Nets      : +{len(added_n)} / -{len(removed_n)} / ~{len(changed_n)}",
    ]
    if added_c:
        text_lines.append(f"  + Components: {', '.join(added_c[:30])}")
    if removed_c:
        text_lines.append(f"  - Components: {', '.join(removed_c[:30])}")
    for ch in changed_c[:20]:
        text_lines.append(f"  ~ Component {ch['designator']}: {ch['old'].get('value','')} -> {ch['new'].get('value','')}")
    if added_n:
        text_lines.append(f"  + Nets: {', '.join(added_n[:30])}")
    if removed_n:
        text_lines.append(f"  - Nets: {', '.join(removed_n[:30])}")
    return emit(payload, args.text, text_lines)


# -------------------------------------------------------------- pinmap ------


def _c_macro_segment(raw: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", raw.strip()).strip("_").upper()
    return s or "UNNAMED"


def _c_macro_ident(raw: str) -> str:
    s = _c_macro_segment(raw)
    if s[0].isdigit():
        s = f"PIN_{s}"
    return s


def cmd_pinmap(args: argparse.Namespace) -> int:
    parsed = parse_netlist(Path(args.file))
    mcu = args.mcu.strip()

    # Never silently ignore partial netlist parse errors in pinmap!
    if parsed["skippedComponentCount"] > 0 or parsed["skippedEntryCount"] > 0 or parsed["parseErrors"]:
        payload = {
            "ok": False,
            "command": "pinmap",
            "mcu": mcu,
            "format": parsed["format"],
            "skippedComponentCount": parsed["skippedComponentCount"],
            "skippedEntryCount": parsed["skippedEntryCount"],
            "parseErrors": parsed["parseErrors"][:20],
            "error": "Netlist had partial parse errors; refusing to export potentially truncated pinmap",
        }
        return emit(
            payload,
            args.text,
            [f"Pinmap FAIL for {mcu}: partial netlist parse errors ({parsed['parseErrors'][:5]})"],
        )

    pins: List[Dict[str, str]] = []
    for net_name, entries in sorted(parsed["nets"].items()):
        for e in entries:
            if e["designator"].upper() == mcu.upper():
                pins.append({"pin": e["pin"], "pinName": e.get("pinName", ""), "net": net_name})

    pins.sort(key=lambda item: natural_pin_sort_key(item["pin"]))

    if args.format == "json":
        out_str = json.dumps(
            {
                "ok": len(pins) > 0,
                "mcu": mcu,
                "format": parsed["format"],
                "parsedPinCount": parsed["parsedPinCount"],
                "pinCount": len(pins),
                "pins": pins,
            },
            indent=2,
            ensure_ascii=False,
        )
    elif args.format == "md":
        lines = [f"# {mcu} Pinout Map", "", "| Pin | Pin Name | Net |", "| :---: | :--- | :--- |"]
        for p in pins:
            lines.append(f"| `{p['pin']}` | `{p['pinName'] or '-'}` | `{p['net']}` |")
        out_str = "\n".join(lines) + "\n"
    else:
        guard = f"BOARD_PINS_{_c_macro_segment(mcu)}_H"
        lines = [
            "/* Auto-generated from EasyEDA Pro netlist by audit_artifacts.py pinmap */",
            f"#ifndef {guard}",
            f"#define {guard}",
            "",
        ]
        used_macros: Dict[str, int] = {}
        for p in pins:
            base = _c_macro_ident(f"PIN_{_c_macro_segment(mcu)}_{_c_macro_segment(p['net'])}")
            cnt = used_macros.get(base, 0) + 1
            used_macros[base] = cnt
            macro = base if cnt == 1 else f"{base}_{cnt}"
            val_str = p["pinName"] or p["pin"]
            lines.append(f'#define {macro:<40} "{val_str}"  /* pin {p["pin"]}, net {p["net"]} */')
        lines.extend(["", f"#endif /* {guard} */", ""])
        out_str = "\n".join(lines)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(out_str, encoding="utf-8")
        return emit(
            {"ok": len(pins) > 0, "command": "pinmap", "mcu": mcu, "pinCount": len(pins), "out": out_path.as_posix()},
            args.text,
            [f"Pinmap exported for {mcu}: {len(pins)} pin(s) -> {out_path.as_posix()}"],
        )

    print(out_str, end="" if out_str.endswith("\n") else "\n")
    return 0 if len(pins) > 0 else 1


# ------------------------------------------------------------- manifest -----


def _classify_release_file(rel: str) -> str:
    low = rel.lower()
    if "gerber" in low or low.endswith((".zip", ".gtl", ".gbl", ".gko", ".drl")):
        return "gerber"
    if "bom" in low and low.endswith(".html"):
        return "ibom"
    if "bom" in low:
        return "bom"
    if any(k in low for k in ("cpl", "pick", "pnp", "pos", "coord", "坐标")):
        return "cpl"
    if low.endswith((".step", ".stp", ".obj", ".wrl")):
        return "3d"
    if low.endswith(".pdf"):
        return "pdf"
    if low.endswith((".net", ".json")) and "net" in low:
        return "netlist"
    if low.endswith((".png", ".jpg", ".jpeg", ".svg")):
        return "image"
    return "other"


def cmd_manifest(args: argparse.Namespace) -> int:
    rel_dir = Path(args.dir).resolve()
    if not rel_dir.is_dir():
        raise ValueError(f"Release directory not found: {rel_dir}")
    out_resolved = Path(args.out).resolve() if args.out else None

    entries: List[Dict[str, Any]] = []
    for p in sorted(rel_dir.rglob("*")):
        if not p.is_file():
            continue
        if out_resolved is not None and p.resolve() == out_resolved:
            continue
        if p.name in (".DS_Store", "Thumbs.db"):
            continue
        rel = p.relative_to(rel_dir).as_posix()
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        entries.append(
            {
                "path": rel,
                "category": _classify_release_file(rel),
                "bytes": p.stat().st_size,
                "sha256": h.hexdigest(),
            }
        )

    payload = {
        "ok": len(entries) > 0,
        "command": "manifest",
        "releaseDir": rel_dir.as_posix(),
        "fileCount": len(entries),
        "files": entries,
    }
    if out_resolved is not None:
        out_resolved.parent.mkdir(parents=True, exist_ok=True)
        out_resolved.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    text_lines = [f"Release Manifest ({len(entries)} files) -> {out_resolved.as_posix() if out_resolved else 'stdout'}"]
    for e in entries:
        text_lines.append(f"  [{e['category']:<7}] {e['sha256'][:12]}  {e['bytes']:>9} B  {e['path']}")
    return emit(payload, args.text, text_lines)


# ----------------------------------------- PCB evaluation & scoring (v2.2) ---


def cmd_snapshot_check(args: argparse.Namespace) -> int:
    rep = validate_snapshot(Path(args.file), strict=args.strict)
    snap = rep["snapshot"]
    if args.emit_normalized:
        out_p = Path(args.emit_normalized)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(snap, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    payload = {
        "ok": rep["ok"],
        "command": "snapshot-check",
        "schemaVersion": rep["schemaVersion"],
        "contentDigest": rep["contentDigest"],
        "originalUnit": rep["originalUnit"],
        "originMm": rep["originMm"],
        "completeness": rep["completeness"],
        "failCount": len(rep["fails"]),
        "warnCount": len(rep["warnings"]),
        "fails": rep["fails"],
        "warnings": rep["warnings"],
    }
    if args.include_snapshot:
        payload["snapshot"] = snap
    if args.emit_normalized:
        payload["normalizedOut"] = Path(args.emit_normalized).as_posix()

    comp = rep["completeness"]
    text_lines = [
        f"PCB Snapshot Check ({rep['schemaVersion']}): {'PASS' if rep['ok'] else 'FAIL'}",
        f"  Digest: {rep['contentDigest'][:16]}... | Unit: {rep['originalUnit']} -> mm | Origin: {rep['originMm']}",
        f"  Complete: {comp['complete']} | Present: {len(comp['presentSections'])} | Missing: {comp['missingSections']}",
        f"  Supports: {comp['supportsAnalysis']}",
    ]
    for f in rep["fails"]:
        text_lines.append(f"  [FAIL] {f.get('code')}: {f.get('message') or f}")
    for w in rep["warnings"]:
        text_lines.append(f"  [WARN] {w.get('code')}: {w.get('message') or w}")
    return emit(payload, args.text, text_lines)


def cmd_constraints_check(args: argparse.Namespace) -> int:
    snap = load_pcb_snapshot(Path(args.snapshot)) if args.snapshot else None
    k_des: Optional[Set[str]] = None
    k_nets: Optional[Set[str]] = None
    if args.netlist:
        nl = parse_netlist(Path(args.netlist))
        k_des = set(nl["components"].keys())
        k_nets = set(nl["nets"].keys())
    rep = validate_constraints(Path(args.file), snapshot=snap, known_designators=k_des, known_nets=k_nets)
    payload = {
        "ok": rep["ok"],
        "command": "constraints-check",
        "schemaVersion": rep["schemaVersion"],
        "ruleVersion": rep["ruleVersion"],
        "boardProfile": rep["boardProfile"],
        "activeCount": rep["activeCount"],
        "notApplicableCount": rep["notApplicableCount"],
        "pendingConflictCount": rep["pendingConflictCount"],
        "pendingConflicts": rep["pendingConflicts"],
        "failCount": len(rep["fails"]),
        "warnCount": len(rep["warnings"]),
        "fails": rep["fails"],
        "warnings": rep["warnings"],
    }
    text_lines = [
        f"PCB Constraints Check ({rep['ruleVersion'] or 'unversioned'}): {'PASS' if rep['ok'] else 'FAIL'}",
        f"  Active: {rep['activeCount']}, N/A: {rep['notApplicableCount']}, PendingConflicts: {rep['pendingConflictCount']}",
    ]
    for f in rep["fails"]:
        text_lines.append(f"  [FAIL] {f.get('code')}: {f.get('message') or f}")
    for c in rep["pendingConflicts"]:
        text_lines.append(f"  [CONFLICT] {c.get('code')}: {c.get('message') or c}")
    for w in rep["warnings"]:
        text_lines.append(f"  [WARN] {w.get('code')}: {w.get('message') or w}")
    return emit(payload, args.text, text_lines)


def cmd_trace_audit(args: argparse.Namespace) -> int:
    nets_filter: Optional[List[str]] = None
    if args.net:
        nets_filter = []
        for entry in args.net:
            nets_filter.extend(tok.strip() for tok in entry.split(",") if tok.strip())
    pairs_req: Optional[List[Tuple[str, str]]] = None
    if args.pairs:
        pairs_req = []
        for entry in args.pairs:
            for item in entry.split(","):
                tok = item.strip()
                if not tok:
                    continue
                if ":" not in tok:
                    raise ValueError(f"Invalid --pairs item '{tok}' (expected FROM:TO, e.g. JP1.1:U2.4)")
                a, b = tok.split(":", 1)
                pairs_req.append((a.strip(), b.strip()))
    c_data = load_constraints(Path(args.constraints)) if args.constraints else None
    rep = analyze_traces(
        Path(args.file),
        nets_filter=nets_filter,
        pairs=pairs_req,
        constraints_data=c_data,
        detour_threshold=args.detour_threshold,
        tol_mm=args.tol_mm,
    )
    payload = {"command": "trace-audit", **rep}
    s = rep["summary"]
    text_lines = [
        f"Trace Graph Audit: {'PASS' if rep['ok'] else 'FAIL'} (verified={rep['verified']})",
        (
            f"  Nets: {s['analyzedNetCount']} | Open: {s['openNetCount']} | "
            f"PlaneConnected: {s['planeConnectedNetCount']} | FlaggedDetours: {s['flaggedDetourCount']} | "
            f"GroundSplits: {s['groundSplitCrossingCount']} (verified={s['groundSplitAuditVerified']})"
        ),
    ]
    for pr in rep.get("pairs", [])[:12]:
        ex = f" exempt={pr['exceptions']}" if pr["exceptions"] else ""
        text_lines.append(
            f"  [PAIR] {pr['net']} {pr['from']}->{pr['to']}: status={pr['status']} "
            f"copper={pr['shortestConnectedPathMm']}mm straight={pr['straightLineMm']}mm "
            f"detour={pr['detourRatio']}x vias={pr['pathViaCount']}{ex}"
        )
    for a in rep.get("anomalies", [])[:15]:
        text_lines.append(f"  [ANOMALY] {a.get('code')}: {a.get('message')}")
    return emit(payload, args.text, text_lines)


def cmd_pcb_score(args: argparse.Namespace) -> int:
    ext = json.loads(read_text_auto(Path(args.metrics))) if args.metrics else None
    w_cfg = json.loads(read_text_auto(Path(args.weights))) if args.weights else None
    req_ev = json.loads(read_text_auto(Path(args.required_evidence))) if args.required_evidence else None
    decl_roles = json.loads(read_text_auto(Path(args.declared_roles))) if args.declared_roles else None
    dec_pairs = _load_json_list(args.decoupling_pairs, "--decoupling-pairs", wrap_key="decouplingPairs") if args.decoupling_pairs else None
    shared_caps = [tok.strip() for e in (args.allow_shared_cap or []) for tok in e.split(",") if tok.strip()] or None
    rep = score_pcb(
        Path(args.snapshot) if args.snapshot else None,
        constraints_or_path=Path(args.constraints) if args.constraints else None,
        stage=args.stage,
        external_metrics=ext,
        weights=w_cfg,
        weight_profile=args.weight_profile,
        rule_version=args.rule_version,
        design_id=args.design_id,
        candidate_id=args.candidate_id,
        board_profile=args.board_profile,
        required_evidence=req_ev,
        declared_roles=decl_roles,
        declared_decoupling_pairs=dec_pairs,
        allow_shared_decoupling_caps=shared_caps,
    )
    payload = {"command": "pcb-score", **rep}
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return emit(payload, args.text, format_score_text(rep))


def cmd_pcb_compare(args: argparse.Namespace) -> int:
    reports = []
    for f in args.reports:
        raw = json.loads(read_text_auto(Path(f)))
        if not isinstance(raw, dict) or raw.get("schemaVersion") != "pcb-score/1.0":
            raise ValueError(f"File '{f}' is not a valid pcb-score/1.0 report")
        reports.append(raw)
    rep = compare_pcb_candidates(reports)
    payload = {"command": "pcb-compare", **rep}
    return emit(payload, args.text, format_compare_text(rep))


def _load_json_dict(path_str: str, flag_name: str) -> Dict[str, Any]:
    raw = json.loads(read_text_auto(Path(path_str)))
    if not isinstance(raw, dict):
        raise ValueError(f"{flag_name} must be a JSON object (got {type(raw).__name__}): {path_str}")
    return raw


def _load_json_list(path_str: str, flag_name: str, wrap_key: Optional[str] = None) -> List[Any]:
    raw = json.loads(read_text_auto(Path(path_str)))
    if isinstance(raw, list):
        return raw
    if wrap_key and isinstance(raw, dict) and isinstance(raw.get(wrap_key), list):
        return raw[wrap_key]
    hint = f" or object with '{wrap_key}' array" if wrap_key else ""
    raise ValueError(f"{flag_name} must be a JSON array{hint} (got {type(raw).__name__}): {path_str}")


def cmd_routing_strategy(args: argparse.Namespace) -> int:
    locks = [tok.strip() for e in (args.lock_net or []) for tok in e.split(",") if tok.strip()] or None
    decl_roles = json.loads(read_text_auto(Path(args.declared_roles))) if args.declared_roles else None
    series_c = [tok.strip() for e in (args.series_resistor or []) for tok in e.split(",") if tok.strip()] or None
    diff_p = _load_json_list(args.diff_pairs, "--diff-pairs", wrap_key="differentialPairs") if args.diff_pairs else None
    rep = build_routing_strategy(
        Path(args.file),
        constraints_or_path=Path(args.constraints) if args.constraints else None,
        topology=args.topology,
        manual_locked_nets=locks,
        declared_roles=decl_roles,
        series_components=series_c,
        differential_pairs=diff_p,
    )
    payload = {"command": "routing-strategy", **rep}
    lines = [
        f"Routing Strategy ({rep['topology']['topology']}): {'PASS' if rep['ok'] else 'WARN/FAIL'}",
        f"  Locked nets ({len(rep['lockedNets'])}): {rep['lockedNets']}",
        f"  Autoroute allowed ({len(rep['autorouteAllowedNets'])}): {rep['autorouteAllowedNets']}",
        f"  Unknown nets ({len(rep['unknownNets'])}): {rep['unknownNets']} | Role conflicts: {len(rep['roleConflicts'])}",
        f"  Signal chains: {rep['signalChains'].get('chainCount', 0)} | Diff pairs: {rep['differentialPairs'].get('pairCount', 0)}",
        f"  Missing protocol params: {len(rep['missingProtocolParams'])}, Topology checks: {len(rep['topologyChecks'])}",
    ]
    return emit(payload, args.text, lines)


def cmd_return_path_audit(args: argparse.Namespace) -> int:
    nets_f = [tok.strip() for e in (args.net or []) for tok in e.split(",") if tok.strip()] or None
    dpairs = _load_json_list(args.decoupling_pairs, "--decoupling-pairs", wrap_key="decouplingPairs") if args.decoupling_pairs else None
    rep = analyze_return_path(
        Path(args.file),
        critical_nets=nets_f,
        decoupling_pairs=dpairs,
        min_bridge_mm=args.min_bridge_mm,
        stitch_radius_mm=args.stitch_radius_mm,
        antipad_clearance_mm=args.antipad_clearance_mm,
    )
    payload = {"command": "return-path-audit", **rep}
    s = rep["summary"]
    lines = [
        f"Return Path Audit: {'PASS' if rep['ok'] else 'FAIL'} (verified={rep['verified']})",
        (
            f"  Islands={s['floatingIslandCount']} Bridges={s['narrowBridgeCount']} "
            f"FloatingVias={s['unconnectedStitchingViaCount']} Splits={s['referenceInterruptionCount']} "
            f"LayerChangeIssues={s['layerChangeReturnIssueCount']}"
        ),
    ]
    return emit(payload, args.text, lines)


def cmd_power_pdn_audit(args: argparse.Namespace) -> int:
    budgets = _load_json_list(args.budgets, "--budgets", wrap_key="budgets")
    rep = analyze_power_pdn(Path(args.file), budgets, temp_c=args.temp_c)
    payload = {"command": "power-pdn-audit", **rep}
    lines = [
        f"Power PDN Audit (T={args.temp_c}C): {'PASS' if rep['ok'] else 'FAIL'} (verified={rep['verified']})",
        f"  Nets={len(rep['nets'])}, Unknowns={len(rep['unknownItems'])}, Proof={rep['thermalAndSafetyProof']}",
    ]
    return emit(payload, args.text, lines)


def cmd_trace_optimize(args: argparse.Namespace) -> int:
    if args.apply_copy:
        in_resolved = Path(args.file).resolve()
        out_resolved = Path(args.apply_copy).resolve()
        if out_resolved == in_resolved:
            raise ValueError("--apply-copy must point to a distinct copy path (never overwrite original snapshot in place)")
        rep = apply_trace_optimizations(
            in_resolved,
            constraints_or_path=Path(args.constraints) if args.constraints else None,
            authorized_copy=True,
            min_clearance_mm=args.min_clearance_mm,
            min_gain_mm=args.min_gain_mm,
        )
        out_resolved.parent.mkdir(parents=True, exist_ok=True)
        out_resolved.write_text(json.dumps(rep["snapshot"], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        payload = {"command": "trace-optimize", **{k: v for k, v in rep.items() if k != "snapshot"}, "outputCopy": out_resolved.as_posix()}
    else:
        rep = plan_trace_optimizations(
            Path(args.file),
            constraints_or_path=Path(args.constraints) if args.constraints else None,
            min_clearance_mm=args.min_clearance_mm,
            min_gain_mm=args.min_gain_mm,
        )
        payload = {"command": "trace-optimize", **rep}
    lines = [
        f"Trace Optimize ({payload.get('mode', 'dry_run')}): proposals={payload['proposalCount']}, "
        f"rejected={payload['rejectedCount']}, dCopper={payload['totalCopperDeltaMm']} mm, dVias={payload['totalViaDelta']}"
    ]
    return emit(payload, args.text, lines)


def cmd_layout_partition(args: argparse.Namespace) -> int:
    m_map = _load_json_dict(args.manual_map, "--manual-map") if args.manual_map else None
    i_spec = _load_json_dict(args.interfaces, "--interfaces") if args.interfaces else None
    rep = analyze_layout_partitions(Path(args.file), manual_assignments=m_map, interface_specs=i_spec)
    if args.svg_out:
        p = Path(args.svg_out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(rep["svg"], encoding="utf-8")
    payload = {"command": "layout-partition", **{k: v for k, v in rep.items() if k != "svg"}}
    if args.svg_out:
        payload["svgOut"] = Path(args.svg_out).as_posix()
    lines = [
        f"Layout Partition: {'PASS' if rep['ok'] else 'CONFLICT'} | Groups={len(rep['groups'])} | "
        f"FixedInterfaces={len(rep['fixedInterfaces'])} | Conflicts={len(rep['conflicts'])}"
    ]
    return emit(payload, args.text, lines)


def cmd_orientation_opt(args: argparse.Namespace) -> int:
    ang = _load_json_dict(args.angles, "--angles") if args.angles else None
    plim = _load_json_list(args.pair_limits, "--pair-limits", wrap_key="pairLimits") if args.pair_limits else None
    rep = optimize_orientations(Path(args.file), allowed_angles_by_des=ang, key_pair_limits_mm=plim)
    payload = {"command": "orientation-opt", **rep}
    lines = [
        f"Orientation Opt (read-only): evaluated={rep['evaluatedCount']}, "
        f"recommendedChanges={rep['recommendedChangeCount']}, skipped={rep['skippedCount']}"
    ]
    return emit(payload, args.text, lines)


def cmd_assembly_audit(args: argparse.Namespace) -> int:
    specs = _load_json_dict(args.specs, "--specs") if args.specs else None
    rep = audit_mechanical_assembly(Path(args.file), profile=args.profile, mechanical_specs=specs)
    if args.svg_out:
        p = Path(args.svg_out)
        p.parent.mkdir(parents=True, exist_ok=True)
        svg_text = rep.get("silkscreenPreviewSvg") or (
            '<svg xmlns="http://www.w3.org/2000/svg" width="360" height="80" viewBox="0 0 360 80">'
            '<rect width="100%" height="100%" fill="#0f172a"/>'
            '<text x="16" y="44" fill="#94a3b8" font-size="11" font-family="monospace">'
            'No silkscreen relocations required</text></svg>'
        )
        p.write_text(svg_text, encoding="utf-8")
    payload = {"command": "assembly-audit", **{k: v for k, v in rep.items() if k != "silkscreenPreviewSvg"}}
    if args.svg_out:
        payload["svgOut"] = Path(args.svg_out).as_posix()
    s = rep["summary"]
    lines = [
        f"Mechanical/Assembly Audit ({args.profile}): {'PASS' if rep['ok'] else 'FAIL'} | "
        f"errors={s['errorCount']} warnings={s['warningCount']} 3D={rep['3dInterferenceExcluded']}"
    ]
    return emit(payload, args.text, lines)


def cmd_layout_explore(args: argparse.Namespace) -> int:
    cp4_fb = _load_json_dict(args.cp4_feedback, "--cp4-feedback") if args.cp4_feedback else None
    rep = explore_layout_candidates(
        Path(args.file),
        constraints_or_path=Path(args.constraints) if args.constraints else None,
        seed=args.seed,
        max_candidates=args.max_candidates,
        time_budget_sec=args.time_budget,
        cp4_feedback=cp4_fb,
    )
    if args.svg_dir:
        d = Path(args.svg_dir)
        d.mkdir(parents=True, exist_ok=True)
        for c in rep["candidates"]:
            (d / f"{c['candidateId']}.svg").write_text(c["svg"], encoding="utf-8")
    clean_cands = [{k: v for k, v in c.items() if k != "svg"} for c in rep["candidates"]]
    payload = {"command": "layout-explore", **rep, "candidates": clean_cands}
    lines = [
        f"Layout Explore ({rep['evaluationStage']}, seed={rep['seed']}): recommended={rep['recommendedCandidateId']} | "
        f"shortlisted={len(clean_cands)} eliminated={len(rep['eliminated'])} | trialRouted={rep['trialRoutingPerformed']}"
    ]
    return emit(payload, args.text, lines)


def cmd_pcb_review(args: argparse.Namespace) -> int:
    budgets = _load_json_list(args.budgets, "--budgets", wrap_key="budgets") if args.budgets else None
    specs = _load_json_dict(args.specs, "--specs") if args.specs else None
    silk = _load_json_list(args.silkscreen, "--silkscreen", wrap_key="silkscreen") if args.silkscreen else None
    prod = _load_json_dict(args.production_audit, "--production-audit") if args.production_audit else None
    rep = generate_pcb_review(
        Path(args.file),
        constraints_or_path=Path(args.constraints) if args.constraints else None,
        stage=args.stage,
        power_budgets=budgets,
        assembly_profile=args.profile,
        mechanical_specs=specs,
        silkscreen_items=silk,
        production_audit=prod,
        revision_label=args.revision,
    )
    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(rep["markdown"], encoding="utf-8")
    if args.out_svg:
        Path(args.out_svg).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_svg).write_text(rep["svg"], encoding="utf-8")
    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(json.dumps(rep, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    diff_res = None
    if args.compare:
        old_rep = _load_json_dict(args.compare, "--compare")
        diff_res = compare_pcb_revisions(old_rep, rep)
        if args.compare_svg:
            Path(args.compare_svg).parent.mkdir(parents=True, exist_ok=True)
            Path(args.compare_svg).write_text(diff_res["comparisonSvg"], encoding="utf-8")
        diff_res = {k: v for k, v in diff_res.items() if k != "comparisonSvg"}

    payload = {
        "command": "pcb-review",
        **{k: v for k, v in rep.items() if k not in ("svg", "markdown")},
    }
    if diff_res is not None:
        payload["revisionDiff"] = diff_res
        payload["ok"] = bool(rep["ok"] and diff_res["ok"])
    c = rep["counts"]
    lines = [
        f"PCB Review [{rep['stage']}] {rep['designId']} ({rep['revisionLabel']}): {rep['scoreReport']['verdict']}",
        f"  Errors={c['actualErrorCount']} Risks={c['heuristicRiskCount']} Manual={c['manualReviewCount']} CoverageGaps={c['coverageGapCount']}",
    ]
    if diff_res:
        ds = diff_res["summary"]
        lines.append(
            f"  Diff ({diff_res['fromRevision']}->{diff_res['toRevision']}): "
            f"resolved={ds['resolvedCount']} added={ds['addedCount']} unchanged={ds['unchangedCount']} evidence_lost={ds['evidenceLostCount']}"
        )
    return emit(payload, args.text, lines)


def cmd_template_check(args: argparse.Namespace) -> int:
    if args.instantiate:
        ports = _load_json_dict(args.ports, "--ports") if args.ports else {}
        rep = instantiate_template(
            Path(args.file),
            args.instantiate,
            ports,
            selected_device=args.device,
            selected_package=args.package,
            imu_axis_rotation_deg=args.imu_rot,
            live_library_verified=args.live_library_verified,
        )
        payload = {"command": "template-check", "mode": "instantiate", **rep}
        lines = [
            f"Template Instantiate '{rep['templateId']}' ({rep['instancePrefix']}): "
            f"reviewRequired={rep['reviewRequired']} localNets={len(rep['localNets'])}"
        ]
        return emit(payload, args.text, lines)

    rep = validate_template(Path(args.file))
    payload = {"command": "template-check", "mode": "validate", **rep}
    lines = [f"Template Validate '{rep['templateId']}': {'PASS' if rep['ok'] else 'FAIL'} (fails={len(rep['fails'])})"]
    return emit(payload, args.text, lines)


def cmd_spice_report(args: argparse.Namespace) -> int:
    spec = _load_json_dict(args.file, "spice-spec")
    rep = analyze_spice_simulation(spec, try_live_ngspice=args.live_ngspice)
    payload = {"command": "spice-report", **rep}
    lines = [
        f"SPICE Report ({rep['circuitName']}): status={rep['status']} verified={rep['verified']} "
        f"(analyticalSubstituted={rep['analyticalFormulaSubstituted']})"
    ]
    return emit(payload, args.text, lines)


def cmd_via_in_pad(args: argparse.Namespace) -> int:
    fab = _load_json_dict(args.fab_process, "--fab-process") if args.fab_process else None
    rep = audit_via_in_pad(Path(args.file), fabrication_process=fab)
    payload = {"command": "via-in-pad", **rep}
    s = rep["summary"]
    lines = [
        f"Via-in-Pad Audit (DRC-independent): {'PASS' if rep['ok'] else 'FAIL'}",
        f"  CheckedSMT={s['checkedSmtPadCount']} Findings={s['findingCount']} (drill={s['drillInPadCount']}, ring={s['annularRingOverlapCount']}) ExemptVIP={s['exemptedVipCount']} Thermal={s['thermalPadViaCount']}",
    ]
    for f in rep["findings"][:10]:
        lines.append(f"  [{f['severity'].upper()}] {f['message']}")
    return emit(payload, args.text, lines)


def cmd_sensor_audit(args: argparse.Namespace) -> int:
    specs = _load_json_dict(args.specs, "--specs") if args.specs else None
    env = _load_json_dict(args.motion_envelope, "--motion-envelope") if args.motion_envelope else None
    rep = audit_sensor_layout(Path(args.file), mechanical_specs=specs, motion_envelope=env)
    alerts: List[Dict[str, Any]] = []
    if args.compare:
        old_rep = _load_json_dict(args.compare, "--compare")
        old_fp = old_rep.get("revisionFingerprint") or (old_rep.get("sensorLayoutAudit") or {}).get("revisionFingerprint")
        alerts = compare_sensor_revisions(old_fp, rep.get("revisionFingerprint"))
    payload = {"command": "sensor-audit", **rep, "revisionAlerts": alerts}
    if alerts:
        payload["ok"] = False
    s = rep["summary"]
    lines = [
        f"Sensor Layout Audit: {'PASS' if payload['ok'] else 'REVIEW/FAIL'} | IMUs={s['imuCount']} Pairs={s['imuPairCount']} Mags={s['magnetometerCount']} Motion={rep['motionEnvelopeStatus']}",
        f"  Errors={s['errorCount']} Warnings={s['warningCount']} RevisionAlerts={len(alerts)}",
    ]
    for a in alerts[:10]:
        lines.append(f"  [REV-ALERT] {a['code']}: {a['message']}")
    return emit(payload, args.text, lines)


def cmd_decoupling_audit(args: argparse.Namespace) -> int:
    c_rep = validate_constraints(Path(args.constraints), snapshot=load_pcb_snapshot(Path(args.file))) if args.constraints else None
    dpairs = _load_json_list(args.pairs, "--pairs", wrap_key="decouplingPairs") if args.pairs else None
    shared = [tok.strip() for e in (args.allow_shared_cap or []) for tok in e.split(",") if tok.strip()] or None
    declared_roles = _load_json_dict(args.declared_roles, "--declared-roles") if args.declared_roles else None
    rep = analyze_decoupling_pairing(
        Path(args.file),
        constraints_rep=c_rep,
        declared_pairs=dpairs,
        allow_shared_caps=shared,
        declared_roles=declared_roles,
        stage=args.stage,
    )
    payload = {"command": "decoupling-audit", **rep}
    lines = [
        f"Decoupling Audit [{rep['stage']}]: status={rep['decouplingStatus']} passed={rep['decouplingPassed']}",
        f"  RequiredPins={rep['requiredPowerPinCount']} ConfirmedPairs={rep['confirmedPairCount']} Unpaired={rep['unpairedPinCount']} Ambiguous={len(rep['ambiguousItems'])} Conflicts={len(rep['conflicts'])}",
    ]
    return emit(payload, args.text, lines)


def cmd_project_audit(args: argparse.Namespace) -> int:
    exp_path = args.expected_state or args.before_snapshot
    got_path = args.reopened_state or args.after_reopen_snapshot
    if bool(exp_path) ^ bool(got_path):
        raise ValueError(
            "project-audit reopen comparison requires BOTH --expected-state/--before-snapshot AND --reopened-state/--after-reopen-snapshot"
        )

    checks: Dict[str, Any] = {}
    lines: List[str] = []

    if args.open_path:
        roots = [tok.strip() for e in (args.allowed_root or []) for tok in e.split(",") if tok.strip()] or None
        rep_open = validate_open_project_path(args.open_path, allowed_roots=roots)
        checks["open_path_guard"] = rep_open
        lines.append(f"Project Open Path Guard: {'PASS' if rep_open['ok'] else 'BLOCKED'} ({rep_open['code']}) -> {rep_open['resolvedPath']}")

    if exp_path and got_path:
        exp = _load_json_dict(exp_path, "--expected-state")
        got = _load_json_dict(got_path, "--reopened-state")
        rep_reopen = verify_reopen_consistency(exp, got)
        checks["reopen_consistency"] = rep_reopen
        lines.append(f"Project Reopen Consistency: {'PASS' if rep_reopen['ok'] else 'FAIL'} (mismatches={rep_reopen['mismatchCount']})")
        for mm in rep_reopen["mismatches"]:
            lines.append(f"  [MISMATCH] {mm['code']}: {mm['message']}")

    if args.project:
        rep_tree = audit_project_persistence(Path(args.project))
        checks["tree_persistence"] = rep_tree
        lines.append(
            f"Project Persistence Audit: {'PASS' if rep_tree['ok'] else 'BLOCKED'} (exportBlocked={rep_tree['exportBlocked']}, anomalies={rep_tree['anomalyCount']})"
        )
        for a in rep_tree["anomalies"]:
            lines.append(f"  [ANOMALY] {a['code']}: {a['message']}")

    if not checks:
        raise ValueError("project-audit requires <project> directory/.eprj3, OR --open-path, OR --expected-state + --reopened-state")

    if len(checks) == 1:
        only_mode, only_rep = next(iter(checks.items()))
        payload = {"command": "project-audit", "mode": only_mode, **only_rep}
        return emit(payload, args.text, lines)

    all_ok = all(bool(r.get("ok")) for r in checks.values())
    export_blocked = any(bool(r.get("exportBlocked")) or not bool(r.get("ok")) for r in checks.values())
    payload = {
        "command": "project-audit",
        "mode": "combined",
        "ok": all_ok,
        "exportBlocked": export_blocked,
        "checks": checks,
    }
    return emit(payload, args.text, lines)


# ------------------------------------------------------------------ main ----


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Offline EDA artifact auditor for EasyEDA Pro / JLCEDA Pro")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_nl = sub.add_parser("netlist", help="Semantic netlist audit (pinInfoMap/pins/canonical/Protel2)")
    p_nl.add_argument("file", help="Netlist file")
    p_nl.add_argument("--allow-mechanical-only", action="store_true", help="Exempt pure mechanical designs with 0 nets")
    p_nl.add_argument("--text", action="store_true")
    p_nl.set_defaults(func=cmd_netlist)

    p_bc = sub.add_parser("bom-cpl", help="Strict BOM + CPL cross-check with optional PCB baseline orientation check")
    p_bc.add_argument("--bom", required=True, help="BOM file path")
    p_bc.add_argument("--cpl", required=True, help="Pick-and-Place / CPL file path")
    p_bc.add_argument("--gerber", help="Optional Gerber ZIP/dir for exact outline bbox")
    p_bc.add_argument("--board-bbox", help="Optional exact bbox: xmin,ymin,xmax,ymax (mm)")
    p_bc.add_argument("--board-mm", help="Optional nominal board size WxH (mm, span check)")
    p_bc.add_argument("--pcb-ref", help="Optional PCB baseline JSON to verify placement, layer & orientation")
    p_bc.add_argument("--offset-config", help="Optional JSON map {byDesignator, byFootprint} of rotation offsets (deg)")
    p_bc.add_argument("--pos-tol-mm", type=float, default=0.15, help="Position tolerance vs PCB baseline (mm)")
    p_bc.add_argument("--angle-tol-deg", type=float, default=1.0, help="Rotation tolerance vs PCB baseline (deg)")
    p_bc.add_argument("--allow-symmetric-180", action="store_true", help="Allow 180-deg equivalence on non-polarized 2-pin passives")
    p_bc.add_argument("--text", action="store_true")
    p_bc.set_defaults(func=cmd_bom_cpl)

    p_pa = sub.add_parser("pcb-audit", help="Verify Schematic<->PCB pad nets and PCB<->CPL coordinates/orientation")
    p_pa.add_argument("--pcb-ref", required=True, help="PCB baseline JSON exported from editor")
    p_pa.add_argument("--netlist", help="Optional schematic netlist for pad-by-pad net parity check")
    p_pa.add_argument("--cpl", help="Optional CPL file for placement/layer/orientation parity check")
    p_pa.add_argument("--offset-config", help="Optional JSON map {byDesignator, byFootprint} of rotation offsets (deg)")
    p_pa.add_argument("--pos-tol-mm", type=float, default=0.15)
    p_pa.add_argument("--angle-tol-deg", type=float, default=1.0)
    p_pa.add_argument("--allow-symmetric-180", action="store_true")
    p_pa.add_argument("--text", action="store_true")
    p_pa.set_defaults(func=cmd_pcb_audit)

    p_ci = sub.add_parser("component-integrity", help="Check pre/post Source component update association integrity")
    p_ci.add_argument("--before", required=True, help="Pre-update component snapshot JSON")
    p_ci.add_argument("--after", required=True, help="Post-update component snapshot JSON")
    p_ci.add_argument("--expected-swap", help="Comma-separated designators intentionally swapped to a new part")
    p_ci.add_argument("--allow-added", help="Comma-separated designators intentionally added")
    p_ci.add_argument("--text", action="store_true")
    p_ci.set_defaults(func=cmd_component_integrity)

    p_gb = sub.add_parser("gerber", help="Verify Gerber ZIP or directory layers, drills & size")
    p_gb.add_argument("path", help="Gerber .zip file or directory")
    p_gb.add_argument("--layers", type=int, default=2, choices=[1, 2, 4, 6, 8, 10])
    p_gb.add_argument("--smt", action="store_true", help="Require paste-mask layer(s) for SMT")
    p_gb.add_argument("--text", action="store_true")
    p_gb.set_defaults(func=cmd_gerber)

    p_df = sub.add_parser("diff", help="Semantic hardware diff (.eprj3 V3 logs or netlists)")
    p_df.add_argument("old", help="Baseline .eprj3 dir/file or netlist")
    p_df.add_argument("new", help="Updated .eprj3 dir/file or netlist")
    p_df.add_argument("--text", action="store_true")
    p_df.set_defaults(func=cmd_diff)

    p_pm = sub.add_parser("pinmap", help="Export MCU pinmap to JSON, C header, or Markdown")
    p_pm.add_argument("file", help="Netlist file")
    p_pm.add_argument("--mcu", required=True, help="MCU designator (e.g. U1)")
    p_pm.add_argument("--format", choices=["json", "c", "md"], default="c")
    p_pm.add_argument("--out", help="Optional output file path")
    p_pm.add_argument("--text", action="store_true")
    p_pm.set_defaults(func=cmd_pinmap)

    p_mf = sub.add_parser("manifest", help="Generate SHA256 manifest for manufacturing release dir")
    p_mf.add_argument("dir", help="Release directory")
    p_mf.add_argument("--out", help="Output manifest JSON file path (excluded from self-hashing)")
    p_mf.add_argument("--text", action="store_true")
    p_mf.set_defaults(func=cmd_manifest)

    p_sc = sub.add_parser("snapshot-check", help="Validate & normalize PCB geometry snapshot (v1.0 or legacy pcb_baseline)")
    p_sc.add_argument("file", help="PCB snapshot or pcb_baseline JSON path")
    p_sc.add_argument("--strict", action="store_true", help="Treat missing sections/stale pours/missing pad coords as failures")
    p_sc.add_argument("--emit-normalized", help="Optional path to write canonical millimeter snapshot JSON")
    p_sc.add_argument("--include-snapshot", action="store_true", help="Include full normalized snapshot in JSON stdout")
    p_sc.add_argument("--text", action="store_true")
    p_sc.set_defaults(func=cmd_snapshot_check)

    p_cc = sub.add_parser("constraints-check", help="Validate traceable PCB layout/routing constraints (pcb-constraints/1.0)")
    p_cc.add_argument("file", help="Constraints JSON file")
    p_cc.add_argument("--snapshot", help="Optional PCB snapshot JSON for stale designator/net verification")
    p_cc.add_argument("--netlist", help="Optional schematic netlist for stale designator/net verification")
    p_cc.add_argument("--text", action="store_true")
    p_cc.set_defaults(func=cmd_constraints_check)

    p_ta = sub.add_parser("trace-audit", help="Analyze real copper connectivity, trace length, detour ratio, vias & branches")
    p_ta.add_argument("file", help="PCB geometry snapshot JSON file")
    p_ta.add_argument("--net", action="append", help="Filter to specific net(s) (repeatable or comma-separated)")
    p_ta.add_argument("--pairs", action="append", help="Endpoint pairs FROM:TO (repeatable or comma-separated, e.g. JP1.1:U2.4)")
    p_ta.add_argument("--constraints", help="Optional pcb-constraints/1.0 JSON for length-matching/pair annotations")
    p_ta.add_argument("--detour-threshold", type=float, default=1.8, help="Detour ratio screening threshold (default 1.8)")
    p_ta.add_argument("--tol-mm", type=float, default=0.02, help="Same-layer connection clustering tolerance in mm (default 0.02)")
    p_ta.add_argument("--text", action="store_true")
    p_ta.set_defaults(func=cmd_trace_audit)

    p_ps = sub.add_parser("pcb-score", help="Compute CP3/CP4 hard gates, coverage-separated conservative & verified scores")
    p_ps.add_argument("--snapshot", help="PCB geometry snapshot JSON path")
    p_ps.add_argument("--constraints", help="Optional pcb-constraints/1.0 JSON path")
    p_ps.add_argument("--stage", choices=["CP3", "CP4"], default="CP4", help="Evaluation stage (default CP4)")
    p_ps.add_argument("--metrics", help="Optional external/synthetic metrics JSON path")
    p_ps.add_argument("--weights", help="Optional category weight overrides JSON path")
    p_ps.add_argument("--weight-profile", default="default_2layer_v1", help="Weight profile identifier")
    p_ps.add_argument("--rule-version", help="Override ruleVersion label (e.g. builtin-2.0 or legacy builtin-1.0)")
    p_ps.add_argument("--design-id", help="Override designId label")
    p_ps.add_argument("--candidate-id", default="candidate", help="Candidate identifier for comparison")
    p_ps.add_argument("--board-profile", help="Optional board profile declaring required engineering evidence (#30)")
    p_ps.add_argument("--required-evidence", help="Optional JSON list/object of required engineering evidence items (#30)")
    p_ps.add_argument("--declared-roles", help="Optional JSON net-role declarations (#25)")
    p_ps.add_argument("--decoupling-pairs", help="Optional JSON confirmed decoupling pin-to-cap pairings (#32)")
    p_ps.add_argument("--allow-shared-cap", action="append", help="Authorized shared decoupling cap designator(s) (#32)")
    p_ps.add_argument("--out", help="Optional output path to save pcb-score/1.0 JSON")
    p_ps.add_argument("--text", action="store_true")
    p_ps.set_defaults(func=cmd_pcb_score)

    p_pc = sub.add_parser("pcb-compare", help="Compare 2+ pcb-score/1.0 reports under anti-gaming comparability gates")
    p_pc.add_argument("reports", nargs="+", help="Two or more pcb-score/1.0 JSON files")
    p_pc.add_argument("--text", action="store_true")
    p_pc.set_defaults(func=cmd_pcb_compare)

    p_rs = sub.add_parser("routing-strategy", help="Generate topology-aware critical-net routing order & lock policy (#15/#25)")
    p_rs.add_argument("file", help="PCB geometry snapshot JSON")
    p_rs.add_argument("--constraints", help="Optional pcb-constraints/1.0 JSON")
    p_rs.add_argument("--topology", choices=["buck", "boost", "generic"], help="Explicit converter topology")
    p_rs.add_argument("--lock-net", action="append", help="Additional net(s) to lock from autorouting (repeatable or comma-separated)")
    p_rs.add_argument("--declared-roles", help="Optional JSON net-role declarations (#25)")
    p_rs.add_argument("--series-resistor", action="append", help="Series termination resistor designator(s) (#26)")
    p_rs.add_argument("--diff-pairs", help="Optional JSON differential pair declarations (#27)")
    p_rs.add_argument("--text", action="store_true")
    p_rs.set_defaults(func=cmd_routing_strategy)

    p_rp = sub.add_parser("return-path-audit", help="Audit reference-plane continuity, bridges, islands & layer-change returns (#14)")
    p_rp.add_argument("file", help="PCB geometry snapshot JSON")
    p_rp.add_argument("--net", action="append", help="Filter to critical net(s) (repeatable or comma-separated)")
    p_rp.add_argument("--decoupling-pairs", help="Optional JSON list of decoupling pair specs {capPowerPad, icPowerPad, capGndPad, icGndPad}")
    p_rp.add_argument("--min-bridge-mm", type=float, default=1.0)
    p_rp.add_argument("--stitch-radius-mm", type=float, default=3.0)
    p_rp.add_argument("--antipad-clearance-mm", type=float, default=0.25)
    p_rp.add_argument("--text", action="store_true")
    p_rp.set_defaults(func=cmd_return_path_audit)

    p_pdn = sub.add_parser("power-pdn-audit", help="Analyze piecewise DC R, IR drop, necking & via bottlenecks (#16)")
    p_pdn.add_argument("file", help="PCB geometry snapshot JSON")
    p_pdn.add_argument("--budgets", required=True, help="JSON list/object of per-net current budgets")
    p_pdn.add_argument("--temp-c", type=float, default=25.0)
    p_pdn.add_argument("--text", action="store_true")
    p_pdn.set_defaults(func=cmd_power_pdn_audit)

    p_to = sub.add_parser("trace-optimize", help="Dry-run or authorized-copy guarded local trace optimization (#17)")
    p_to.add_argument("file", help="PCB geometry snapshot JSON")
    p_to.add_argument("--constraints", help="Optional pcb-constraints/1.0 JSON")
    p_to.add_argument("--apply-copy", help="Write optimized snapshot to a distinct authorized copy path (default: dry-run)")
    p_to.add_argument("--min-clearance-mm", type=float, default=0.2)
    p_to.add_argument("--min-gain-mm", type=float, default=0.2)
    p_to.add_argument("--text", action="store_true")
    p_to.set_defaults(func=cmd_trace_optimize)

    p_lp = sub.add_parser("layout-partition", help="Netlist functional partitioning, lock/plug checks & offline SVG (#12)")
    p_lp.add_argument("file", help="PCB geometry snapshot JSON")
    p_lp.add_argument("--manual-map", help="Optional JSON {designator: groupId} overrides")
    p_lp.add_argument("--interfaces", help="Optional JSON interface mating/sweep specs")
    p_lp.add_argument("--svg-out", help="Optional SVG output path")
    p_lp.add_argument("--text", action="store_true")
    p_lp.set_defaults(func=cmd_layout_partition)

    p_oo = sub.add_parser("orientation-opt", help="Pad-accurate component rotation optimization & flyline crossing analysis (#13)")
    p_oo.add_argument("file", help="PCB geometry snapshot JSON")
    p_oo.add_argument("--angles", help="Optional JSON {designator: [angles]}")
    p_oo.add_argument("--pair-limits", help="Optional JSON list of {from, to, maxMm}")
    p_oo.add_argument("--text", action="store_true")
    p_oo.set_defaults(func=cmd_orientation_opt)

    p_aa = sub.add_parser("assembly-audit", help="Mating/cable/jumper/tool clearances, silkscreen & robot-board IMU audit (#19)")
    p_aa.add_argument("file", help="PCB geometry snapshot JSON")
    p_aa.add_argument("--profile", choices=["standard", "hand_solder", "smt_production", "robot_board"], default="standard")
    p_aa.add_argument("--specs", help="Optional JSON mechanical/silkscreen/IMU specs")
    p_aa.add_argument("--svg-out", help="Optional silkscreen suggestion before/after SVG path")
    p_aa.add_argument("--text", action="store_true")
    p_aa.set_defaults(func=cmd_assembly_audit)

    p_le = sub.add_parser("layout-explore", help="Seeded multi-candidate legal placement exploration & CP4 blockage co-opt (#18/#31)")
    p_le.add_argument("file", help="PCB geometry snapshot JSON")
    p_le.add_argument("--constraints", help="Optional pcb-constraints/1.0 JSON")
    p_le.add_argument("--seed", type=int, default=42)
    p_le.add_argument("--max-candidates", type=int, default=4)
    p_le.add_argument("--time-budget", type=float, default=5.0)
    p_le.add_argument("--cp4-feedback", help="Optional JSON CP4 blockage evidence to infer movable passives & local reroute scope (#31)")
    p_le.add_argument("--svg-dir", help="Optional directory to emit per-candidate SVGs")
    p_le.add_argument("--text", action="store_true")
    p_le.set_defaults(func=cmd_layout_explore)

    p_rv = sub.add_parser("pcb-review", help="Unified read-only PCB review (JSON/MD/SVG) & revision comparison (#20)")
    p_rv.add_argument("file", help="PCB geometry snapshot JSON")
    p_rv.add_argument("--constraints", help="Optional pcb-constraints/1.0 JSON")
    p_rv.add_argument("--stage", choices=["CP3", "CP4"], default="CP4")
    p_rv.add_argument("--budgets", help="Optional power PDN budgets JSON")
    p_rv.add_argument("--profile", choices=["standard", "hand_solder", "smt_production", "robot_board"], default="standard")
    p_rv.add_argument("--specs", help="Optional mechanical/silkscreen specs JSON")
    p_rv.add_argument("--silkscreen", help="Optional silkscreen items JSON array")
    p_rv.add_argument("--production-audit", help="Optional pcb-audit or bom-cpl JSON output to merge into review")
    p_rv.add_argument("--revision", default="revA")
    p_rv.add_argument("--out-json", help="Save full review JSON")
    p_rv.add_argument("--out-md", help="Save Markdown review report")
    p_rv.add_argument("--out-svg", help="Save offline annotated board SVG")
    p_rv.add_argument("--compare", help="Compare against an earlier pcb-review JSON report")
    p_rv.add_argument("--compare-svg", help="Save side-by-side revision diff SVG")
    p_rv.add_argument("--text", action="store_true")
    p_rv.set_defaults(func=cmd_pcb_review)

    p_tc = sub.add_parser("template-check", help="Validate or instantiate a reusable circuit template (#22)")
    p_tc.add_argument("file", help="Template JSON file")
    p_tc.add_argument("--instantiate", help="Instance prefix (e.g. ch1) to run isolated-namespace instantiation")
    p_tc.add_argument("--ports", help="JSON {portName: netName} bindings for --instantiate")
    p_tc.add_argument("--device", help="Selected MPN to check against verified devices")
    p_tc.add_argument("--package", help="Selected package/footprint to check against verified packages")
    p_tc.add_argument("--imu-rot", type=float, help="Requested IMU rotation deg")
    p_tc.add_argument("--live-library-verified", action="store_true", help="Assert live LIB_Device pinout check completed")
    p_tc.add_argument("--text", action="store_true")
    p_tc.set_defaults(func=cmd_template_check)

    p_sp = sub.add_parser("spice-report", help="Analyze optional SPICE op/transient/sweep waveforms (#23)")
    p_sp.add_argument("file", help="SPICE simulation spec/waveform JSON")
    p_sp.add_argument("--live-ngspice", action="store_true", help="Attempt live ngspice execution if installed")
    p_sp.add_argument("--text", action="store_true")
    p_sp.set_defaults(func=cmd_spice_report)

    p_vip = sub.add_parser("via-in-pad", help="DRC-independent SMT via-in-pad drill/ring audit & process exemptions (#34)")
    p_vip.add_argument("file", help="PCB geometry snapshot JSON")
    p_vip.add_argument("--fab-process", help="Optional JSON fabricationProcess spec (e.g. viaInPadAllowed, filledAndCappedConfirmed)")
    p_vip.add_argument("--text", action="store_true")
    p_vip.set_defaults(func=cmd_via_in_pad)

    p_sa = sub.add_parser("sensor-audit", help="Dual-IMU lever-arm kinematics & magnetometer CRST/material audit (#33)")
    p_sa.add_argument("file", help="PCB geometry snapshot JSON")
    p_sa.add_argument("--specs", help="Optional JSON mechanical/IMU/magnetometer specs")
    p_sa.add_argument("--motion-envelope", help="Optional JSON angularVelocityDegS / angularAccelerationDegS2")
    p_sa.add_argument("--compare", help="Optional earlier sensor-audit JSON to trigger lever-arm/BOM-material alerts")
    p_sa.add_argument("--text", action="store_true")
    p_sa.set_defaults(func=cmd_sensor_audit)

    p_da = sub.add_parser("decoupling-audit", help="Multi-supply-pin decoupling capacitor pairing & CP3/CP4 return audit (#32)")
    p_da.add_argument("file", help="PCB geometry snapshot JSON")
    p_da.add_argument("--constraints", help="Optional pcb-constraints/1.0 JSON")
    p_da.add_argument("--pairs", help="Optional JSON confirmed decoupling pairs")
    p_da.add_argument("--allow-shared-cap", action="append", help="Authorized shared capacitor designator(s)")
    p_da.add_argument("--declared-roles", help="Optional JSON map {netName: role} for explicit power/ground role declarations")
    p_da.add_argument("--stage", choices=["CP3", "CP4"], default="CP4")
    p_da.add_argument("--text", action="store_true")
    p_da.set_defaults(func=cmd_decoupling_audit)

    p_pr = sub.add_parser("project-audit", help="Project open-path guard, post-save .eprj3 persistence & reopen stackup check (#35)")
    p_pr.add_argument("project", nargs="?", help="Project directory or .eprj3 manifest path")
    p_pr.add_argument("--open-path", help="Validate/canonicalize a project open path before CLI open")
    p_pr.add_argument("--allowed-root", action="append", help="Allowed root directory(ies) for --open-path")
    p_pr.add_argument("--expected-state", help="Pre-close snapshot/state JSON for reopen comparison")
    p_pr.add_argument("--before-snapshot", help="Alias for --expected-state (pre-close snapshot/state JSON)")
    p_pr.add_argument("--reopened-state", help="Post-reopen snapshot/state JSON for reopen comparison")
    p_pr.add_argument("--after-reopen-snapshot", help="Alias for --reopened-state (post-reopen snapshot/state JSON)")
    p_pr.add_argument("--text", action="store_true")
    p_pr.set_defaults(func=cmd_project_audit)

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        err_payload = {"ok": False, "command": getattr(args, "cmd", "unknown"), "error": str(exc)}
        print(json.dumps(err_payload, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
