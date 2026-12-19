#!/usr/bin/env python3
"""Issue #11 tests: Real copper path, detour ratio, T-junction, arc, cross-layer isolation & exceptions."""

import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
AUDIT_PY = SCRIPTS_DIR / "audit_artifacts.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from pcb_eval import analyze_traces


def _mini_snap(components, tracks, arcs=None, vias=None, slots=None, filled=None, stackup=None) -> dict:
    nets = {}
    for c in components:
        for p in c["pads"]:
            if p.get("net"):
                nets.setdefault(p["net"], []).append(f"{c['designator']}.{p['pad']}")
    return {
        "schemaVersion": "pcb-geometry-snapshot/1.0",
        "designId": "trace_unit",
        "unit": "mm",
        "origin": {"x": 0, "y": 0},
        "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 30, "y": 0}, {"x": 30, "y": 30}, {"x": 0, "y": 30}]},
        "slots": slots or [],
        "stackup": stackup,
        "keepouts": [],
        "mechanicalLocks": [],
        "components": components,
        "nets": nets,
        "tracks": tracks,
        "arcs": arcs or [],
        "vias": vias or [],
        "pourBoundaries": [{"id": "p1", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": []}] if filled else [],
        "filledCopper": filled or [],
    }


def _pad_comp(des: str, x: float, y: float, net: str, layer: str = "top", ptype: str = "smd") -> dict:
    return {
        "designator": des,
        "footprint": "TP",
        "layer": layer,
        "x": x,
        "y": y,
        "rotation": 0.0,
        "pads": [{"pad": "1", "net": net, "type": ptype, "layer": layer, "x": x, "y": y, "width": 0.6, "height": 0.6}],
    }


class TestTraceGraph(unittest.TestCase):
    def test_345_right_triangle_detour(self) -> None:
        # Straight distance = 5.0 mm; routed L-path = 3 + 4 = 7.0 mm => detour = 1.4x, 1 bend
        snap = _mini_snap(
            [_pad_comp("A", 0, 0, "SIG"), _pad_comp("B", 3, 4, "SIG")],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 0, "y1": 0, "x2": 3, "y2": 0, "width": 0.2},
                {"id": "t2", "net": "SIG", "layer": "top", "x1": 3, "y1": 0, "x2": 3, "y2": 4, "width": 0.2},
            ],
        )
        rep = analyze_traces(snap)
        self.assertTrue(rep["ok"])
        self.assertAlmostEqual(rep["nets"]["SIG"]["totalPlanarCopperMm"], 7.0, places=3)
        self.assertEqual(rep["nets"]["SIG"]["bendCount"], 1)
        pair = rep["pairs"][0]
        self.assertAlmostEqual(pair["straightLineMm"], 5.0, places=3)
        self.assertAlmostEqual(pair["shortestConnectedPathMm"], 7.0, places=3)
        self.assertAlmostEqual(pair["detourRatio"], 1.4, places=3)

    def test_t_shaped_shared_power_trunk_counted_once_and_exempt(self) -> None:
        # Shared VCC trunk (0,0)->(10,0) with T-branch at (5,0)->(5,5):
        # Total planar copper MUST be 10 + 5 = 15.0 mm (trunk counted ONCE!), branchCount = 1!
        snap = _mini_snap(
            [_pad_comp("J1", 0, 0, "VCC"), _pad_comp("U1", 10, 0, "VCC"), _pad_comp("U2", 5, 5, "VCC")],
            [
                {"id": "trunk", "net": "VCC", "layer": "top", "x1": 0, "y1": 0, "x2": 10, "y2": 0, "width": 0.5},
                {"id": "branch", "net": "VCC", "layer": "top", "x1": 5, "y1": 0, "x2": 5, "y2": 5, "width": 0.5},
            ],
        )
        rep = analyze_traces(snap, pairs=[("J1.1", "U2.1")], detour_threshold=1.2)
        self.assertTrue(rep["ok"])
        self.assertAlmostEqual(rep["nets"]["VCC"]["totalPlanarCopperMm"], 15.0, places=3)
        self.assertEqual(rep["nets"]["VCC"]["branchCount"], 1)
        pair = next(p for p in rep["pairs"] if p["from"] == "J1.1" and p["to"] == "U2.1")
        self.assertAlmostEqual(pair["shortestConnectedPathMm"], 10.0, places=3)
        self.assertAlmostEqual(pair["straightLineMm"], math.hypot(5, 5), places=3)
        self.assertIn("shared_power_trunk", pair["exceptions"])
        self.assertFalse(pair["flaggedDetour"])

    def test_arc_trace_length_r_delta_theta(self) -> None:
        # Quarter-circle arc of radius 4.0 mm from (4,0) to (0,4): length = pi/2 * 4 = 2*pi ~= 6.2832 mm
        snap = _mini_snap(
            [_pad_comp("A", 4, 0, "RF"), _pad_comp("B", 0, 4, "RF")],
            [],
            arcs=[{"id": "a1", "net": "RF", "layer": "top", "cx": 0, "cy": 0, "radius": 4.0, "startAngleDeg": 0.0, "endAngleDeg": 90.0, "width": 0.25}],
        )
        rep = analyze_traces(snap)
        self.assertTrue(rep["ok"])
        expected_arc = 4.0 * math.pi / 2.0
        self.assertAlmostEqual(rep["nets"]["RF"]["totalPlanarCopperMm"], expected_arc, places=3)
        self.assertAlmostEqual(rep["pairs"][0]["shortestConnectedPathMm"], expected_arc, places=3)

    def test_cross_layer_crossing_without_via_must_be_open(self) -> None:
        # Top track (0,5)->(10,5) crosses bottom track (5,0)->(5,10) at (5,5) with NO via!
        # MUST NOT connect!
        snap = _mini_snap(
            [_pad_comp("A", 0, 5, "SIG", layer="top"), _pad_comp("B", 5, 10, "SIG", layer="bottom")],
            [
                {"id": "t_top", "net": "SIG", "layer": "top", "x1": 0, "y1": 5, "x2": 10, "y2": 5, "width": 0.2},
                {"id": "t_bot", "net": "SIG", "layer": "bottom", "x1": 5, "y1": 0, "x2": 5, "y2": 10, "width": 0.2},
            ],
        )
        rep = analyze_traces(snap)
        self.assertFalse(rep["ok"])
        self.assertTrue(rep["nets"]["SIG"]["openNet"])
        self.assertEqual(rep["pairs"][0]["status"], "open_net")
        self.assertEqual(len(rep["nets"]["SIG"]["crossLayerCrossingsWithoutVia"]), 1)
        cross = rep["nets"]["SIG"]["crossLayerCrossingsWithoutVia"][0]
        self.assertEqual(cross["coordsMm"], {"xMm": 5.0, "yMm": 5.0})

        # Adding a via at (5,5) bridges top<->bottom cleanly!
        # Without stackup, verticalViaMm MUST be None (never guessed!)
        snap["vias"] = [{"id": "v1", "net": "SIG", "x": 5, "y": 5, "drill": 0.3, "outer": 0.45, "startLayer": "top", "endLayer": "bottom"}]
        rep_via = analyze_traces(snap)
        self.assertTrue(rep_via["ok"])
        self.assertAlmostEqual(rep_via["pairs"][0]["shortestConnectedPathMm"], 10.0, places=3)
        self.assertEqual(rep_via["pairs"][0]["pathViaCount"], 1)
        self.assertIsNone(rep_via["pairs"][0]["verticalViaMm"])

        # With verified stackup totalThicknessMm=1.6, verticalViaMm=1.6 AND planar length stays 10.0 (unmixed!)
        snap["stackup"] = {"copperLayerCount": 2, "totalThicknessMm": 1.6, "layers": []}
        rep_st = analyze_traces(snap)
        self.assertAlmostEqual(rep_st["pairs"][0]["shortestConnectedPathMm"], 10.0, places=3)
        self.assertAlmostEqual(rep_st["pairs"][0]["verticalViaMm"], 1.6, places=3)

    def test_slot_detour_exemption_open_net_zero_straight_and_plane_connected(self) -> None:
        # 1) Slot detour: straight line (0,5)->(10,5) blocked by slot x=[4..6], y=[2..8]; route goes around at y=10
        snap_slot = _mini_snap(
            [_pad_comp("A", 0, 5, "SIG"), _pad_comp("B", 10, 5, "SIG")],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 0, "y1": 5, "x2": 0, "y2": 10, "width": 0.2},
                {"id": "t2", "net": "SIG", "layer": "top", "x1": 0, "y1": 10, "x2": 10, "y2": 10, "width": 0.2},
                {"id": "t3", "net": "SIG", "layer": "top", "x1": 10, "y1": 10, "x2": 10, "y2": 5, "width": 0.2},
            ],
            slots=[{"id": "iso_slot", "polygon": [{"x": 4, "y": 2}, {"x": 6, "y": 2}, {"x": 6, "y": 8}, {"x": 4, "y": 8}]}],
        )
        rep_slot = analyze_traces(snap_slot, detour_threshold=1.5)
        self.assertTrue(rep_slot["ok"])
        p_slot = rep_slot["pairs"][0]
        self.assertAlmostEqual(p_slot["detourRatio"], 2.0, places=3)
        self.assertTrue(any("slot_or_keepout_detour:iso_slot" == e for e in p_slot["exceptions"]))
        self.assertFalse(p_slot["flaggedDetour"])

        # 2) Zero straight-line distance (top & bottom pads stacked at exact same XY (5,5) linked by via)
        snap_zero = _mini_snap(
            [_pad_comp("A", 5, 5, "CLK", layer="top"), _pad_comp("B", 5, 5, "CLK", layer="bottom")],
            [],
            vias=[{"id": "v1", "net": "CLK", "x": 5, "y": 5, "drill": 0.3, "outer": 0.45, "startLayer": "top", "endLayer": "bottom"}],
        )
        rep_z = analyze_traces(snap_zero)
        self.assertEqual(rep_z["pairs"][0]["status"], "zero_straight_distance")
        self.assertEqual(rep_z["pairs"][0]["reason"], "ZERO_STRAIGHT_DISTANCE")
        self.assertIsNone(rep_z["pairs"][0]["detourRatio"])

        # 3) Plane-connected without explicit single-track path
        snap_plane = _mini_snap(
            [_pad_comp("A", 2, 2, "GND", layer="bottom"), _pad_comp("B", 18, 12, "GND", layer="bottom")],
            [],
            filled=[{"id": "f1", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 0}, {"x": 20, "y": 0}, {"x": 20, "y": 20}, {"x": 0, "y": 20}]}],
        )
        rep_p = analyze_traces(snap_plane)
        self.assertTrue(rep_p["ok"])
        self.assertEqual(rep_p["nets"]["GND"]["status"], "plane_connected_no_exact_path")
        self.assertEqual(rep_p["pairs"][0]["reason"], "PLANE_CONNECTED_NO_EXACT_PATH")
        self.assertIsNone(rep_p["pairs"][0]["shortestConnectedPathMm"])

        # 4) Broken/open net reports localization (net, endpoints, layer, coords)
        snap_open = _mini_snap(
            [_pad_comp("A", 1, 1, "NET_X", layer="top"), _pad_comp("B", 10, 1, "NET_X", layer="top")],
            [{"id": "t1", "net": "NET_X", "layer": "top", "x1": 1, "y1": 1, "x2": 4, "y2": 1, "width": 0.2}],
        )
        rep_o = analyze_traces(snap_open)
        self.assertFalse(rep_o["ok"])
        oa = next(a for a in rep_o["anomalies"] if a["code"] == "OPEN_NET")
        self.assertEqual(oa["net"], "NET_X")
        self.assertEqual(oa["endpoints"], ["A.1", "B.1"])
        self.assertEqual(oa["layer"], "top")
        self.assertEqual(oa["coordsMm"], {"xMm": 10.0, "yMm": 1.0})

    def test_cli_trace_audit(self) -> None:
        snap = _mini_snap(
            [_pad_comp("A", 0, 0, "SIG"), _pad_comp("B", 3, 4, "SIG")],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 0, "y1": 0, "x2": 3, "y2": 0, "width": 0.2},
                {"id": "t2", "net": "SIG", "layer": "top", "x1": 3, "y1": 0, "x2": 3, "y2": 4, "width": 0.2},
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "snap.json"
            p.write_text(json.dumps(snap), encoding="utf-8")
            r = subprocess.run([sys.executable, str(AUDIT_PY), "trace-audit", str(p), "--text"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("detour=1.4x", r.stdout)

    def test_round1_regressions_pad_touch_ground_split_dedup_and_list_nets(self) -> None:
        # B5: Large pads with track touching interior MUST NOT teleport (<1.0x detour)!
        p_big_a = {
            "designator": "A", "footprint": "BIG", "layer": "top", "x": 0, "y": 5, "rotation": 0,
            "pads": [{"pad": "1", "net": "SIG", "type": "smd", "layer": "top", "x": 0, "y": 5, "width": 2.0, "height": 2.0}],
        }
        p_big_b = {
            "designator": "B", "footprint": "BIG", "layer": "top", "x": 10, "y": 5, "rotation": 0,
            "pads": [{"pad": "1", "net": "SIG", "type": "smd", "layer": "top", "x": 10, "y": 5, "width": 2.0, "height": 2.0}],
        }
        snap_big = _mini_snap(
            [p_big_a, p_big_b],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 0, "y1": 5, "x2": 0.8, "y2": 5, "width": 0.25},
                {"id": "t2", "net": "SIG", "layer": "top", "x1": 0.8, "y1": 5, "x2": 9.2, "y2": 5, "width": 0.25},
                {"id": "t3", "net": "SIG", "layer": "top", "x1": 9.2, "y1": 5, "x2": 10, "y2": 5, "width": 0.25},
            ],
        )
        rep_big = analyze_traces(snap_big)
        self.assertGreaterEqual(rep_big["pairs"][0]["detourRatio"], 1.0)
        self.assertAlmostEqual(rep_big["pairs"][0]["shortestConnectedPathMm"], 10.0, places=3)

        # B6.1: Two overlapping continuous GND fills MUST emit ZERO false-positive ground split crossings!
        snap_ovl = _mini_snap(
            [_pad_comp("A", 5, 10, "SIG"), _pad_comp("B", 25, 10, "SIG")],
            [{"id": "t1", "net": "SIG", "layer": "top", "x1": 5, "y1": 10, "x2": 25, "y2": 10, "width": 0.2}],
            filled=[
                {"id": "f1", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 0}, {"x": 18, "y": 0}, {"x": 18, "y": 20}, {"x": 0, "y": 20}]},
                {"id": "f2", "net": "GND", "layer": "bottom", "polygon": [{"x": 12, "y": 0}, {"x": 30, "y": 0}, {"x": 30, "y": 20}, {"x": 12, "y": 20}]},
            ],
        )
        rep_ovl = analyze_traces(snap_ovl)
        self.assertEqual(rep_ovl["summary"]["groundSplitCrossingCount"], 0)

        # B6.2: Splitting signal track with vertex INSIDE GND split MUST still be detected (zero evasion!)
        snap_evade = _mini_snap(
            [_pad_comp("A", 5, 10, "SIG"), _pad_comp("B", 25, 10, "SIG")],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 5, "y1": 10, "x2": 15, "y2": 10, "width": 0.2},
                {"id": "t2", "net": "SIG", "layer": "top", "x1": 15, "y1": 10, "x2": 25, "y2": 10, "width": 0.2},
            ],
            filled=[
                {"id": "f1", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 0}, {"x": 14, "y": 0}, {"x": 14, "y": 20}, {"x": 0, "y": 20}]},
                {"id": "f2", "net": "GND", "layer": "bottom", "polygon": [{"x": 16, "y": 0}, {"x": 30, "y": 0}, {"x": 30, "y": 20}, {"x": 16, "y": 20}]},
            ],
        )
        rep_ev = analyze_traces(snap_evade)
        self.assertGreaterEqual(rep_ev["summary"]["groundSplitCrossingCount"], 1)

        # B7.1 & B7.2: Sub-tolerance offset duplicate track deduplicates; opposing semicircles BOTH kept!
        snap_dedup = _mini_snap(
            [_pad_comp("A", 0, 0, "SIG"), _pad_comp("B", 10, 0, "SIG")],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 0, "y1": 0, "x2": 10, "y2": 0, "width": 0.2},
                {"id": "t2", "net": "SIG", "layer": "top", "x1": 0.005, "y1": 0, "x2": 10, "y2": 0, "width": 0.2},
            ],
        )
        self.assertAlmostEqual(analyze_traces(snap_dedup)["nets"]["SIG"]["totalPlanarCopperMm"], 10.0, delta=0.02)

        snap_semi = _mini_snap(
            [_pad_comp("A", 4, 0, "LOOP"), _pad_comp("B", -4, 0, "LOOP")],
            [],
            arcs=[
                {"id": "a_top", "net": "LOOP", "layer": "top", "cx": 0, "cy": 0, "radius": 4, "startAngleDeg": 0, "endAngleDeg": 180, "width": 0.2},
                {"id": "a_bot", "net": "LOOP", "layer": "top", "cx": 0, "cy": 0, "radius": 4, "startAngleDeg": 0, "endAngleDeg": -180, "width": 0.2},
            ],
        )
        self.assertAlmostEqual(analyze_traces(snap_semi)["nets"]["LOOP"]["totalPlanarCopperMm"], 2.0 * math.pi * 4.0, places=2)

        # B7.4: List-format nets does NOT falsely fail with CLEARED_NET_PIN_LIST
        snap_list_nets = _mini_snap(
            [_pad_comp("A", 0, 0, "VDD_3V3"), _pad_comp("B", 5, 0, "VDD_3V3")],
            [{"id": "t1", "net": "VDD_3V3", "layer": "top", "x1": 0, "y1": 0, "x2": 5, "y2": 0, "width": 0.3}],
        )
        snap_list_nets["nets"] = ["VDD_3V3"]
        rep_ln = analyze_traces(snap_list_nets)
        self.assertTrue(rep_ln["ok"], rep_ln["anomalies"])
        # NB2: VDD_3V3 recognized as power rail!
        self.assertTrue(rep_ln["nets"]["VDD_3V3"]["isPowerOrGround"])

    def test_round2_regressions_solid_gnd_edge_tail_pad_touch_bends_and_declared_empty_net(self) -> None:
        # B4: Multi-segment signal exiting solid continuous GND pour edge MUST NOT false-flag GROUND_SPLIT_CROSSING!
        snap_tail = _mini_snap(
            [_pad_comp("A", 10, 10, "SIG"), _pad_comp("B", 22, 12, "SIG")],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 10, "y1": 10, "x2": 15, "y2": 10, "width": 0.2},
                {"id": "t2", "net": "SIG", "layer": "top", "x1": 15, "y1": 10, "x2": 22, "y2": 10, "width": 0.2},
                {"id": "t3", "net": "SIG", "layer": "top", "x1": 22, "y1": 10, "x2": 22, "y2": 12, "width": 0.2},
            ],
            filled=[
                {"id": "f_solid", "net": "GND", "layer": "bottom", "polygon": [{"x": 0, "y": 0}, {"x": 20, "y": 0}, {"x": 20, "y": 20}, {"x": 0, "y": 20}]},
            ],
        )
        self.assertEqual(analyze_traces(snap_tail)["summary"]["groundSplitCrossingCount"], 0)

        # NB1: Bend inside a large pad MUST be counted in pathBendCount (real copper beats equal-length pad_touch!)
        p_big = {
            "designator": "A", "footprint": "BIG", "layer": "top", "x": 0, "y": 0, "rotation": 0,
            "pads": [{"pad": "1", "net": "SIG", "type": "smd", "layer": "top", "x": 0, "y": 0, "width": 2.0, "height": 2.0}],
        }
        snap_bend = _mini_snap(
            [p_big, _pad_comp("B", 0.5, 5, "SIG")],
            [
                {"id": "t1", "net": "SIG", "layer": "top", "x1": 0, "y1": 0, "x2": 0.5, "y2": 0, "width": 0.2},
                {"id": "t2", "net": "SIG", "layer": "top", "x1": 0.5, "y1": 0, "x2": 0.5, "y2": 5, "width": 0.2},
            ],
        )
        rep_b = analyze_traces(snap_bend)
        self.assertEqual(rep_b["pairs"][0]["pathBendCount"], 1)

        # B1: List-format nets declaring a net whose pads were cleared MUST trigger DECLARED_NET_NO_PADS!
        snap_clr = _mini_snap(
            [_pad_comp("A", 0, 0, ""), _pad_comp("B", 5, 0, "")],
            [],
        )
        snap_clr["nets"] = ["SIG_CLEARED"]
        rep_c = analyze_traces(snap_clr)
        self.assertFalse(rep_c["ok"])
        self.assertTrue(any(a["code"] == "DECLARED_NET_NO_PADS" for a in rep_c["anomalies"]))


if __name__ == "__main__":
    unittest.main()
