#!/usr/bin/env python3
"""
Issue #21 tests: Sanitized 555 breathing-LED benchmark (20 components, 64 pads, 14 nets),
6 paired fault injections, 4 legal counterexamples, shuffled-order invariance, and
regression summary (detection rate, false positives, runtime, coverage).
"""

import copy
import sys
import time
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
FIXTURES_DIR = SKILL_DIR / "tests" / "fixtures"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(FIXTURES_DIR) not in sys.path:
    sys.path.insert(0, str(FIXTURES_DIR))

from pcb_eval import (
    analyze_traces,
    compare_pcb_candidates,
    load_constraints,
    load_pcb_snapshot,
    score_pcb,
    validate_constraints,
    validate_snapshot,
)
from generate_555_benchmark import (
    build_555_benchmark_snapshot,
    inject_cleared_net,
    inject_deleted_required_via,
    inject_excessive_detour,
    inject_ground_split_crossing,
    inject_moved_locked_part,
    inject_omitted_copper_layer,
    shuffle_snapshot_order,
)


class TestPcbBenchmarkSuite(unittest.TestCase):
    def test_555_baseline_structure_and_jp1_u2_shared_vcc_trunk(self) -> None:
        raw = build_555_benchmark_snapshot()
        constraints = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")

        snap_rep = validate_snapshot(raw, strict=True)
        self.assertTrue(snap_rep["ok"], snap_rep["fails"])
        snap = snap_rep["snapshot"]
        self.assertEqual(len(snap["components"]), 20)
        self.assertEqual(snap["completeness"]["actualCounts"]["pads"], 64)
        self.assertEqual(len(snap["nets"]), 14)

        # Constraints validate cleanly against the 555 snapshot (power-only USB: D+/D- inactive!)
        c_rep = validate_constraints(constraints, snapshot=snap)
        self.assertTrue(c_rep["ok"], c_rep["fails"])

        # Trace audit: JP1.1 -> U2.4 RESET shares VCC trunk (~48.76 mm vs 12.15 mm straight)
        tr = analyze_traces(snap, pairs=[("JP1.1", "U2.4")], constraints_data=constraints)
        self.assertTrue(tr["ok"], tr["anomalies"])
        self.assertEqual(tr["summary"]["openNetCount"], 0)
        jp_u2 = next(p for p in tr["pairs"] if p["from"] == "JP1.1" and p["to"] == "U2.4")
        self.assertAlmostEqual(jp_u2["straightLineMm"], 12.15, places=2)
        self.assertAlmostEqual(jp_u2["shortestConnectedPathMm"], 48.76, delta=0.1)
        self.assertIn("shared_power_trunk", jp_u2["exceptions"])
        self.assertFalse(jp_u2["flaggedDetour"])

    def test_order_invariance_and_legal_optimization(self) -> None:
        raw = build_555_benchmark_snapshot()
        constraints = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")

        shuffled = shuffle_snapshot_order(raw, seed=2026)
        n1 = load_pcb_snapshot(raw)
        n2 = load_pcb_snapshot(shuffled)
        self.assertEqual(n1["contentDigest"], n2["contentDigest"])

        sc1 = score_pcb(raw, constraints_or_path=constraints, stage="CP4", candidate_id="orig")
        sc2 = score_pcb(shuffled, constraints_or_path=constraints, stage="CP4", candidate_id="shuf")
        self.assertEqual(sc1["scoreSummary"], sc2["scoreSummary"])
        self.assertEqual(sc1["hardSummary"], sc2["hardSummary"])

        # Legal optimization: fix detoured board back to clean direct route -> preserves connectivity & improves score!
        detoured = inject_excessive_detour(raw)
        sc_det = score_pcb(detoured, constraints_or_path=constraints, stage="CP4", candidate_id="before_opt")
        sc_opt = score_pcb(raw, constraints_or_path=constraints, stage="CP4", candidate_id="after_opt")
        self.assertTrue(sc_det["autoSelectEligible"])
        self.assertTrue(sc_opt["autoSelectEligible"])
        self.assertGreater(sc_opt["scoreSummary"]["conservativeScore"], sc_det["scoreSummary"]["conservativeScore"])
        cmp_opt = compare_pcb_candidates([sc_det, sc_opt])
        self.assertEqual(cmp_opt["autoWinner"], "after_opt")

    def test_paired_fault_injections_and_legal_counterexamples_detection_metrics(self) -> None:
        t0 = time.perf_counter()
        base = build_555_benchmark_snapshot()
        constraints_pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        base_score = score_pcb(base, constraints_or_path=constraints_pwr, stage="CP4", candidate_id="baseline")
        self.assertTrue(base_score["autoSelectEligible"], base_score)

        # --- 6 Paired Fault Injections (MUST ALL BE DETECTED!) ---
        fault_cases = [
            ("moved_locked_part", inject_moved_locked_part(base), "hard"),
            ("excessive_detour", inject_excessive_detour(base), "soft_drop"),
            ("ground_split_crossing", inject_ground_split_crossing(base), "soft_drop"),
            ("deleted_required_via", inject_deleted_required_via(base), "hard"),
            ("omitted_copper_layer", inject_omitted_copper_layer(base), "hard"),
            ("cleared_net", inject_cleared_net(base), "hard"),
        ]

        detected = 0
        for name, mutated, expected_mode in fault_cases:
            sc_mut = score_pcb(mutated, constraints_or_path=constraints_pwr, stage="CP4", candidate_id=name)
            cmp_r = compare_pcb_candidates([sc_mut, base_score])
            # Invariant: no fault injection may EVER beat baseline!
            self.assertEqual(cmp_r["ranking"][0]["candidateId"], "baseline", f"Fault '{name}' beat baseline!")

            if expected_mode == "hard":
                is_det = sc_mut["hardSummary"]["failCount"] > 0 and not sc_mut["autoSelectEligible"]
            else:
                is_det = (
                    sc_mut["scoreSummary"]["conservativeScore"] is not None
                    and sc_mut["scoreSummary"]["conservativeScore"] < base_score["scoreSummary"]["conservativeScore"]
                )
            self.assertTrue(is_det, f"Fault injection '{name}' was NOT detected! report={sc_mut}")
            detected += 1

        detection_rate = detected / len(fault_cases)
        self.assertEqual(detection_rate, 1.0)

        # --- 4 Legal Counterexamples (MUST HAVE ZERO FALSE POSITIVES!) ---
        false_positives = 0

        # Counterexample 1: Shared power trunk (VCC JP1.1 -> U2.4)
        tr_base = analyze_traces(base, pairs=[("JP1.1", "U2.4")], constraints_data=constraints_pwr)
        jp_pair = next(p for p in tr_base["pairs"] if p["from"] == "JP1.1" and p["to"] == "U2.4")
        if jp_pair["flaggedDetour"]:
            false_positives += 1

        # Counterexample 2: Allowed board-edge connector overhang (J1 protrudes 1.2 mm <= allowOverhangMm 1.5 mm)
        gates = {g["id"]: g for g in base_score["hardGates"]}
        if gates["hard.keepout_and_outline_clear"]["status"] != "pass":
            false_positives += 1

        # Counterexample 3: Power-only USB-C does NOT generate active D+/D- constraints
        c_rep = validate_constraints(constraints_pwr, snapshot=load_pcb_snapshot(base))
        active_usb_diff = [
            c for c in c_rep["constraints"]
            if c["applicability"]["active"] and c["measurementMethod"] == "differential_impedance"
        ]
        if active_usb_diff:
            false_positives += 1

        # Counterexample 4: Intentional length-matched serpentine trace (exempt in BOTH trace_graph AND score_pcb!)
        meander_snap = inject_excessive_detour(base)
        c_lm = copy.deepcopy(constraints_pwr)
        c_lm["constraints"].append(
            {
                "id": "C-INTENT-LENMATCH",
                "target": {"kind": "net", "ref": "EMIT_Q1"},
                "applicability": {"active": True, "when": "Intentional serpentine delay matching"},
                "unit": "mm",
                "measurementMethod": "length_mismatch",
                "bounds": {"max": 0.5},
                "category": "datasheet_requirement",
                "severity": "advisory",
                "source": {"origin": "app_note", "title": "Length Matching Rule", "page": 3},
                "confirmationStatus": "confirmed",
                "exceptionRationale": "Serpentine required for matched flight time",
            }
        )
        tr_lm = analyze_traces(meander_snap, constraints_data=c_lm)
        emit_pair = next(p for p in tr_lm["pairs"] if p["net"] == "EMIT_Q1")
        if emit_pair["flaggedDetour"] or "intentional_length_matching" not in emit_pair["exceptions"]:
            false_positives += 1
        # Also verify score_pcb gives full credit (zero detour penalty) for the length-matched trace!
        sc_lm_meander = score_pcb(meander_snap, constraints_or_path=c_lm, stage="CP4", candidate_id="lm_meander")
        sc_lm_straight = score_pcb(base, constraints_or_path=c_lm, stage="CP4", candidate_id="lm_straight")
        if sc_lm_meander["scoreSummary"]["conservativeScore"] < sc_lm_straight["scoreSummary"]["conservativeScore"]:
            false_positives += 1

        self.assertEqual(false_positives, 0)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        benchmark_report = {
            "benchmarkId": "bench_555_breathing_led_v1",
            "benchmarkKind": "synthetic",
            "faultCaseCount": len(fault_cases),
            "detectedFaultCount": detected,
            "detectionRate": round(detection_rate, 4),
            "legalCounterexampleCount": 4,
            "falsePositives": false_positives,
            "baselineCoveragePct": base_score["scoreSummary"]["coveragePct"],
            "elapsedMs": round(elapsed_ms, 2),
        }
        self.assertEqual(benchmark_report["detectionRate"], 1.0)
        self.assertEqual(benchmark_report["falsePositives"], 0)
        self.assertGreaterEqual(benchmark_report["baselineCoveragePct"], 90.0)
        self.assertLess(benchmark_report["elapsedMs"], 5000.0)


if __name__ == "__main__":
    unittest.main()
