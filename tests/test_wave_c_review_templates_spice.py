#!/usr/bin/env python3
"""Wave C unit tests: Issues #20 (PCB review & diff), #22 (templates), #23 (SPICE sim)."""

import copy
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
FIXTURES_DIR = SKILL_DIR / "tests" / "fixtures"
TEMPLATES_DIR = SKILL_DIR / "templates"
AUDIT_PY = SCRIPTS_DIR / "audit_artifacts.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(FIXTURES_DIR) not in sys.path:
    sys.path.insert(0, str(FIXTURES_DIR))

from pcb_eval import (
    analyze_spice_simulation,
    compare_pcb_revisions,
    generate_pcb_review,
    instantiate_template,
    load_constraints,
    load_template,
    validate_template,
)
from generate_555_benchmark import (
    build_555_benchmark_snapshot,
    inject_excessive_detour,
    inject_moved_locked_part,
    inject_omitted_copper_layer,
)


def _make_square_waveform(freq_hz: float, duration_s: float, n_pts: int = 800, duty: float = 0.6, v_high: float = 4.8, startup_delay_s: float = 0.005):
    ts = [duration_s * k / (n_pts - 1) for k in range(n_pts)]
    vs = []
    i_led = []
    period = 1.0 / freq_hz
    for t in ts:
        if t < startup_delay_s:
            vs.append(0.1)
            i_led.append(0.0)
        else:
            phase = ((t - startup_delay_s) % period) / period
            if phase < duty:
                vs.append(v_high)
                i_led.append(12.5)
            else:
                vs.append(0.1)
                i_led.append(0.05)
    return ts, vs, i_led


class TestWaveCReviewTemplatesSpice(unittest.TestCase):
    # ==================== Issue #20 ====================
    def test_issue20_review_report_svg_coverage_gaps_and_anti_gaming_revision_diff(self) -> None:
        # Build board with 1 excessive detour + 1 moved locked part + missing return-path evidence (stale pour!)
        base = build_555_benchmark_snapshot()
        c_pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        s_rev_a = inject_moved_locked_part(inject_excessive_detour(base))
        s_rev_a["pourBoundaries"][0]["state"] = "stale"

        rev_a = generate_pcb_review(s_rev_a, constraints_or_path=c_pwr, stage="CP4", revision_label="revA")
        self.assertTrue(rev_a["readOnly"])
        self.assertGreaterEqual(rev_a["counts"]["actualErrorCount"], 1)   # moved locked J1
        self.assertGreaterEqual(rev_a["counts"]["heuristicRiskCount"], 1) # EMIT_Q1 detour
        self.assertGreaterEqual(rev_a["counts"]["coverageGapCount"], 1)   # stale return path / missing PDN
        self.assertTrue(any(g["module"] == "return_path" for g in rev_a["coverageGaps"]))
        self.assertIn("<svg", rev_a["svg"])
        self.assertIn("Coverage Gaps", rev_a["markdown"])

        # Anti-gaming revision diff: revB omits bottom copper layer!
        # Previously flagged trace/return_path issues MUST become `evidence_lost`, NEVER `resolved`!
        s_rev_b_cheat = inject_omitted_copper_layer(s_rev_a)
        rev_b_cheat = generate_pcb_review(s_rev_b_cheat, constraints_or_path=c_pwr, stage="CP4", revision_label="revB_omit")
        diff_cheat = compare_pcb_revisions(rev_a, rev_b_cheat)
        self.assertGreaterEqual(diff_cheat["summary"]["evidenceLostCount"], 1)
        # Specifically verify EMIT_Q1 detour is NOT listed as resolved!
        self.assertFalse(any(r["code"] == "EXCESSIVE_DETOUR" for r in diff_cheat["resolved"]))
        self.assertIn("<svg", diff_cheat["comparisonSvg"])

        # Origin change triggers comparability warning!
        rev_b_shift = copy.deepcopy(rev_a)
        rev_b_shift["originMm"] = {"x": 10.0, "y": 5.0}
        diff_orig = compare_pcb_revisions(rev_a, rev_b_shift)
        self.assertFalse(diff_orig["directlyComparable"])
        self.assertTrue(any("origin" in w.lower() for w in diff_orig["comparabilityWarnings"]))

        # Genuine fix (baseline) resolves detour & locked move cleanly!
        rev_b_clean = generate_pcb_review(base, constraints_or_path=c_pwr, stage="CP4", revision_label="revB_clean")
        diff_clean = compare_pcb_revisions(rev_a, rev_b_clean)
        self.assertTrue(any(r["code"] == "LOCKED_PART_MOVED" for r in diff_clean["resolved"]))
        self.assertTrue(any(r["code"] == "EXCESSIVE_DETOUR" for r in diff_clean["resolved"]))

    # ==================== Issue #22 ====================
    def test_issue22_templates_validation_double_instance_isolation_and_review_triggers(self) -> None:
        t555 = load_template(TEMPLATES_DIR / "ne555_led_driver.json")
        timu = load_template(TEMPLATES_DIR / "imu_decoupling_module.json")
        self.assertTrue(validate_template(t555)["ok"])
        self.assertTrue(validate_template(timu)["ok"])

        # 1) Unbuilt prototype claiming hardwareBenchVerified=True MUST FAIL!
        t_fake = copy.deepcopy(t555)
        t_fake["evidence"]["hardwareBenchVerified"] = True
        r_fake = validate_template(t_fake)
        self.assertFalse(r_fake["ok"])
        self.assertTrue(any(f["code"] == "UNSUBSTANTIATED_HARDWARE_VERIFICATION_CLAIM" for f in r_fake["fails"]))

        # 2) Hardcoded project designator (U1) in template MUST FAIL!
        t_ref = copy.deepcopy(t555)
        t_ref["peripherals"][0]["roleId"] = "U1"
        self.assertFalse(validate_template(t_ref)["ok"])

        # 3) Instantiating the same template TWICE produces 100% disjoint local nets (no shorts!)
        ports = {"VCC": "5V", "GND": "GND", "ENABLE": "EN_ALL"}
        inst1 = instantiate_template(t555, "ch1", ports, live_library_verified=True)
        inst2 = instantiate_template(t555, "ch2", ports, live_library_verified=True)
        self.assertFalse(inst1["reviewRequired"])
        self.assertEqual(set(inst1["localNets"]) & set(inst2["localNets"]), set())

        # 4) Same device name with DIFFERENT package + rotated IMU axis + skipped live check trigger review!
        imu_ports = {"VDD": "3V3", "VDDIO": "3V3", "GND": "GND", "BUS_SCK": "SCK", "BUS_SDI": "MOSI", "BUS_SDO": "MISO", "BUS_CS": "CS_IMU", "INT1": "IMU_INT"}
        inst_imu = instantiate_template(
            timu, "imu0", imu_ports,
            selected_device="ICM-42688-P",
            selected_package="QFN-24_4x4mm",  # different package!
            imu_axis_rotation_deg=90.0,       # rotated axis!
            live_library_verified=False,
        )
        self.assertTrue(inst_imu["reviewRequired"])
        t_codes = {tr["code"] for tr in inst_imu["reviewTriggers"]}
        self.assertIn("LIVE_LIBRARY_PINOUT_CHECK_REQUIRED", t_codes)
        self.assertIn("PACKAGE_FOOTPRINT_CHANGED_REVIEW_REQUIRED", t_codes)
        self.assertIn("IMU_AXIS_ORIENTATION_CHANGED_REVIEW_REQUIRED", t_codes)

    # ==================== Issue #23 ====================
    def test_issue23_spice_report_known_wave_no_osc_not_steady_missing_model_and_cli(self) -> None:
        base_spec = {
            "circuitName": "NE555_Breathing_LED",
            "supplyRangeV": {"min": 4.5, "nominal": 5.0, "max": 5.5},
            "nodeMap": {"VCC": "n_vcc", "GND": "0", "OUT": "n_out", "TRIG": "n_trig"},
            "modelPinOrder": {"NE555_BEH": ["GND", "TRIG", "OUT", "RESET", "CTRL", "THR", "DIS", "VCC"]},
            "models": [
                {"name": "NE555_BEH", "source": "TI_MacroModel", "version": "1.0", "kind": "behavioral", "limitations": "Ideal comparator thresholds; excludes thermal & shoot-through"},
            ],
            "operatingPoint": {"converged": True, "nodeVoltagesV": {"n_vcc": 5.0}},
        }

        # 1) Known oscillating parameter sweep (5V nominal & 4.5V low-Vdd)
        t1, v1, i1 = _make_square_waveform(100.0, 0.08, duty=0.6)
        t2, v2, i2 = _make_square_waveform(92.0, 0.08, duty=0.58, v_high=4.3)
        spec_ok = copy.deepcopy(base_spec)
        spec_ok["sweepRuns"] = [
            {"caseId": "nom_5v", "parameters": {"vddV": 5.0, "rTolPct": 0.0, "cEffFactor": 1.0}, "converged": True, "waveform": {"timeS": t1, "vOutV": v1, "iLedMa": i1}},
            {"caseId": "low_4v5_derated", "parameters": {"vddV": 4.5, "rTolPct": 1.0, "cEffFactor": 0.8}, "converged": True, "waveform": {"timeS": t2, "vOutV": v2, "iLedMa": i2}},
        ]
        rep_ok = analyze_spice_simulation(spec_ok)
        self.assertTrue(rep_ok["ok"])
        self.assertFalse(rep_ok["analyticalFormulaSubstituted"])
        self.assertAlmostEqual(rep_ok["sweepResults"][0]["steadyStateFreqHz"], 100.0, delta=2.0)
        self.assertAlmostEqual(rep_ok["sweepResults"][0]["dutyCyclePct"], 60.0, delta=3.0)
        self.assertEqual(rep_ok["sweepResults"][0]["ledCurrent"]["subjectiveBrightnessAssertion"], "forbidden_current_is_not_perceived_brightness")
        self.assertEqual(rep_ok["safetyAndThermalSignoff"], "requires_human_and_bench_test")
        self.assertIsNotNone(rep_ok["behavioralScopeWarning"])

        # 2) NO_OSCILLATION (flat DC stuck low)
        spec_flat = copy.deepcopy(base_spec)
        spec_flat["sweepRuns"] = [{"caseId": "stuck", "parameters": {"vddV": 5.0}, "converged": True, "waveform": {"timeS": t1, "vOutV": [0.05] * len(t1)}}]
        rep_flat = analyze_spice_simulation(spec_flat)
        self.assertEqual(rep_flat["status"], "NO_OSCILLATION")
        self.assertFalse(rep_flat["ok"])

        # 3) NOT_REACHED_STEADY_STATE (only 1.5 cycles captured)
        ts_short, vs_short, _ = _make_square_waveform(50.0, 0.035, n_pts=300)
        spec_short = copy.deepcopy(base_spec)
        spec_short["sweepRuns"] = [{"caseId": "short_win", "parameters": {"vddV": 5.0}, "converged": True, "waveform": {"timeS": ts_short, "vOutV": vs_short}}]
        rep_short = analyze_spice_simulation(spec_short)
        self.assertEqual(rep_short["status"], "NOT_REACHED_STEADY_STATE")

        # 4) MODEL_MISSING, NODE_MAPPING_MISSING, SIMULATOR_MISSING, CONVERGENCE_FAILURE — NEVER substitute formulas!
        spec_nomodel = copy.deepcopy(spec_ok)
        spec_nomodel["models"] = []
        self.assertEqual(analyze_spice_simulation(spec_nomodel)["status"], "MODEL_MISSING")

        spec_nonode = copy.deepcopy(spec_ok)
        spec_nonode["nodeMap"] = {}
        self.assertEqual(analyze_spice_simulation(spec_nonode)["status"], "NODE_MAPPING_MISSING")

        spec_nosim = copy.deepcopy(base_spec)
        spec_nosim["operatingPoint"] = None
        rep_nosim = analyze_spice_simulation(spec_nosim)
        self.assertEqual(rep_nosim["status"], "SIMULATOR_MISSING")
        self.assertFalse(rep_nosim["analyticalFormulaSubstituted"])

        spec_conv = copy.deepcopy(base_spec)
        spec_conv["sweepRuns"] = [{"caseId": "diverge", "converged": False, "error": "Timestep too small"}]
        self.assertEqual(analyze_spice_simulation(spec_conv)["status"], "CONVERGENCE_FAILURE")

        # 5) CLI smoke test for template-check & spice-report
        with tempfile.TemporaryDirectory() as td:
            p_sp = Path(td) / "sim.json"
            p_sp.write_text(json.dumps(spec_ok), encoding="utf-8")
            r_sp = subprocess.run([sys.executable, str(AUDIT_PY), "spice-report", str(p_sp), "--text"], capture_output=True, text=True)
            self.assertEqual(r_sp.returncode, 0, r_sp.stdout + r_sp.stderr)
            r_tc = subprocess.run([sys.executable, str(AUDIT_PY), "template-check", str(TEMPLATES_DIR / "ne555_led_driver.json"), "--text"], capture_output=True, text=True)
            self.assertEqual(r_tc.returncode, 0, r_tc.stdout + r_tc.stderr)

    # ==================== Round 1A Adversarial Regressions (Wave C) ====================
    def test_round1_regressions_issue20_22_23(self) -> None:
        # --- #20: anti-gaming (drop drc, drop filledCopper, drop silkscreen, relax constraints), PDN drop fail, pcb-audit fails[], coordinate-less dedup, CLI compare exit code ---
        s555 = build_555_benchmark_snapshot()
        c_pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")

        # (a) Dropping DRC in revB => SHORT becomes evidence_lost, NEVER resolved!
        sa_drc = copy.deepcopy(s555)
        sa_drc["drc"] = {"errorCount": 2, "errors": [{"code": "SHORT", "message": "Short A"}, {"code": "CLEARANCE", "message": "Clearance B"}]}
        ra_drc = generate_pcb_review(sa_drc, constraints_or_path=c_pwr, revision_label="revA")
        # Both coordinate-less DRC errors MUST be preserved (no ID collision!)
        drc_ids = [f["id"] for f in ra_drc["findings"] if f["code"] in ("SHORT", "CLEARANCE")]
        self.assertEqual(len(drc_ids), 2)
        sb_nodrc = copy.deepcopy(s555)
        sb_nodrc["drc"] = None
        rb_nodrc = generate_pcb_review(sb_nodrc, constraints_or_path=c_pwr, revision_label="revB")
        diff_nodrc = compare_pcb_revisions(ra_drc, rb_nodrc)
        self.assertEqual(diff_nodrc["summary"]["resolvedCount"], 0)
        self.assertGreaterEqual(diff_nodrc["summary"]["evidenceLostCount"], 2)

        # (b) Dropping silkscreen in revB => silkscreen errors become evidence_lost!
        silk_bad = [{"id": "s1", "designator": "R6", "text": "R6", "layer": "top", "x": 37.0, "y": 19.0, "width": 1.5, "height": 1.0}]
        ra_silk = generate_pcb_review(s555, silkscreen_items=silk_bad, revision_label="revA")
        rb_nosilk = generate_pcb_review(s555, silkscreen_items=None, revision_label="revB")
        diff_silk = compare_pcb_revisions(ra_silk, rb_nosilk)
        self.assertTrue(any(e["code"] == "SILKSCREEN_CLIPPED_BY_PAD" for e in diff_silk["evidenceLost"]))
        self.assertFalse(any(r["code"] == "SILKSCREEN_CLIPPED_BY_PAD" for r in diff_silk["resolved"]))

        # (c) Relaxing constraint threshold under same ruleVersion => directlyComparable=False & evidence_lost!
        c_tight = copy.deepcopy(c_pwr)
        c_tight["constraints"][0]["bounds"]["max"] = 0.05
        ra_con = generate_pcb_review(s555, constraints_or_path=c_tight, revision_label="revA")
        c_loose = copy.deepcopy(c_pwr)
        c_loose["constraints"][0]["bounds"]["max"] = 500.0
        rb_con = generate_pcb_review(s555, constraints_or_path=c_loose, revision_label="revB")
        diff_con = compare_pcb_revisions(ra_con, rb_con)
        self.assertFalse(diff_con["directlyComparable"])
        self.assertTrue(any("Constraint" in w for w in diff_con["comparabilityWarnings"]))

        # (d) PDN drop budget exceeded + pcb-audit `fails[]` ingested as actual_error!
        budgets_tight = [{"net": "VBUS", "sourcePad": "J1.A4", "loads": [{"pad": "D1.1", "continuousAmp": 1.0}], "dropBudgetV": 0.0001, "copperOz": 1.0}]
        rep_pdn_prod = generate_pcb_review(
            s555,
            power_budgets=budgets_tight,
            production_audit={"ok": False, "command": "pcb-audit", "fails": [{"code": "PAD_NET_MISMATCH", "designator": "U1", "message": "Pad 1 net mismatch"}]},
        )
        fcodes = {f["code"] for f in rep_pdn_prod["findings"] if f["kind"] == "actual_error"}
        self.assertIn("PDN_VOLTAGE_DROP_BUDGET_EXCEEDED", fcodes)
        self.assertIn("PAD_NET_MISMATCH", fcodes)

        # (e) compare_pcb_revisions rejects invalid {} JSON, and CLI pcb-review --compare exits non-zero when diff fails!
        with self.assertRaises(ValueError):
            compare_pcb_revisions({}, ra_drc)
        with tempfile.TemporaryDirectory() as td:
            p_old = Path(td) / "old.json"
            p_old.write_text(json.dumps(ra_drc), encoding="utf-8")
            p_b = Path(td) / "sb.json"
            sb_shift = copy.deepcopy(s555)
            sb_shift["origin"] = {"x": 5.0, "y": 0.0}
            p_b.write_text(json.dumps(sb_shift), encoding="utf-8")
            proc = subprocess.run([sys.executable, str(AUDIT_PY), "pcb-review", str(p_b), "--compare", str(p_old)], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)

        # --- #22: (mpn, package) pair mismatch, keepouts required, LED1/u1 forbidden, blank bench record, imu_rot=NaN, prefixed constraints/keepouts ---
        timu = load_template(TEMPLATES_DIR / "imu_decoupling_module.json")
        imu_ports = {"VDD": "3V3", "VDDIO": "3V3", "GND": "GND", "BUS_SCK": "SCK", "BUS_SDI": "MOSI", "BUS_SDO": "MISO", "BUS_CS": "CS", "INT1": "INT"}
        # Mismatched (ICM-42688-P, BMI088's LGA-16) MUST trigger PACKAGE_FOOTPRINT_CHANGED_REVIEW_REQUIRED!
        inst_mismatch = instantiate_template(
            timu, "imu0", imu_ports,
            selected_device="ICM-42688-P",
            selected_package="LGA-16_3.0x4.5mm_P0.5mm",
            live_library_verified=True,
        )
        self.assertTrue(inst_mismatch["reviewRequired"])
        self.assertTrue(any(t["code"] == "PACKAGE_FOOTPRINT_CHANGED_REVIEW_REQUIRED" for t in inst_mismatch["reviewTriggers"]))
        self.assertTrue(len(inst_mismatch["relativePlacementConstraints"]) > 0 and inst_mismatch["relativePlacementConstraints"][0]["fromRef"].startswith("imu0_"))
        self.assertTrue(len(inst_mismatch["keepouts"]) > 0 and inst_mismatch["keepouts"][0]["instanceZone"].startswith("imu0_"))

        # Missing keepouts, lowercase/LED1 designator, non-bool/blank bench claim ALL FAIL validate_template!
        t_noko = copy.deepcopy(timu)
        t_noko.pop("keepouts")
        self.assertFalse(validate_template(t_noko)["ok"])
        t_led1 = copy.deepcopy(timu)
        t_led1["peripherals"][0]["roleId"] = "LED1"
        self.assertFalse(validate_template(t_led1)["ok"])
        t_blank = copy.deepcopy(timu)
        t_blank["evidence"]["hardwareBenchVerified"] = True
        t_blank["evidence"]["hardwareBenchRecord"] = {"boardRevision": " ", "testDate": "2026-01-01", "labReport": "ok"}
        self.assertFalse(validate_template(t_blank)["ok"])
        with self.assertRaises(ValueError):
            instantiate_template(timu, "imu0", imu_ports, imu_axis_rotation_deg=float("nan"), live_library_verified=True)

        # --- #23: duplicate/reversed timeS, NaN waveform, damped collapse, missing supplyRangeV/limitations, OP-only consistency ---
        base_sp = {
            "circuitName": "NE555_R1",
            "supplyRangeV": {"min": 4.5, "nominal": 5.0, "max": 5.5},
            "nodeMap": {"VCC": "n_vcc", "GND": "0", "OUT": "n_out"},
            "modelPinOrder": {"NE555_BEH": ["GND", "TRIG", "OUT", "RESET", "CTRL", "THR", "DIS", "VCC"]},
            "models": [{"name": "NE555_BEH", "source": "TI", "version": "1.0", "kind": "behavioral", "limitations": "Ideal thresholds"}],
        }
        # Missing supplyRangeV or missing model limitations MUST fail!
        sp_nosup = copy.deepcopy(base_sp)
        sp_nosup.pop("supplyRangeV")
        sp_nosup["operatingPoint"] = {"converged": True, "nodeVoltagesV": {"n_vcc": 5.0}}
        self.assertFalse(analyze_spice_simulation(sp_nosup)["ok"])
        self.assertEqual(analyze_spice_simulation(sp_nosup)["status"], "SUPPLY_RANGE_MISSING")

        sp_nolim = copy.deepcopy(base_sp)
        sp_nolim["models"][0]["limitations"] = ""
        sp_nolim["operatingPoint"] = {"converged": True, "nodeVoltagesV": {"n_vcc": 5.0}}
        self.assertEqual(analyze_spice_simulation(sp_nolim)["status"], "MODEL_MISSING")

        # OP-only converged => ok=True AND verified=True (consistent!)
        sp_op = copy.deepcopy(base_sp)
        sp_op["operatingPoint"] = {"converged": True, "nodeVoltagesV": {"n_vcc": 5.0}}
        r_op = analyze_spice_simulation(sp_op)
        self.assertTrue(r_op["ok"])
        self.assertTrue(r_op["verified"])
        self.assertEqual(r_op["analysisScope"], "operating_point_only")

        # Damped wave collapsing to 0.04 Vpp steady ripple MUST return NO_OSCILLATION!
        t_damp = [i * 0.0002 for i in range(400)]
        v_damp = [5.0 if i < 3 else (0.0 if i < 6 else 2.5 + 0.02 * math.sin(2 * math.pi * 100.0 * t)) for i, t in enumerate(t_damp)]
        sp_damp = copy.deepcopy(base_sp)
        sp_damp["sweepRuns"] = [{"caseId": "damped", "parameters": {"vddV": 5.0}, "converged": True, "waveform": {"timeS": t_damp, "vOutV": v_damp}}]
        self.assertEqual(analyze_spice_simulation(sp_damp)["status"], "NO_OSCILLATION")

        # Duplicate timestamps, reversed timeS, and NaN waveform MUST raise ValueError!
        for bad_t, bad_v in (
            ([0.0] * 20, [0.0, 5.0] * 10),
            (list(reversed(t_damp[:40])), [0.0, 5.0] * 20),
            ([i * 0.001 for i in range(20)], [float("nan")] + [5.0] * 19),
        ):
            sp_bad = copy.deepcopy(base_sp)
            sp_bad["sweepRuns"] = [{"caseId": "bad", "parameters": {"vddV": 5.0}, "converged": True, "waveform": {"timeS": bad_t, "vOutV": bad_v}}]
            with self.assertRaises(ValueError):
                analyze_spice_simulation(sp_bad)

    # ==================== Round 2A Adversarial Regressions (Wave C) ====================
    def test_round2_regressions_issue20_and_23(self) -> None:
        # 1) #20 B4: Relaxing PDN dropBudgetV, clearing mechanical_specs["clearances"], relaxing lock constraint,
        #    or downgrading assemblyProfile MUST mark vanished findings `evidence_lost` (NEVER `resolved`)!
        s555 = build_555_benchmark_snapshot()
        b_tight = [{"net": "VBUS", "sourcePad": "J1.A4", "loads": [{"pad": "D1.1", "continuousAmp": 1.0}], "dropBudgetV": 0.0001, "copperOz": 1.0}]
        b_loose = [{"net": "VBUS", "sourcePad": "J1.A4", "loads": [{"pad": "D1.1", "continuousAmp": 1.0}], "dropBudgetV": 5.0, "copperOz": 1.0}]
        ra_pdn = generate_pcb_review(s555, power_budgets=b_tight, revision_label="revA")
        rb_pdn = generate_pcb_review(s555, power_budgets=b_loose, revision_label="revB")
        d_pdn = compare_pcb_revisions(ra_pdn, rb_pdn)
        self.assertFalse(d_pdn["directlyComparable"])
        self.assertTrue(any(e["code"] == "PDN_VOLTAGE_DROP_BUDGET_EXCEEDED" for e in d_pdn["evidenceLost"]))
        self.assertFalse(any(r["code"] == "PDN_VOLTAGE_DROP_BUDGET_EXCEEDED" for r in d_pdn["resolved"]))

        # Clearing mechanical_specs["clearances"] while keeping a dummy key -> evidence_lost!
        sp_clr = {"clearances": [{"designator": "J1", "kind": "mating_sweep", "layer": "top", "bbox": {"xmin": 5.0, "ymin": 14.0, "xmax": 10.0, "ymax": 17.0}}]}
        ra_clr = generate_pcb_review(s555, mechanical_specs=sp_clr, revision_label="revA")
        rb_clr = generate_pcb_review(s555, mechanical_specs={"note": "dropped"}, revision_label="revB")
        d_clr = compare_pcb_revisions(ra_clr, rb_clr)
        self.assertFalse(d_clr["directlyComparable"])
        self.assertTrue(any(e["code"] == "MATING_SWEEP_BLOCKED" for e in d_clr["evidenceLost"]))
        self.assertFalse(any(r["code"] == "MATING_SWEEP_BLOCKED" for r in d_clr["resolved"]))

        # Downgrading assemblyProfile (hand_solder -> standard) -> evidence_lost!
        ra_hs = generate_pcb_review(s555, assembly_profile="hand_solder", revision_label="revA")
        rb_st = generate_pcb_review(s555, assembly_profile="standard", revision_label="revB")
        d_prof = compare_pcb_revisions(ra_hs, rb_st)
        self.assertFalse(d_prof["directlyComparable"])
        if any(f["code"] == "HAND_SOLDER_REWORK_SPACING_TIGHT" for f in ra_hs["findings"]):
            self.assertTrue(any(e["code"] == "HAND_SOLDER_REWORK_SPACING_TIGHT" for e in d_prof["evidenceLost"]))
            self.assertFalse(any(r["code"] == "HAND_SOLDER_REWORK_SPACING_TIGHT" for r in d_prof["resolved"]))

        # 2) #23 B5: Startup ringing (5 cycles) followed by dead DC stall at 0 V MUST return NO_OSCILLATION!
        ts_stall = [i * 0.0001 for i in range(600)]
        vs_stall = [2.5 + 2.0 * math.sin(2.0 * math.pi * 500.0 * t) if t < 0.01 else 0.0 for t in ts_stall]
        sp_stall = {
            "circuitName": "NE555_Stall",
            "supplyRangeV": {"min": 4.5, "nominal": 5.0, "max": 5.5},
            "nodeMap": {"VCC": "n_vcc", "GND": "0", "OUT": "n_out"},
            "modelPinOrder": {"NE555_BEH": ["GND", "TRIG", "OUT", "RESET", "CTRL", "THR", "DIS", "VCC"]},
            "models": [{"name": "NE555_BEH", "source": "TI", "version": "1.0", "kind": "behavioral", "limitations": "Ideal thresholds"}],
            "sweepRuns": [{"caseId": "ring_then_stall", "parameters": {"vddV": 5.0}, "converged": True, "waveform": {"timeS": ts_stall, "vOutV": vs_stall}}],
        }
        r_stall = analyze_spice_simulation(sp_stall)
        self.assertEqual(r_stall["status"], "NO_OSCILLATION")
        self.assertFalse(r_stall["ok"])
        self.assertFalse(r_stall["sweepResults"][0]["oscillating"])

        # 3) #23 R3-NB3: 2-cycle startup ringing followed by stall MUST ALSO return NO_OSCILLATION!
        vs_stall2 = [2.5 + 2.0 * math.sin(2.0 * math.pi * 500.0 * t) if t < 0.005 else 0.0 for t in ts_stall]
        sp_stall2 = copy.deepcopy(sp_stall)
        sp_stall2["sweepRuns"][0]["waveform"]["vOutV"] = vs_stall2
        self.assertEqual(analyze_spice_simulation(sp_stall2)["status"], "NO_OSCILLATION")

        # 4) #20 R3-NB1: Deleting snapshot.mechanicalLocks in revB flags evidence_lost (not resolved)!
        sa_lk = copy.deepcopy(s555)
        for c in sa_lk["components"]:
            if c["designator"] == "J1":
                c["x"] += 5.0
        ra_lk = generate_pcb_review(sa_lk, revision_label="revA")
        sb_nolk = copy.deepcopy(sa_lk)
        sb_nolk["mechanicalLocks"] = []
        rb_nolk = generate_pcb_review(sb_nolk, revision_label="revB")
        d_lk = compare_pcb_revisions(ra_lk, rb_nolk)
        self.assertFalse(d_lk["directlyComparable"])
        self.assertTrue(any(e["code"] == "LOCKED_PART_MOVED" for e in d_lk["evidenceLost"]))
        self.assertFalse(any(r["code"] == "LOCKED_PART_MOVED" for r in d_lk["resolved"]))


if __name__ == "__main__":
    unittest.main()
