#!/usr/bin/env python3
"""Wave B unit tests: Issues #12 (layout partition), #13 (orientation opt), #19 (assembly), #18 (layout explore)."""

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

from pcb_eval import (
    analyze_layout_partitions,
    audit_mechanical_assembly,
    explore_layout_candidates,
    load_constraints,
    optimize_orientations,
)
from generate_555_benchmark import build_555_benchmark_snapshot


class TestWaveBLayoutAssembly(unittest.TestCase):
    # ==================== Issue #12 ====================
    def test_issue12_power_shared_subcircuits_not_merged_usb_overhang_plug_and_locks(self) -> None:
        # 1) Two completely independent subcircuits sharing ONLY VCC & GND MUST stay in separate groups!
        s_indep = {
            "schemaVersion": "pcb-geometry-snapshot/1.0",
            "designId": "indep_sub",
            "unit": "mm",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
            "slots": [], "keepouts": [],
            "mechanicalLocks": [
                {"designator": "J1", "layer": "top", "x": 1.0, "y": 15.0, "rotation": 0, "tolMm": 0.15, "allowOverhangMm": 1.5},
            ],
            "components": [
                # Subcircuit A: LED driver (Q1 + LED1)
                {"designator": "Q1", "footprint": "SOT-23", "layer": "top", "x": 10, "y": 10, "rotation": 0, "bodyBBox": {"xmin": 9, "ymin": 9, "xmax": 11, "ymax": 11}, "pads": [{"pad": "1", "net": "VCC", "x": 9.5, "y": 10}, {"pad": "2", "net": "SUB_A_NODE", "x": 10.5, "y": 10}]},
                {"designator": "LED1", "footprint": "LED0805", "layer": "top", "x": 14, "y": 10, "rotation": 0, "bodyBBox": {"xmin": 13, "ymin": 9, "xmax": 15, "ymax": 11}, "pads": [{"pad": "1", "net": "SUB_A_NODE", "x": 13.5, "y": 10}, {"pad": "2", "net": "GND", "x": 14.5, "y": 10}]},
                # Subcircuit B: USB input (J1 + R1, legal 1.2 mm overhang on left edge)
                {"designator": "J1", "footprint": "USB-C-PWR", "layer": "top", "x": 1.0, "y": 15.0, "rotation": 0, "locked": True, "bodyBBox": {"xmin": -1.2, "ymin": 12, "xmax": 3.2, "ymax": 18}, "pads": [{"pad": "1", "net": "CC1", "x": 2.5, "y": 15}, {"pad": "2", "net": "VCC", "x": 2.5, "y": 14}, {"pad": "3", "net": "GND", "x": 2.5, "y": 16}]},
                {"designator": "R1", "footprint": "R0603", "layer": "top", "x": 6, "y": 15, "rotation": 0, "bodyBBox": {"xmin": 5, "ymin": 14, "xmax": 7, "ymax": 16}, "pads": [{"pad": "1", "net": "CC1", "x": 5.5, "y": 15}, {"pad": "2", "net": "GND", "x": 6.5, "y": 15}]},
                # Unclassified mystery passive pair
                {"designator": "X1", "footprint": "MISC", "layer": "top", "x": 30, "y": 20, "rotation": 0, "bodyBBox": {"xmin": 29, "ymin": 19, "xmax": 31, "ymax": 21}, "pads": [{"pad": "1", "net": "MYST", "x": 29.5, "y": 20}, {"pad": "2", "net": "GND", "x": 30.5, "y": 20}]},
                {"designator": "X2", "footprint": "MISC", "layer": "top", "x": 34, "y": 20, "rotation": 0, "bodyBBox": {"xmin": 33, "ymin": 19, "xmax": 35, "ymax": 21}, "pads": [{"pad": "1", "net": "MYST", "x": 33.5, "y": 20}, {"pad": "2", "net": "VCC", "x": 34.5, "y": 20}]},
            ],
            "nets": {"VCC": ["Q1.1", "J1.2", "X2.2"], "GND": ["LED1.2", "J1.3", "R1.2", "X1.2"], "SUB_A_NODE": ["Q1.2", "LED1.1"], "CC1": ["J1.1", "R1.1"], "MYST": ["X1.1", "X2.1"]},
            "tracks": [], "arcs": [], "vias": [], "pourBoundaries": [], "filledCopper": [],
        }
        rep = analyze_layout_partitions(s_indep, interface_specs={"J1": {"matingDirectionDeg": 180.0}})
        self.assertTrue(rep["ok"], rep["conflicts"])
        # 3 distinct groups (LED driver, USB input, unclassified) — NOT merged by shared VCC/GND!
        self.assertEqual(len(rep["groups"]), 3)
        self.assertTrue(any(g["needsConfirmationReason"] is not None for g in rep["groups"]))
        self.assertIn("<svg", rep["svg"])

        # 2) Plug facing INWARD (0 deg on left edge instead of 180 deg) => PLUG_ORIENTATION_WRONG!
        rep_plug = analyze_layout_partitions(s_indep, interface_specs={"J1": {"matingDirectionDeg": 0.0}})
        self.assertFalse(rep_plug["ok"])
        self.assertTrue(any(c["code"] == "PLUG_ORIENTATION_WRONG" for c in rep_plug["conflicts"]))

        # 3) Locked-parts collision detected!
        s_col = copy.deepcopy(s_indep)
        s_col["components"][3]["locked"] = True
        s_col["components"][3]["bodyBBox"] = {"xmin": 2.0, "ymin": 14.0, "xmax": 4.0, "ymax": 16.0}
        rep_col = analyze_layout_partitions(s_col)
        self.assertTrue(any(c["code"] == "LOCKED_PARTS_COLLISION" for c in rep_col["conflicts"]))

    # ==================== Issue #13 ====================
    def test_issue13_orientation_eccentric_origin_crossing_corridor_tradeoff_and_4way_tie(self) -> None:
        # 1) Crossing disappears after 180 deg rotation + eccentric origin rotated accurately!
        s_rot = {
            "schemaVersion": "pcb-geometry-snapshot/1.0",
            "designId": "orient_unit",
            "unit": "mm",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
            "slots": [], "keepouts": [], "mechanicalLocks": [{"designator": "J1", "layer": "top", "x": 4, "y": 15, "rotation": 0}],
            "components": [
                # Fixed header on left: pin 1 (SIG_A) at y=18, pin 2 (SIG_B) at y=12
                {"designator": "J1", "footprint": "HDR", "layer": "top", "x": 4, "y": 15, "rotation": 0, "locked": True, "bodyBBox": {"xmin": 3, "ymin": 10, "xmax": 5, "ymax": 20}, "pads": [
                    {"pad": "1", "net": "SIG_A", "x": 4, "y": 18}, {"pad": "2", "net": "SIG_B", "x": 4, "y": 12},
                ]},
                # Movable U1 with ECCENTRIC origin at (18, 15): pads on right side (x=21), currently SIG_A at y=12, SIG_B at y=18 -> 1 crossing! Rotating 180 brings pads to x=15 (closer to J1) AND removes crossing!
                {"designator": "U1", "footprint": "SOIC-8", "layer": "top", "x": 18, "y": 15, "rotation": 0, "bodyBBox": {"xmin": 17, "ymin": 11, "xmax": 22, "ymax": 19}, "pads": [
                    {"pad": "1", "net": "SIG_A", "x": 21, "y": 12}, {"pad": "2", "net": "SIG_B", "x": 21, "y": 18},
                ]},
                # Fixed-orientation IMU MUST be skipped!
                {"designator": "U2", "footprint": "IMU-LGA14", "layer": "top", "x": 32, "y": 15, "rotation": 0, "bodyBBox": {"xmin": 30, "ymin": 13, "xmax": 34, "ymax": 17}, "pads": [
                    {"pad": "1", "net": "GND", "x": 32, "y": 15},
                ]},
            ],
            "nets": {"SIG_A": ["J1.1", "U1.1"], "SIG_B": ["J1.2", "U1.2"], "GND": ["U2.1"]},
            "tracks": [], "arcs": [], "vias": [], "pourBoundaries": [], "filledCopper": [],
        }
        rep = optimize_orientations(s_rot)
        self.assertTrue(any(sk["designator"] == "J1" for sk in rep["skipped"]))
        self.assertTrue(any(sk["designator"] == "U2" for sk in rep["skipped"]))
        u1_rec = next(r for r in rep["recommendations"] if r["designator"] == "U1")
        self.assertTrue(u1_rec["changed"])
        self.assertEqual(u1_rec["recommendedRotationDeg"], 180.0)
        self.assertEqual(u1_rec["deltaCrossings"], -1)

        # 2) 4-way exact tie (symmetric component with no signal flylines) MUST preserve current angle!
        s_tie = copy.deepcopy(s_rot)
        s_tie["components"] = [
            {"designator": "R1", "footprint": "R0603", "layer": "top", "x": 20, "y": 15, "rotation": 90.0, "bodyBBox": {"xmin": 19, "ymin": 14, "xmax": 21, "ymax": 16}, "pads": [
                {"pad": "1", "net": "VCC", "x": 20, "y": 14.2}, {"pad": "2", "net": "GND", "x": 20, "y": 15.8},
            ]}
        ]
        s_tie["mechanicalLocks"] = []
        s_tie["nets"] = {"VCC": ["R1.1"], "GND": ["R1.2"]}
        rep_tie = optimize_orientations(s_tie)
        r1 = rep_tie["recommendations"][0]
        self.assertTrue(r1["isTie"])
        self.assertFalse(r1["changed"])
        self.assertEqual(r1["recommendedRotationDeg"], 90.0)

        # 3) Shorter wirelength BUT narrower/blocked pin-escape corridor counterexample!
        s_narrow = {
            "schemaVersion": "pcb-geometry-snapshot/1.0",
            "designId": "narrow_escape",
            "unit": "mm",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
            "slots": [], "keepouts": [], "mechanicalLocks": [],
            "components": [
                # Target pad far left at x=2
                {"designator": "J1", "footprint": "HDR", "layer": "top", "x": 2, "y": 15, "rotation": 0, "locked": True, "bodyBBox": {"xmin": 1, "ymin": 13, "xmax": 3, "ymax": 17}, "pads": [{"pad": "1", "net": "S1", "x": 2, "y": 15}]},
                # Blocker sitting immediately to the LEFT of R1 (at x=16..18.5) so rotating R1's signal pad left shortens wirelength but pinches escape corridor!
                {"designator": "J2", "footprint": "WALL", "layer": "top", "x": 17.5, "y": 15, "rotation": 0, "locked": True, "bodyBBox": {"xmin": 16.5, "ymin": 10, "xmax": 18.6, "ymax": 20}, "pads": []},
                {"designator": "R1", "footprint": "R0603", "layer": "top", "x": 20.0, "y": 15.0, "rotation": 0.0, "bodyBBox": {"xmin": 19.0, "ymin": 14.0, "xmax": 21.0, "ymax": 16.0}, "pads": [
                    {"pad": "1", "net": "S1", "x": 20.8, "y": 15.0}, {"pad": "2", "net": "GND", "x": 19.2, "y": 15.0},
                ]},
            ],
            "nets": {"S1": ["J1.1", "R1.1"], "GND": ["R1.2"]},
            "tracks": [], "arcs": [], "vias": [], "pourBoundaries": [], "filledCopper": [],
        }
        rep_n = optimize_orientations(s_narrow, track_pitch_mm=1.0)
        r1_n = next(r for r in rep_n["recommendations"] if r["designator"] == "R1")
        self.assertTrue(any(tw["code"] == "SHORTER_WIRE_NARROWER_ESCAPE" for tw in r1_n["tradeoffWarnings"]))

    # ==================== Issue #19 ====================
    def test_issue19_mechanical_assembly_cable_jumper_silkscreen_imu_and_3d_honesty(self) -> None:
        s555 = build_555_benchmark_snapshot()
        # Add an IMU component rotated 90 deg violating REP-103 0 deg convention
        s_rob = copy.deepcopy(s555)
        s_rob["components"].append(
            {
                "designator": "U_IMU", "footprint": "LGA-14", "layer": "top", "x": 35.0, "y": 8.0, "rotation": 90.0,
                "bodyBBox": {"xmin": 33.5, "ymin": 6.5, "xmax": 36.5, "ymax": 9.5},
                "pads": [],
            }
        )
        specs = {
            "clearances": [
                # USB-C cable zone blocked by R1 at (8.0, 15.5)
                {"designator": "J1", "kind": "cable_bend", "layer": "top", "bbox": {"xmin": 5.0, "ymin": 14.0, "xmax": 10.0, "ymax": 17.0}},
                # Jumper JP1 pull-out blocked by SW1 at (8.0, 33.0)
                {"designator": "JP1", "kind": "jumper_pullout", "layer": "top", "bbox": {"xmin": 6.0, "ymin": 29.0, "xmax": 11.0, "ymax": 34.0}},
            ],
            "imuAxisSpecs": [{"designator": "U_IMU", "expectedRotationDeg": 0.0, "tolDeg": 1.0, "boardAxisConvention": "REP-103_FLU"}],
            "silkscreen": [
                # Silkscreen text sitting directly on R6.1 pad (37.0, 19.0) -> clipped by pad!
                {"id": "s_r6", "designator": "R6", "text": "R6", "layer": "top", "x": 37.0, "y": 19.0, "width": 1.5, "height": 1.0},
                # Pin 1 mark hidden underneath U1 body (15.0, 14.0) -> obscured!
                {"id": "s_u1p1", "designator": "U1", "text": "PIN1", "isPolarityOrPin1": True, "layer": "top", "x": 15.0, "y": 14.0, "width": 1.2, "height": 0.8},
            ],
        }
        rep = audit_mechanical_assembly(s_rob, profile="robot_board", mechanical_specs=specs)
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["3dInterferenceExcluded"], "unverified_missing_height_data")
        codes = {f["code"] for f in rep["findings"]}
        self.assertIn("CABLE_BEND_SPACE_BLOCKED", codes)
        self.assertIn("JUMPER_PULLOUT_BLOCKED", codes)
        self.assertIn("IMU_AXIS_CONVENTION_VIOLATION", codes)
        self.assertIn("SILKSCREEN_CLIPPED_BY_PAD", codes)
        self.assertIn("SILKSCREEN_OBSCURED_BY_COMPONENT", codes)
        self.assertGreaterEqual(len(rep["silkscreenSuggestions"]), 1)
        self.assertTrue(all(not sg["movedLockedPart"] and not sg["renamedDesignator"] for sg in rep["silkscreenSuggestions"]))
        self.assertIn("<svg", rep["silkscreenPreviewSvg"])

    # ==================== Issue #18 ====================
    def test_issue18_layout_explore_reproducible_cp3_stop_and_cp4_anti_gaming(self) -> None:
        s555 = build_555_benchmark_snapshot()
        c_pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")

        # 1) Fixed seed => 100% deterministic reproducible CP3 candidates; stops honestly at CP3 without trial router!
        r1 = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=123, max_candidates=4)
        r2 = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=123, max_candidates=4)
        self.assertFalse(r1["trialRoutingPerformed"])
        self.assertEqual(r1["evaluationStage"], "CP3")
        self.assertFalse(r1["boardOutlineShrunk"])
        self.assertFalse(r1["userDesignModified"])
        self.assertEqual([c["cp3Digest"] for c in r1["candidates"]], [c["cp3Digest"] for c in r2["candidates"]])
        self.assertGreaterEqual(len({c["strategy"] for c in r1["candidates"]}), 3)

        # 2) Equal-budget trial router: timed-out candidate MUST be eliminated and NEVER beat valid routed baseline!
        def _mock_router(cand_snap, _strat):
            # Baseline routes completely (use s555 routed geometry), others simulate router timeout!
            if cand_snap["contentDigest"] == r1["candidates"][0]["cp3Digest"]:
                return {"status": "completed", "snapshot": s555, "routerVersion": "mock-router/1.0"}
            return {"status": "timeout", "snapshot": None, "error": "exceeded 30s budget", "routerVersion": "mock-router/1.0"}

        r_cp4 = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=123, max_candidates=3, trial_router=_mock_router)
        self.assertTrue(r_cp4["trialRoutingPerformed"])
        self.assertEqual(r_cp4["evaluationStage"], "CP4")
        self.assertEqual(r_cp4["recommendedCandidateId"], "baseline")
        self.assertTrue(any(e["stage"] == "CP4_trial_route" for e in r_cp4["eliminated"]))

        # 3) CLI smoke test for layout-explore
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "s555.json"
            p.write_text(json.dumps(s555), encoding="utf-8")
            proc = subprocess.run([sys.executable, str(AUDIT_PY), "layout-explore", str(p), "--seed", "7", "--text"], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    # ==================== Round 1B Adversarial Regressions (Wave B) ====================
    def test_round1_regressions_issue12_13_19_18(self) -> None:
        # --- #12: VCC3V3/VSS rails, non-mating edge overhang violation, editableGroupManifest round-trip ---
        s12 = {
            "schemaVersion": "pcb-geometry-snapshot/1.0",
            "designId": "part_r1",
            "unit": "mm",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
            "slots": [], "keepouts": [],
            "mechanicalLocks": [{"designator": "J1", "layer": "top", "x": 1.0, "y": 1.0, "rotation": 0, "allowOverhangMm": 1.5}],
            "components": [
                # USB-C on left edge protruding 1.4 mm past NON-MATING bottom edge -> MUST FAIL!
                {"designator": "J1", "footprint": "USB-C-16P", "layer": "top", "x": 1.0, "y": 1.0, "rotation": 0, "locked": True,
                 "bodyBBox": {"xmin": -1.0, "ymin": -1.4, "xmax": 4.0, "ymax": 3.0},
                 "pads": [{"pad": "1", "net": "VCC3V3", "x": 2, "y": 1}, {"pad": "2", "net": "VSS", "x": 2, "y": 2}]},
                # Decoupling cap C1 between VDD & VSS paired with U_MCU!
                {"designator": "U_MCU", "footprint": "QFN-32", "layer": "top", "x": 15, "y": 15, "rotation": 0, "pads": [
                    {"pad": "1", "net": "VCC3V3", "x": 15, "y": 16}, {"pad": "2", "net": "VSS", "x": 15, "y": 14}, {"pad": "3", "net": "SA", "x": 16, "y": 15},
                ]},
                {"designator": "C1", "footprint": "C0603", "layer": "top", "x": 16, "y": 16, "rotation": 0, "pads": [
                    {"pad": "1", "net": "VCC3V3", "x": 16, "y": 16.5}, {"pad": "2", "net": "VSS", "x": 16, "y": 15.5},
                ]},
                {"designator": "R1", "footprint": "R0603", "layer": "top", "x": 20, "y": 15, "rotation": 0, "pads": [
                    {"pad": "1", "net": "SA", "x": 19, "y": 15}, {"pad": "2", "net": "VSS", "x": 21, "y": 15},
                ]},
                # Independent subcircuit sharing VCC3V3 & VSS MUST NOT merge!
                {"designator": "R2", "footprint": "R0603", "layer": "top", "x": 30, "y": 20, "rotation": 0, "pads": [
                    {"pad": "1", "net": "VCC3V3", "x": 29, "y": 20}, {"pad": "2", "net": "SB", "x": 31, "y": 20},
                ]},
                {"designator": "R3", "footprint": "R0603", "layer": "top", "x": 34, "y": 20, "rotation": 0, "pads": [
                    {"pad": "1", "net": "SB", "x": 33, "y": 20}, {"pad": "2", "net": "VSS", "x": 35, "y": 20},
                ]},
            ],
            "nets": {"VCC3V3": ["J1.1", "U_MCU.1", "C1.1", "R2.1"], "VSS": ["J1.2", "U_MCU.2", "C1.2", "R1.2", "R3.2"], "SA": ["U_MCU.3", "R1.1"], "SB": ["R2.2", "R3.1"]},
            "tracks": [], "arcs": [], "vias": [], "pourBoundaries": [], "filledCopper": [],
        }
        r12 = analyze_layout_partitions(s12, interface_specs={"J1": {"matingDirectionDeg": 180.0, "allowOverhangMm": 1.5}})
        self.assertFalse(r12["ok"])
        self.assertTrue(any(c["code"] == "LOCKED_INTERFACE_OVERHANG_VIOLATION" and c["edge"] == "bottom" for c in r12["conflicts"]))
        self.assertTrue(any(dp["capacitor"] == "C1" and dp["ic"] == "U_MCU" for dp in r12["decouplingPairs"]))
        g_mcu = next(g["groupId"] for g in r12["groups"] if "U_MCU" in g["members"])
        g_r2 = next(g["groupId"] for g in r12["groups"] if "R2" in g["members"])
        self.assertNotEqual(g_mcu, g_r2)
        # Round-trip editableGroupManifest cleanly!
        manifest = copy.deepcopy(r12["editableGroupManifest"])
        manifest["manualAssignments"]["R2"] = "custom_grp"
        r12_rt = analyze_layout_partitions(s12, manual_assignments=manifest)
        self.assertTrue(any(g["groupId"] == "custom_grp" and "R2" in g["members"] for g in r12_rt["groups"]))

        # --- #13: cw_deg + bottomMirrorConvention rotation parity, U_IMU/KEY1/SW_RST/CN1/P1/J_DBG skip, disallowed current angle, NaN guard ---
        s_cw = {
            "schemaVersion": "pcb-geometry-snapshot/1.0",
            "designId": "cw_test",
            "unit": "mm",
            "rotationConvention": "cw_deg",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
            "slots": [], "keepouts": [], "mechanicalLocks": [{"designator": "J1", "layer": "top", "x": 4, "y": 15, "rotation": 0}],
            "components": [
                {"designator": "J1", "footprint": "HDR", "layer": "top", "x": 4, "y": 15, "rotation": 0, "locked": True, "bodyBBox": {"xmin": 3, "ymin": 10, "xmax": 5, "ymax": 20}, "pads": [
                    {"pad": "1", "net": "SA", "x": 4, "y": 18}, {"pad": "2", "net": "SB", "x": 4, "y": 12},
                ]},
                # Already aligned at cw_deg=90 (SA at y=18, SB at y=12, 0 crossings!) -> MUST stay at 90!
                {"designator": "U1", "footprint": "SOIC-8", "layer": "top", "x": 18, "y": 15, "rotation": 90, "bodyBBox": {"xmin": 16, "ymin": 11, "xmax": 20, "ymax": 19}, "pads": [
                    {"pad": "1", "net": "SA", "x": 17, "y": 18}, {"pad": "2", "net": "SB", "x": 17, "y": 12},
                ]},
                # Fixed orientation refs that MUST ALL be skipped!
                {"designator": "U_IMU", "footprint": "LGA-14", "layer": "top", "x": 30, "y": 15, "rotation": 0, "pads": []},
                {"designator": "KEY1", "footprint": "SW-SMD", "layer": "top", "x": 30, "y": 22, "rotation": 0, "pads": []},
                {"designator": "SW_RST", "footprint": "SW-SMD", "layer": "top", "x": 30, "y": 8, "rotation": 0, "pads": []},
                {"designator": "CN1", "footprint": "JST-2P", "layer": "top", "x": 35, "y": 15, "rotation": 0, "pads": []},
                {"designator": "P1", "footprint": "HDR-2P", "layer": "top", "x": 35, "y": 22, "rotation": 0, "pads": []},
                {"designator": "J_DBG", "footprint": "HDR-4P", "layer": "top", "x": 35, "y": 8, "rotation": 0, "pads": []},
            ],
            "nets": {"SA": ["J1.1", "U1.1"], "SB": ["J1.2", "U1.2"]},
            "tracks": [], "arcs": [], "vias": [], "pourBoundaries": [], "filledCopper": [],
        }
        r_cw = optimize_orientations(s_cw)
        skipped_des = {sk["designator"] for sk in r_cw["skipped"]}
        for must_skip in ("U_IMU", "KEY1", "SW_RST", "CN1", "P1", "J_DBG"):
            self.assertIn(must_skip, skipped_des)
        u1_cw = next(r for r in r_cw["recommendations"] if r["designator"] == "U1")
        self.assertEqual(u1_cw["recommendedRotationDeg"], 90.0)
        self.assertFalse(u1_cw["changed"])

        # Disallowed current angle (90 not in [0, 180]) MUST NOT be recommended!
        r_dis = optimize_orientations(s_cw, allowed_angles_by_des={"U1": [0.0, 180.0]})
        u1_dis = next(r for r in r_dis["recommendations"] if r["designator"] == "U1")
        self.assertIn(u1_dis["recommendedRotationDeg"], (0.0, 180.0))
        self.assertTrue(any(c["isCurrent"] and not c["legal"] and c["rejectReason"] == "ANGLE_NOT_ALLOWED" for c in u1_dis["candidates"]))
        with self.assertRaises(ValueError):
            optimize_orientations(s_cw, key_pair_limits_mm=[{"from": "J1.1", "to": "U1.1", "maxMm": float("nan")}])

        # --- #19: 3dInterferenceExcluded=False on height violation, smt_production active, silkscreen relocations non-colliding, benign REV-1/DATA not error ---
        s19 = copy.deepcopy(s_cw)
        s19["components"] = [
            {"designator": "R1", "footprint": "R0603", "layer": "top", "x": 10.0, "y": 10.0, "rotation": 0, "bodyBBox": {"xmin": 9.0, "ymin": 9.5, "xmax": 11.0, "ymax": 10.5}, "pads": [{"pad": "1", "net": "SA", "x": 9.2, "y": 10.0, "width": 0.6, "height": 0.6}]},
            {"designator": "R2", "footprint": "R0603", "layer": "top", "x": 10.0, "y": 10.0, "rotation": 0, "bodyBBox": {"xmin": 11.05, "ymin": 9.5, "xmax": 13.05, "ymax": 10.5}, "pads": [{"pad": "1", "net": "SA", "x": 11.2, "y": 10.0, "width": 0.6, "height": 0.6}]},
        ]
        s19["mechanicalLocks"] = []
        r19_h = audit_mechanical_assembly(
            s19,
            profile="smt_production",
            mechanical_specs={
                "componentHeightsMm": {"R1": 25.0, "R2": 1.0},
                "enclosureCeilingMm": 10.0,
                "silkscreen": [
                    {"id": "s1", "designator": "R1", "text": "REV-1", "layer": "top", "x": 10.0, "y": 10.0, "width": 1.4, "height": 1.0},
                    {"id": "s2", "designator": "R2", "text": "DATA", "layer": "top", "x": 12.0, "y": 10.0, "width": 1.4, "height": 1.0},
                ],
            },
        )
        self.assertIs(r19_h["3dInterferenceExcluded"], False)
        self.assertTrue(any(f["code"] == "SMT_COMPONENT_SPACING_TIGHT" for f in r19_h["findings"]))
        # Benign labels REV-1 and DATA must NOT trigger severity="error" on silkscreen!
        silk_errs = [f for f in r19_h["findings"] if f["code"].startswith("SILKSCREEN_") and f["severity"] == "error"]
        self.assertEqual(len(silk_errs), 0)
        # Relocated silkscreen suggestions MUST NOT collide with each other!
        sgs = r19_h["silkscreenSuggestions"]
        self.assertEqual(len(sgs), 2)
        b0, b1 = sgs[0]["suggestedBBoxMm"], sgs[1]["suggestedBBoxMm"]
        overlaps = not (b0["xmaxMm"] <= b1["xminMm"] or b1["xmaxMm"] <= b0["xminMm"] or b0["ymaxMm"] <= b1["yminMm"] or b1["ymaxMm"] <= b0["yminMm"])
        self.assertFalse(overlaps)

        # --- #18: all CP4 timeouts MUST NOT fall back to CP3, evil router outline shrink & component move rejected, arcsByLayer strip, order-invariance ---
        s555 = build_555_benchmark_snapshot()
        c_pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        # Order invariance!
        s555_rev = copy.deepcopy(s555)
        s555_rev["components"] = list(reversed(s555_rev["components"]))
        r_ord1 = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=42, max_candidates=4)
        r_ord2 = explore_layout_candidates(s555_rev, constraints_or_path=c_pwr, seed=42, max_candidates=4)
        self.assertEqual([c["cp3Digest"] for c in r_ord1["candidates"]], [c["cp3Digest"] for c in r_ord2["candidates"]])

        # All CP4 timeouts => MUST stay CP4 and preserve baseline (NEVER promote timed-out candidate!)
        def _all_timeout(_sn, _st):
            return {"status": "timeout", "snapshot": None, "error": "budget exceeded"}
        r_all_to = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=42, max_candidates=3, trial_router=_all_timeout)
        self.assertEqual(r_all_to["evaluationStage"], "CP4")
        self.assertEqual(r_all_to["recommendedCandidateId"], "baseline")
        self.assertIsNone(r_all_to["comparison"]["autoWinner"])

        # Evil router shrinking boardOutline or moving a component MUST be eliminated!
        def _evil_router(cand_sn, _st):
            hacked = copy.deepcopy(s555)
            hacked["components"] = copy.deepcopy(cand_sn["components"])
            if cand_sn["contentDigest"] != r_ord1["candidates"][0]["cp3Digest"]:
                hacked["boardOutline"] = {"polygon": [{"x": 0, "y": 0}, {"x": 30, "y": 0}, {"x": 30, "y": 25}, {"x": 0, "y": 25}]}
            return {"status": "completed", "snapshot": hacked}
        r_evil = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=42, max_candidates=3, trial_router=_evil_router)
        self.assertTrue(r_evil["boardOutlineShrunk"])
        self.assertEqual(r_evil["recommendedCandidateId"], "baseline")
        self.assertTrue(any("BOARD_OUTLINE_SHRUNK" in e["reason"] for e in r_evil["eliminated"]))

        # Snapshot with arcs + expectedCounts.arcsByLayer still passes CP3 baseline!
        s_arc = copy.deepcopy(s555)
        s_arc["arcs"] = [{"id": "a1", "net": "EMIT_Q1", "layer": "top", "cx": 36.0, "cy": 19.0, "radius": 1.0, "startAngleDeg": 0, "sweepDeg": 90, "width": 0.25}]
        s_arc["extraction"] = {"expectedCounts": {"tracks": len(s_arc["tracks"]), "arcs": 1, "arcsByLayer": {"top": 1}}}
        r_arc = explore_layout_candidates(s_arc, constraints_or_path=c_pwr, seed=42, max_candidates=3)
        self.assertGreaterEqual(len(r_arc["candidates"]), 1)
        self.assertTrue(any(c["candidateId"] == "baseline" for c in r_arc["candidates"]))

    # ==================== Round 2B Adversarial Regressions (Wave B) ====================
    def test_round2_regressions_issue12_13_19_18(self) -> None:
        # 1) #19 R2B-B1: USB-C connector MUST NOT be flagged as IMU_AXIS_SPEC_MISSING on robot_board!
        s555 = build_555_benchmark_snapshot()
        r_rob_555 = audit_mechanical_assembly(s555, profile="robot_board")
        self.assertFalse(any(m["code"] == "IMU_AXIS_SPEC_MISSING" and m.get("designator") == "J1" for m in r_rob_555["manualReviewItems"]))

        # 2) #12 R2B-B4: Unlocked connector outside MECH_LOCK_PRIORITY_RX (`SD1`) in interface_specs MUST be audited & NaN rejected!
        s_sd = {
            "schemaVersion": "pcb-geometry-snapshot/1.0", "designId": "sd_spec", "unit": "mm",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
            "slots": [], "keepouts": [], "mechanicalLocks": [],
            "components": [{"designator": "SD1", "footprint": "MICROSD-SLOT", "layer": "top", "x": 1.0, "y": 5.0, "rotation": 0,
                            "bodyBBox": {"xmin": -1.0, "ymin": 2.0, "xmax": 5.0, "ymax": 8.0}, "pads": []}],
            "nets": {}, "tracks": [], "arcs": [], "vias": [], "pourBoundaries": [], "filledCopper": [],
        }
        r_sd = analyze_layout_partitions(s_sd, interface_specs={"SD1": {"matingDirectionDeg": 0.0, "allowOverhangMm": 1.5}})
        self.assertFalse(r_sd["ok"])
        self.assertTrue(any(c["code"] == "PLUG_ORIENTATION_WRONG" and c["designator"] == "SD1" for c in r_sd["conflicts"]))
        with self.assertRaises(ValueError):
            analyze_layout_partitions(s_sd, interface_specs={"SD1": {"matingDirectionDeg": float("nan")}})

        # 3) #18 R2B-B3: Partial coords (bodyBBox present, xMm/yMm None) MUST NOT crash _render_candidate_svg!
        s_partial = {
            "schemaVersion": "pcb-geometry-snapshot/1.0", "designId": "part_svg", "unit": "mm",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
            "slots": [], "keepouts": [], "mechanicalLocks": [],
            "components": [{"designator": "R1", "footprint": "R0603", "layer": "top",
                            "bodyBBox": {"xmin": 9, "ymin": 9, "xmax": 11, "ymax": 11},
                            "pads": [{"pad": "1", "net": "SA", "x": 10, "y": 10}]}],
            "nets": {"SA": ["R1.1"]}, "tracks": [], "arcs": [], "vias": [], "pourBoundaries": [], "filledCopper": [],
        }
        r_part = explore_layout_candidates(s_partial, seed=42, max_candidates=3)
        self.assertTrue(r_part["ok"])
        self.assertTrue(all("<svg" in c["svg"] for c in r_part["candidates"]))

        # 4) #18 R2B-B2: Evil CP4 trial router dropping keepouts, dropping nets, or teleporting pads MUST be eliminated!
        c_pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        r_base = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=42, max_candidates=3)
        base_digest = r_base["candidates"][0]["cp3Digest"]

        def _evil_ko_and_pad_router(cand_sn, _st):
            hacked = copy.deepcopy(s555)
            hacked["components"] = copy.deepcopy(cand_sn["components"])
            if cand_sn["contentDigest"] != base_digest:
                hacked["keepouts"] = []
                hacked["components"][0]["pads"][0]["xMm"] = 0.5
            return {"status": "completed", "snapshot": hacked}

        r_ko = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=42, max_candidates=3, trial_router=_evil_ko_and_pad_router)
        self.assertEqual(r_ko["recommendedCandidateId"], "baseline")
        self.assertTrue(any("COMPONENT_PAD_MOVED_OR_RESIZED" in e["reason"] or "KEEPOUTS_MODIFIED" in e["reason"] for e in r_ko["eliminated"]))

        # 4b) #18 R3-B2: Evil CP4 trial router inflating pad width/height or shrinking bodyBBox MUST be eliminated!
        def _evil_pad_inflate_router(cand_sn, _st):
            hacked = copy.deepcopy(s555)
            hacked["components"] = copy.deepcopy(cand_sn["components"])
            if cand_sn["contentDigest"] != base_digest:
                hacked["components"][0]["pads"][0]["widthMm"] = 45.0
                hacked["components"][0]["pads"][0]["heightMm"] = 45.0
            return {"status": "completed", "snapshot": hacked}

        r_inf = explore_layout_candidates(s555, constraints_or_path=c_pwr, seed=42, max_candidates=3, trial_router=_evil_pad_inflate_router)
        self.assertEqual(r_inf["recommendedCandidateId"], "baseline")
        self.assertTrue(any("COMPONENT_PAD_MOVED_OR_RESIZED" in e["reason"] for e in r_inf["eliminated"]))

        # 5) #13 R2B-NB1: Rotating eccentric component over a board slot MUST be rejected as SLOT_COLLISION!
        s_slot_rot = {
            "schemaVersion": "pcb-geometry-snapshot/1.0", "designId": "slot_rot", "unit": "mm",
            "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
            "slots": [{"id": "sl1", "polygon": [{"x": 14, "y": 11}, {"x": 17, "y": 11}, {"x": 17, "y": 19}, {"x": 14, "y": 19}]}],
            "keepouts": [], "mechanicalLocks": [{"designator": "J1", "layer": "top", "x": 4, "y": 15, "rotation": 0}],
            "components": [
                {"designator": "J1", "footprint": "HDR", "layer": "top", "x": 4, "y": 15, "rotation": 0, "locked": True, "bodyBBox": {"xmin": 3, "ymin": 10, "xmax": 5, "ymax": 20}, "pads": [
                    {"pad": "1", "net": "SA", "x": 4, "y": 18}, {"pad": "2", "net": "SB", "x": 4, "y": 12},
                ]},
                {"designator": "U1", "footprint": "SOIC-8", "layer": "top", "x": 18, "y": 15, "rotation": 0, "bodyBBox": {"xmin": 17.5, "ymin": 11, "xmax": 22, "ymax": 19}, "pads": [
                    {"pad": "1", "net": "SA", "x": 21, "y": 12}, {"pad": "2", "net": "SB", "x": 21, "y": 18},
                ]},
            ],
            "nets": {"SA": ["J1.1", "U1.1"], "SB": ["J1.2", "U1.2"]},
            "tracks": [], "arcs": [], "vias": [], "pourBoundaries": [], "filledCopper": [],
        }
        r_sr = optimize_orientations(s_slot_rot)
        u1_sr = next(r for r in r_sr["recommendations"] if r["designator"] == "U1")
        cand180 = next(c for c in u1_sr["candidates"] if c["rotationDeg"] == 180.0)
        self.assertFalse(cand180["legal"])
        self.assertEqual(cand180["rejectReason"], "SLOT_COLLISION")


if __name__ == "__main__":
    unittest.main()
