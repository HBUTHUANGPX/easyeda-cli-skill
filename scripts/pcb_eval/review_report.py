"""
Issue #20: Read-only unified PCB engineering review report (JSON + Markdown +
offline annotated SVG) and anti-gaming revision-to-revision comparison.

Hard guarantees:
- Merges snapshot, constraints, trace-graph, return-path, power-PDN, mechanical/
  assembly, scoring, and optional production audit (`pcb-audit`/`bom-cpl`) findings.
- Every finding has a deterministic stable ID, severity, kind (`actual_error` |
  `heuristic_risk` | `manual_review`), ruleSource, target, layer, coordsMm,
  measuredValue, recommendation, and verificationStatus.
- Explicitly reports coverage gaps — NEVER reports "0 issues" when a module was
  skipped or unverified.
- Revision diff (`compare_pcb_revisions`) checks origin/unit/ruleVersion parity
  first and classifies issues into `added`, `resolved`, `unchanged`, and
  `evidence_lost` — NEVER marking an issue `resolved` if a newer revision omitted
  a copper layer or lost verification coverage!
- Strictly read-only: never writes project files, never uploads, never places orders.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .constraints import validate_constraints
from .mechanical_assembly import audit_mechanical_assembly
from .power_pdn import analyze_power_pdn
from .return_path import analyze_return_path
from .scoring import score_pcb
from .sensor_layout import compare_sensor_revisions
from .snapshot import load_pcb_snapshot, validate_snapshot
from .trace_graph import analyze_traces

REVIEW_SCHEMA_VERSION = "pcb-review-report/1.0"


def _stable_finding_id(
    module: str,
    code: str,
    target: str,
    layer: str,
    coords: Optional[Dict[str, Any]],
    disambiguator: str = "",
) -> str:
    has_coords = isinstance(coords, dict) and coords.get("xMm") is not None and coords.get("yMm") is not None
    qx = round(float(coords["xMm"]), 1) if has_coords else "na"
    qy = round(float(coords["yMm"]), 1) if has_coords else "na"
    # When coords are absent, include normalized disambiguator so distinct coordinate-less findings never collide!
    tail = "" if has_coords else f"|{disambiguator.strip()}"
    raw = f"{module}|{code}|{target}|{layer}|{qx}|{qy}{tail}"
    return f"F-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10].upper()}"


def _make_finding(
    *,
    module: str,
    code: str,
    severity: str,
    kind: str,
    rule_source: str,
    target: str,
    layer: Optional[str],
    coords_mm: Optional[Dict[str, Any]],
    measured_value: Any,
    recommendation: str,
    verification_status: str = "verified",
    message: str = "",
    gate_id: Optional[str] = None,
) -> Dict[str, Any]:
    ly = str(layer or "board")
    msg_str = message or recommendation
    rec: Dict[str, Any] = {
        "id": _stable_finding_id(module, code, target, ly, coords_mm, disambiguator=msg_str),
        "module": module,
        "code": code,
        "severity": severity,
        "kind": kind,  # actual_error | heuristic_risk | manual_review
        "ruleSource": rule_source,
        "target": target,
        "layer": ly,
        "coordsMm": coords_mm,
        "measuredValue": measured_value,
        "recommendation": recommendation,
        "verificationStatus": verification_status,
        "message": msg_str,
    }
    if gate_id:
        rec["gateId"] = gate_id
    return rec


def render_review_svg(snap: Dict[str, Any], findings: Sequence[Dict[str, Any]], title: str = "PCB Review") -> str:
    """Render an offline standalone SVG map with tooltips and numbered finding legend."""
    bb = (snap.get("boardOutline") or {}).get("bboxMm") or {"xminMm": 0.0, "yminMm": 0.0, "xmaxMm": 50.0, "ymaxMm": 40.0}
    pad, scale = 5.0, 10.0
    board_w_px = int(max(12.0, bb["xmaxMm"] - bb["xminMm"] + 2 * pad) * scale)
    board_h_px = int(max(12.0, bb["ymaxMm"] - bb["yminMm"] + 2 * pad) * scale)

    def tx(x: float) -> float:
        return round((x - bb["xminMm"] + pad) * scale, 2)

    def ty(y: float) -> float:
        return round((bb["ymaxMm"] - y + pad) * scale, 2)

    pinned: List[Tuple[int, Dict[str, Any], float, float]] = []
    for f in findings:
        co = f.get("coordsMm")
        if not isinstance(co, dict) or co.get("xMm") is None or co.get("yMm") is None:
            continue
        pinned.append((len(pinned) + 1, f, tx(co["xMm"]), ty(co["yMm"])))

    legend_rows = min(len(pinned), 20)
    legend_h = (22 + legend_rows * 14) if legend_rows > 0 else 0
    w_px = max(board_w_px, 420)
    h_px = board_h_px + legend_h

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w_px}" height="{h_px}" viewBox="0 0 {w_px} {h_px}">',
        '<rect width="100%" height="100%" fill="#0f172a"/>',
        f'<text x="10" y="16" fill="#e2e8f0" font-size="11" font-family="monospace">{html.escape(title)}</text>',
        f'<rect x="{tx(bb["xminMm"])}" y="{ty(bb["ymaxMm"])}" width="{round((bb["xmaxMm"]-bb["xminMm"])*scale,2)}" '
        f'height="{round((bb["ymaxMm"]-bb["yminMm"])*scale,2)}" fill="#1e293b" stroke="#94a3b8" stroke-width="1.5"/>',
    ]
    for t in (snap.get("tracks") or [])[:400]:
        col = "#3b82f6" if t["layer"] == "bottom" else "#ef4444"
        lines.append(
            f'<line x1="{tx(t["x1Mm"])}" y1="{ty(t["y1Mm"])}" x2="{tx(t["x2Mm"])}" y2="{ty(t["y2Mm"])}" '
            f'stroke="{col}" stroke-opacity="0.35" stroke-width="1.2"/>'
        )
    for c in snap.get("components") or []:
        cbb = c.get("bodyBBoxMm")
        if not cbb:
            continue
        lines.append(
            f'<rect x="{tx(cbb["xminMm"])}" y="{ty(cbb["ymaxMm"])}" '
            f'width="{max(2,round((cbb["xmaxMm"]-cbb["xminMm"])*scale,2))}" '
            f'height="{max(2,round((cbb["ymaxMm"]-cbb["yminMm"])*scale,2))}" '
            'fill="#334155" fill-opacity="0.45" stroke="#64748b" stroke-width="0.8"/>'
        )
    kind_color = {"actual_error": "#ef4444", "heuristic_risk": "#f59e0b", "manual_review": "#38bdf8"}
    for pin_idx, f, cx, cy in pinned:
        col = kind_color.get(f["kind"], "#f59e0b")
        tip = html.escape(f"#{pin_idx} [{f['id']}] {f['module']}/{f['code']} ({f['target']}): {f['message']}")
        lines.append(
            f'<g><title>{tip}</title>'
            f'<circle cx="{cx}" cy="{cy}" r="7" fill="{col}" fill-opacity="0.85" stroke="#ffffff" stroke-width="1"/>'
            f'<text x="{cx}" y="{cy}" fill="#ffffff" font-size="8" font-family="monospace" text-anchor="middle" dominant-baseline="middle">{pin_idx}</text></g>'
        )
    if legend_rows > 0:
        ly0 = board_h_px + 14
        lines.append(f'<text x="10" y="{ly0}" fill="#94a3b8" font-size="10" font-family="monospace">Finding Legend:</text>')
        for row_i, (pin_idx, f, _, _) in enumerate(pinned[:legend_rows]):
            col = kind_color.get(f["kind"], "#f59e0b")
            lbl = html.escape(f"#{pin_idx} [{f['id']}] {f['code']} ({f['target']})")
            lines.append(f'<text x="14" y="{ly0 + 14 * (row_i + 1)}" fill="{col}" font-size="9" font-family="monospace">{lbl}</text>')
    lines.append("</svg>")
    return "\n".join(lines)


def render_review_markdown(rep: Dict[str, Any]) -> str:
    sc = rep["scoreReport"]["scoreSummary"]
    lines = [
        f"# PCB Engineering Review — `{rep['designId']}` ({rep['stage']})",
        "",
        f"- **Verdict**: `{rep['scoreReport']['verdict']}` (`autoSelectEligible={rep['scoreReport']['autoSelectEligible']}`)",
        f"- **Scores**: conservative=`{sc['conservativeScore']}`, verified=`{sc['verifiedScore']}`, coverage=`{sc['coveragePct']}%`",
        f"- **Snapshot Digest**: `{rep['contentDigest'][:16]}...` | Origin: `{rep['originMm']}` | RuleVersion: `{rep['ruleVersion']}`",
        f"- **Findings**: actual_errors=`{rep['counts']['actualErrorCount']}`, heuristic_risks=`{rep['counts']['heuristicRiskCount']}`, manual_review=`{rep['counts']['manualReviewCount']}`, coverage_gaps=`{len(rep['coverageGaps'])}`",
        "",
    ]
    if rep["coverageGaps"]:
        lines.append("## Coverage Gaps (Unverified Modules — Never Counted as Zero Issues)")
        for g in rep["coverageGaps"]:
            lines.append(f"- **[{g['module']}]** `{g['code']}`: {g['reason']}")
        lines.append("")

    for section_title, kind_key in (
        ("Actual Errors", "actual_error"),
        ("Heuristic Risks", "heuristic_risk"),
        ("Manual Review Items", "manual_review"),
    ):
        items = [f for f in rep["findings"] if f["kind"] == kind_key]
        lines.append(f"## {section_title} ({len(items)})")
        if not items:
            lines.append("- None.")
        else:
            for f in items:
                co = f" @ ({f['coordsMm']['xMm']}, {f['coordsMm']['yMm']}) mm" if isinstance(f.get("coordsMm"), dict) and f["coordsMm"].get("xMm") is not None else ""
                lines.append(f"- `{f['id']}` **[{f['module']}/{f['code']}]** `{f['target']}` ({f['layer']}{co}): {f['message']} — *{f['recommendation']}*")
        lines.append("")
    return "\n".join(lines)


def generate_pcb_review(
    snapshot_or_path: Any,
    *,
    constraints_or_path: Any = None,
    stage: str = "CP4",
    power_budgets: Optional[Sequence[Dict[str, Any]]] = None,
    assembly_profile: str = "standard",
    mechanical_specs: Optional[Dict[str, Any]] = None,
    silkscreen_items: Optional[Sequence[Dict[str, Any]]] = None,
    production_audit: Optional[Dict[str, Any]] = None,
    revision_label: str = "revA",
) -> Dict[str, Any]:
    """Run read-only multi-module PCB review and emit JSON, Markdown, and offline SVG."""
    snap_val = validate_snapshot(snapshot_or_path)
    snap = snap_val["snapshot"]
    c_rep = validate_constraints(constraints_or_path, snapshot=snap) if constraints_or_path is not None else None
    score_rep = score_pcb(snap, constraints_or_path=constraints_or_path, stage=stage, candidate_id=revision_label)
    trace_rep = analyze_traces(snap, constraints_data={"constraints": c_rep["constraints"]} if c_rep else None) if stage == "CP4" else None
    rp_rep = analyze_return_path(snap) if stage == "CP4" else None
    pdn_rep = analyze_power_pdn(snap, power_budgets) if power_budgets else None
    asm_rep = audit_mechanical_assembly(snap, profile=assembly_profile, mechanical_specs=mechanical_specs, silkscreen_items=silkscreen_items)

    findings: List[Dict[str, Any]] = []
    coverage_gaps: List[Dict[str, Any]] = []
    verified_modules: Dict[str, bool] = {}

    # 1) Snapshot completeness
    verified_modules["snapshot"] = bool(snap_val["ok"])
    for f in snap_val["fails"]:
        findings.append(
            _make_finding(
                module="snapshot", code=f["code"], severity="error", kind="actual_error",
                rule_source="pcb-geometry-snapshot/1.0", target=str(f.get("section") or f.get("layers") or "snapshot"),
                layer="board", coords_mm=None, measured_value=f.get("actual"),
                recommendation="Re-export complete PCB snapshot via paginated doc api before sign-off",
                message=str(f.get("message") or f["code"]),
            )
        )
    if snap["completeness"]["missingSections"]:
        coverage_gaps.append({"module": "snapshot", "code": "MISSING_SECTIONS", "reason": f"Missing sections: {snap['completeness']['missingSections']}"})

    # 2) Scoring hard gates (locked parts, keepouts, DRC, unrouted, datasheet rules)
    hard_gate_statuses = {g["id"]: g["status"] for g in score_rep["hardGates"]}
    verified_modules["scoring"] = bool(score_rep["publishable"]) and all(st != "unknown" for st in hard_gate_statuses.values())
    for g in score_rep["hardGates"]:
        if g["status"] == "fail":
            for v in g.get("violations") or [{"code": g["id"], "message": g["reason"]}]:
                findings.append(
                    _make_finding(
                        module="scoring", code=str(v.get("code") or g["id"]), severity="error", kind="actual_error",
                        rule_source=str(v.get("source") or g["id"]),
                        target=str(v.get("designator") or v.get("net") or g["id"]),
                        layer=v.get("layer"), coords_mm=v.get("coordsMm") or v.get("actualMm"),
                        measured_value=v.get("deltaMm") or v.get("measured") or v.get("protrusionMm"),
                        recommendation=f"Resolve hard gate failure in {g['id']} before release",
                        message=str(v.get("message") or g["reason"]),
                        gate_id=g["id"],
                    )
                )
        elif g["status"] == "unknown":
            coverage_gaps.append({"module": "scoring", "code": g["id"], "reason": g["reason"]})

    # 3) Trace graph detours & anomalies (heuristic risks vs open errors already captured)
    if trace_rep is not None:
        verified_modules["trace"] = bool(trace_rep.get("verified"))
        if not trace_rep.get("verified"):
            coverage_gaps.append({"module": "trace", "code": "TRACE_AUDIT_UNVERIFIED", "reason": str(trace_rep.get("reason") or "Incomplete trace geometry")})
        else:
            for a in trace_rep.get("anomalies") or []:
                code = a.get("code")
                if code == "EXCESSIVE_DETOUR":
                    findings.append(
                        _make_finding(
                            module="trace", code=code, severity="warning", kind="heuristic_risk",
                            rule_source="trace-audit:detour_threshold",
                            target=f"{a.get('net')}:{'->'.join(a.get('endpoints') or [])}",
                            layer=a.get("layer"), coords_mm=a.get("coordsMm"),
                            measured_value=a.get("detourRatio"),
                            recommendation="Inspect route path and consider local straightening if unobstructed",
                            message=str(a.get("message") or code),
                        )
                    )
                elif code == "CROSS_LAYER_CROSSING_NO_VIA":
                    findings.append(
                        _make_finding(
                            module="trace", code=code, severity="warning", kind="heuristic_risk",
                            rule_source="trace-audit:layer_isolation",
                            target=str(a.get("net")), layer=",".join(a.get("layers") or []),
                            coords_mm=a.get("coordsMm"), measured_value=a.get("trackIds"),
                            recommendation="Verify whether a via was intentionally omitted or missed at cross-layer crossing",
                            message=str(a.get("message") or code),
                        )
                    )
    else:
        verified_modules["trace"] = False
        coverage_gaps.append({"module": "trace", "code": "STAGE_NOT_ROUTED", "reason": f"Trace audit skipped at stage {stage}"})

    # 4) Return path audit
    if rp_rep is not None:
        verified_modules["return_path"] = bool(rp_rep.get("verified"))
        if not rp_rep.get("verified"):
            coverage_gaps.append({"module": "return_path", "code": str(rp_rep.get("reason") or "RETURN_PATH_UNVERIFIED"), "reason": "Rebuilt filledCopper missing or stale; return-path continuity unverified"})
        else:
            for item in (
                rp_rep["floatingIslands"]
                + rp_rep["narrowBridges"]
                + rp_rep["unconnectedStitchingVias"]
                + rp_rep["antipadBreaks"]
                + rp_rep["referenceInterruptions"]
                + rp_rep["layerChangeAudits"]
            ):
                findings.append(
                    _make_finding(
                        module="return_path", code=item["code"], severity="warning", kind="heuristic_risk",
                        rule_source="return-path-audit",
                        target=str(item.get("net") or item.get("fillId") or item.get("viaId") or "gnd"),
                        layer=item.get("layer") or item.get("fromLayer"),
                        coords_mm=item.get("coordsMm") or item.get("startMm"),
                        measured_value=item.get("gapLengthMm") or item.get("widthMm") or item.get("voidSpanMm"),
                        recommendation="Restore continuous reference copper or add connected stitching return path",
                        message=str(item.get("message") or item["code"]),
                    )
                )
    else:
        verified_modules["return_path"] = False
        coverage_gaps.append({"module": "return_path", "code": "STAGE_NOT_ROUTED", "reason": f"Return-path audit skipped at stage {stage}"})

    # 5) Power PDN (optional)
    if pdn_rep is not None:
        verified_modules["power_pdn"] = bool(pdn_rep.get("verified"))
        if not pdn_rep.get("verified"):
            coverage_gaps.append({"module": "power_pdn", "code": "PDN_PARTIAL_OR_UNVERIFIED", "reason": f"{len(pdn_rep.get('unknownItems', []))} unknown PDN item(s)"})
        for nrep in pdn_rep.get("nets") or []:
            if nrep.get("budgetExceeded"):
                findings.append(
                    _make_finding(
                        module="power_pdn", code="PDN_VOLTAGE_DROP_BUDGET_EXCEEDED", severity="error", kind="actual_error",
                        rule_source="power-pdn-audit:dropBudgetV", target=str(nrep.get("net") or "power"),
                        layer="board", coords_mm=None,
                        measured_value=nrep.get("maxSteadyVoltageDropV"),
                        recommendation="Widen power trunk/neck or add parallel copper/vias to satisfy DC voltage-drop budget",
                        message=(
                            f"Power net '{nrep.get('net')}' max DC drop {nrep.get('maxSteadyVoltageDropV')} V "
                            f"exceeds budget {nrep.get('dropBudgetV')} V"
                        ),
                    )
                )
            for uitem in nrep.get("unknownItems") or []:
                if uitem.get("code") == "LOAD_PATH_OPEN":
                    findings.append(
                        _make_finding(
                            module="power_pdn", code="PDN_LOAD_PATH_OPEN", severity="error", kind="actual_error",
                            rule_source="power-pdn-audit", target=f"{nrep.get('net')}:{uitem.get('pad')}",
                            layer="board", coords_mm=None, measured_value=None,
                            recommendation="Route continuous power copper from sourcePad to load pad",
                            message=f"Power load '{uitem.get('pad')}' on net '{nrep.get('net')}' has no routed path from source",
                        )
                    )
            for bn in nrep.get("bottlenecks") or []:
                findings.append(
                    _make_finding(
                        module="power_pdn", code=bn["code"], severity="warning", kind="heuristic_risk",
                        rule_source="power-pdn-audit", target=str(bn.get("net") or nrep.get("net")),
                        layer=bn.get("layer"), coords_mm=bn.get("coordsMm"),
                        measured_value=bn.get("voltageDropV") or bn.get("continuousAmp"),
                        recommendation="Widen power trace neck or add parallel stitching vias to reduce DC drop",
                        message=str(bn.get("message") or bn["code"]),
                    )
                )
    else:
        verified_modules["power_pdn"] = False
        coverage_gaps.append({"module": "power_pdn", "code": "POWER_BUDGETS_NOT_SUPPLIED", "reason": "No per-net current budgets provided; DC IR drop unverified"})

    # 6) Mechanical & assembly audit
    asm_subchecks = {
        "silkscreen": bool(asm_rep.get("silkscreenAuditVerified")),
        "3dHeights": asm_rep.get("3dInterferenceExcluded") != "unverified_missing_height_data",
        "clearances": bool(isinstance(mechanical_specs, dict) and mechanical_specs.get("clearances")),
        "imuAxisSpecs": bool(isinstance(mechanical_specs, dict) and mechanical_specs.get("imuAxisSpecs")),
        "mechanicalSpecs": bool(mechanical_specs),
    }
    verified_modules["assembly"] = True
    if not asm_subchecks["silkscreen"]:
        coverage_gaps.append({"module": "assembly", "code": "SILKSCREEN_NOT_EXTRACTED", "reason": "Silkscreen primitives absent; legibility/polarity checks unverified"})
    if not asm_subchecks["3dHeights"]:
        coverage_gaps.append({"module": "assembly", "code": "MISSING_3D_HEIGHT_DATA", "reason": "3D component heights/enclosure ceiling absent; 3D interference unverified"})
    for af in asm_rep.get("findings") or []:
        rec_text = (
            "; ".join(af["postEditRequirements"])
            if isinstance(af.get("postEditRequirements"), list) and af["postEditRequirements"]
            else "Adjust clearance, connector/IMU orientation, or silkscreen label placement"
        )
        findings.append(
            _make_finding(
                module="assembly", code=af["code"], severity=af["severity"],
                kind="actual_error" if af["severity"] == "error" else "heuristic_risk",
                rule_source=f"mechanical-assembly:{assembly_profile}",
                target=str(af.get("padRef") or af.get("designator") or af.get("text") or "assembly"),
                layer=af.get("layer"), coords_mm=af.get("coordsMm"),
                measured_value=af.get("minDrillToPadClearanceMm") if af.get("minDrillToPadClearanceMm") is not None else (af.get("measuredHeightMm") or af.get("gapMm")),
                recommendation=rec_text,
                message=str(af.get("message") or af["code"]),
            )
        )
    for mr in asm_rep.get("manualReviewItems") or []:
        findings.append(
            _make_finding(
                module="assembly", code=mr["code"], severity="info", kind="manual_review",
                rule_source=f"mechanical-assembly:{assembly_profile}",
                target=str(mr.get("designator") or "board"), layer="board", coords_mm=None,
                measured_value=None, recommendation=str(mr["message"]),
                verification_status="manual_required", message=str(mr["message"]),
            )
        )

    # 7) Optional external production audit (`pcb-audit` / `bom-cpl`) — ingest BOTH `fails` AND `mismatches`!
    if isinstance(production_audit, dict):
        verified_modules["production"] = True
        prod_added = 0
        for mm in (production_audit.get("mismatches") or []):
            prod_added += 1
            mm_dict = mm if isinstance(mm, dict) else {"reason": str(mm)}
            findings.append(
                _make_finding(
                    module="production", code=str(mm_dict.get("code") or "PRODUCTION_PARITY_MISMATCH"),
                    severity="error", kind="actual_error",
                    rule_source="pcb-audit/bom-cpl", target=str(mm_dict.get("designator") or "production"),
                    layer="board", coords_mm=None, measured_value=mm_dict.get("delta"),
                    recommendation="Re-export synchronized BOM/CPL/PCB artifacts and re-run pcb-audit",
                    message=str(mm_dict.get("reason") or mm_dict.get("message") or mm_dict),
                )
            )
        for fl in (production_audit.get("fails") or []):
            prod_added += 1
            fl_dict = fl if isinstance(fl, dict) else {"message": str(fl)}
            findings.append(
                _make_finding(
                    module="production", code=str(fl_dict.get("code") or "PRODUCTION_AUDIT_FAIL"),
                    severity="error", kind="actual_error",
                    rule_source=str(production_audit.get("command") or "pcb-audit/bom-cpl"),
                    target=str(fl_dict.get("designator") or fl_dict.get("net") or "production"),
                    layer="board", coords_mm=None, measured_value=fl_dict.get("delta") or fl_dict.get("actual"),
                    recommendation="Resolve BOM/CPL/PCB production parity failure and re-run audit",
                    message=str(fl_dict.get("message") or fl_dict.get("reason") or fl_dict),
                )
            )
        if production_audit.get("ok") is False and prod_added == 0:
            findings.append(
                _make_finding(
                    module="production", code="PRODUCTION_AUDIT_FAILED", severity="error", kind="actual_error",
                    rule_source=str(production_audit.get("command") or "pcb-audit/bom-cpl"),
                    target="production", layer="board", coords_mm=None, measured_value=None,
                    recommendation="Inspect production audit output and resolve errors",
                    message=str(production_audit.get("error") or "External production audit returned ok=false"),
                )
            )
    else:
        verified_modules["production"] = False
        coverage_gaps.append({"module": "production", "code": "PRODUCTION_AUDIT_NOT_SUPPLIED", "reason": "No BOM/CPL/Gerber parity output merged into review"})

    # Deduplicate findings by stable ID deterministically
    uniq: Dict[str, Dict[str, Any]] = {}
    for f in findings:
        uniq.setdefault(f["id"], f)
    final_findings = sorted(uniq.values(), key=lambda x: ({"actual_error": 0, "heuristic_risk": 1, "manual_review": 2}[x["kind"]], x["module"], x["id"]))

    counts = {
        "total": len(final_findings),
        "actualErrorCount": sum(1 for f in final_findings if f["kind"] == "actual_error"),
        "heuristicRiskCount": sum(1 for f in final_findings if f["kind"] == "heuristic_risk"),
        "manualReviewCount": sum(1 for f in final_findings if f["kind"] == "manual_review"),
        "coverageGapCount": len(coverage_gaps),
    }
    constraints_digest = (
        hashlib.sha256(json.dumps(c_rep.get("constraints") or [], sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        if c_rep is not None
        else None
    )
    power_budgets_digest = (
        hashlib.sha256(json.dumps(list(power_budgets), sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        if power_budgets is not None
        else None
    )
    mechanical_specs_digest = (
        hashlib.sha256(json.dumps(mechanical_specs, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        if mechanical_specs is not None
        else None
    )
    mechanical_locks_digest = hashlib.sha256(
        json.dumps(snap.get("mechanicalLocks") or [], sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    report: Dict[str, Any] = {
        "ok": counts["actualErrorCount"] == 0 and score_rep["autoSelectEligible"],
        "readOnly": True,
        "schemaVersion": REVIEW_SCHEMA_VERSION,
        "revisionLabel": revision_label,
        "designId": snap.get("designId", ""),
        "stage": stage,
        "ruleVersion": score_rep["ruleVersion"],
        "constraintsDigest": constraints_digest,
        "powerBudgetsDigest": power_budgets_digest,
        "mechanicalSpecsDigest": mechanical_specs_digest,
        "mechanicalLocksDigest": mechanical_locks_digest,
        "assemblyProfile": assembly_profile,
        "assemblySubchecks": asm_subchecks,
        "sensorRevisionFingerprint": (asm_rep.get("sensorLayoutAudit") or {}).get("revisionFingerprint"),
        "viaInPadSummary": (asm_rep.get("viaInPadAudit") or {}).get("summary"),
        "hardGateStatuses": hard_gate_statuses,
        "originMm": snap["originMm"],
        "originalUnit": snap["originalUnit"],
        "contentDigest": snap["contentDigest"],
        "verifiedModules": verified_modules,
        "missingCopperLayers": snap["completeness"].get("missingCopperLayers", []),
        "counts": counts,
        "coverageGaps": coverage_gaps,
        "findings": final_findings,
        "scoreReport": score_rep,
    }
    report["svg"] = render_review_svg(snap, final_findings, title=f"{report['designId']} ({revision_label})")
    report["markdown"] = render_review_markdown(report)
    return report


def _parse_svg_dims(svg_text: str) -> Tuple[int, int]:
    mw = re.search(r'\bwidth="(\d+(?:\.\d+)?)"', svg_text or "")
    mh = re.search(r'\bheight="(\d+(?:\.\d+)?)"', svg_text or "")
    w = int(float(mw.group(1))) if mw else 540
    h = int(float(mh.group(1))) if mh else 440
    return max(200, w), max(160, h)


def compare_pcb_revisions(rev_a: Dict[str, Any], rev_b: Dict[str, Any]) -> Dict[str, Any]:
    """
    Compare two `generate_pcb_review` reports (rev_a -> rev_b):
    - Strictly validates both inputs have `schemaVersion == pcb-review-report/1.0`.
    - Warns first if designId, originMm, stage, ruleVersion, constraintsDigest, or assemblyProfile changed.
    - Classifies findings into `added`, `resolved`, `unchanged`, and `evidence_lost`.
    - Anti-gaming guarantee: dropping DRC, filledCopper, silkscreen, 3D heights, copper layers,
      or relaxing constraint thresholds NEVER marks an issue `resolved` — ALWAYS `evidence_lost`!
    """
    for lbl, rv in (("rev_a", rev_a), ("rev_b", rev_b)):
        if not isinstance(rv, dict) or rv.get("schemaVersion") != REVIEW_SCHEMA_VERSION:
            raise ValueError(f"{lbl} must be a valid '{REVIEW_SCHEMA_VERSION}' review report object")

    comp_warnings: List[str] = []
    if rev_a.get("designId") != rev_b.get("designId"):
        comp_warnings.append(f"designId changed: '{rev_a.get('designId')}' -> '{rev_b.get('designId')}'")
    if rev_a.get("originMm") != rev_b.get("originMm"):
        comp_warnings.append(f"Coordinate origin changed: {rev_a.get('originMm')} -> {rev_b.get('originMm')}; coordinate-based matching may not be directly comparable")
    if rev_a.get("stage") != rev_b.get("stage"):
        comp_warnings.append(f"Evaluation stage changed: '{rev_a.get('stage')}' -> '{rev_b.get('stage')}'")
    if rev_a.get("ruleVersion") != rev_b.get("ruleVersion"):
        comp_warnings.append(f"Rule version changed: '{rev_a.get('ruleVersion')}' -> '{rev_b.get('ruleVersion')}'")
    constraints_changed = rev_a.get("constraintsDigest") != rev_b.get("constraintsDigest")
    if constraints_changed:
        comp_warnings.append("Constraint specification/thresholds changed between revisions (constraintsDigest mismatch)")
    power_budgets_changed = rev_a.get("powerBudgetsDigest") != rev_b.get("powerBudgetsDigest")
    if power_budgets_changed:
        comp_warnings.append("Power PDN budget specification/thresholds changed between revisions (powerBudgetsDigest mismatch)")
    mech_specs_changed = rev_a.get("mechanicalSpecsDigest") != rev_b.get("mechanicalSpecsDigest")
    if mech_specs_changed:
        comp_warnings.append("Mechanical/assembly specification changed between revisions (mechanicalSpecsDigest mismatch)")
    mech_locks_changed = rev_a.get("mechanicalLocksDigest") != rev_b.get("mechanicalLocksDigest")
    if mech_locks_changed:
        comp_warnings.append("Snapshot mechanicalLocks changed between revisions (mechanicalLocksDigest mismatch)")
    asm_profile_changed = rev_a.get("assemblyProfile") != rev_b.get("assemblyProfile")
    if asm_profile_changed:
        comp_warnings.append(f"Assembly profile changed: '{rev_a.get('assemblyProfile')}' -> '{rev_b.get('assemblyProfile')}'")

    fa_map = {f["id"]: f for f in rev_a.get("findings") or []}
    fb_map = {f["id"]: f for f in rev_b.get("findings") or []}
    vm_b = rev_b.get("verifiedModules") or {}
    hg_b = rev_b.get("hardGateStatuses") or {}
    asm_sub_b = rev_b.get("assemblySubchecks") or {}
    b_missing_layers = set(rev_b.get("missingCopperLayers") or [])
    a_missing_layers = set(rev_a.get("missingCopperLayers") or [])
    newly_omitted_layers = b_missing_layers - a_missing_layers

    added: List[Dict[str, Any]] = []
    resolved: List[Dict[str, Any]] = []
    unchanged: List[Dict[str, Any]] = []
    evidence_lost: List[Dict[str, Any]] = []

    for fid, fa in sorted(fa_map.items()):
        if fid in fb_map:
            unchanged.append(fb_map[fid])
        else:
            mod = fa.get("module", "")
            code = str(fa.get("code") or "")
            gid = str(fa.get("gateId") or fa.get("ruleSource") or "")
            loss_reason: Optional[str] = None

            if bool(newly_omitted_layers) and mod in ("trace", "return_path", "scoring", "power_pdn"):
                loss_reason = f"Revision '{rev_b.get('revisionLabel')}' omitted copper layer(s) {sorted(newly_omitted_layers)}"
            elif mod == "scoring" and gid and hg_b.get(gid) == "unknown":
                loss_reason = f"Hard gate '{gid}' became unknown/unverified in revision '{rev_b.get('revisionLabel')}'"
            elif mod in ("scoring", "trace") and (constraints_changed or (mech_locks_changed and gid == "hard.locked_parts_intact")):
                loss_reason = "Constraint thresholds or snapshot mechanicalLocks changed between revisions; disappearance cannot be counted as resolved"
            elif mod == "power_pdn" and power_budgets_changed:
                loss_reason = "Power PDN budgets/thresholds changed between revisions; disappearance cannot be counted as resolved"
            elif mod == "assembly" and (code.startswith("SILKSCREEN_") or code == "MISSING_POLARITY_OR_PIN1_SILKSCREEN") and asm_sub_b.get("silkscreen") is False:
                loss_reason = f"Silkscreen data absent in revision '{rev_b.get('revisionLabel')}'"
            elif mod == "assembly" and code == "HEIGHT_EXCEEDS_ENCLOSURE_CEILING" and asm_sub_b.get("3dHeights") is False:
                loss_reason = f"3D height data absent in revision '{rev_b.get('revisionLabel')}'"
            elif mod == "assembly" and code in ("MATING_SWEEP_BLOCKED", "CABLE_BEND_SPACE_BLOCKED", "JUMPER_PULLOUT_BLOCKED", "MOUNTING_TOOL_CLEARANCE_BLOCKED", "ASSEMBLY_CLEARANCE_BLOCKED") and (asm_sub_b.get("clearances") is False or mech_specs_changed):
                loss_reason = "Mechanical clearance specs dropped or changed between revisions"
            elif mod == "assembly" and code in ("IMU_AXIS_CONVENTION_VIOLATION", "IMU_COMPONENT_MISSING") and (asm_sub_b.get("imuAxisSpecs") is False or mech_specs_changed):
                loss_reason = "IMU axis specs dropped or changed between revisions"
            elif mod == "assembly" and (asm_profile_changed or mech_specs_changed):
                loss_reason = "Assembly profile or mechanical specs changed between revisions; disappearance cannot be counted as resolved"
            elif vm_b.get(mod) is False:
                loss_reason = f"Module '{mod}' is unverified in revision '{rev_b.get('revisionLabel')}'"

            if loss_reason is not None:
                evidence_lost.append({**fa, "evidenceLostReason": loss_reason})
            else:
                resolved.append(fa)

    for fid, fb in sorted(fb_map.items()):
        if fid not in fa_map:
            added.append(fb)

    sensor_rev_alerts = compare_sensor_revisions(
        rev_a.get("sensorRevisionFingerprint"),
        rev_b.get("sensorRevisionFingerprint"),
    )
    for sa in sensor_rev_alerts:
        comp_warnings.append(sa["message"])

    # Dynamically size side-by-side comparison SVG so wide boards never clip or overlap!
    wa, ha = _parse_svg_dims(rev_a.get("svg") or "")
    wb, hb = _parse_svg_dims(rev_b.get("svg") or "")
    gap_px = 30
    tot_w = 20 + wa + gap_px + wb + 20
    tot_h = 48 + max(ha, hb) + 20
    comp_svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{tot_w}" height="{tot_h}" viewBox="0 0 {tot_w} {tot_h}">'
        '<rect width="100%" height="100%" fill="#020617"/>'
        f'<text x="20" y="24" fill="#f8fafc" font-size="13" font-family="monospace">'
        f'Revision Diff: {html.escape(str(rev_a.get("revisionLabel","A")))} -> {html.escape(str(rev_b.get("revisionLabel","B")))} | '
        f'resolved={len(resolved)} added={len(added)} unchanged={len(unchanged)} evidence_lost={len(evidence_lost)}</text>'
        f'<g transform="translate(20,40)">' + (rev_a.get("svg") or "") + "</g>"
        f'<g transform="translate({20 + wa + gap_px},40)">' + (rev_b.get("svg") or "") + "</g>"
        "</svg>"
    )

    return {
        "ok": len(comp_warnings) == 0 and len(evidence_lost) == 0,
        "directlyComparable": len(comp_warnings) == 0,
        "comparabilityWarnings": comp_warnings,
        "fromRevision": rev_a.get("revisionLabel"),
        "toRevision": rev_b.get("revisionLabel"),
        "summary": {
            "addedCount": len(added),
            "resolvedCount": len(resolved),
            "unchangedCount": len(unchanged),
            "evidenceLostCount": len(evidence_lost),
        },
        "added": added,
        "resolved": resolved,
        "unchanged": unchanged,
        "evidenceLost": evidence_lost,
        "sensorRevisionAlerts": sensor_rev_alerts,
        "comparisonSvg": comp_svg,
    }
