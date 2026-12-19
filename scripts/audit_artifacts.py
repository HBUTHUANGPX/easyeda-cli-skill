#!/usr/bin/env python3
"""
audit_artifacts.py — Optional Python 3.8+ stdlib-only offline EDA artifact auditor
for EasyEDA Pro / JLCEDA Pro workflows.

Zero third-party packages required.
Subcommands:
  netlist   Semantic audit of EasyEDA JSON / Protel2 .net / canonical JSON netlists
  bom-cpl   Cross-check BOM + Pick-and-Place CSV/TSV (UTF-16LE/UTF-8/GB18030, CN/EN)
  gerber    Verify Gerber ZIP/dir layers, drills, and board outline dimensions (MM/INCH)
  diff      Semantic hardware diff across .eprj3 V3 logs (handles |||, multi-DOCHEAD, ATTR join)
  pinmap    Export MCU pin assignments to JSON, C header (board_pins.h), or Markdown
  manifest  Generate deterministic SHA256 release_manifest.json for a release folder
"""

from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import io
import json
import os
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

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


def read_eda_table(path: Path) -> Tuple[List[str], List[Dict[str, str]]]:
    """Read EasyEDA Pro BOM/CPL CSV/TSV (often UTF-16LE + TAB despite .csv extension)."""
    text = read_text_auto(path)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return [], []
    header_line = lines[0]
    counts = {d: header_line.count(d) for d in ("\t", ",", ";")}
    delim = max(counts, key=counts.get)
    if counts[delim] == 0:
        delim = ","
    reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delim)
    headers = [h.strip() for h in (reader.fieldnames or []) if h is not None]
    rows: List[Dict[str, str]] = []
    for raw_row in reader:
        clean = {(k.strip() if k else ""): (v.strip() if isinstance(v, str) else "") for k, v in raw_row.items()}
        if any(clean.values()):
            rows.append(clean)
    return headers, rows


def pick_col(headers: Sequence[str], patterns: Sequence[str]) -> Optional[str]:
    norm = [(h, re.sub(r"[\s_\-()（）]+", "", h).lower()) for h in headers]
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for orig, low in norm:
            if rx.search(orig) or rx.search(low):
                return orig
    return None


def parse_length_mm(raw: str, header_name: str = "") -> Optional[float]:
    if not raw:
        return None
    s = raw.strip().lower()
    factor = 1.0
    if s.endswith("mil"):
        factor = 0.0254
        s = s[:-3].strip()
    elif s.endswith("mm"):
        factor = 1.0
        s = s[:-2].strip()
    elif s.endswith("in") or s.endswith("inch"):
        factor = 25.4
        s = re.sub(r"(inch|in)$", "", s).strip()
    elif "mil" in header_name.lower():
        factor = 0.0254
    try:
        return float(s) * factor
    except ValueError:
        return None


def normalize_layer(raw: str) -> str:
    s = raw.strip().lower()
    if s in ("t", "top", "toplayer", "top layer", "顶层", "正面", "f.cu"):
        return "top"
    if s in ("b", "bot", "bottom", "bottomlayer", "bottom layer", "底层", "背面", "b.cu"):
        return "bottom"
    return s or "unknown"


def split_designators(raw: str) -> List[str]:
    return [tok.strip() for tok in re.split(r"[,，;\s]+", raw.strip()) if tok.strip()]


# --------------------------------------------------------------- netlists ---

POWER_NET_RX = re.compile(
    r"^(\+?\d+(\.\d+)?V\d*|VCC|VDD|VBUS|VIN|VBAT|VOUT|VREF|AVDD|DVDD|V3V3|3V3|5V|12V|24V|SYS_\d+V).*$",
    re.IGNORECASE,
)
GND_NET_RX = re.compile(r"^(GND|AGND|DGND|PGND|SGND|VSS|AVSS|DVSS|EARTH|PE|0V)(_.*)?$", re.IGNORECASE)
AUTO_NET_RX = re.compile(r"^(\$?\d*N\d+|Net-\(.*\)|UNCONNECTED.*)$", re.IGNORECASE)
COMPLEMENT_SUFFIXES = [
    ("_DP", "_DM"), ("_P", "_N"), ("_POS", "_NEG"), ("_H", "_L"), ("_HI", "_LO"),
    ("+", "-"), ("_TX", "_RX"), ("TXD", "RXD"), ("_IN", "_OUT"), ("_SDA", "_SCL"),
    ("SDA", "SCL"), ("MISO", "MOSI"), ("_MISO", "_MOSI"), ("_CLK", "_DAT"),
    ("_CS", "_CLK"), ("_A", "_B"),
]


def _normalize_indexed(name: str) -> str:
    return re.sub(r"\d+", "#", name.upper())


def _is_complementary_pair(a: str, b: str) -> bool:
    ua, ub = a.upper(), b.upper()
    if _normalize_indexed(ua) == _normalize_indexed(ub):
        return True  # e.g. GPIO0 vs GPIO1, CAN1_TX vs CAN2_TX, D0 vs D1
    for s1, s2 in COMPLEMENT_SUFFIXES:
        if (ua.endswith(s1) and ub.endswith(s2) and ua[:-len(s1)] == ub[:-len(s2)]) or (
            ua.endswith(s2) and ub.endswith(s1) and ua[:-len(s2)] == ub[:-len(s1)]
        ):
            return True
    return False


def parse_netlist(path: Path) -> Dict[str, Any]:
    """
    Parse EasyEDA Pro JSON (components[].pins), Protel2 .net, or canonical JSON
    into {format, components: {des: {...}}, nets: {net: [{designator, pin, pinName}]}}.
    """
    text = read_text_auto(path).strip()
    components: Dict[str, Dict[str, Any]] = {}
    nets: Dict[str, List[Dict[str, str]]] = {}

    if text.startswith("{"):
        data = json.loads(text)
        # Format A: Canonical JSON {components, nets}
        if isinstance(data.get("nets"), dict):
            fmt = "canonical-json"
            raw_comps = data.get("components")
            if isinstance(raw_comps, dict):
                for des, info in raw_comps.items():
                    components[des] = info if isinstance(info, dict) else {"value": str(info)}
            elif isinstance(raw_comps, list):
                for c in raw_comps:
                    if isinstance(c, dict) and c.get("designator"):
                        components[str(c["designator"])] = c
            for net_name, pins in data["nets"].items():
                if not isinstance(pins, list):
                    continue
                entries = []
                for p in pins:
                    if isinstance(p, dict):
                        des = str(p.get("designator") or p.get("component") or "")
                        pin = str(p.get("pin") or p.get("pinNumber") or "")
                        pname = str(p.get("pinName") or p.get("name") or "")
                        if des:
                            entries.append({"designator": des, "pin": pin, "pinName": pname})
                    elif isinstance(p, str) and "-" in p:
                        des, pin = p.split("-", 1)
                        entries.append({"designator": des, "pin": pin, "pinName": ""})
                nets[str(net_name)] = entries
            return {"format": fmt, "components": components, "nets": nets}

        # Format B: EasyEDA Pro JLCEDA/EasyEDA JSON ({components: {id: {props, pins}} or [...]})
        raw_comps = data.get("components")
        if raw_comps is not None:
            fmt = "easyeda-json"
            items = raw_comps.values() if isinstance(raw_comps, dict) else raw_comps
            for c in items:
                if not isinstance(c, dict):
                    continue
                props = c.get("props") if isinstance(c.get("props"), dict) else c
                des = str(
                    props.get("Designator")
                    or props.get("designator")
                    or props.get("name")
                    or c.get("designator")
                    or ""
                ).strip()
                if not des:
                    continue
                components[des] = {
                    "designator": des,
                    "value": str(props.get("Value") or props.get("Name") or props.get("value") or ""),
                    "footprint": str(props.get("Footprint") or props.get("footprint") or ""),
                    "lcsc": str(props.get("Supplier Part") or props.get("LCSC") or props.get("lcsc") or ""),
                }
                pins = c.get("pins")
                if isinstance(pins, dict):
                    for pin_num, pin_val in pins.items():
                        if isinstance(pin_val, dict):
                            net_name = str(pin_val.get("net") or pin_val.get("netName") or "").strip()
                            pname = str(pin_val.get("name") or pin_val.get("pinName") or "").strip()
                        else:
                            net_name = str(pin_val or "").strip()
                            pname = ""
                        if net_name:
                            nets.setdefault(net_name, []).append(
                                {"designator": des, "pin": str(pin_num), "pinName": pname}
                            )
                elif isinstance(pins, list):
                    for p in pins:
                        if not isinstance(p, dict):
                            continue
                        net_name = str(p.get("net") or p.get("netName") or "").strip()
                        if net_name:
                            nets.setdefault(net_name, []).append(
                                {
                                    "designator": des,
                                    "pin": str(p.get("number") or p.get("pin") or ""),
                                    "pinName": str(p.get("name") or p.get("pinName") or ""),
                                }
                            )
            return {"format": fmt, "components": components, "nets": nets}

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
            if block:
                des = block[0]
                components[des] = {
                    "designator": des,
                    "footprint": block[1] if len(block) > 1 else "",
                    "value": block[2] if len(block) > 2 else "",
                }
        elif lines[i] == "(":
            block = []
            i += 1
            while i < len(lines) and lines[i] != ")":
                block.append(lines[i])
                i += 1
            if block:
                net_name = block[0]
                pins_list = nets.setdefault(net_name, [])
                for entry in block[1:]:
                    tok = entry.split()[0]
                    if "-" in tok:
                        des, pin = tok.rsplit("-", 1)
                        pins_list.append({"designator": des, "pin": pin, "pinName": ""})
        i += 1
    if components or nets:
        return {"format": "protel2", "components": components, "nets": nets}
    raise ValueError(f"Unrecognized netlist format in {path}")


def cmd_netlist(args: argparse.Namespace) -> int:
    parsed = parse_netlist(Path(args.file))
    nets: Dict[str, List[Dict[str, str]]] = parsed["nets"]
    fails: List[Dict[str, Any]] = []
    warns: List[Dict[str, Any]] = []

    named_nets: List[str] = []
    for net_name, pins in sorted(nets.items()):
        if not AUTO_NET_RX.match(net_name):
            named_nets.append(net_name)

        # Single-pin net check
        if len(pins) == 1:
            des = pins[0]["designator"]
            if re.match(r"^(TP|MH|H|FID|NT)\d*", des, re.IGNORECASE):
                continue
            if AUTO_NET_RX.match(net_name):
                warns.append({"code": "SINGLE_PIN_AUTO_NET", "net": net_name, "pin": pins[0]})
            else:
                fails.append({"code": "SINGLE_PIN_NAMED_NET", "net": net_name, "pin": pins[0]})

        # Power/GND short heuristic (same net name matching both? check multi-rail merge)
        if POWER_NET_RX.match(net_name) and GND_NET_RX.match(net_name):
            fails.append({"code": "POWER_GND_SHORT_NAME", "net": net_name})

    # Fuzzy typo detection among named nets (excluding bus indices & complementary pairs)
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
        "failCount": len(fails),
        "warnCount": len(warns),
        "fails": fails,
        "warnings": warns,
    }
    text_lines = [
        f"Netlist Audit ({parsed['format']}): {'PASS' if ok else 'FAIL'}",
        f"  Components: {len(parsed['components'])}, Nets: {len(nets)}, Fails: {len(fails)}, Warnings: {len(warns)}",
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
    # Inner copper layers G1..G4 / InnerLayerN / InN_Cu
    m_in = re.search(r"(\.g([1-9]\d*)$|innerlayer([1-9]\d*)|in([1-9]\d*)[_.-]?cu)", low)
    if m_in:
        idx = m_in.group(2) or m_in.group(3) or m_in.group(4)
        return f"inner_copper_{idx}"
    # Check X2 %TF.FileFunction,...*%
    ff_match = re.search(r"%TF\.FileFunction,([^*]+)\*%", head_text, re.IGNORECASE)
    ff = ff_match.group(1).lower() if ff_match else ""
    if ff:
        m_ff_in = re.search(r"copper,l(\d+),inr", ff)
        if m_ff_in:
            return f"inner_copper_{int(m_ff_in.group(1)) - 1}"
    for key, name_pats, ff_pats in LAYER_RULES:
        if any(re.search(p, low) for p in name_pats):
            # Avoid false match on README.txt as drill
            if key == "drill" and low.endswith(".txt") and "drill" not in low and "M48" not in head_text:
                continue
            return key
        if ff and any(re.search(p, ff) for p in ff_pats):
            return key
    return None


def _parse_gerber_bbox_mm(text: str) -> Optional[Dict[str, float]]:
    """Parse Gerber outline coordinates supporting %MOIN/%MOMM, %FS[LT][AI], and modal X/Y."""
    unit_scale = 1.0  # mm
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
        return sign * (int(digits) / (10 ** dec_d)) * unit_scale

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

    required = ["top_copper", "bottom_copper", "top_mask", "bottom_mask", "outline", "drill"]
    for idx in range(1, max(0, layers - 2) + 1):
        required.append(f"inner_copper_{idx}")
    if smt:
        required.extend(["top_paste", "bottom_paste"])

    fails: List[str] = []
    warns: List[str] = []
    for req in required:
        if req not in found:
            if req in ("top_paste", "bottom_paste"):
                # For single-sided SMT, one paste layer is sufficient; warn if missing one, fail only if BOTH missing
                continue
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
    if "drill" in found and drill_hits == 0:
        warns.append("Drill file present but 0 X/Y drill hits parsed (verify Excellon format)")
    if outline_bbox is None:
        warns.append("Could not parse board outline bounding box from outline layer")
    else:
        if outline_bbox["widthMm"] > 100.0 or outline_bbox["heightMm"] > 100.0:
            warns.append(
                f"Board size {outline_bbox['widthMm']}x{outline_bbox['heightMm']} mm exceeds typical 100x100 mm "
                "promotional tier threshold (confirm live pricing on JLCPCB / 嘉立创下单助手)"
            )

    return {
        "ok": len(fails) == 0,
        "command": "gerber",
        "expectedLayers": layers,
        "smt": smt,
        "memberCount": len(members),
        "detectedLayers": found,
        "drillHits": drill_hits,
        "outlineBBox": outline_bbox,
        "fails": fails,
        "warnings": warns,
    }


def cmd_gerber(args: argparse.Namespace) -> int:
    res = _inspect_gerber(Path(args.path), args.layers, args.smt)
    text_lines = [
        f"Gerber Audit ({args.layers}-layer, smt={args.smt}): {'PASS' if res['ok'] else 'FAIL'}",
        f"  Members: {res['memberCount']}, Layers: {sorted(res['detectedLayers'].keys())}, Drills: {res['drillHits']}",
    ]
    if res["outlineBBox"]:
        b = res["outlineBBox"]
        text_lines.append(f"  Outline: {b['widthMm']} x {b['heightMm']} mm (bbox {b['xminMm']}..{b['xmaxMm']}, {b['yminMm']}..{b['ymaxMm']})")
    for f in res["fails"]:
        text_lines.append(f"  [FAIL] {f}")
    for w in res["warnings"]:
        text_lines.append(f"  [WARN] {w}")
    return emit(res, args.text, text_lines)


# -------------------------------------------------------------- bom-cpl -----

MECH_REF_RX = re.compile(r"^(H|MH|FID|TP|LOGO|QR|NT|SHIELD|MOUNT)\d*", re.IGNORECASE)
DNP_VAL_RX = re.compile(r"^(DNP|DNI|NC|NM|NO[\s_-]?POP|不贴|空贴)$", re.IGNORECASE)
LCSC_RX = re.compile(r"^C\d{4,}$", re.IGNORECASE)
ROTATION_WATCH_FP_RX = re.compile(
    r"(QFN|DFN|BGA|SOT-?23|SOT-?223|SOT-?89|SOD|SMA|SMB|SMC|LED|QFP|LQFP|TQFP|TSSOP|SSOP|SOIC|SOP|USB|TYPE-?C|ELEC|TANT)",
    re.IGNORECASE,
)


def cmd_bom_cpl(args: argparse.Namespace) -> int:
    bom_headers, bom_rows = read_eda_table(Path(args.bom))
    cpl_headers, cpl_rows = read_eda_table(Path(args.cpl))

    b_des_col = pick_col(bom_headers, [r"^designator", r"位号", r"refdes", r"reference"])
    b_lcsc_col = pick_col(bom_headers, [r"lcsc", r"supplier\s*part", r"立创.*编号", r"商品编号"])
    b_fp_col = pick_col(bom_headers, [r"footprint", r"package", r"封装"])
    b_val_col = pick_col(bom_headers, [r"comment", r"^value$", r"^name$", r"值", r"型号", r"名称"])
    b_qty_col = pick_col(bom_headers, [r"quantity", r"^qty$", r"数量"])
    b_dnp_col = pick_col(bom_headers, [r"^dnp$", r"populate", r"贴片", r"bom"])

    c_des_col = pick_col(cpl_headers, [r"^designator", r"位号", r"refdes", r"reference"])
    c_x_col = pick_col(cpl_headers, [r"mid\s*x", r"center\s*x", r"pos\s*x", r"中心\s*x", r"^x(\(|$)"])
    c_y_col = pick_col(cpl_headers, [r"mid\s*y", r"center\s*y", r"pos\s*y", r"中心\s*y", r"^y(\(|$)"])
    c_layer_col = pick_col(cpl_headers, [r"layer", r"side", r"图层", r"面"])
    c_rot_col = pick_col(cpl_headers, [r"rot", r"angle", r"旋转", r"角度"])

    fails: List[str] = []
    warns: List[str] = []
    rotation_watchlist: List[Dict[str, str]] = []

    if not b_des_col:
        fails.append(f"Could not locate Designator column in BOM headers: {bom_headers}")
    if not c_des_col:
        fails.append(f"Could not locate Designator column in CPL headers: {cpl_headers}")

    bom_parts: Dict[str, Dict[str, str]] = {}
    bom_dnp_or_mech: Set[str] = set()
    if b_des_col:
        for row in bom_rows:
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
                    warns.append(f"BOM row '{','.join(refs)}' Quantity={q} differs from expanded designator count={len(refs)}")
            is_dnp = bool(DNP_VAL_RX.match(val) or dnp_raw.lower() in ("yes", "true", "1", "dnp", "no", "不贴"))
            # Note: if column is 'Do Not Populate'/'DNP', 'yes'/'true' means DNP; ignore 'no' unless value says DNP
            if b_dnp_col and "dnp" in b_dnp_col.lower():
                is_dnp = dnp_raw.lower() in ("yes", "true", "1", "dnp") or bool(DNP_VAL_RX.match(val))
            elif b_dnp_col and "populate" in b_dnp_col.lower():
                is_dnp = dnp_raw.lower() in ("no", "false", "0", "dnp") or bool(DNP_VAL_RX.match(val))
            else:
                is_dnp = bool(DNP_VAL_RX.match(val))

            for ref in refs:
                if is_dnp or MECH_REF_RX.match(ref):
                    bom_dnp_or_mech.add(ref)
                    continue
                if ref in bom_parts:
                    fails.append(f"Duplicate BOM designator: {ref}")
                bom_parts[ref] = {"designator": ref, "value": val, "footprint": fp, "lcsc": lcsc}
                if not LCSC_RX.match(lcsc):
                    fails.append(f"BOM part {ref} ({val}/{fp}) missing valid LCSC Part # (got '{lcsc}')")
                if ROTATION_WATCH_FP_RX.search(fp) or re.match(r"^(U|D|LED|Q|J)\d+", ref, re.IGNORECASE):
                    rotation_watchlist.append({"designator": ref, "footprint": fp, "lcsc": lcsc})

    cpl_parts: Dict[str, Dict[str, Any]] = {}
    xs: List[float] = []
    ys: List[float] = []
    if c_des_col:
        for row in cpl_rows:
            ref = row.get(c_des_col, "").strip()
            if not ref:
                continue
            if MECH_REF_RX.match(ref) or ref in bom_dnp_or_mech:
                continue
            x_mm = parse_length_mm(row.get(c_x_col, ""), c_x_col or "") if c_x_col else None
            y_mm = parse_length_mm(row.get(c_y_col, ""), c_y_col or "") if c_y_col else None
            layer = normalize_layer(row.get(c_layer_col, "")) if c_layer_col else "unknown"
            rot = row.get(c_rot_col, "") if c_rot_col else ""
            if ref in cpl_parts:
                fails.append(f"Duplicate CPL designator: {ref}")
            cpl_parts[ref] = {"designator": ref, "xMm": x_mm, "yMm": y_mm, "layer": layer, "rotation": rot}
            if x_mm is not None:
                xs.append(x_mm)
            if y_mm is not None:
                ys.append(y_mm)
            if layer not in ("top", "bottom"):
                warns.append(f"CPL part {ref} has non-standard layer value '{row.get(c_layer_col, '')}'")

    bom_set = set(bom_parts.keys())
    cpl_set = set(cpl_parts.keys())
    in_bom_only = sorted(bom_set - cpl_set)
    in_cpl_only = sorted(cpl_set - bom_set)
    if in_bom_only:
        fails.append(f"Parts in BOM but missing from CPL ({len(in_bom_only)}): {in_bom_only[:20]}")
    if in_cpl_only:
        warns.append(f"Parts in CPL but not in active BOM ({len(in_cpl_only)}, verify THT/QR/PCB-only): {in_cpl_only[:20]}")

    # Coordinate bounds checking (exact bbox via --board-bbox or --gerber, or span check via --board-mm)
    bbox: Optional[Tuple[float, float, float, float]] = None
    if args.gerber:
        g = _inspect_gerber(Path(args.gerber), layers=2, smt=False)
        ob = g.get("outlineBBox")
        if ob:
            bbox = (ob["xminMm"], ob["yminMm"], ob["xmaxMm"], ob["ymaxMm"])
    elif args.board_bbox:
        parts = [float(v.strip()) for v in args.board_bbox.split(",")]
        if len(parts) != 4:
            raise ValueError("--board-bbox must be xmin,ymin,xmax,ymax")
        bbox = (parts[0], parts[1], parts[2], parts[3])

    if bbox and cpl_parts:
        xmin, ymin, xmax, ymax = bbox
        tol = 1.0  # 1 mm tolerance for edge-overhanging connectors
        oob = [
            ref for ref, p in cpl_parts.items()
            if p["xMm"] is not None and p["yMm"] is not None
            and not (xmin - tol <= p["xMm"] <= xmax + tol and ymin - tol <= p["yMm"] <= ymax + tol)
        ]
        if oob:
            fails.append(f"CPL parts outside board outline bbox {bbox} (±1mm): {oob[:20]}")
    elif args.board_mm and xs and ys:
        m = re.match(r"^\s*([\d.]+)\s*[xX×,]\s*([\d.]+)\s*$", args.board_mm)
        if not m:
            raise ValueError("--board-mm must look like WxH (e.g. 96.5x49.5)")
        w, h = float(m.group(1)), float(m.group(2))
        span_x = max(xs) - min(xs)
        span_y = max(ys) - min(ys)
        if span_x > w + 2.0 or span_y > h + 2.0:
            fails.append(f"CPL coordinate span ({span_x:.2f}x{span_y:.2f} mm) exceeds --board-mm {w}x{h} mm")
        elif min(xs) < -1.0 or min(ys) < -1.0 or max(xs) > w + 1.0 or max(ys) > h + 1.0:
            warns.append(
                f"CPL span ({span_x:.2f}x{span_y:.2f} mm) fits inside {w}x{h} mm, "
                "but coordinates are offset from (0,0) — pass --gerber or --board-bbox for exact origin verification"
            )

    ok = len(fails) == 0
    payload = {
        "ok": ok,
        "command": "bom-cpl",
        "activeBomCount": len(bom_parts),
        "dnpOrMechanicalExcluded": sorted(bom_dnp_or_mech),
        "activeCplCount": len(cpl_parts),
        "inBomOnly": in_bom_only,
        "inCplOnly": in_cpl_only,
        "smtRotationWatchlistCount": len(rotation_watchlist),
        "smtRotationWatchlist": rotation_watchlist[:50],
        "fails": fails,
        "warnings": warns,
    }
    text_lines = [
        f"BOM / CPL Cross-Audit: {'PASS' if ok else 'FAIL'}",
        f"  Active BOM: {len(bom_parts)}, Active CPL: {len(cpl_parts)}, Excluded DNP/Mech: {len(bom_dnp_or_mech)}",
        f"  SMT 3D-Preview Rotation Watchlist: {len(rotation_watchlist)} part(s)",
    ]
    for f in fails:
        text_lines.append(f"  [FAIL] {f}")
    for w in warns:
        text_lines.append(f"  [WARN] {w}")
    return emit(payload, args.text, text_lines)


# --------------------------------------------------------------- diff -------


def _parse_v3_log_file(path: Path) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    """
    Parse EasyEDA Pro V3 log (.esch2/.epcb2/.epan2/.ecfg) with:
      - optional trailing '|' on the final line
      - tombstones: empty body (||| or trailing ||), ||"", ||null, DELETE_DOC
      - multi-DOCHEAD scoping keyed by (doc_uuid, type, id)
      - LWW tie-breaking by (ticket, -client, line_order)
    """
    text = read_text_auto(path)
    docs_meta: Dict[str, Dict[str, Any]] = {}
    deleted_docs: Set[str] = set()
    # key -> (ticket, neg_client, line_idx, payload_or_None)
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

        # Parse inner payload (empty string, "", null => deletion tombstone)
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
            docs_meta[cur_doc_id] = body_obj if isinstance(body_obj, dict) else {}
            continue
        if rec_type == "DELETE_DOC":
            target_doc = rec_id or cur_doc_id
            deleted_docs.add(target_doc)
            continue

        key = (cur_doc_id, rec_type, rec_id)
        prev = state.get(key)
        # Keep larger ticket; on equal ticket keep smaller client (lexicographic) or later append
        replace = False
        if prev is None:
            replace = True
        elif ticket > prev[0]:
            replace = True
        elif ticket == prev[0]:
            if cur_client and prev[1] and cur_client < prev[1]:
                replace = True
            elif cur_client == prev[1] and line_idx >= prev[2]:
                replace = True
        if replace:
            state[key] = (ticket, cur_client, line_idx, None if is_deleted else (body_obj if isinstance(body_obj, dict) else {"value": body_obj}))

    live: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for key, (_, _, _, payload) in state.items():
        if key[0] in deleted_docs or payload is None:
            continue
        live[key] = payload
    return live


def _extract_project_snapshot(target: Path) -> Dict[str, Any]:
    """Extract normalized components + nets snapshot from .eprj3 dir/manifest, V3 file, or netlist."""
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
            elif "NET" in body and isinstance(body.get("net"), str) and body["net"]:
                nets_seen.add(body["net"])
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
    pins: List[Dict[str, str]] = []
    for net_name, entries in sorted(parsed["nets"].items()):
        for e in entries:
            if e["designator"].upper() == mcu.upper():
                pins.append({"pin": e["pin"], "pinName": e.get("pinName", ""), "net": net_name})

    def _pin_sort_key(item: Dict[str, str]) -> Tuple[int, int, str]:
        p = item["pin"]
        return (0, int(p), "") if p.isdigit() else (1, 0, p)

    pins.sort(key=_pin_sort_key)

    if args.format == "json":
        out_str = json.dumps({"ok": len(pins) > 0, "mcu": mcu, "pinCount": len(pins), "pins": pins}, indent=2, ensure_ascii=False)
    elif args.format == "md":
        lines = [f"# {mcu} Pinout Map", "", "| Pin | Pin Name | Net |", "| :---: | :--- | :--- |"]
        for p in pins:
            lines.append(f"| `{p['pin']}` | `{p['pinName'] or '-'}` | `{p['net']}` |")
        out_str = "\n".join(lines) + "\n"
    else:  # C header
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
            continue  # Exclude --out manifest file itself from hashing!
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


# ------------------------------------------------------------------ main ----


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Offline EDA artifact auditor for EasyEDA Pro / JLCEDA Pro")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_nl = sub.add_parser("netlist", help="Semantic netlist audit (single-pin nets, typos, shorts)")
    p_nl.add_argument("file", help="Netlist file (EasyEDA JSON, Protel2 .net, or canonical JSON)")
    p_nl.add_argument("--text", action="store_true")
    p_nl.set_defaults(func=cmd_netlist)

    p_bc = sub.add_parser("bom-cpl", help="Cross-check BOM + CPL CSV/TSV files")
    p_bc.add_argument("--bom", required=True, help="BOM file path")
    p_bc.add_argument("--cpl", required=True, help="Pick-and-Place / CPL file path")
    p_bc.add_argument("--gerber", help="Optional Gerber ZIP/dir to extract exact outline bbox")
    p_bc.add_argument("--board-bbox", help="Optional exact bbox: xmin,ymin,xmax,ymax (mm)")
    p_bc.add_argument("--board-mm", help="Optional nominal board size WxH (mm, span check)")
    p_bc.add_argument("--text", action="store_true")
    p_bc.set_defaults(func=cmd_bom_cpl)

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
