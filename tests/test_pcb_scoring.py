#!/usr/bin/env python3
"""Issue #10 tests: Hard/soft separation, coverage math, CP3 vs CP4, dedup, ties & anti-gaming."""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
FIXTURES_DIR = SKILL_DIR / "tests" / "fixtures"
AUDIT_PY = SCRIPTS_DIR / "audit_artifacts.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(FIXTURES_DIR) not in sys.path:
    sys.path.insert(0, str(FIXTURES_DIR))

from pcb_eval import compare_pcb_candidates, format_score_text, score_pcb
from generate_555_benchmark import (
    build_555_benchmark_snapshot,
    inject_excessive_detour,
    inject_omitted_copper_layer,
)


class TestPcbScoring(unittest.TestCase):
    def test_exact_coverage_conservative_and_verified_score_math(self) -> None:
        # Exact Issue #10 numerical spec:
        # Applicable weight W = 100; verified weight = 80; earned = 72 =>
        # coveragePct = 80.0, conservativeScore = 72.0, verifiedScore = 90.0!
        ext = {
            "hardGates": [{"id": "hard.ok", "status": "pass", "required": True, "reason": "ok"}],
            "customMetrics": [
                {"id": "m_place", "category": "placement", "weight": 20, "status": "verified", "normalizedScore": 0.9, "rawValue": 0.1},
                {"id": "m_crit", "category": "critical_paths", "weight": 25, "status": "verified", "normalizedScore": 0.9, "rawValue": 1.1},
                {"id": "m_ret", "category": "return_path", "weight": 20, "status": "verified", "normalizedScore": 0.9, "rawValue": 0.0},
                {"id": "m_gen", "category": "general_routing", "weight": 15, "status": "verified", "normalizedScore": 0.9, "rawValue": 1.1},
                {"id": "m_mech", "category": "mechanical_assembly", "weight": 15, "status": "unverified", "unverifiedReason": "CPL not exported"},
                {"id": "m_silk", "category": "silkscreen", "weight": 5, "status": "unverified", "unverifiedReason": "Silkscreen not extracted"},
                {"id": "m_rf", "category": "critical_paths", "weight": 10, "status": "not_applicable", "notApplicableReason": "No RF antenna on board"},
            ],
        }
        rep = score_pcb(design_id="d1", stage="CP4", external_metrics=ext, candidate_id="c1")
        self.assertTrue(rep["publishable"])
        self.assertTrue(rep["autoSelectEligible"])
        ss = rep["scoreSummary"]
        self.assertAlmostEqual(ss["applicableWeight"], 100.0, places=4)
        self.assertAlmostEqual(ss["verifiedWeight"], 80.0, places=4)
        self.assertAlmostEqual(ss["earnedPoints"], 72.0, places=4)
        self.assertAlmostEqual(ss["coveragePct"], 80.0, places=2)
        self.assertAlmostEqual(ss["conservativeScore"], 72.0, places=2)
        self.assertAlmostEqual(ss["verifiedScore"], 90.0, places=2)

    def test_all_missing_or_zero_weight_is_unpublishable_and_na_requires_reason(self) -> None:
        # 1) All metrics unverified => publishable=False, scores=None
        rep_miss = score_pcb(
            design_id="d1",
            stage="CP4",
            external_metrics={
                "hardGates": [{"id": "hard.ok", "status": "pass", "required": True, "reason": "ok"}],
                "customMetrics": [
                    {"id": "m1", "category": "placement", "weight": 50, "status": "unverified", "unverifiedReason": "missing"},
                ],
            },
        )
        self.assertFalse(rep_miss["publishable"])
        self.assertFalse(rep_miss["autoSelectEligible"])
        self.assertIsNone(rep_miss["scoreSummary"]["conservativeScore"])
        self.assertIsNone(rep_miss["scoreSummary"]["verifiedScore"])

        # 2) W == 0 (all metrics not_applicable) => publishable=False
        rep_w0 = score_pcb(
            design_id="d1",
            stage="CP4",
            external_metrics={
                "hardGates": [{"id": "hard.ok", "status": "pass", "required": True, "reason": "ok"}],
                "customMetrics": [
                    {"id": "m1", "category": "placement", "weight": 50, "status": "not_applicable", "notApplicableReason": "pure mechanical"},
                ],
            },
        )
        self.assertFalse(rep_w0["publishable"])
        self.assertIsNone(rep_w0["scoreSummary"]["conservativeScore"])

        # 3) not_applicable WITHOUT reason MUST raise ValueError!
        with self.assertRaises(ValueError):
            score_pcb(
                design_id="d1",
                external_metrics={
                    "hardGates": [{"id": "hard.ok", "status": "pass", "required": True, "reason": "ok"}],
                    "customMetrics": [{"id": "m1", "category": "placement", "weight": 50, "status": "not_applicable"}],
                },
            )

    def test_cp3_does_not_apply_cp4_zero_ratline_gate_and_unknown_blocks_autoselect(self) -> None:
        snap = build_555_benchmark_snapshot()
        # Strip all tracks & DRC to simulate CP3 pre-routing placement candidate!
        snap_cp3 = copy.deepcopy(snap)
        snap_cp3["tracks"] = []
        snap_cp3["vias"] = []
        snap_cp3["drc"] = None
        snap_cp3["extraction"]["expectedCounts"]["tracks"] = 0
        snap_cp3["extraction"]["expectedCounts"]["vias"] = 0
        snap_cp3["extraction"]["expectedCounts"]["tracksByLayer"] = {"top": 0, "bottom": 0}

        rep_cp3 = score_pcb(snap_cp3, stage="CP3", candidate_id="cp3_cand")
        gates_cp3 = {g["id"]: g for g in rep_cp3["hardGates"]}
        self.assertEqual(gates_cp3["hard.no_unrouted_nets"]["status"], "not_applicable")
        self.assertEqual(gates_cp3["hard.no_drc_errors"]["status"], "not_applicable")
        self.assertEqual(rep_cp3["hardSummary"]["failCount"], 0)
        self.assertEqual(rep_cp3["hardSummary"]["unknownCount"], 0)
        self.assertTrue(rep_cp3["autoSelectEligible"])

        # At CP4, missing DRC evidence MUST mark no_drc_errors='unknown' and block autoSelectEligible!
        snap_no_drc = copy.deepcopy(snap)
        snap_no_drc["drc"] = None
        rep_cp4_unk = score_pcb(snap_no_drc, stage="CP4", candidate_id="cp4_no_drc")
        gates_cp4 = {g["id"]: g for g in rep_cp4_unk["hardGates"]}
        self.assertEqual(gates_cp4["hard.no_drc_errors"]["status"], "unknown")
        self.assertFalse(rep_cp4_unk["autoSelectEligible"])
        self.assertEqual(rep_cp4_unk["verdict"], "INCOMPLETE_HARD_EVIDENCE")

    def test_hard_failure_never_offset_by_soft_score_and_exact_ties(self) -> None:
        # Candidate A: 0 hard fails, conservative=60
        a = score_pcb(
            design_id="d1", stage="CP4", candidate_id="clean_60",
            external_metrics={
                "hardGates": [{"id": "hard.drc", "status": "pass", "required": True, "reason": "0 errors"}],
                "customMetrics": [{"id": "m1", "category": "placement", "weight": 100, "status": "verified", "normalizedScore": 0.6}],
            },
        )
        # Candidate B: 1 hard fail (short!), conservative=100 -> MUST lose to Candidate A!
        b = score_pcb(
            design_id="d1", stage="CP4", candidate_id="short_100",
            external_metrics={
                "hardGates": [{"id": "hard.drc", "status": "fail", "required": True, "reason": "1 short"}],
                "customMetrics": [{"id": "m1", "category": "placement", "weight": 100, "status": "verified", "normalizedScore": 1.0}],
            },
        )
        cmp_res = compare_pcb_candidates([b, a])
        self.assertTrue(cmp_res["comparable"])
        self.assertEqual(cmp_res["ranking"][0]["candidateId"], "clean_60")
        self.assertEqual(cmp_res["autoWinner"], "clean_60")

        # Exact tie detection
        a2 = copy.deepcopy(a)
        a2["candidateId"] = "clean_60_twin"
        cmp_tie = compare_pcb_candidates([a, a2])
        self.assertTrue(cmp_tie["isTie"])
        self.assertIsNone(cmp_tie["autoWinner"])
        self.assertEqual(set(cmp_tie["tiedCandidateIds"]), {"clean_60", "clean_60_twin"})

    def test_anti_gaming_drop_low_metric_omit_layer_and_disconnect_long_wire(self) -> None:
        # 1) Dropping a low-scoring metric MUST NOT improve rank!
        full_cand = score_pcb(
            design_id="d_ag", stage="CP4", candidate_id="full_honest",
            external_metrics={
                "hardGates": [{"id": "hard.drc", "status": "pass", "required": True, "reason": "ok"}],
                "customMetrics": [
                    {"id": "m_good", "category": "placement", "weight": 80, "status": "verified", "normalizedScore": 0.9},
                    {"id": "m_bad", "category": "return_path", "weight": 20, "status": "verified", "normalizedScore": 0.0},
                ],
            },
        )
        cheated_drop = score_pcb(
            design_id="d_ag", stage="CP4", candidate_id="dropped_low_metric",
            external_metrics={
                "hardGates": [{"id": "hard.drc", "status": "pass", "required": True, "reason": "ok"}],
                "customMetrics": [
                    {"id": "m_good", "category": "placement", "weight": 80, "status": "verified", "normalizedScore": 0.9},
                    {"id": "m_bad", "category": "return_path", "weight": 20, "status": "unverified", "unverifiedReason": "omitted"},
                ],
            },
        )
        # Notice verifiedScore jumped 72 -> 90, yet compare_pcb_candidates MUST block it from winning!
        self.assertEqual(cheated_drop["scoreSummary"]["verifiedScore"], 90.0)
        self.assertEqual(full_cand["scoreSummary"]["verifiedScore"], 72.0)
        cmp_drop = compare_pcb_candidates([cheated_drop, full_cand])
        self.assertFalse(cmp_drop["evidenceComparable"])
        self.assertEqual(cmp_drop["ranking"][0]["candidateId"], "full_honest")
        self.assertIsNone(cmp_drop["autoWinner"])

        # 2) Omitting a copper layer MUST NOT improve rank!
        snap_base = build_555_benchmark_snapshot()
        snap_detour = inject_excessive_detour(snap_base)
        snap_omit_layer = inject_omitted_copper_layer(snap_detour)
        sc_detour = score_pcb(snap_detour, stage="CP4", candidate_id="detoured_complete")
        sc_omit = score_pcb(snap_omit_layer, stage="CP4", candidate_id="omitted_bottom_layer")
        cmp_omit = compare_pcb_candidates([sc_omit, sc_detour])
        self.assertFalse(cmp_omit["evidenceComparable"])
        self.assertEqual(cmp_omit["ranking"][0]["candidateId"], "detoured_complete")
        self.assertGreater(sc_omit["hardSummary"]["failCount"], 0)

        # 3) Disconnecting a long detoured wire MUST NOT improve rank or score!
        snap_cut = copy.deepcopy(snap_detour)
        snap_cut["tracks"] = [t for t in snap_cut["tracks"] if t["net"] != "EMIT_Q1"]
        snap_cut["extraction"]["expectedCounts"]["tracks"] = len(snap_cut["tracks"])
        snap_cut["extraction"]["expectedCounts"]["tracksByLayer"]["top"] = sum(1 for t in snap_cut["tracks"] if t["layer"] == "top")
        sc_cut = score_pcb(snap_cut, stage="CP4", candidate_id="disconnected_long_wire")
        self.assertGreater(sc_cut["hardSummary"]["failCount"], 0)
        self.assertFalse(sc_cut["autoSelectEligible"])
        cmp_cut = compare_pcb_candidates([sc_cut, sc_detour])
        self.assertEqual(cmp_cut["ranking"][0]["candidateId"], "detoured_complete")
        self.assertEqual(cmp_cut["autoWinner"], "detoured_complete")

        # 4) Different designId / stage / weightProfile MUST abort as NON-COMPARABLE!
        sc_other_stage = score_pcb(snap_base, stage="CP3", candidate_id="cp3_other")
        cmp_bad_meta = compare_pcb_candidates([sc_detour, sc_other_stage])
        self.assertFalse(cmp_bad_meta["comparable"])
        self.assertEqual(cmp_bad_meta["ranking"], [])

    def test_boundary_values_deduplication_and_cli_compare(self) -> None:
        # Boundary values: best -> 1.0, worst -> 0.0, midpoint -> 0.5
        ext = {
            "hardGates": [{"id": "hard.ok", "status": "pass", "required": True, "reason": "ok"}],
            "customMetrics": [
                {"id": "b_best", "category": "placement", "weight": 20, "status": "verified", "direction": "lower_is_better", "curve": {"best": 1.0, "worst": 3.0}, "rawValue": 1.0},
                {"id": "b_mid", "category": "critical_paths", "weight": 40, "status": "verified", "direction": "lower_is_better", "curve": {"best": 1.0, "worst": 3.0}, "rawValue": 2.0},
                {"id": "b_worst", "category": "general_routing", "weight": 40, "status": "verified", "direction": "lower_is_better", "curve": {"best": 1.0, "worst": 3.0}, "rawValue": 5.0},
            ],
        }
        rep = score_pcb(design_id="d_bound", stage="CP4", external_metrics=ext)
        by_id = {m["id"]: m for m in rep["softMetrics"]}
        self.assertEqual(by_id["b_best"]["normalizedScore"], 1.0)
        self.assertEqual(by_id["b_mid"]["normalizedScore"], 0.5)
        self.assertEqual(by_id["b_worst"]["normalizedScore"], 0.0)
        self.assertAlmostEqual(rep["scoreSummary"]["conservativeScore"], 40.0, places=2)

        # Deduplication check: component protruding outside outline triggers hard gate AND is NOT double-counted in edge_margin!
        snap = build_555_benchmark_snapshot()
        # Move R6 (no overhang allowance) past right board edge x=48 -> hard outline fail, deduped in mechanical_assembly!
        for c in snap["components"]:
            if c["designator"] == "R6":
                c["bodyBBox"]["xmax"] = 49.0
        rep_dedup = score_pcb(snap, stage="CP4")
        self.assertIn("edge_margin:R6", rep_dedup["deduplicatedIssuesSkipped"])

        # Text explainer answers what lost points, why, and what is unverified
        txt = "\n".join(format_score_text(rep_dedup))
        self.assertIn("Missing Verification:", txt)
        self.assertIn("silkscreen.legibility", txt)

        # CLI pcb-score + pcb-compare round-trip
        with tempfile.TemporaryDirectory() as td:
            p_a = Path(td) / "snap_a.json"
            p_b = Path(td) / "snap_b.json"
            s_a = Path(td) / "score_a.json"
            s_b = Path(td) / "score_b.json"
            p_a.write_text(json.dumps(build_555_benchmark_snapshot()), encoding="utf-8")
            p_b.write_text(json.dumps(inject_excessive_detour(build_555_benchmark_snapshot())), encoding="utf-8")

            r1 = subprocess.run(
                [sys.executable, str(AUDIT_PY), "pcb-score", "--snapshot", str(p_a), "--candidate-id", "clean", "--out", str(s_a)],
                capture_output=True, text=True,
            )
            r2 = subprocess.run(
                [sys.executable, str(AUDIT_PY), "pcb-score", "--snapshot", str(p_b), "--candidate-id", "detoured", "--out", str(s_b)],
                capture_output=True, text=True,
            )
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)

            r_cmp = subprocess.run(
                [sys.executable, str(AUDIT_PY), "pcb-compare", str(s_a), str(s_b), "--text"],
                capture_output=True, text=True,
            )
            self.assertEqual(r_cmp.returncode, 0, r_cmp.stdout + r_cmp.stderr)
            self.assertIn("autoWinner=clean", r_cmp.stdout)

    def test_round1_regressions_monotonic_exemption_anti_gaming_hard_gates_and_nan(self) -> None:
        from pcb_eval import load_constraints

        # B1: Lengthening C1.1 -> U1.8 from 3.495 mm (1.32x) to ~6.5 mm (2.46x) MUST strictly decrease score!
        base = build_555_benchmark_snapshot()
        c_pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        sc_good = score_pcb(base, constraints_or_path=c_pwr, stage="CP4", candidate_id="good_dec")

        worse = copy.deepcopy(base)
        # Replace direct C1.1(12,19) -> (12,16.6) -> U1.8(13.095,16.6) with a longer 6.5 mm meander
        worse["tracks"] = [
            t for t in worse["tracks"]
            if not (t["net"] == "VCC" and ((t["x1"] == 12.0 and t["y1"] == 19.0) or (t["x1"] == 12.0 and t["y1"] == 16.6)))
        ]
        pts = [(12.0, 19.0), (10.5, 19.0), (10.5, 16.6), (13.095, 16.6)]
        for i in range(len(pts) - 1):
            worse["tracks"].append(
                {"id": f"trk_dec_long_{i}", "net": "VCC", "layer": "top", "x1": pts[i][0], "y1": pts[i][1], "x2": pts[i + 1][0], "y2": pts[i + 1][1], "width": 0.5}
            )
        worse["extraction"]["expectedCounts"]["tracks"] = len(worse["tracks"])
        worse["extraction"]["expectedCounts"]["tracksByLayer"]["top"] = sum(1 for t in worse["tracks"] if t["layer"] == "top")
        sc_worse = score_pcb(worse, constraints_or_path=c_pwr, stage="CP4", candidate_id="worse_dec")
        self.assertLess(sc_worse["scoreSummary"]["conservativeScore"], sc_good["scoreSummary"]["conservativeScore"])
        cmp_dec = compare_pcb_candidates([sc_worse, sc_good])
        self.assertEqual(cmp_dec["autoWinner"], "good_dec")

        # B2.1: Tampering customMetrics weights MUST abort as NON-COMPARABLE!
        m_a = score_pcb(
            design_id="d_tamp", stage="CP4", candidate_id="honest",
            external_metrics={
                "hardGates": [{"id": "h", "status": "pass", "required": True, "reason": "ok"}],
                "customMetrics": [
                    {"id": "m1", "category": "placement", "weight": 50, "status": "verified", "normalizedScore": 0.9},
                    {"id": "m2", "category": "return_path", "weight": 50, "status": "verified", "normalizedScore": 0.2},
                ],
            },
        )
        m_w = score_pcb(
            design_id="d_tamp", stage="CP4", candidate_id="tamper_w",
            external_metrics={
                "hardGates": [{"id": "h", "status": "pass", "required": True, "reason": "ok"}],
                "customMetrics": [
                    {"id": "m1", "category": "placement", "weight": 99, "status": "verified", "normalizedScore": 0.9},
                    {"id": "m2", "category": "return_path", "weight": 1, "status": "verified", "normalizedScore": 0.2},
                ],
            },
        )
        self.assertFalse(compare_pcb_candidates([m_a, m_w])["comparable"])

        # B2.2: Marking low metric not_applicable + adding dummy metric MUST abort as NON-COMPARABLE!
        m_na_cheat = score_pcb(
            design_id="d_tamp", stage="CP4", candidate_id="na_cheat",
            external_metrics={
                "hardGates": [{"id": "h", "status": "pass", "required": True, "reason": "ok"}],
                "customMetrics": [
                    {"id": "m1", "category": "placement", "weight": 50, "status": "verified", "normalizedScore": 0.9},
                    {"id": "m2", "category": "return_path", "weight": 50, "status": "not_applicable", "notApplicableReason": "excuse"},
                    {"id": "m_dummy", "category": "silkscreen", "weight": 1, "status": "verified", "normalizedScore": 1.0},
                ],
            },
        )
        self.assertFalse(compare_pcb_candidates([m_a, m_na_cheat])["comparable"])

        # B2.3: 3-candidate strict-subset (es_B ⊂ es_A ⊂ es_C): B MUST NOT beat A!
        mk_3 = lambda cid, s2, s3: score_pcb(
            design_id="d_3c", stage="CP4", candidate_id=cid,
            external_metrics={
                "hardGates": [{"id": "h", "status": "pass", "required": True, "reason": "ok"}],
                "customMetrics": [
                    {"id": "m1", "category": "placement", "weight": 60, "status": "verified", "normalizedScore": 0.8},
                    {"id": "m2", "category": "return_path", "weight": 20, "status": s2, "normalizedScore": 0.0 if s2 == "verified" else None, "unverifiedReason": "u"},
                    {"id": "m3", "category": "silkscreen", "weight": 20, "status": s3, "normalizedScore": 0.5 if s3 == "verified" else None, "unverifiedReason": "u"},
                ],
            },
        )
        cand_c = mk_3("C_full", "verified", "verified")
        cand_a = mk_3("A_two", "verified", "unverified")
        cand_b = mk_3("B_one", "unverified", "unverified")
        cmp_3 = compare_pcb_candidates([cand_b, cand_a, cand_c])
        order_3 = [r["candidateId"] for r in cmp_3["ranking"]]
        self.assertEqual(order_3, ["C_full", "A_two", "B_one"])

        # B3.1: Disconnecting a 25x-detoured wire MUST NOT increase conservativeScore!
        s_25x = copy.deepcopy(base)
        s_25x["tracks"] = [t for t in s_25x["tracks"] if t["net"] != "EMIT_Q1"]
        # 25x serpentine on EMIT_Q1 (straight = 3.0 mm -> 75+ mm route)
        pts_25 = [(34.0, 19.0), (34.0, 2.0), (35.0, 2.0), (35.0, 19.0), (36.0, 19.0), (36.0, 2.0), (37.0, 2.0), (37.0, 19.0)]
        for i in range(len(pts_25) - 1):
            s_25x["tracks"].append({"id": f"trk_25_{i}", "net": "EMIT_Q1", "layer": "top", "x1": pts_25[i][0], "y1": pts_25[i][1], "x2": pts_25[i + 1][0], "y2": pts_25[i + 1][1], "width": 0.25})
        s_25x["extraction"]["expectedCounts"]["tracks"] = len(s_25x["tracks"])
        s_25x["extraction"]["expectedCounts"]["tracksByLayer"]["top"] = sum(1 for t in s_25x["tracks"] if t["layer"] == "top")

        s_cut25 = copy.deepcopy(s_25x)
        s_cut25["tracks"] = [t for t in s_cut25["tracks"] if t["net"] != "EMIT_Q1"]
        s_cut25["extraction"]["expectedCounts"]["tracks"] = len(s_cut25["tracks"])
        s_cut25["extraction"]["expectedCounts"]["tracksByLayer"]["top"] = sum(1 for t in s_cut25["tracks"] if t["layer"] == "top")

        sc_25 = score_pcb(s_25x, stage="CP4", candidate_id="routed_25x")
        sc_cut25 = score_pcb(s_cut25, stage="CP4", candidate_id="cut_25x")
        self.assertLessEqual(sc_cut25["scoreSummary"]["conservativeScore"], sc_25["scoreSummary"]["conservativeScore"])

        # B3.2: NaN, Inf, bool, invalid direction MUST raise ValueError!
        for bad_val in (float("nan"), float("inf"), True, 1.5, -0.1):
            with self.assertRaises(ValueError):
                score_pcb(
                    design_id="d_nan",
                    external_metrics={
                        "hardGates": [{"id": "h", "status": "pass", "required": True, "reason": "ok"}],
                        "customMetrics": [{"id": "m", "category": "placement", "weight": 100, "status": "verified", "normalizedScore": bad_val}],
                    },
                )
        with self.assertRaises(ValueError):
            score_pcb(
                design_id="d_dir",
                external_metrics={
                    "hardGates": [{"id": "h", "status": "pass", "required": True, "reason": "ok"}],
                    "customMetrics": [{"id": "m", "category": "placement", "weight": 100, "status": "verified", "direction": "sideways", "normalizedScore": 0.5}],
                },
            )

        # B4.1 & B4.2: Empty drc={} -> unknown; drc with errorCount=0 + errors=[SHORT] -> fail!
        s_edrc = copy.deepcopy(base)
        s_edrc["drc"] = {}
        sc_edrc = score_pcb(s_edrc, stage="CP4")
        self.assertEqual({g["id"]: g["status"] for g in sc_edrc["hardGates"]}["hard.no_drc_errors"], "unknown")
        self.assertFalse(sc_edrc["autoSelectEligible"])

        s_bad_drc = copy.deepcopy(base)
        s_bad_drc["drc"] = {"errorCount": 0, "errors": [{"code": "SHORT"}]}
        sc_bdrc = score_pcb(s_bad_drc, stage="CP4")
        self.assertEqual({g["id"]: g["status"] for g in sc_bdrc["hardGates"]}["hard.no_drc_errors"], "fail")

        # B4.3: Unresolved SOURCE_PRECEDENCE_REVIEW blocks autoSelectEligible via hard.constraints_valid='unknown'!
        c_conf = copy.deepcopy(c_pwr)
        c_conf["constraints"].append(
            {
                "id": "C-GUIDE-VCC-ALT",
                "target": {"kind": "net", "ref": "VCC"},
                "applicability": {"active": True, "when": "alt"},
                "unit": "mm",
                "measurementMethod": "track_width",
                "bounds": {"min": 0.8},
                "category": "engineering_guideline",
                "severity": "advisory",
                "source": {"origin": "app_note", "title": "Alt"},
                "confirmationStatus": "confirmed",
            }
        )
        sc_conf = score_pcb(base, constraints_or_path=c_conf, stage="CP4")
        self.assertEqual({g["id"]: g["status"] for g in sc_conf["hardGates"]}["hard.constraints_valid"], "unknown")
        self.assertFalse(sc_conf["autoSelectEligible"])

        # B4.4: CP3 with routing-only hard rules -> hard.datasheet_constraints == 'not_applicable'!
        sc_cp3_ds = score_pcb(base, constraints_or_path=c_pwr, stage="CP3")
        self.assertEqual({g["id"]: g["status"] for g in sc_cp3_ds["hardGates"]}["hard.datasheet_constraints"], "not_applicable")

        # B4.5: Small keepout fully enclosed inside U1 bodyBBox MUST fail hard.keepout_and_outline_clear!
        s_ko_in = copy.deepcopy(base)
        s_ko_in["keepouts"].append(
            {"id": "ko_inside_u1", "layers": ["top"], "polygon": [{"x": 14.5, "y": 13.5}, {"x": 15.5, "y": 13.5}, {"x": 15.5, "y": 14.5}, {"x": 14.5, "y": 14.5}], "reason": "enclosed test"}
        )
        sc_ko = score_pcb(s_ko_in, stage="CP4")
        self.assertEqual({g["id"]: g["status"] for g in sc_ko["hardGates"]}["hard.keepout_and_outline_clear"], "fail")

    def test_round2_regressions_nets_cheat_malformed_drc_slit_cut_plane_and_arcs_keepout(self) -> None:
        from pcb_eval import load_constraints

        base = build_555_benchmark_snapshot()
        det = inject_excessive_detour(base)
        sc_det = score_pcb(det, stage="CP4", candidate_id="det_honest")

        # B1: Deleting 'nets' OR converting to list-format 'nets' + clearing EMIT_Q1 pads MUST NEVER win!
        cheat_del = copy.deepcopy(det)
        del cheat_del["nets"]
        for c in cheat_del["components"]:
            for p in c["pads"]:
                if p["net"] == "EMIT_Q1":
                    p["net"] = ""
        cheat_del["tracks"] = [t for t in cheat_del["tracks"] if t["net"] != "EMIT_Q1"]
        cheat_del["extraction"]["expectedCounts"]["tracks"] = len(cheat_del["tracks"])
        cheat_del["extraction"]["expectedCounts"]["tracksByLayer"]["top"] = sum(1 for t in cheat_del["tracks"] if t["layer"] == "top")
        sc_del = score_pcb(cheat_del, stage="CP4", candidate_id="cheat_del_nets")
        self.assertFalse(sc_del["autoSelectEligible"])
        self.assertNotEqual(compare_pcb_candidates([sc_del, sc_det])["autoWinner"], "cheat_del_nets")

        cheat_list = copy.deepcopy(cheat_del)
        cheat_list["nets"] = list(det["nets"].keys())
        sc_list = score_pcb(cheat_list, stage="CP4", candidate_id="cheat_list_nets")
        self.assertGreater(sc_list["hardSummary"]["failCount"], 0)
        self.assertFalse(sc_list["autoSelectEligible"])

        # B2: Malformed drc dicts MUST mark unknown (never pass, never crash TypeError!)
        for bad_drc in ({"errorCount": None}, {"errors": "5 shorts!"}, {"errorCount": False}, {"errorCount": -1}, {"errorCount": 0, "shortCount": None}, {"errorCount": 0, "unroutedCount": None}):
            sd = copy.deepcopy(base)
            sd["drc"] = bad_drc
            sc_d = score_pcb(sd, stage="CP4")
            self.assertEqual({g["id"]: g["status"] for g in sc_d["hardGates"]}["hard.no_drc_errors"], "unknown", f"bad_drc={bad_drc}")
            self.assertFalse(sc_d["autoSelectEligible"])

        # B5: Malformed constraints (xMm=None, min="bad") return clean HARD_FAIL (never crash); TopLayer alias passes!
        c_bad = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [
                {
                    "id": "C-BAD-1",
                    "target": {"kind": "component", "ref": "J1"},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "mm",
                    "measurementMethod": "locked_position",
                    "bounds": {"xMm": None, "yMm": None},
                    "category": "user_mechanical_lock",
                    "severity": "hard",
                    "source": {"origin": "user_spec", "title": "CAD"},
                    "confirmationStatus": "confirmed",
                },
                {
                    "id": "C-BAD-2",
                    "target": {"kind": "net", "ref": "VCC"},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "mm",
                    "measurementMethod": "track_width",
                    "bounds": {"min": "not_a_number"},
                    "category": "manufacturing_limit",
                    "severity": "hard",
                    "source": {"origin": "jlc_process", "title": "JLC"},
                    "confirmationStatus": "confirmed",
                },
            ],
        }
        sc_cbad = score_pcb(base, constraints_or_path=c_bad, stage="CP4")
        self.assertEqual(sc_cbad["verdict"], "HARD_FAIL")

        c_alias = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        c_alias["constraints"][0]["bounds"]["layer"] = "TopLayer"
        sc_alias = score_pcb(base, constraints_or_path=c_alias, stage="CP4")
        self.assertEqual({g["id"]: g["status"] for g in sc_alias["hardGates"]}["hard.locked_parts_intact"], "pass")

        # B6.1: Cutting a signal trace crossing a GND slit MUST NOT boost return_path or conservativeScore!
        from generate_555_benchmark import inject_ground_split_crossing
        s_slit = inject_ground_split_crossing(base)
        s_slit_cut = copy.deepcopy(s_slit)
        s_slit_cut["tracks"] = [t for t in s_slit_cut["tracks"] if t["net"] != "CTRL_LINK"]
        s_slit_cut["extraction"]["expectedCounts"]["tracks"] = len(s_slit_cut["tracks"])
        s_slit_cut["extraction"]["expectedCounts"]["tracksByLayer"]["top"] = sum(1 for t in s_slit_cut["tracks"] if t["layer"] == "top")
        sc_slit = score_pcb(s_slit, stage="CP4", candidate_id="slit_routed")
        sc_slit_cut = score_pcb(s_slit_cut, stage="CP4", candidate_id="slit_cut")
        self.assertLessEqual(sc_slit_cut["scoreSummary"]["conservativeScore"], sc_slit["scoreSummary"]["conservativeScore"])

        # B6.2 & B6.3: Single plane-connected CLK net -> critical_paths unverified (NOT 1.0!) and general_routing N/A!
        s_plane_clk = {
            "schemaVersion": "pcb-geometry-snapshot/1.0",
            "designId": "plane_clk",
            "unit": "mm",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 20, "y": 0}, {"x": 20, "y": 20}, {"x": 0, "y": 20}]},
            "slots": [],
            "keepouts": [],
            "mechanicalLocks": [],
            "components": [
                {"designator": "A", "layer": "top", "x": 2, "y": 2, "rotation": 0, "bodyBBox": {"xmin": 1, "ymin": 1, "xmax": 3, "ymax": 3}, "pads": [{"pad": "1", "net": "CLK", "type": "smd", "layer": "top", "x": 2, "y": 2}]},
                {"designator": "B", "layer": "top", "x": 18, "y": 18, "rotation": 0, "bodyBBox": {"xmin": 17, "ymin": 17, "xmax": 19, "ymax": 19}, "pads": [{"pad": "1", "net": "CLK", "type": "smd", "layer": "top", "x": 18, "y": 18}]},
            ],
            "nets": {"CLK": ["A.1", "B.1"]},
            "tracks": [],
            "arcs": [],
            "vias": [],
            "pourBoundaries": [{"id": "p1", "net": "CLK", "layer": "top", "state": "rebuilt", "polygon": [{"x": 0, "y": 0}, {"x": 20, "y": 0}, {"x": 20, "y": 20}, {"x": 0, "y": 20}]}],
            "filledCopper": [{"id": "f1", "net": "CLK", "layer": "top", "polygon": [{"x": 0, "y": 0}, {"x": 20, "y": 0}, {"x": 20, "y": 20}, {"x": 0, "y": 20}]}],
            "drc": {"errorCount": 0, "errors": []},
        }
        sc_pc = score_pcb(s_plane_clk, stage="CP4")
        sm_pc = {m["id"]: m for m in sc_pc["softMetrics"]}
        self.assertEqual(sm_pc["critical_paths.routed_quality"]["status"], "unverified")
        self.assertEqual(sm_pc["general_routing.detour_and_vias"]["status"], "not_applicable")

        # NB2: Arc passing through keepout MUST fail hard.keepout_and_outline_clear!
        s_arc_ko = copy.deepcopy(base)
        s_arc_ko["arcs"] = [{"id": "arc_bad", "net": "CC1", "layer": "top", "cx": 1.75, "cy": 1.75, "radius": 0.5, "startAngleDeg": 0, "endAngleDeg": 180, "width": 0.2}]
        s_arc_ko["extraction"]["expectedCounts"]["arcs"] = 1
        sc_ako = score_pcb(s_arc_ko, stage="CP4")
        self.assertEqual({g["id"]: g["status"] for g in sc_ako["hardGates"]}["hard.keepout_and_outline_clear"], "fail")

        # NB3: Marking a failing hard gate not_applicable aborts compare as comparable=False; unknown weights raises ValueError!
        hg_a = score_pcb(
            design_id="d_hg", stage="CP4", candidate_id="honest_fail",
            external_metrics={
                "hardGates": [{"id": "h1", "status": "fail", "required": True, "reason": "short"}],
                "customMetrics": [{"id": "m1", "category": "placement", "weight": 100, "status": "verified", "normalizedScore": 0.8}],
            },
        )
        hg_b = score_pcb(
            design_id="d_hg", stage="CP4", candidate_id="na_drop_hard",
            external_metrics={
                "hardGates": [{"id": "h1", "status": "not_applicable", "required": False, "reason": "excuse"}],
                "customMetrics": [{"id": "m1", "category": "placement", "weight": 100, "status": "verified", "normalizedScore": 0.8}],
            },
        )
        self.assertFalse(compare_pcb_candidates([hg_a, hg_b])["comparable"])

        with self.assertRaises(ValueError):
            score_pcb(base, stage="CP4", weights={"bogus_category": 50.0})


if __name__ == "__main__":
    unittest.main()
