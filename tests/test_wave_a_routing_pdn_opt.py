#!/usr/bin/env python3
"""Wave A unit tests: Issues #15 (routing strategy), #14 (return path), #16 (power PDN), #17 (trace optimizer)."""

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
AUDIT_PY = SCRIPTS_DIR / "audit_artifacts.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(FIXTURES_DIR) not in sys.path:
    sys.path.insert(0, str(FIXTURES_DIR))

from pcb_eval import (
    analyze_power_pdn,
    analyze_return_path,
    analyze_traces,
    apply_trace_optimizations,
    build_routing_strategy,
    load_constraints,
    load_pcb_snapshot,
    plan_trace_optimizations,
    verify_routing_protection,
)
from generate_555_benchmark import build_555_benchmark_snapshot, inject_excessive_detour, inject_ground_split_crossing


def _pad_c(des: str, x: float, y: float, net: str, layer: str = "top", fp: str = "TP") -> dict:
    return {
        "designator": des, "footprint": fp, "layer": layer, "x": x, "y": y, "rotation": 0,
        "bodyBBox": {"xmin": x - 0.5, "ymin": y - 0.5, "xmax": x + 0.5, "ymax": y + 0.5},
        "pads": [{"pad": "1", "net": net, "type": "smd", "layer": layer, "x": x, "y": y, "width": 0.6, "height": 0.6}],
    }


def _snap_base(comps, tracks, vias=None, filled=None, pours=None, slots=None, stackup=None) -> dict:
    nets = {}
    for c in comps:
        for p in c["pads"]:
            if p.get("net"):
                nets.setdefault(p["net"], []).append(f"{c['designator']}.{p['pad']}")
    return {
        "schemaVersion": "pcb-geometry-snapshot/1.0",
        "designId": "wave_a_unit",
        "unit": "mm",
        "origin": {"x": 0, "y": 0},
        "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]},
        "slots": slots or [],
        "stackup": stackup,
        "keepouts": [],
        "mechanicalLocks": [],
        "components": comps,
        "nets": nets,
        "tracks": tracks,
        "arcs": [],
        "vias": vias or [],
        "pourBoundaries": pours if pours is not None else ([{"id": "p1", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": []}] if filled else []),
        "filledCopper": filled if filled is not None else [],
        "drc": {"errorCount": 0, "errors": []},
    }


class TestWaveARoutingPdnOpt(unittest.TestCase):
    # ==================== Issue #15 ====================
    def test_issue15_buck_boost_usb_power_only_and_constrained_diff_pair(self) -> None:
        # 1) Buck vs Boost separate hot commutation loops!
        buck_snap = _snap_base(
            [_pad_c("U1", 10, 10, "SW"), _pad_c("L1", 15, 10, "SW"), _pad_c("CIN1", 6, 10, "VIN"), _pad_c("R1", 25, 10, "GPIO1"), _pad_c("R2", 30, 10, "GPIO1")],
            [{"id": "t1", "net": "SW", "layer": "top", "x1": 10, "y1": 10, "x2": 15, "y2": 10, "width": 0.8}],
        )
        r_buck = build_routing_strategy(buck_snap, topology="buck")
        r_boost = build_routing_strategy(buck_snap, topology="boost")
        self.assertIn("Cin", r_buck["topology"]["hotCommutationLoop"][0])
        self.assertIn("Cout", r_boost["topology"]["hotCommutationLoop"][0])
        self.assertNotEqual(r_buck["topology"]["hotCommutationLoop"], r_boost["topology"]["hotCommutationLoop"])
        self.assertIn("SW", r_buck["lockedNets"])
        self.assertIn("GPIO1", r_buck["autorouteAllowedNets"])

        # 2) Power-only USB-C skips D+/D- with explicit reason (zero fabricated USB impedance!)
        snap_555 = build_555_benchmark_snapshot()
        c_pwr = load_constraints(FIXTURES_DIR / "constraints_usb_power_only.json")
        r_pwr = build_routing_strategy(snap_555, constraints_or_path=c_pwr)
        self.assertEqual(len(r_pwr["missingProtocolParams"]), 0)
        self.assertTrue(any(s["net"] == "USB_DP" for s in r_pwr["skippedItems"]))

        # 3) Constrained differential pair vs unconstrained differential pair (refuses fabrication!)
        diff_snap = _snap_base(
            [
                _pad_c("U1", 5, 10, "USB_DP"), _pad_c("J1", 25, 10, "USB_DP"),
                _pad_c("U2", 5, 12, "USB_DM"), _pad_c("J2", 25, 12, "USB_DM"),
                _pad_c("C1", 6, 15, "VDD_3V3"), _pad_c("U3", 8, 15, "VDD_3V3"),
            ],
            [
                {"id": "tdp", "net": "USB_DP", "layer": "top", "x1": 5, "y1": 10, "x2": 25, "y2": 10, "width": 0.2},
                {"id": "tdm", "net": "USB_DM", "layer": "top", "x1": 5, "y1": 12, "x2": 25, "y2": 12, "width": 0.2},
            ],
        )
        r_unspec = build_routing_strategy(diff_snap)
        self.assertGreaterEqual(len(r_unspec["missingProtocolParams"]), 2)
        c_usb_data = load_constraints(FIXTURES_DIR / "constraints_usb_data.json")
        # Bind U1.1/C1.1 so constraints match
        diff_snap["components"][0]["pads"].append({"pad": "2", "net": "VDD_3V3", "type": "smd", "layer": "top", "x": 5, "y": 14})
        r_spec = build_routing_strategy(diff_snap, constraints_or_path=c_usb_data)
        self.assertEqual(len(r_spec["missingProtocolParams"]), 0)
        self.assertIn("USB_DP", r_spec["lockedNets"])
        self.assertIn("USB_DM", r_spec["lockedNets"])

        # 4) ESD long stub check + post-autoroute locked-net protection check
        esd_snap = _snap_base(
            [_pad_c("J1", 2, 10, "SIG"), _pad_c("TVS1", 10, 16, "SIG"), _pad_c("U1", 20, 10, "SIG")],
            [
                {"id": "t_main", "net": "SIG", "layer": "top", "x1": 2, "y1": 10, "x2": 20, "y2": 10, "width": 0.2},
                {"id": "t_stub", "net": "SIG", "layer": "top", "x1": 10, "y1": 10, "x2": 10, "y2": 16, "width": 0.2},
            ],
        )
        r_esd = build_routing_strategy(esd_snap, esd_stub_max_mm=3.0)
        self.assertTrue(any(tc["code"] == "ESD_LONG_STUB" for tc in r_esd["topologyChecks"]))

        # Verify autoroute overwrite detection on locked net
        mod_555 = copy.deepcopy(snap_555)
        for t in mod_555["tracks"]:
            if t["net"] == "VCC":
                t["x2"] += 1.0
                break
        prot = verify_routing_protection(snap_555, mod_555, r_pwr, autoroute_status="timeout")
        self.assertFalse(prot["protectedIntact"])
        self.assertTrue(prot["rollbackRequired"])

    # ==================== Issue #14 ====================
    def test_issue14_return_path_continuous_slot_bridge_floating_via_ref_change_and_stale(self) -> None:
        # 1) Continuous GND on 555 baseline -> clean + decoupling breakdown!
        s555 = build_555_benchmark_snapshot()
        rp_ok = analyze_return_path(
            s555,
            decoupling_pairs=[{"capPowerPad": "C1.1", "icPowerPad": "U1.8", "capGndPad": "C1.2", "icGndPad": "U1.1"}],
        )
        self.assertTrue(rp_ok["verified"])
        self.assertTrue(rp_ok["ok"], rp_ok)
        self.assertEqual(rp_ok["decouplingLoops"][0]["loopInductanceAndEmi"], "unverified_requires_em_sim_or_measurement")
        self.assertFalse(rp_ok["summary"]["rewardsRawViaCount"])

        # 2) Ground slot crossing reports exact start, end, and span length!
        rp_slot = analyze_return_path(inject_ground_split_crossing(s555))
        self.assertFalse(rp_slot["ok"])
        self.assertGreaterEqual(rp_slot["summary"]["referenceInterruptionCount"], 1)
        intr = rp_slot["referenceInterruptions"][0]
        self.assertGreater(intr["gapLengthMm"], 1.0)
        self.assertIn("startMm", intr)
        self.assertIn("endMm", intr)

        # 3) Narrow copper bridge, floating copper island, floating GND stitching via, and different reference nets!
        s_bad = _snap_base(
            [
                _pad_c("A", 2, 10, "SIG", layer="top"),
                _pad_c("B", 30, 10, "SIG", layer="bottom"),
                _pad_c("G1", 5, 5, "GND", layer="bottom"),
                _pad_c("P1", 25, 25, "VCC", layer="top"),
            ],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 2, "y1": 10, "x2": 15, "y2": 10, "width": 0.2},
                {"id": "t2", "net": "SIG", "layer": "bottom", "x1": 15, "y1": 10, "x2": 30, "y2": 10, "width": 0.2},
            ],
            vias=[
                {"id": "v_sig", "net": "SIG", "x": 15, "y": 10, "drill": 0.3, "outer": 0.45, "startLayer": "top", "endLayer": "bottom"},
                # Floating GND via (only touches bottom fill, NO top copper!)
                {"id": "v_float_gnd", "net": "GND", "x": 16, "y": 10, "drill": 0.3, "outer": 0.45, "startLayer": "top", "endLayer": "bottom"},
            ],
            filled=[
                # Anchored bottom GND plane
                {"id": "f_gnd_bot", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 0}, {"x": 38, "y": 0}, {"x": 38, "y": 28}, {"x": 0, "y": 28}]},
                # Anchored top VCC plane over v_sig -> different reference net (GND vs VCC)!
                {"id": "f_vcc_top", "net": "VCC", "layer": "top", "polygon": [{"x": 10, "y": 5}, {"x": 35, "y": 5}, {"x": 35, "y": 28}, {"x": 10, "y": 28}]},
                # Floating copper island (0 pads/vias!)
                {"id": "f_float", "net": "GND", "layer": "top", "polygon": [{"x": 1, "y": 20}, {"x": 5, "y": 20}, {"x": 5, "y": 24}, {"x": 1, "y": 24}]},
                # Narrow 0.4 mm copper bridge strip
                {"id": "f_narrow", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 29.0}, {"x": 10, "y": 29.0}, {"x": 10, "y": 29.4}, {"x": 0, "y": 29.4}]},
            ],
            pours=[{"id": "p1", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": []}],
        )
        rp_bad = analyze_return_path(s_bad, min_bridge_mm=1.0)
        self.assertGreaterEqual(rp_bad["summary"]["floatingIslandCount"], 1)
        self.assertGreaterEqual(rp_bad["summary"]["narrowBridgeCount"], 1)
        self.assertGreaterEqual(rp_bad["summary"]["unconnectedStitchingViaCount"], 1)
        self.assertTrue(any(lc["code"] == "DIFFERENT_REFERENCE_NETS_AT_LAYER_CHANGE" and lc["autoShortForbidden"] for lc in rp_bad["layerChangeAudits"]))

        # 4) Stale pour cache => verified=False!
        s_stale = copy.deepcopy(s555)
        s_stale["pourBoundaries"][0]["state"] = "stale"
        rp_stale = analyze_return_path(s_stale)
        self.assertFalse(rp_stale["verified"])
        self.assertEqual(rp_stale["reason"], "MISSING_OR_STALE_FILLED_COPPER")

    # ==================== Issue #16 ====================
    def test_issue16_power_pdn_exact_resistance_half_width_t_load_neck_and_missing_copper(self) -> None:
        st_1oz = {
            "copperLayerCount": 2, "totalThicknessMm": 1.6,
            "layers": [
                {"id": "top", "type": "copper", "thicknessMm": 0.035},
                {"id": "core", "type": "dielectric", "thicknessMm": 1.53},
                {"id": "bottom", "type": "copper", "thicknessMm": 0.035},
            ],
        }
        # 1) Exact rectangular copper trace: L=10 mm, w=1.0 mm, t=0.035 mm, T=20 C => R = 1.68e-5 * 10 / 0.035 = 0.0048 ohm
        s_rect = _snap_base(
            [_pad_c("SRC", 0, 5, "VBUS"), _pad_c("LD1", 10, 5, "VBUS")],
            [{"id": "t1", "net": "VBUS", "layer": "top", "x1": 0, "y1": 5, "x2": 10, "y2": 5, "width": 1.0}],
            stackup=st_1oz,
        )
        r_full = analyze_power_pdn(s_rect, [{"net": "VBUS", "sourcePad": "SRC.1", "loads": [{"pad": "LD1.1", "continuousAmp": 2.0, "peakAmp": 4.0, "peakDurationMs": 5.0}]}], temp_c=20.0)
        self.assertTrue(r_full["verified"])
        r_1 = r_full["nets"][0]["branches"][0]["pathResistanceOhm"]
        self.assertAlmostEqual(r_1, 0.0048, places=5)
        self.assertAlmostEqual(r_full["nets"][0]["branches"][0]["steadyVoltageDropV"], 0.0096, places=5)
        self.assertAlmostEqual(r_full["nets"][0]["branches"][0]["peakVoltageDropV"], 0.0192, places=5)
        self.assertEqual(r_full["thermalAndSafetyProof"], "unverified_dc_estimate_only")

        # 2) Half width (w=0.5 mm) => EXACTLY 2x resistance!
        s_half = copy.deepcopy(s_rect)
        s_half["tracks"][0]["width"] = 0.5
        r_half = analyze_power_pdn(s_half, [{"net": "VBUS", "sourcePad": "SRC.1", "loads": [{"pad": "LD1.1", "continuousAmp": 2.0}]}], temp_c=20.0)
        self.assertAlmostEqual(r_half["nets"][0]["branches"][0]["pathResistanceOhm"], 2.0 * r_1, places=5)

        # 3) T-shaped shared trunk: trunk (0,5)->(10,5) feeds LD1 (10,10, 1A) and LD2 (20,5, 2A) => trunk carries 3A!
        # Plus narrow neck on LD2 branch (width 0.3 mm < minWidthMm 1.0 mm) detected!
        s_t = _snap_base(
            [_pad_c("SRC", 0, 5, "VBAT"), _pad_c("LD1", 10, 10, "VBAT"), _pad_c("LD2", 20, 5, "VBAT")],
            [
                {"id": "trunk", "net": "VBAT", "layer": "top", "x1": 0, "y1": 5, "x2": 10, "y2": 5, "width": 1.0},
                {"id": "br1", "net": "VBAT", "layer": "top", "x1": 10, "y1": 5, "x2": 10, "y2": 10, "width": 1.0},
                {"id": "br2_neck", "net": "VBAT", "layer": "top", "x1": 10, "y1": 5, "x2": 20, "y2": 5, "width": 0.3},
            ],
            stackup=st_1oz,
        )
        r_t = analyze_power_pdn(
            s_t,
            [{"net": "VBAT", "sourcePad": "SRC.1", "minWidthMm": 1.0, "loads": [{"pad": "LD1.1", "continuousAmp": 1.0}, {"pad": "LD2.1", "continuousAmp": 2.0}]}],
            temp_c=20.0,
        )
        trunk_seg = next(s for s in r_t["nets"][0]["segments"] if s["primId"] == "trunk")
        self.assertAlmostEqual(trunk_seg["continuousAmp"], 3.0, places=4)  # 1A + 2A downstream without double-count!
        self.assertTrue(any(b["code"] in ("TRACE_NECKING", "PAD_EXIT_NECK") and b["primId"] == "br2_neck" for b in r_t["nets"][0]["bottlenecks"]))

        # 4) Missing copper thickness => explicitly marked unverified!
        s_nocu = copy.deepcopy(s_rect)
        s_nocu["stackup"] = None
        r_nocu = analyze_power_pdn(s_nocu, [{"net": "VBUS", "sourcePad": "SRC.1", "loads": [{"pad": "LD1.1", "continuousAmp": 1.0}]}])
        self.assertFalse(r_nocu["verified"])
        self.assertTrue(any(u["code"] == "MISSING_COPPER_THICKNESS" for u in r_nocu["unknownItems"]))

    # ==================== Issue #17 ====================
    def test_issue17_trace_optimizer_vias_split_reject_serpentine_rollback_and_idempotency(self) -> None:
        gnd_solid = [{"id": "fg", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 0}, {"x": 38, "y": 0}, {"x": 38, "y": 28}, {"x": 0, "y": 28}]}]

        # 1) Safely removes 2 redundant signal vias on an unprotected low-speed net & idempotent on re-run!
        s_vias = _snap_base(
            [_pad_c("A", 2, 10, "LED_SIG"), _pad_c("B", 22, 10, "LED_SIG"), _pad_c("G1", 2, 2, "GND", layer="bottom")],
            [
                {"id": "t1", "net": "LED_SIG", "layer": "top", "x1": 2, "y1": 10, "x2": 8, "y2": 10, "width": 0.25},
                {"id": "t_hop", "net": "LED_SIG", "layer": "bottom", "x1": 8, "y1": 10, "x2": 16, "y2": 10, "width": 0.25},
                {"id": "t2", "net": "LED_SIG", "layer": "top", "x1": 16, "y1": 10, "x2": 22, "y2": 10, "width": 0.25},
            ],
            vias=[
                {"id": "v1", "net": "LED_SIG", "x": 8, "y": 10, "drill": 0.3, "outer": 0.45, "startLayer": "top", "endLayer": "bottom"},
                {"id": "v2", "net": "LED_SIG", "x": 16, "y": 10, "drill": 0.3, "outer": 0.45, "startLayer": "top", "endLayer": "bottom"},
            ],
            filled=gnd_solid,
            pours=[{"id": "p1", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": []}],
        )
        # Default dry-run does NOT apply!
        dry = apply_trace_optimizations(s_vias, authorized_copy=False)
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["totalViaDelta"], -2)

        # Authorized copy applies cleanly -> 0 vias remaining, then collinear merge on pass 2 or 0 edits once straight!
        applied = apply_trace_optimizations(s_vias, authorized_copy=True)
        self.assertTrue(applied["ok"])
        self.assertTrue(applied["applied"])
        self.assertEqual(len(applied["snapshot"]["vias"]), 0)
        # Run again until fixed point (merges the 3 now-collinear segments into 1), then next run MUST propose 0 edits!
        applied2 = apply_trace_optimizations(applied["snapshot"], authorized_copy=True)
        applied3 = plan_trace_optimizations(applied2["snapshot"])
        self.assertEqual(applied3["proposalCount"], 0)

        # 2) Shortcut across a GND split MUST BE REJECTED!
        s_split = _snap_base(
            [_pad_c("A", 5, 10, "SIG_LOW"), _pad_c("B", 25, 10, "SIG_LOW"), _pad_c("G1", 2, 2, "GND", layer="bottom")],
            [
                # Currently routes around the GND split (over continuous copper bridge at y=22)
                {"id": "t1", "net": "SIG_LOW", "layer": "top", "x1": 5, "y1": 10, "x2": 5, "y2": 22, "width": 0.25},
                {"id": "t2", "net": "SIG_LOW", "layer": "top", "x1": 5, "y1": 22, "x2": 25, "y2": 22, "width": 0.25},
                {"id": "t3", "net": "SIG_LOW", "layer": "top", "x1": 25, "y1": 22, "x2": 25, "y2": 10, "width": 0.25},
            ],
            filled=[
                # U-shaped GND fill with a split gap at x=12..18, y=0..18 (continuous at y=18..28)
                {"id": "f_u", "net": "GND", "layer": "bottom", "polygon": [
                    {"x": 0, "y": 0}, {"x": 12, "y": 0}, {"x": 12, "y": 18}, {"x": 18, "y": 18},
                    {"x": 18, "y": 0}, {"x": 38, "y": 0}, {"x": 38, "y": 28}, {"x": 0, "y": 28},
                ]},
            ],
            pours=[{"id": "p1", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": []}],
        )
        pl_split = plan_trace_optimizations(s_split)
        self.assertEqual(pl_split["proposalCount"], 0)
        self.assertTrue(any(r["rejectionReason"] == "SHORTCUT_CROSSES_GROUND_SPLIT" for r in pl_split["rejectedCandidates"]))

        # 3) Intentional length-matched serpentine MUST be preserved (skipped as protected!)
        c_lm = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [{
                "id": "C-LM", "target": {"kind": "net", "ref": "SIG_LOW"},
                "applicability": {"active": True, "when": "matched delay"},
                "unit": "mm", "measurementMethod": "length_mismatch", "bounds": {"max": 0.5},
                "category": "datasheet_requirement", "severity": "hard",
                "source": {"origin": "app_note", "title": "AN"}, "confirmationStatus": "confirmed",
            }],
        }
        s_serp = copy.deepcopy(s_split)
        s_serp["filledCopper"] = gnd_solid
        pl_serp = plan_trace_optimizations(s_serp, constraints_or_path=c_lm)
        self.assertEqual(pl_serp["proposalCount"], 0)
        self.assertTrue(any(sk["net"] == "SIG_LOW" for sk in pl_serp["skippedProtectedNets"]))

        # 4) Simulated exception / post-edit verifier failure triggers verified rollback!
        def _boom(_snap):
            raise RuntimeError("simulated_editor_crash")

        rb = apply_trace_optimizations(s_vias, authorized_copy=True, post_edit_verifier=_boom)
        self.assertFalse(rb["applied"])
        self.assertTrue(rb["rolledBack"])
        self.assertTrue(rb["rollbackVerified"])
        self.assertEqual(rb["beforeDigest"], rb["afterDigest"])

        # 5) CLI refuse in-place --apply-copy overwrite!
        with tempfile.TemporaryDirectory() as td:
            p_in = Path(td) / "s.json"
            p_in.write_text(json.dumps(s_vias), encoding="utf-8")
            r_same = subprocess.run([sys.executable, str(AUDIT_PY), "trace-optimize", str(p_in), "--apply-copy", str(p_in)], capture_output=True, text=True)
            self.assertEqual(r_same.returncode, 2)

    # ==================== Round 1 Adversarial Regressions (Wave A) ====================
    def test_round1_regressions_issue15_14_16_17(self) -> None:
        # --- #15: mixed None/float digest, via outerMm mutation, autoroute failed/unverified, RF/DIFF/TUNED protection, segment distance, inactive USB_DP ---
        s15 = _snap_base(
            [
                _pad_c("U1", 0, 10, "TRIG1"), _pad_c("U2", 20, 10, "TRIG1"),
                _pad_c("Q1", 0, 10.2, "OUT1"), _pad_c("R1", 10, 10.2, "OUT1"),
                _pad_c("U3", 2, 20, "RF_ANT"), _pad_c("J1", 12, 20, "RF_ANT"),
                _pad_c("U4", 2, 22, "DIFF_P"), _pad_c("J2", 12, 22, "DIFF_P"),
                _pad_c("U5", 2, 24, "TUNED_DATA0"), _pad_c("J3", 12, 24, "TUNED_DATA0"),
                _pad_c("U6", 2, 26, "USB_DP"), _pad_c("J4", 12, 26, "USB_DP"),
            ],
            [
                {"id": "t_none", "net": "TRIG1", "layer": "top", "x1": 0, "y1": 10, "x2": 10, "y2": 10, "width": None},
                {"id": "t_flt", "net": "TRIG1", "layer": "top", "x1": 10, "y1": 10, "x2": 20, "y2": 10, "width": 0.25},
                {"id": "t_out", "net": "OUT1", "layer": "top", "x1": 0, "y1": 10.2, "x2": 10, "y2": 10.2, "width": 0.25},
                {"id": "t_rf", "net": "RF_ANT", "layer": "top", "x1": 2, "y1": 20, "x2": 12, "y2": 20, "width": 0.3},
            ],
            vias=[{"id": "v1", "net": "TRIG1", "x": 10, "y": 10, "drill": 0.3, "outer": 0.6, "startLayer": "top", "endLayer": "bottom"}],
        )
        c_na_usb = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [{
                "id": "C-USB-NA", "target": {"kind": "net", "ref": "USB_DP"},
                "applicability": {"active": False, "when": "power-only", "notApplicableReason": "power-only USB-C"},
                "unit": "ohm", "measurementMethod": "differential_impedance", "bounds": {"target": 90.0},
                "category": "datasheet_requirement", "severity": "hard",
                "source": {"origin": "datasheet", "title": "USB"}, "confirmationStatus": "confirmed",
            }],
        }
        r15 = build_routing_strategy(s15, constraints_or_path=c_na_usb)
        self.assertIn("RF_ANT", r15["lockedNets"])
        self.assertIn("DIFF_P", r15["lockedNets"])
        self.assertIn("TUNED_DATA0", r15["lockedNets"])
        self.assertFalse(any(m["net"] == "USB_DP" for m in r15["missingProtocolParams"]))
        self.assertTrue(any(tc["code"] == "HIGH_Z_NEAR_SWITCHING_OUTPUT" for tc in r15["topologyChecks"]))

        # Via outerMm mutation detected + autoroute_status="failed" & missingLayers rejected
        s15_shrunk_via = copy.deepcopy(s15)
        s15_shrunk_via["vias"][0]["outer"] = 0.35
        prot_via = verify_routing_protection(s15, s15_shrunk_via, r15)
        self.assertFalse(prot_via["protectedIntact"])
        prot_fail = verify_routing_protection(s15, s15, r15, autoroute_status="failed")
        self.assertFalse(prot_fail["ok"])
        self.assertTrue(prot_fail["manualReviewRequired"])
        s15_missing_ly = copy.deepcopy(s15)
        s15_missing_ly["extraction"] = {"missingCopperLayers": ["bottom"]}
        prot_miss = verify_routing_protection(s15, s15_missing_ly, r15, autoroute_status="completed")
        self.assertFalse(prot_miss["ok"])
        self.assertTrue(prot_miss["manualReviewRequired"])

        # --- #14: empty fills unverified, mutually floating islands+via, vertex-in-gap, 100%-unreferenced, sub-0.15mm split, anti-pad void, 2L CLK ref loss, open cap GND, invalid min_bridge ---
        s14_empty = _snap_base([_pad_c("U1", 5, 5, "SIG")], [])
        rp_empty = analyze_return_path(s14_empty)
        self.assertFalse(rp_empty["verified"])
        self.assertEqual(rp_empty["reason"], "NO_FILLED_COPPER_GEOMETRY")
        with self.assertRaises(ValueError):
            analyze_return_path(s14_empty, min_bridge_mm=0.0)

        s14_adv = _snap_base(
            [
                _pad_c("G_ANCH", 3, 3, "GND", layer="bottom"),
                _pad_c("A1", 5, 10, "CLK1", layer="top"), _pad_c("A2", 35, 10, "CLK1", layer="top"),
                _pad_c("B1", 5, 25, "CLK2", layer="top"), _pad_c("B2", 35, 25, "CLK2", layer="top"),
                _pad_c("C1P", 5, 5, "VCC", layer="top"), _pad_c("C1G", 6, 5, "GND", layer="top"),  # OPEN cap GND pad!
            ],
            [
                # Vertex-in-gap split at (20, 10) inside split x=18..22!
                {"id": "t_vg1", "net": "CLK1", "layer": "top", "x1": 5, "y1": 10, "x2": 20, "y2": 10, "width": 0.2},
                {"id": "t_vg2", "net": "CLK1", "layer": "top", "x1": 20, "y1": 10, "x2": 35, "y2": 10, "width": 0.2},
                # 100%-unreferenced trace at y=25 outside GND y=0..18!
                {"id": "t_unref", "net": "CLK2", "layer": "top", "x1": 5, "y1": 25, "x2": 35, "y2": 25, "width": 0.2},
            ],
            vias=[
                # Floating GND via joining two padless floating islands (0 pads!)
                {"id": "v_float_pair", "net": "GND", "x": 25, "y": 25, "drill": 0.3, "outer": 0.5, "startLayer": "top", "endLayer": "bottom"},
                # Signal CLK1 layer change on 2-layer board with only bottom GND -> loses adjacent reference on bottom!
                {"id": "v_clk_2l", "net": "CLK1", "x": 8, "y": 10, "drill": 0.3, "outer": 0.5, "startLayer": "top", "endLayer": "bottom"},
                # Unrelated GND via near open C1G (0.5 mm away, NOT routed to C1G!)
                {"id": "v_unrel", "net": "GND", "x": 6.5, "y": 5, "drill": 0.3, "outer": 0.5, "startLayer": "top", "endLayer": "bottom"},
            ],
            filled=[
                {"id": "f_left", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 0}, {"x": 18, "y": 0}, {"x": 18, "y": 18}, {"x": 0, "y": 18}]},
                {"id": "f_right", "net": "GND", "layer": "bottom", "polygon": [{"x": 22, "y": 0}, {"x": 38, "y": 0}, {"x": 38, "y": 18}, {"x": 22, "y": 18}]},
                # Two padless floating islands linked only by v_float_pair
                {"id": "f_fl_top", "net": "GND", "layer": "top", "polygon": [{"x": 22, "y": 22}, {"x": 28, "y": 22}, {"x": 28, "y": 28}, {"x": 22, "y": 28}]},
                {"id": "f_fl_bot", "net": "GND", "layer": "bottom", "polygon": [{"x": 22, "y": 22}, {"x": 28, "y": 22}, {"x": 28, "y": 28}, {"x": 22, "y": 28}]},
            ],
            pours=[{"id": "p1", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": []}],
        )
        # Anchor f_right with a real GND pad so both left & right are anchored
        s14_adv["components"].append(_pad_c("G_ANCH2", 30, 3, "GND", layer="bottom"))
        s14_adv["nets"]["GND"].append("G_ANCH2.1")
        rp_adv = analyze_return_path(s14_adv, decoupling_pairs=[{"capPowerPad": "C1P.1", "icPowerPad": "A1.1", "capGndPad": "C1G.1", "icGndPad": "G_ANCH.1"}])
        self.assertGreaterEqual(rp_adv["summary"]["floatingIslandCount"], 2)
        self.assertTrue(any(v["viaId"] == "v_float_pair" for v in rp_adv["unconnectedStitchingVias"]))
        self.assertTrue(any(r["net"] == "CLK1" and r.get("vertexInGap") for r in rp_adv["referenceInterruptions"]))
        self.assertTrue(any(r["net"] == "CLK2" and r.get("unreferencedFullSegment") for r in rp_adv["referenceInterruptions"]))
        self.assertTrue(any(lc["code"] == "MISSING_ADJACENT_REFERENCE_AT_LAYER_CHANGE" and lc["viaId"] == "v_clk_2l" for lc in rp_adv["layerChangeAudits"]))
        self.assertIsNone(rp_adv["decouplingLoops"][0]["groundPadToEffectiveGroundMm"])
        self.assertEqual(rp_adv["decouplingLoops"][0]["groundReturnKind"], "open_or_unrouted")

        # --- #16: 4-layer single via NOT false-positive parallel loop, per-layer stackup via height, strict NaN/bool/<=0, multi-net ok ---
        stack4 = {
            "layers": [
                {"id": "top", "type": "copper", "thicknessMm": 0.035},
                {"id": "core1", "type": "dielectric", "thicknessMm": 0.4},
                {"id": "in1", "type": "copper", "thicknessMm": 0.035},
                {"id": "core2", "type": "dielectric", "thicknessMm": 0.6},
                {"id": "in2", "type": "copper", "thicknessMm": 0.035},
                {"id": "core3", "type": "dielectric", "thicknessMm": 0.4},
                {"id": "bottom", "type": "copper", "thicknessMm": 0.035},
            ]
        }
        s16_4l = _snap_base(
            [_pad_c("SRC", 0, 10, "VBUS", layer="top"), _pad_c("LD1", 20, 10, "VBUS", layer="bottom")],
            [
                {"id": "t1", "net": "VBUS", "layer": "top", "x1": 0, "y1": 10, "x2": 10, "y2": 10, "width": 1.0},
                {"id": "t2", "net": "VBUS", "layer": "bottom", "x1": 10, "y1": 10, "x2": 20, "y2": 10, "width": 1.0},
            ],
            vias=[{"id": "v_p", "net": "VBUS", "x": 10, "y": 10, "drill": 0.3, "outer": 0.6, "startLayer": "top", "endLayer": "bottom", "layers": ["top", "in1", "in2", "bottom"]}],
            stackup=stack4,
        )
        r16_4l = analyze_power_pdn(s16_4l, [{"net": "VBUS", "sourcePad": "SRC.1", "loads": [{"pad": "LD1.1", "continuousAmp": 1.0}], "viaPlatingMm": 0.02}])
        self.assertTrue(r16_4l["ok"], r16_4l)
        self.assertEqual(r16_4l["nets"][0]["status"], "verified")
        self.assertIsNotNone(r16_4l["nets"][0]["vias"][0]["resistanceOhm"])
        # Multi-net with 1 failing net => overall ok=False
        r16_multi = analyze_power_pdn(
            s16_4l,
            [
                {"net": "VBUS", "sourcePad": "SRC.1", "loads": [{"pad": "LD1.1", "continuousAmp": 1.0}], "viaPlatingMm": 0.02},
                {"net": "MISSING", "sourcePad": "NO.1", "loads": [{"pad": "NO.2", "continuousAmp": 1.0}]},
            ],
        )
        self.assertFalse(r16_multi["ok"])
        with self.assertRaises(ValueError):
            analyze_power_pdn(s16_4l, [{"net": "VBUS", "sourcePad": "SRC.1", "loads": [{"pad": "LD1.1", "continuousAmp": True}]}])
        with self.assertRaises(ValueError):
            analyze_power_pdn(s16_4l, [{"net": "VBUS", "sourcePad": "SRC.1", "loads": [{"pad": "LD1.1", "continuousAmp": 1.0}], "copperThicknessByLayerMm": {"top": 0.0}}])

        # --- #17: simultaneous 2-net mutual short prevention, arc obstacle, acute angle <90 deg reject, stale pours stop, mid-segment T-tap preservation ---
        s17_short = _snap_base(
            [
                _pad_c("A1", 10, 10, "SIG1"), _pad_c("A2", 20, 10, "SIG1"),
                _pad_c("B1", 15, 5, "SIG2"), _pad_c("B2", 15, 15, "SIG2"),
            ],
            [
                {"id": "s1a", "net": "SIG1", "layer": "top", "x1": 10, "y1": 10, "x2": 15, "y2": 20, "width": 0.25},
                {"id": "s1b", "net": "SIG1", "layer": "top", "x1": 15, "y1": 20, "x2": 20, "y2": 10, "width": 0.25},
                {"id": "s2a", "net": "SIG2", "layer": "top", "x1": 15, "y1": 5, "x2": 25, "y2": 10, "width": 0.25},
                {"id": "s2b", "net": "SIG2", "layer": "top", "x1": 25, "y1": 10, "x2": 15, "y2": 15, "width": 0.25},
            ],
        )
        s17_short["netRoles"] = {"SIG1": "general_low_speed", "SIG2": "general_low_speed"}
        opt_short = apply_trace_optimizations(s17_short, authorized_copy=True)
        # At most ONE of the two crossing shortcuts can be accepted so zero dead short is created!
        self.assertLessEqual(opt_short["proposalCount"], 1)
        if opt_short["applied"]:
            self.assertTrue(opt_short["ok"])

        # Acute angle (< 90 deg) rejected!
        s17_acute = _snap_base(
            [_pad_c("P1", 2, 10, "SIG1"), _pad_c("P2", 18, 10, "SIG1"), _pad_c("P3", 2, 15, "SIG1")],
            [
                {"id": "t_in", "net": "SIG1", "layer": "top", "x1": 2, "y1": 10, "x2": 10, "y2": 10, "width": 0.25},
                {"id": "t_br", "net": "SIG1", "layer": "top", "x1": 10, "y1": 10, "x2": 18, "y2": 10, "width": 0.25},
                {"id": "t_up", "net": "SIG1", "layer": "top", "x1": 10, "y1": 10, "x2": 10, "y2": 15, "width": 0.25},
                {"id": "t_lf", "net": "SIG1", "layer": "top", "x1": 10, "y1": 15, "x2": 2, "y2": 15, "width": 0.25},
            ],
        )
        s17_acute["netRoles"] = {"SIG1": "general_low_speed"}
        pl_ac = plan_trace_optimizations(s17_acute)
        self.assertEqual(pl_ac["proposalCount"], 0)
        self.assertTrue(any(r["rejectionReason"] == "CREATES_ACUTE_ANGLE" for r in pl_ac["rejectedCandidates"]))

        # Stale pours block apply_trace_optimizations!
        s17_stale = copy.deepcopy(s17_short)
        s17_stale["pourBoundaries"] = [{"id": "p1", "net": "GND", "layer": "bottom", "state": "stale", "polygon": []}]
        r_stale_opt = apply_trace_optimizations(s17_stale, authorized_copy=True)
        self.assertFalse(r_stale_opt["applied"])
        self.assertEqual(r_stale_opt["reason"], "RETURN_PATH_UNVERIFIED_REBUILD_POURS_FIRST")

        # Mid-segment T-tap preserved in dry-run!
        s17_midtap = _snap_base(
            [_pad_c("P1", 5, 10, "SIG1"), _pad_c("P2", 25, 10, "SIG1"), _pad_c("P3", 12, 20, "SIG1")],
            [
                {"id": "m1", "net": "SIG1", "layer": "top", "x1": 5, "y1": 10, "x2": 20, "y2": 10, "width": 0.25},
                {"id": "m2", "net": "SIG1", "layer": "top", "x1": 20, "y1": 10, "x2": 25, "y2": 15, "width": 0.25},
                {"id": "m3", "net": "SIG1", "layer": "top", "x1": 25, "y1": 15, "x2": 25, "y2": 10, "width": 0.25},
                {"id": "tap", "net": "SIG1", "layer": "top", "x1": 12, "y1": 10, "x2": 12, "y2": 20, "width": 0.25},
            ],
        )
        s17_midtap["netRoles"] = {"SIG1": "general_low_speed"}
        pl_tap = plan_trace_optimizations(s17_midtap)
        # m1 has mid-segment tap at (12,10) so m1 MUST NOT be removed!
        self.assertTrue(all("m1" not in p["removeTrackIds"] for p in pl_tap["proposals"]))

    # ==================== Round 2 Adversarial Regressions (Wave A) ====================
    def test_round2_regressions_issue14_15_16_17(self) -> None:
        # 1) #17 B1: Multi-pass (Pass 1 via removal + Pass 2 collinear merge) leaves 0 duplicate intermediate tracks!
        s_vias = _snap_base(
            [_pad_c("A", 2, 10, "SIG_LOW"), _pad_c("B", 22, 10, "SIG_LOW")],
            [
                {"id": "t1", "net": "SIG_LOW", "layer": "top", "x1": 2, "y1": 10, "x2": 8, "y2": 10, "width": 0.25},
                {"id": "t_hop", "net": "SIG_LOW", "layer": "bottom", "x1": 8, "y1": 10, "x2": 16, "y2": 10, "width": 0.25},
                {"id": "t2", "net": "SIG_LOW", "layer": "top", "x1": 16, "y1": 10, "x2": 22, "y2": 10, "width": 0.25},
            ],
            vias=[
                {"id": "v1", "net": "SIG_LOW", "x": 8, "y": 10, "drill": 0.3, "outer": 0.5, "startLayer": "top", "endLayer": "bottom"},
                {"id": "v2", "net": "SIG_LOW", "x": 16, "y": 10, "drill": 0.3, "outer": 0.5, "startLayer": "top", "endLayer": "bottom"},
            ],
        )
        ap = apply_trace_optimizations(s_vias, authorized_copy=True)
        self.assertTrue(ap["applied"])
        self.assertEqual(len(ap["snapshot"]["tracks"]), 1)

        # 2) #17 B2: Per-track `locked: true` respected even when passed as a file Path (CLI)!
        s_lkt = _snap_base(
            [_pad_c("A", 2, 10, "SIG_LOW"), _pad_c("B", 22, 10, "SIG_LOW")],
            [
                {"id": "t1", "net": "SIG_LOW", "layer": "top", "x1": 2, "y1": 10, "x2": 12, "y2": 20, "width": 0.25, "locked": True},
                {"id": "t2", "net": "SIG_LOW", "layer": "top", "x1": 12, "y1": 20, "x2": 22, "y2": 10, "width": 0.25},
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            p_lkt = Path(td) / "lkt.json"
            p_lkt.write_text(json.dumps(s_lkt), encoding="utf-8")
            self.assertEqual(plan_trace_optimizations(p_lkt)["proposalCount"], 0)
            self.assertFalse(apply_trace_optimizations(p_lkt, authorized_copy=True)["applied"])

        # 3) #17 B3: NaN/negative min_clearance_mm & #15 NB3 NaN esd_stub_max_mm fail fast!
        with self.assertRaises(ValueError):
            apply_trace_optimizations(s_vias, authorized_copy=True, min_clearance_mm=float("nan"))
        with self.assertRaises(ValueError):
            plan_trace_optimizations(s_vias, min_clearance_mm=-0.1)
        with self.assertRaises(ValueError):
            build_routing_strategy(s_vias, esd_stub_max_mm=float("nan"))

        # 4) #14 B6: Edge-touching board slot with healthy 10 mm bridge MUST NOT emit false 0.125 mm narrow bridge!
        s_wide_slot = _snap_base(
            [_pad_c("G1", 5, 5, "GND", layer="bottom")],
            [],
            slots=[{"id": "sl1", "polygon": [{"x": 15.0, "y": 10.0}, {"x": 15.25, "y": 10.0}, {"x": 15.25, "y": 30.0}, {"x": 15.0, "y": 30.0}]}],
            filled=[{"id": "f1", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 30}, {"x": 0, "y": 30}]}],
            pours=[{"id": "p1", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": []}],
        )
        rp_ws = analyze_return_path(s_wide_slot, min_bridge_mm=1.0)
        self.assertEqual(len(rp_ws["narrowBridges"]), 0)

        # 5) #14 NB1: 4-layer board checks adjacent in1 GND split (not masked by non-adjacent solid in2!)
        stack4 = {
            "layers": [
                {"id": "top", "type": "copper", "thicknessMm": 0.035},
                {"id": "d1", "type": "dielectric", "thicknessMm": 0.2},
                {"id": "in1", "type": "copper", "thicknessMm": 0.035},
                {"id": "d2", "type": "dielectric", "thicknessMm": 0.8},
                {"id": "in2", "type": "copper", "thicknessMm": 0.035},
                {"id": "d3", "type": "dielectric", "thicknessMm": 0.2},
                {"id": "bottom", "type": "copper", "thicknessMm": 0.035},
            ]
        }
        s4_adj = _snap_base(
            [
                _pad_c("A", 5, 10, "CLK", layer="top"), _pad_c("B", 35, 10, "CLK", layer="top"),
                _pad_c("G1", 5, 5, "GND", layer="in1"), _pad_c("G2", 30, 5, "GND", layer="in1"), _pad_c("G3", 5, 5, "GND", layer="in2"),
            ],
            [{"id": "tclk", "net": "CLK", "layer": "top", "x1": 5, "y1": 10, "x2": 35, "y2": 10, "width": 0.2}],
            filled=[
                {"id": "f_in1_l", "net": "GND", "layer": "in1", "polygon": [{"x": 0, "y": 0}, {"x": 15, "y": 0}, {"x": 15, "y": 25}, {"x": 0, "y": 25}]},
                {"id": "f_in1_r", "net": "GND", "layer": "in1", "polygon": [{"x": 25, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 25}, {"x": 25, "y": 25}]},
                {"id": "f_in2_s", "net": "GND", "layer": "in2", "polygon": [{"x": 0, "y": 0}, {"x": 40, "y": 0}, {"x": 40, "y": 25}, {"x": 0, "y": 25}]},
            ],
            pours=[{"id": "p1", "net": "GND", "layer": "in1", "state": "rebuilt", "polygon": []}],
            stackup=stack4,
        )
        rp4 = analyze_return_path(s4_adj)
        self.assertGreaterEqual(rp4["summary"]["referenceInterruptionCount"], 1)
        self.assertEqual(rp4["referenceInterruptions"][0]["referenceLayer"], "in1")

        # 6) #14 R3-B1: Exact analytical scanline detects razor-thin 0.20mm edge bridge AND 0.40mm interior bridge at 100% positions!
        from pcb_eval.return_path import _polygon_min_bridge_width_mm
        poly40 = [{"xMm": 0.0, "yMm": 0.0}, {"xMm": 40.0, "yMm": 0.0}, {"xMm": 40.0, "yMm": 30.0}, {"xMm": 0.0, "yMm": 30.0}]
        se_02 = [{"xMm": 15.0, "yMm": 0.20}, {"xMm": 15.25, "yMm": 0.20}, {"xMm": 15.25, "yMm": 30.0}, {"xMm": 15.0, "yMm": 30.0}]
        b_edge = _polygon_min_bridge_width_mm(poly40, [se_02], min_bridge_mm=1.0)
        self.assertIsNotNone(b_edge)
        self.assertAlmostEqual(b_edge["widthMm"], 0.20, places=3)
        s_in1 = [{"xMm": 15.0, "yMm": 0.0}, {"xMm": 15.25, "yMm": 0.0}, {"xMm": 15.25, "yMm": 14.8}, {"xMm": 15.0, "yMm": 14.8}]
        s_in2 = [{"xMm": 15.0, "yMm": 15.2}, {"xMm": 15.25, "yMm": 15.2}, {"xMm": 15.25, "yMm": 30.0}, {"xMm": 15.0, "yMm": 30.0}]
        b_int = _polygon_min_bridge_width_mm(poly40, [s_in1, s_in2], min_bridge_mm=1.0)
        self.assertIsNotNone(b_int)
        self.assertAlmostEqual(b_int["widthMm"], 0.40, places=3)

        # 7) #17 R3-NB2: Track with `locked: true` and NO explicit `id` (synthesized `trk_1`) is still preserved!
        s_noid = _snap_base(
            [_pad_c("A", 2, 10, "SIG_LOW"), _pad_c("B", 22, 10, "SIG_LOW")],
            [
                {"net": "SIG_LOW", "layer": "top", "x1": 2, "y1": 10, "x2": 12, "y2": 20, "width": 0.25, "locked": True},
                {"net": "SIG_LOW", "layer": "top", "x1": 12, "y1": 20, "x2": 22, "y2": 10, "width": 0.25},
            ],
        )
        self.assertEqual(plan_trace_optimizations(s_noid)["proposalCount"], 0)


if __name__ == "__main__":
    unittest.main()
