"""
Issue #35: Project path canonicalization & traversal guard, post-save `.eprj3`
tree persistence anomaly detector (duplicate UUID, empty-shell target PCB,
nested absolute-path directory artifacts), and cross-session reopen structural
verification (layer count, stackup order, dielectric thickness, components, copper).

Hard guarantees:
- Resolves real absolute paths & symlinks BEFORE opening a project and checks
  allowed root boundaries, rejecting `..` parent traversal segments, repeated
  root path anomalies, and out-of-root escapes.
- After save, scans the project tree read-only for duplicate same-UUID PCB
  files, empty-shell target `.epcb2` files (e.g. <= 512 bytes), and nested
  absolute-path directory writes — blocking export and emitting recovery steps
  WITHOUT silently overwriting or mutating user project files.
- Independently verifies reopened copper layer count, stackup order, dielectric
  thicknesses, components, and tracks/vias/arcs; NEVER treats API `true` or
  single-file `format validate` pass as persistence proof.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .snapshot import load_pcb_snapshot

PERSISTENCE_SCHEMA_VERSION = "pcb-project-persistence/1.0"
EMPTY_SHELL_MAX_BYTES = 512

# Matches embedded absolute path segments accidentally nested inside a project dir
NESTED_ABS_ROOT_SEGMENTS = {"users", "home", "var", "tmp", "private", "opt", "mnt", "volumes", "c:", "d:", "e:"}
DOCHEAD_UUID_RX = re.compile(r'"uuid"\s*:\s*"([^"]+)"', re.IGNORECASE)


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _has_parent_segment(raw_path: str) -> bool:
    norm = raw_path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    return ".." in parts


def _has_repeated_root_segment(raw_path: str, resolved_path: Path) -> bool:
    """Detect duplicated absolute root trees like /work/a/work/a/... or /Users/<user>/.../Users/<user>/..."""
    norm = raw_path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    # Look for repeated 2-segment root prefix (e.g. Users/<name> or projects/<name> repeated deeper)
    low_parts = [p.lower() for p in parts]
    if len(low_parts) >= 4:
        for seg_len in (2, 3):
            for i in range(len(low_parts) - seg_len):
                pat = low_parts[i : i + seg_len]
                # Only treat as repeated root when first segment looks like a root/workspace dir
                if pat[0] in ("users", "home", "var", "tmp", "private", "opt", "projects", "work", "documents"):
                    for j in range(i + seg_len, len(low_parts) - seg_len + 1):
                        if low_parts[j : j + seg_len] == pat:
                            return True
    # Also check Windows drive letter appearing after segment 0 (e.g., C:/proj/C:/proj/...)
    for p in parts[1:]:
        if re.match(r"^[A-Za-z]:$", p):
            return True
    res_parts = [p.lower() for p in resolved_path.parts if p not in ("/", "\\")]
    if len(res_parts) >= 4:
        for i in range(len(res_parts) - 2):
            if res_parts[i] in ("users", "home", "private", "opt", "var"):
                pair = res_parts[i : i + 2]
                for j in range(i + 2, len(res_parts) - 1):
                    if res_parts[j : j + 2] == pair:
                        return True
    return False


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def validate_open_project_path(
    raw_path: str,
    *,
    allowed_roots: Optional[Sequence[str]] = None,
    cwd: Optional[str] = None,
    allow_relative_parent: bool = False,
) -> Dict[str, Any]:
    """
    Validate & canonicalize a project path BEFORE invoking EasyEDA CLI `open`.

    - Rejects `..` parent-traversal segments by default (`RELATIVE_PARENT_SEGMENT_BLOCKED`)
      because JLCEDA Pro 4.1.128 can persist PCB edits into nested absolute paths when
      opened via uncanonicalized `..` paths.
    - Rejects repeated root path segments (`REPEATED_ROOT_PATH_DETECTED`).
    - Resolves symlinks and checks `allowed_roots` containment (`OUTSIDE_ALLOWED_ROOTS`).
    - Zero false positives on normal canonical absolute paths inside allowed roots.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {
            "ok": False,
            "code": "EMPTY_PROJECT_PATH",
            "rawPath": raw_path,
            "resolvedPath": None,
            "reason": "Project path must be a non-empty string",
        }

    raw_s = raw_path.strip()
    has_dotdot = _has_parent_segment(raw_s)

    base_cwd = Path(cwd).resolve(strict=False) if cwd else Path.cwd().resolve(strict=False)
    cand_p = Path(raw_s)
    if not cand_p.is_absolute():
        cand_p = base_cwd / cand_p

    # Resolve symlinks AND normalize '..' to determine true filesystem target
    resolved = cand_p.resolve(strict=False)
    is_symlink = cand_p.is_symlink() or any(parent.is_symlink() for parent in cand_p.parents if parent.exists())
    has_rep_root = _has_repeated_root_segment(raw_s, resolved)

    issues: List[Dict[str, Any]] = []
    if has_dotdot and not allow_relative_parent:
        issues.append(
            {
                "code": "RELATIVE_PARENT_SEGMENT_BLOCKED",
                "message": (
                    f"Project path contains '..' parent traversal segment ('{raw_s}'). "
                    f"Use canonical absolute path '{resolved.as_posix()}' to prevent nested-directory PCB save corruption."
                ),
            }
        )
    if has_rep_root:
        issues.append(
            {
                "code": "REPEATED_ROOT_PATH_DETECTED",
                "message": f"Project path contains repeated/nested root segments: '{raw_s}'",
            }
        )

    resolved_roots: List[str] = []
    within_allowed = True
    if allowed_roots:
        root_paths = [Path(r).resolve(strict=False) for r in allowed_roots if str(r).strip()]
        resolved_roots = [rp.as_posix() for rp in root_paths]
        if root_paths:
            within_allowed = any(_is_within_root(resolved, rp) for rp in root_paths)
            if not within_allowed:
                issues.append(
                    {
                        "code": "OUTSIDE_ALLOWED_ROOTS",
                        "resolvedPath": resolved.as_posix(),
                        "allowedRoots": resolved_roots,
                        "message": f"Resolved path '{resolved.as_posix()}' escapes allowed root(s) {resolved_roots}",
                    }
                )

    return {
        "ok": len(issues) == 0,
        "code": issues[0]["code"] if issues else "OK",
        "rawPath": raw_s,
        "resolvedPath": resolved.as_posix(),
        "hadParentSegment": has_dotdot,
        "hadRepeatedRoot": has_rep_root,
        "involvedSymlink": bool(is_symlink),
        "withinAllowedRoots": within_allowed,
        "allowedRoots": resolved_roots,
        "issues": issues,
        "recommendedCanonicalPath": resolved.as_posix(),
    }


def _extract_v3_doc_meta(file_path: Path) -> Dict[str, Any]:
    """
    Read-only inspection of a `.epcb2` / `.esch2` V3 document supporting:
      - Real EasyEDA Pro pipe-delimited JSON objects (`{"type":"DOCHEAD","id":"<uuid>"}||{"client":...}|`)
      - JSON-array-lines (`["DOCHEAD",{"uuid":"<uuid>"}]`)
      - Single or pretty-printed multiline JSON objects
    """
    size = file_path.stat().st_size
    text = file_path.read_text(encoding="utf-8", errors="replace")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    doc_uuid = ""
    doc_type = ""
    entity_lines = 0
    header_types = {"DOCHEAD", "DOCTYPE", "CANVAS", "LAYER", "RULE", "PREFERENCE", "CONFIG", "HEAD"}

    for ln in lines:
        # 1) Pipe-delimited V3 record (real EasyEDA Pro .epcb2 / .esch2 format: `{...}||...` or `{...}|...`)
        if "|" in ln and ln.startswith("{"):
            parts = ln.split("||") if "||" in ln else ln.split("|")
            try:
                hdr = json.loads(parts[0])
            except Exception:
                hdr = None
            if isinstance(hdr, dict):
                rtype = str(hdr.get("type") or "").strip().upper()
                if rtype in ("DOCHEAD", "DOCTYPE"):
                    if not doc_uuid:
                        doc_uuid = str(hdr.get("id") or hdr.get("uuid") or hdr.get("docUuid") or "")
                    if not doc_type:
                        doc_type = str(hdr.get("docType") or rtype)
                    if not doc_uuid:
                        for p_seg in parts[1:]:
                            if p_seg.startswith("{"):
                                try:
                                    body = json.loads(p_seg)
                                    if isinstance(body, dict):
                                        doc_uuid = str(body.get("uuid") or body.get("docUuid") or body.get("id") or "")
                                        if doc_uuid:
                                            break
                                except Exception:
                                    pass
                elif rtype and rtype not in header_types:
                    entity_lines += 1
                continue

        # 2) Array-line V3 record (`["DOCHEAD", {...}]` or `["TRACK", ...]`)
        if ln.startswith("["):
            if "DOCHEAD" in ln:
                m = DOCHEAD_UUID_RX.search(ln)
                if m and not doc_uuid:
                    doc_uuid = m.group(1)
                try:
                    parsed = json.loads(ln)
                    if isinstance(parsed, list) and len(parsed) >= 2 and isinstance(parsed[1], dict):
                        doc_uuid = str(parsed[1].get("uuid") or parsed[1].get("docUuid") or parsed[1].get("id") or doc_uuid)
                        doc_type = str(parsed[1].get("type") or parsed[1].get("docType") or doc_type)
                except Exception:
                    pass
            elif not any(ht in ln for ht in ("DOCHEAD", "CANVAS", "LAYER", "RULE")):
                entity_lines += 1
            continue

    # 3) Fallback for pretty-printed multiline JSON document
    if not doc_uuid:
        try:
            whole = json.loads(text)
            if isinstance(whole, dict):
                doc_uuid = str(whole.get("uuid") or whole.get("docUuid") or whole.get("id") or "")
                doc_type = str(whole.get("docType") or whole.get("type") or doc_type)
                if isinstance(whole.get("entities"), list):
                    entity_lines = max(entity_lines, len(whole["entities"]))
        except Exception:
            m = DOCHEAD_UUID_RX.search(text[:2048])
            if m:
                doc_uuid = m.group(1)

    return {
        "path": file_path.as_posix(),
        "sizeBytes": size,
        "lineCount": len(lines),
        "entityLineCount": entity_lines,
        "uuid": doc_uuid,
        "docType": doc_type,
        "looksLikeEmptyShell": (size <= EMPTY_SHELL_MAX_BYTES and entity_lines <= 2) or (entity_lines == 0 and size <= 4096),
    }


def _is_nested_abs_relpath(rel_parts: Tuple[str, ...], project_root: Path) -> bool:
    """Detect files written into nested absolute-path folders inside the project directory."""
    if len(rel_parts) < 3:
        return False
    low = [p.lower() for p in rel_parts[:-1]]
    if low[0] in NESTED_ABS_ROOT_SEGMENTS:
        return True
    # Also check if any directory segment sequence repeats project_root's own ancestor names (e.g. proj/<parent>/<proj>/pcb/...)
    root_anc = [p.lower() for p in project_root.parts if p not in ("/", "\\")]
    if len(root_anc) >= 2:
        tail2 = root_anc[-2:]
        for i in range(len(low) - 1):
            if low[i : i + 2] == tail2:
                return True
    if any(re.match(r"^[A-Za-z]:$", seg) for seg in rel_parts[:-1]):
        return True
    return False


def audit_project_persistence(
    project_path: Any,
    *,
    expected_pcb_relpaths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Read-only post-save `.eprj3` project persistence consistency audit.

    Detects:
      1. `DUPLICATE_DOCUMENT_UUID`: multiple `.epcb2`/`.esch2` files sharing the same UUID
      2. `EMPTY_SHELL_TARGET_PCB`: expected target PCB (e.g. `pcb/PCB1.epcb2`) remains an empty shell
      3. `NESTED_ABSOLUTE_PATH_ARTIFACT`: `.epcb2`/`.esch2` written inside a nested absolute path directory

    Blocks export and provides explicit recovery info; NEVER overwrites or deletes files.
    """
    p = Path(project_path).resolve(strict=False)
    if p.is_file() and p.suffix.lower() == ".eprj3":
        proj_dir = p.parent
        manifest_path: Optional[Path] = p
    elif p.is_dir():
        proj_dir = p
        eprj_list = sorted(proj_dir.glob("*.eprj3"))
        manifest_path = eprj_list[0] if eprj_list else (proj_dir / "project.json" if (proj_dir / "project.json").is_file() else None)
    else:
        raise ValueError(f"Project path does not exist: {project_path}")

    # Collect expected PCB paths from manifest (if readable JSON) + caller overrides
    expected_pcbs: List[str] = [str(x).replace("\\", "/") for x in (expected_pcb_relpaths or []) if str(x).strip()]
    manifest_uuids: Dict[str, str] = {}
    if manifest_path and manifest_path.is_file():
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            if isinstance(mdata, dict):
                pcbs_sec = mdata.get("pcbs") or mdata.get("pcb") or {}
                if isinstance(pcbs_sec, dict):
                    for uid, info in pcbs_sec.items():
                        if isinstance(info, dict) and info.get("path"):
                            rp = str(info["path"]).replace("\\", "/")
                            if rp not in expected_pcbs:
                                expected_pcbs.append(rp)
                            manifest_uuids[rp] = str(uid)
                        elif isinstance(info, str) and info.strip():
                            rp = info.strip().replace("\\", "/")
                            # Only treat string values as file paths if they end with .epcb2 or exist on disk
                            # (avoid false EXPECTED_PCB_MISSING when .eprj3 stores board titles like {"uuid":"PCB1"}!)
                            if rp.lower().endswith(".epcb2") or (proj_dir / rp).is_file():
                                if rp not in expected_pcbs:
                                    expected_pcbs.append(rp)
                                manifest_uuids[rp] = str(uid)
                elif isinstance(pcbs_sec, list):
                    for info in pcbs_sec:
                        if isinstance(info, dict) and info.get("path"):
                            rp = str(info["path"]).replace("\\", "/")
                            if rp not in expected_pcbs:
                                expected_pcbs.append(rp)
                            if info.get("uuid"):
                                manifest_uuids[rp] = str(info["uuid"])
        except Exception:
            pass

    # Scan project tree read-only for all .epcb2 / .esch2 files
    all_pcbs: List[Dict[str, Any]] = []
    all_schs: List[Dict[str, Any]] = []
    for f in sorted(proj_dir.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(proj_dir)
        if any(part in (".git", "node_modules") for part in rel.parts):
            continue
        suf = f.suffix.lower()
        if suf in (".epcb2", ".esch2"):
            meta = _extract_v3_doc_meta(f)
            meta["relPath"] = rel.as_posix()
            meta["isNestedAbsoluteArtifact"] = _is_nested_abs_relpath(rel.parts, proj_dir)
            if suf == ".epcb2":
                all_pcbs.append(meta)
            else:
                all_schs.append(meta)

    # Default expected PCB if manifest didn't enumerate one: top-level pcb/*.epcb2
    if not expected_pcbs:
        expected_pcbs = [m["relPath"] for m in all_pcbs if not m["isNestedAbsoluteArtifact"] and len(Path(m["relPath"]).parts) <= 2]

    anomalies: List[Dict[str, Any]] = []
    recovery_candidates: List[Dict[str, Any]] = []

    # 1) Nested absolute-path artifact detection
    nested_files = [m for m in (all_pcbs + all_schs) if m["isNestedAbsoluteArtifact"]]
    for nf in nested_files:
        anomalies.append(
            {
                "code": "NESTED_ABSOLUTE_PATH_ARTIFACT",
                "severity": "error",
                "relPath": nf["relPath"],
                "sizeBytes": nf["sizeBytes"],
                "uuid": nf["uuid"],
                "message": (
                    f"Document written inside nested absolute-path directory '{nf['relPath']}' "
                    f"({nf['sizeBytes']} bytes) — likely triggered by uncanonicalized '..' open path"
                ),
            }
        )

    # 2) Duplicate UUID detection across PCB and SCH trees
    for kind_lbl, flist in (("pcb", all_pcbs), ("sch", all_schs)):
        by_uuid: Dict[str, List[Dict[str, Any]]] = {}
        for m in flist:
            if m["uuid"]:
                by_uuid.setdefault(m["uuid"], []).append(m)
        for uid, copies in sorted(by_uuid.items()):
            if len(copies) >= 2:
                largest = max(copies, key=lambda x: x["sizeBytes"])
                anomalies.append(
                    {
                        "code": "DUPLICATE_DOCUMENT_UUID",
                        "severity": "error",
                        "kind": kind_lbl,
                        "uuid": uid,
                        "files": [{"relPath": c["relPath"], "sizeBytes": c["sizeBytes"], "looksLikeEmptyShell": c["looksLikeEmptyShell"]} for c in copies],
                        "message": f"Multiple {kind_lbl.upper()} files share identical UUID '{uid}': {[c['relPath'] for c in copies]}",
                    }
                )
                recovery_candidates.append(
                    {
                        "uuid": uid,
                        "largestFullCopy": largest["relPath"],
                        "largestSizeBytes": largest["sizeBytes"],
                        "allCopies": [c["relPath"] for c in copies],
                        "manualAction": "Inspect full copy vs expected target in a clean backup before manually restoring; NEVER silently overwrite.",
                    }
                )

    # 3) Empty-shell target PCB detection
    pcb_by_rel = {m["relPath"]: m for m in all_pcbs}
    for exp_rel in expected_pcbs:
        target_m = pcb_by_rel.get(exp_rel)
        if target_m is None:
            anomalies.append(
                {
                    "code": "EXPECTED_PCB_MISSING",
                    "severity": "error",
                    "expectedRelPath": exp_rel,
                    "message": f"Expected target PCB '{exp_rel}' is missing from project tree",
                }
            )
        elif target_m["looksLikeEmptyShell"] and (
            target_m["sizeBytes"] <= EMPTY_SHELL_MAX_BYTES
            or any(m["relPath"] != exp_rel and m["sizeBytes"] > target_m["sizeBytes"] * 2 for m in all_pcbs)
        ):
            # Look for a larger sibling/nested PCB copy
            larger = [m for m in all_pcbs if m["relPath"] != exp_rel and m["sizeBytes"] > target_m["sizeBytes"] * 2]
            anomalies.append(
                {
                    "code": "EMPTY_SHELL_TARGET_PCB",
                    "severity": "error",
                    "expectedRelPath": exp_rel,
                    "sizeBytes": target_m["sizeBytes"],
                    "entityLineCount": target_m["entityLineCount"],
                    "suspectedFullCopies": [m["relPath"] for m in larger],
                    "message": (
                        f"Expected target PCB '{exp_rel}' is still an empty shell ({target_m['sizeBytes']} bytes, "
                        f"{target_m['entityLineCount']} entities)"
                        + (f"; larger PCB file(s) found at {[m['relPath'] for m in larger]}" if larger else "")
                    ),
                }
            )

    export_blocked = len(anomalies) > 0
    return {
        "ok": not export_blocked,
        "readOnly": True,
        "silentOverwriteForbidden": True,
        "exportBlocked": export_blocked,
        "schemaVersion": PERSISTENCE_SCHEMA_VERSION,
        "projectDir": proj_dir.as_posix(),
        "manifestPath": manifest_path.as_posix() if manifest_path else None,
        "expectedPcbPaths": expected_pcbs,
        "pcbFiles": all_pcbs,
        "schFiles": all_schs,
        "anomalyCount": len(anomalies),
        "anomalies": anomalies,
        "recoveryInfo": recovery_candidates,
    }


def _extract_reopen_state(state_or_snap: Any) -> Dict[str, Any]:
    """Normalize either a pcb-geometry-snapshot/1.0 OR lightweight stackup/counts summary dict."""
    if not isinstance(state_or_snap, dict):
        raise ValueError("Expected snapshot or project state dict")
    if "components" in state_or_snap and isinstance(state_or_snap.get("components"), list):
        snap = state_or_snap if state_or_snap.get("contentDigest") else load_pcb_snapshot(state_or_snap)
        stack_layers = (snap.get("stackup") or {}).get("layers") or []
        copper_order = [ly["id"] for ly in stack_layers if ly.get("type") == "copper"]
        diel_thick = [ly.get("thicknessMm") for ly in stack_layers if ly.get("type") != "copper"]
        return {
            "copperLayerCount": len(copper_order),
            "copperLayerOrder": copper_order,
            "dielectricThicknessesMm": diel_thick,
            "componentCount": len(snap.get("components") or []),
            "designators": sorted(c["designator"] for c in (snap.get("components") or [])),
            "trackCount": len(snap.get("tracks") or []),
            "arcCount": len(snap.get("arcs") or []),
            "viaCount": len(snap.get("vias") or []),
            "apiSaveReturnedTrue": state_or_snap.get("apiSaveReturnedTrue"),
            "singleFileFormatValid": state_or_snap.get("singleFileFormatValid"),
        }
    stack_layers = (state_or_snap.get("stackup") or {}).get("layers") or []
    copper_order = list(state_or_snap.get("copperLayerOrder") or [ly["id"] for ly in stack_layers if ly.get("type") == "copper"])
    diel_thick = list(
        state_or_snap.get("dielectricThicknessesMm")
        if state_or_snap.get("dielectricThicknessesMm") is not None
        else [ly.get("thicknessMm") for ly in stack_layers if ly.get("type") != "copper"]
    )
    copper_cnt = int(state_or_snap.get("copperLayerCount") if state_or_snap.get("copperLayerCount") is not None else len(copper_order))
    return {
        "copperLayerCount": copper_cnt,
        "copperLayerOrder": copper_order,
        "dielectricThicknessesMm": diel_thick,
        "componentCount": state_or_snap.get("componentCount"),
        "designators": sorted(state_or_snap.get("designators") or []) if state_or_snap.get("designators") is not None else None,
        "trackCount": state_or_snap.get("trackCount"),
        "arcCount": state_or_snap.get("arcCount"),
        "viaCount": state_or_snap.get("viaCount"),
        "apiSaveReturnedTrue": state_or_snap.get("apiSaveReturnedTrue"),
        "singleFileFormatValid": state_or_snap.get("singleFileFormatValid"),
    }


def verify_reopen_consistency(
    expected_state_or_snap: Any,
    reopened_state_or_snap: Any,
    *,
    thickness_tol_mm: float = 0.005,
) -> Dict[str, Any]:
    """
    Issue #35: Independently verify reopened project session state against expected
    pre-close state (copper layer count, stackup order, dielectric thicknesses,
    component count/set, and track/arc/via counts).

    Explicitly rejects relying solely on API `true` or single-file `format validate`.
    """
    exp = _extract_reopen_state(expected_state_or_snap)
    got = _extract_reopen_state(reopened_state_or_snap)
    mismatches: List[Dict[str, Any]] = []

    if exp["copperLayerCount"] <= 0 or got["copperLayerCount"] <= 0:
        mismatches.append(
            {
                "code": "STACKUP_UNVERIFIED_MISSING_LAYERS",
                "expected": exp["copperLayerCount"],
                "actual": got["copperLayerCount"],
                "message": "Reopened stackup copper layer count is missing/0; API true or single-file format validity is insufficient",
            }
        )
    elif exp["copperLayerCount"] != got["copperLayerCount"]:
        mismatches.append(
            {
                "code": "STACKUP_LAYER_COUNT_MISMATCH",
                "expected": exp["copperLayerCount"],
                "actual": got["copperLayerCount"],
                "message": f"Reopened copper layer count mismatch: expected {exp['copperLayerCount']} layers, got {got['copperLayerCount']}",
            }
        )

    if exp["copperLayerOrder"] and got["copperLayerOrder"] != exp["copperLayerOrder"]:
        mismatches.append(
            {
                "code": "STACKUP_ORDER_MISMATCH",
                "expected": exp["copperLayerOrder"],
                "actual": got["copperLayerOrder"],
                "message": f"Reopened copper layer order mismatch: expected {exp['copperLayerOrder']}, got {got['copperLayerOrder']}",
            }
        )

    if exp["dielectricThicknessesMm"]:
        ed = exp["dielectricThicknessesMm"]
        gd = got["dielectricThicknessesMm"]
        if len(ed) != len(gd) or any(
            (a is None) != (b is None) or (a is not None and b is not None and abs(float(a) - float(b)) > thickness_tol_mm)
            for a, b in zip(ed, gd)
        ):
            mismatches.append(
                {
                    "code": "STACKUP_DIELECTRIC_THICKNESS_MISMATCH",
                    "expected": ed,
                    "actual": gd,
                    "message": f"Reopened dielectric thicknesses mismatch: expected {ed} mm, got {gd} mm",
                }
            )

    for fld, code in (
        ("componentCount", "REOPEN_COMPONENT_COUNT_MISMATCH"),
        ("trackCount", "REOPEN_TRACK_COUNT_MISMATCH"),
        ("arcCount", "REOPEN_ARC_COUNT_MISMATCH"),
        ("viaCount", "REOPEN_VIA_COUNT_MISMATCH"),
    ):
        if exp.get(fld) is not None and got.get(fld) != exp.get(fld):
            mismatches.append(
                {
                    "code": code,
                    "expected": exp.get(fld),
                    "actual": got.get(fld),
                    "message": f"Reopened {fld} mismatch: expected {exp.get(fld)}, got {got.get(fld)}",
                }
            )

    if exp.get("designators") is not None:
        if got.get("designators") is None:
            mismatches.append(
                {
                    "code": "REOPEN_DESIGNATOR_SET_UNVERIFIED",
                    "expectedCount": len(exp["designators"]),
                    "message": "Reopened state omitted component designator list while expected state provided it",
                }
            )
        elif exp["designators"] != got["designators"]:
            missing_d = sorted(set(exp["designators"]) - set(got["designators"]))
            extra_d = sorted(set(got["designators"]) - set(exp["designators"]))
            mismatches.append(
                {
                    "code": "REOPEN_DESIGNATOR_SET_MISMATCH",
                    "missingDesignators": missing_d,
                    "extraDesignators": extra_d,
                    "message": f"Reopened component designators diverged (missing={missing_d}, extra={extra_d})",
                }
            )

    return {
        "ok": len(mismatches) == 0,
        "schemaVersion": PERSISTENCE_SCHEMA_VERSION,
        "apiTrueInsufficient": True,
        "singleFileFormatValidInsufficient": True,
        "expected": exp,
        "reopened": got,
        "mismatchCount": len(mismatches),
        "mismatches": mismatches,
    }
