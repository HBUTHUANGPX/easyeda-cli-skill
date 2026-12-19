#!/usr/bin/env python3
"""Issue #9 tests: Traceable PCB layout/routing constraints, conflicts & negative cases."""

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

from pcb_eval import load_constraints, validate_constraints


class TestPcbConstraints(unittest.TestCase):
    def test_usb_power_only_vs_usb_data_fixtures_and_decoupling_methods(self) -> None:
        pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        rep_pwr = validate_constraints(pwr)
        self.assertTrue(rep_pwr["ok"], rep_pwr["fails"])
        # USB D+/D- is inactive with explicit reason in power-only config!
        diff_item = next(c for c in rep_pwr["constraints"] if c["id"] == "C-USB-DIFF-NA")
        self.assertFalse(diff_item["applicability"]["active"])
        self.assertTrue(bool(diff_item["applicability"]["notApplicableReason"]))
        self.assertEqual(rep_pwr["notApplicableCount"], 1)

        # All 3 decoupling metrics are modeled separately
        methods = {c["measurementMethod"] for c in rep_pwr["constraints"] if c["id"].startswith("C-DEC-")}
        self.assertEqual(methods, {"pad_center_to_center", "pad_edge_to_edge", "routed_copper_path"})

        # USB data config activates 90 ohm differential & length-matching constraints
        data_c = load_constraints(FIXTURES_DIR / "constraints_usb_data.json")
        rep_data = validate_constraints(data_c)
        self.assertTrue(rep_data["ok"], rep_data["fails"])
        active_methods = {c["measurementMethod"] for c in rep_data["constraints"] if c["applicability"]["active"]}
        self.assertIn("differential_impedance", active_methods)
        self.assertIn("length_mismatch", active_methods)

    def test_negative_cases_unknown_unit_stale_ref_missing_source_and_auto_hard(self) -> None:
        base = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")

        # 1) Unknown unit MUST fail
        c_unit = copy.deepcopy(base)
        c_unit["constraints"][0]["unit"] = "furlongs"
        rep_u = validate_constraints(c_unit)
        self.assertFalse(rep_u["ok"])
        self.assertTrue(any(f["code"] == "UNKNOWN_UNIT" for f in rep_u["fails"]))

        # 2) Stale designator & net reference against known designators/nets MUST fail
        rep_stale = validate_constraints(
            base,
            known_designators={"U1", "C1"},  # J1 missing -> stale!
            known_nets={"GND"},              # VCC missing -> stale!
        )
        self.assertFalse(rep_stale["ok"])
        codes = {f["code"] for f in rep_stale["fails"]}
        self.assertIn("STALE_DESIGNATOR_REFERENCE", codes)
        self.assertIn("STALE_NET_REFERENCE", codes)

        # 3) Missing source provenance MUST fail
        c_src = copy.deepcopy(base)
        c_src["constraints"][0]["source"] = {}
        rep_s = validate_constraints(c_src)
        self.assertFalse(rep_s["ok"])
        self.assertTrue(any(f["code"] == "MISSING_SOURCE_PROVENANCE" for f in rep_s["fails"]))

        # 4) Unverified auto_extracted constraint MUST NOT become hard!
        c_auto = copy.deepcopy(base)
        c_auto["constraints"].append(
            {
                "id": "C-AUTO-BAD",
                "target": {"kind": "net", "ref": "VCC"},
                "applicability": {"active": True, "when": "always"},
                "unit": "mm",
                "measurementMethod": "track_width",
                "bounds": {"min": 0.5},
                "category": "datasheet_requirement",
                "severity": "hard",
                "source": {"origin": "auto_extracted", "title": "OCR Datasheet Extract"},
                "confirmationStatus": "unverified",
                "exceptionRationale": "",
            }
        )
        rep_a = validate_constraints(c_auto)
        self.assertFalse(rep_a["ok"])
        self.assertTrue(any(f["code"] == "UNVERIFIED_AUTO_EXTRACTED_HARD_CONSTRAINT" for f in rep_a["fails"]))

    def test_contradictory_locked_positions_and_multisource_conflict_no_silent_override(self) -> None:
        base = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")

        # 1) Contradictory locked positions for J1 => hard fail + pendingConflicts
        c_lock = copy.deepcopy(base)
        c_lock["constraints"].append(
            {
                "id": "C-LOCK-J1-ALT",
                "target": {"kind": "component", "ref": "J1"},
                "applicability": {"active": True, "when": "Alternative CAD revision"},
                "unit": "mm",
                "measurementMethod": "locked_position",
                "bounds": {"xMm": 12.0, "yMm": 18.0, "tolMm": 0.15},
                "category": "user_mechanical_lock",
                "severity": "hard",
                "source": {"origin": "user_spec", "title": "Enclosure CAD Rev B", "page": 3},
                "confirmationStatus": "confirmed",
                "exceptionRationale": "",
            }
        )
        rep_l = validate_constraints(c_lock)
        self.assertFalse(rep_l["ok"])
        self.assertTrue(any(c["code"] == "CONFLICTING_LOCKED_POSITIONS" for c in rep_l["pendingConflicts"]))

        # 2) Multi-source non-disjoint differing bounds (e.g. manufacturing_limit vs engineering_guideline)
        #    MUST surface in pendingConflicts rather than silently overriding!
        c_diff = copy.deepcopy(base)
        c_diff["constraints"].append(
            {
                "id": "C-GUIDE-VCC-WIDTH",
                "target": {"kind": "net", "ref": "VCC"},
                "applicability": {"active": True, "when": "Team thermal guideline"},
                "unit": "mm",
                "measurementMethod": "track_width",
                "bounds": {"min": 0.8},
                "category": "engineering_guideline",
                "severity": "advisory",
                "source": {"origin": "app_note", "title": "Power Trace Sizing Rule"},
                "confirmationStatus": "confirmed",
                "exceptionRationale": "",
            }
        )
        rep_d = validate_constraints(c_diff)
        self.assertGreaterEqual(rep_d["pendingConflictCount"], 1)
        conflict = next(c for c in rep_d["pendingConflicts"] if c["code"] == "SOURCE_PRECEDENCE_REVIEW")
        self.assertEqual(conflict["resolution"], "PENDING_HUMAN_DECISION")
        self.assertEqual(conflict["recommendedOrder"][0], "C-FAB-TRACE-MIN")

    def test_cli_constraints_check(self) -> None:
        r = subprocess.run(
            [sys.executable, str(AUDIT_PY), "constraints-check", str(FIXTURES_DIR / "constraints_usb_power_only.json"), "--text"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS", r.stdout)

    def test_round1_regressions_reversed_pairs_layer_rot_locks_target_and_stale_pads(self) -> None:
        base = load_constraints(FIXTURES_DIR / "constraints_usb_data.json")

        # B9.1: Reversed net_pair [USB_DM, USB_DP] with disjoint impedance MUST fail!
        c_rev_np = copy.deepcopy(base)
        c_rev_np["constraints"].append(
            {
                "id": "C-USB-IMP-BAD",
                "target": {"kind": "net_pair", "ref": ["USB_DM", "USB_DP"]},
                "applicability": {"active": True, "when": "reversed order conflict"},
                "unit": "ohm",
                "measurementMethod": "differential_impedance",
                "bounds": {"min": 105.0, "max": 120.0},
                "category": "engineering_guideline",
                "severity": "advisory",
                "source": {"origin": "app_note", "title": "Conflicting App Note"},
                "confirmationStatus": "confirmed",
                "exceptionRationale": "",
            }
        )
        rep_np = validate_constraints(c_rev_np)
        self.assertFalse(rep_np["ok"])
        self.assertTrue(any(f["code"] == "CONFLICTING_CONSTRAINT_BOUNDS" for f in rep_np["fails"]))

        # B9.1: Reversed pad_pair (U1.1 -> C1.1 vs C1.1 -> U1.1) with disjoint bounds MUST fail!
        c_rev_pp = copy.deepcopy(base)
        c_rev_pp["constraints"].append(
            {
                "id": "C-DEC-CONFLICT",
                "target": {"kind": "pad_pair", "ref": {"from": "U1.1", "to": "C1.1", "net": "VDD_3V3"}},
                "applicability": {"active": True, "when": "reversed pad_pair conflict"},
                "unit": "mm",
                "measurementMethod": "pad_center_to_center",
                "bounds": {"min": 5.0, "max": 8.0},
                "category": "engineering_guideline",
                "severity": "advisory",
                "source": {"origin": "app_note", "title": "Conflicting Decoupling Note"},
                "confirmationStatus": "confirmed",
                "exceptionRationale": "",
            }
        )
        rep_pp = validate_constraints(c_rev_pp)
        self.assertFalse(rep_pp["ok"])
        self.assertTrue(any(f["code"] == "CONFLICTING_CONSTRAINT_BOUNDS" for f in rep_pp["fails"]))

        # B9.2: locked_position same XY but conflicting layer/rotation + tolMm=0.0!
        c_lr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        c_lr["constraints"].append(
            {
                "id": "C-LOCK-J1-BOT",
                "target": {"kind": "component", "ref": "J1"},
                "applicability": {"active": True, "when": "conflict on layer/rot"},
                "unit": "mm",
                "measurementMethod": "locked_position",
                "bounds": {"xMm": 1.8, "yMm": 18.0, "layer": "bottom", "rotationDeg": 180.0, "tolMm": 0.0, "tolDeg": 0.0},
                "category": "user_mechanical_lock",
                "severity": "hard",
                "source": {"origin": "user_spec", "title": "Alt CAD"},
                "confirmationStatus": "confirmed",
                "exceptionRationale": "",
            }
        )
        rep_lr = validate_constraints(c_lr)
        self.assertFalse(rep_lr["ok"])
        self.assertTrue(any(f["code"] == "CONFLICTING_LOCKED_POSITIONS" for f in rep_lr["fails"]))

        # B9.3: Stale pad number C1.99 caught when snapshot is supplied!
        fake_snap = {
            "components": [
                {"designator": "U1", "pads": [{"pad": "1", "net": "VDD_3V3"}]},
                {"designator": "C1", "pads": [{"pad": "1", "net": "VDD_3V3"}, {"pad": "2", "net": "GND"}]},
            ],
            "nets": {"VDD_3V3": ["U1.1", "C1.1"], "USB_DP": [], "USB_DM": []},
        }
        c_bad_pad = copy.deepcopy(base)
        c_bad_pad["constraints"][2]["target"]["ref"]["from"] = "C1.99"
        rep_bp = validate_constraints(c_bad_pad, snapshot=fake_snap)
        self.assertFalse(rep_bp["ok"])
        self.assertTrue(any(f["code"] == "STALE_PAD_REFERENCE" and f["pad"] == "99" for f in rep_bp["fails"]))

        # B9.4: bounds.target-only conflict detected + case-insensitive Auto_Extracted HARD blocked!
        c_tgt = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [
                {
                    "id": "T1",
                    "target": {"kind": "net", "ref": "RF"},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "ohm",
                    "measurementMethod": "single_ended_impedance",
                    "bounds": {"target": 50.0},
                    "category": "datasheet_requirement",
                    "severity": "advisory",
                    "source": {"origin": "datasheet", "title": "RF IC", "page": 5},
                    "confirmationStatus": "confirmed",
                },
                {
                    "id": "T2",
                    "target": {"kind": "net", "ref": "RF"},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "ohm",
                    "measurementMethod": "single_ended_impedance",
                    "bounds": {"target": 75.0},
                    "category": "engineering_guideline",
                    "severity": "HARD",
                    "source": {"origin": "Auto_Extracted", "title": "OCR"},
                    "confirmationStatus": "unverified",
                },
            ],
        }
        rep_t = validate_constraints(c_tgt)
        self.assertFalse(rep_t["ok"])
        self.assertTrue(any(f["code"] == "UNVERIFIED_AUTO_EXTRACTED_HARD_CONSTRAINT" for f in rep_t["fails"]))
        self.assertTrue(any(c["code"] == "SOURCE_PRECEDENCE_REVIEW" for c in rep_t["pendingConflicts"]))

    def test_round2_regressions_null_bounds_negative_tol_target_range_and_netless_pad_pair(self) -> None:
        # B5: bounds={xMm: None, yMm: None}, bounds={min: None, max: None}, negative tol, target outside [min, max], ref={}
        bad_c = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [
                {
                    "id": "L-NULL",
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
                    "id": "B-NEG-TOL",
                    "target": {"kind": "component", "ref": "J2"},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "mm",
                    "measurementMethod": "locked_position",
                    "bounds": {"xMm": 1.0, "yMm": 2.0, "tolMm": -0.5},
                    "category": "user_mechanical_lock",
                    "severity": "hard",
                    "source": {"origin": "user_spec", "title": "CAD"},
                    "confirmationStatus": "confirmed",
                },
                {
                    "id": "B-TGT-OUT",
                    "target": {"kind": "net", "ref": "RF"},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "ohm",
                    "measurementMethod": "single_ended_impedance",
                    "bounds": {"min": 45.0, "max": 55.0, "target": 90.0},
                    "category": "datasheet_requirement",
                    "severity": "advisory",
                    "source": {"origin": "datasheet", "title": "RF", "page": 1},
                    "confirmationStatus": "confirmed",
                },
                {
                    "id": "B-EMPTY-REF",
                    "target": {"kind": "pad_pair", "ref": {}},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "mm",
                    "measurementMethod": "pad_center_to_center",
                    "bounds": {"min": None, "max": None},
                    "category": "engineering_guideline",
                    "severity": "advisory",
                    "source": {"origin": "app_note", "title": "AN"},
                    "confirmationStatus": "confirmed",
                },
            ],
        }
        rep = validate_constraints(bad_c)
        codes = {f["code"] for f in rep["fails"]}
        self.assertFalse(rep["ok"])
        self.assertIn("MISSING_BOUNDS", codes)
        self.assertIn("NEGATIVE_TOLERANCE", codes)
        self.assertIn("TARGET_OUTSIDE_BOUNDS", codes)
        self.assertIn("INVALID_TARGET", codes)

        # NB5: pad_pair conflict detected even when one specifies 'net' and the other omits 'net'
        c_pp = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [
                {
                    "id": "P1",
                    "target": {"kind": "pad_pair", "ref": {"from": "C1.1", "to": "U1.8", "net": "VCC"}},
                    "applicability": {"active": True, "when": "a"},
                    "unit": "mm",
                    "measurementMethod": "pad_center_to_center",
                    "bounds": {"max": 3.0},
                    "category": "datasheet_requirement",
                    "severity": "advisory",
                    "source": {"origin": "datasheet", "title": "DS", "page": 2},
                    "confirmationStatus": "confirmed",
                },
                {
                    "id": "P2",
                    "target": {"kind": "pad_pair", "ref": ["U1.8", "C1.1"]},
                    "applicability": {"active": True, "when": "b"},
                    "unit": "mm",
                    "measurementMethod": "pad_center_to_center",
                    "bounds": {"min": 6.0},
                    "category": "engineering_guideline",
                    "severity": "advisory",
                    "source": {"origin": "app_note", "title": "AN"},
                    "confirmationStatus": "confirmed",
                },
            ],
        }
        rep_pp = validate_constraints(c_pp)
        self.assertFalse(rep_pp["ok"])
        self.assertTrue(any(f["code"] == "CONFLICTING_CONSTRAINT_BOUNDS" for f in rep_pp["fails"]))


if __name__ == "__main__":
    unittest.main()
