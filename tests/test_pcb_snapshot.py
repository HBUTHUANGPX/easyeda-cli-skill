#!/usr/bin/env python3
"""Issue #8 tests: PCB geometry snapshot normalization, completeness & legacy compatibility."""

import copy
import json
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

from pcb_eval import load_pcb_snapshot, validate_snapshot


def _base_2layer_mm() -> dict:
    return {
        "schemaVersion": "pcb-geometry-snapshot/1.0",
        "designId": "synth_2l",
        "source": {"clientVersion": "4.1.128", "exportedAt": "2026-01-01T10:00:00Z"},
        "unit": "mm",
        "origin": {"x": 0.0, "y": 0.0},
        "rotationConvention": "ccw_deg",
        "bottomMirrorConvention": "mirror_180",
        "centerMode": "component_origin",
        "boardOutline": {"polygon": [{"x": 0, "y": 0}, {"x": 20, "y": 0}, {"x": 20, "y": 15}, {"x": 0, "y": 15}]},
        "slots": [{"id": "slot_1", "polygon": [{"x": 8, "y": 4}, {"x": 12, "y": 4}, {"x": 12, "y": 6}, {"x": 8, "y": 6}]}],
        "stackup": {
            "copperLayerCount": 2,
            "totalThicknessMm": 1.6,
            "layers": [
                {"id": "top", "name": "TopLayer", "type": "copper", "thicknessMm": 0.035},
                {"id": "core", "name": "Core", "type": "dielectric", "thicknessMm": 1.53},
                {"id": "bottom", "name": "BottomLayer", "type": "copper", "thicknessMm": 0.035},
            ],
        },
        "keepouts": [],
        "mechanicalLocks": [{"designator": "J1", "layer": "top", "x": 2.0, "y": 7.5, "rotation": 0.0, "tolMm": 0.15}],
        "components": [
            {
                "designator": "J1",
                "footprint": "CONN_SHIELD",
                "layer": "top",
                "x": 2.0,
                "y": 7.5,
                "rotation": 0.0,
                "mountType": "smd",
                "bodyBBox": {"xmin": 0.5, "ymin": 5.0, "xmax": 3.5, "ymax": 10.0},
                # Same-number multiple pads ("GND" appears twice with distinct coordinates!)
                "pads": [
                    {"pad": "1", "net": "SIG1", "type": "smd", "layer": "top", "x": 3.0, "y": 7.5, "width": 0.8, "height": 0.8},
                    {"pad": "GND", "net": "GND", "type": "tht", "layer": "multi", "x": 1.5, "y": 5.5, "drill": 0.7},
                    {"pad": "GND", "net": "GND", "type": "tht", "layer": "multi", "x": 1.5, "y": 9.5, "drill": 0.7},
                ],
            },
            {
                "designator": "R1",
                "footprint": "R0603",
                "layer": "bottom",
                "x": 15.0,
                "y": 7.5,
                "rotation": 90.0,
                "mountType": "smd",
                "bodyBBox": {"xmin": 14.0, "ymin": 6.5, "xmax": 16.0, "ymax": 8.5},
                "pads": [
                    {"pad": "1", "net": "SIG1", "type": "smd", "layer": "bottom", "x": 15.0, "y": 6.5, "width": 0.8, "height": 0.8},
                    {"pad": "2", "net": "GND", "type": "smd", "layer": "bottom", "x": 15.0, "y": 8.5, "width": 0.8, "height": 0.8},
                ],
            },
        ],
        "nets": {"SIG1": ["J1.1", "R1.1"], "GND": ["J1.GND", "R1.2"]},
        "tracks": [
            {"id": "t1", "net": "SIG1", "layer": "top", "x1": 3.0, "y1": 7.5, "x2": 10.0, "y2": 7.5, "width": 0.25},
            {"id": "t2", "net": "SIG1", "layer": "bottom", "x1": 10.0, "y1": 7.5, "x2": 15.0, "y2": 6.5, "width": 0.25},
        ],
        "arcs": [],
        "vias": [{"id": "v1", "net": "SIG1", "x": 10.0, "y": 7.5, "drill": 0.3, "outer": 0.45, "startLayer": "top", "endLayer": "bottom"}],
        "pourBoundaries": [
            {"id": "p1", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": [{"x": 0.5, "y": 0.5}, {"x": 19.5, "y": 0.5}, {"x": 19.5, "y": 14.5}, {"x": 0.5, "y": 14.5}]}
        ],
        "filledCopper": [
            {"id": "f1", "pourId": "p1", "net": "GND", "layer": "bottom", "polygon": [{"x": 0.5, "y": 0.5}, {"x": 19.5, "y": 0.5}, {"x": 19.5, "y": 14.5}, {"x": 0.5, "y": 14.5}]}
        ],
        "extraction": {
            "missing": [],
            "extractedLayers": ["top", "bottom"],
            "expectedCounts": {"components": 2, "pads": 5, "tracks": 2, "arcs": 0, "vias": 1},
        },
    }


class TestPcbSnapshot(unittest.TestCase):
    def test_mil_vs_mm_nonzero_origin_and_order_independent_digest(self) -> None:
        mm_snap = _base_2layer_mm()
        norm_mm = load_pcb_snapshot(mm_snap)

        # Convert exact same geometry to mil with a non-zero origin (100 mil, 200 mil),
        # reverse list order, reverse track endpoints, and change exportedAt timestamp!
        k = 1.0 / 0.0254
        ox_mil, oy_mil = 100.0, 200.0

        def to_mil_x(x_mm: float) -> float:
            return round(x_mm * k + ox_mil, 6)

        def to_mil_y(y_mm: float) -> float:
            return round(y_mm * k + oy_mil, 6)

        mil_snap = copy.deepcopy(mm_snap)
        mil_snap["unit"] = "mil"
        mil_snap["origin"] = {"offsetX": ox_mil, "offsetY": oy_mil}
        mil_snap["source"]["exportedAt"] = "2099-05-05T05:05:05Z"
        mil_snap["boardOutline"]["polygon"] = [{"x": to_mil_x(p["x"]), "y": to_mil_y(p["y"])} for p in mm_snap["boardOutline"]["polygon"]]
        for sl in mil_snap["slots"]:
            sl["polygon"] = [{"x": to_mil_x(p["x"]), "y": to_mil_y(p["y"])} for p in sl["polygon"]]
        for lk in mil_snap["mechanicalLocks"]:
            lk["x"], lk["y"] = to_mil_x(lk["x"]), to_mil_y(lk["y"])
        for c in mil_snap["components"]:
            c["x"], c["y"] = to_mil_x(c["x"]), to_mil_y(c["y"])
            bb = c["bodyBBox"]
            c["bodyBBox"] = {
                "xmin": to_mil_x(bb["xmin"]), "ymin": to_mil_y(bb["ymin"]),
                "xmax": to_mil_x(bb["xmax"]), "ymax": to_mil_y(bb["ymax"]),
            }
            for p in c["pads"]:
                p["x"], p["y"] = to_mil_x(p["x"]), to_mil_y(p["y"])
                if "width" in p:
                    p["width"] = round(p["width"] * k, 6)
                if "height" in p:
                    p["height"] = round(p["height"] * k, 6)
                if "drill" in p:
                    p["drill"] = round(p["drill"] * k, 6)
            c["pads"].reverse()
        mil_snap["components"].reverse()
        for t in mil_snap["tracks"]:
            # Swap endpoints too!
            t["x1"], t["x2"] = to_mil_x(t["x2"]), to_mil_x(t["x1"])
            t["y1"], t["y2"] = to_mil_y(t["y2"]), to_mil_y(t["y1"])
            t["width"] = round(t["width"] * k, 6)
        mil_snap["tracks"].reverse()
        for v in mil_snap["vias"]:
            v["x"], v["y"] = to_mil_x(v["x"]), to_mil_y(v["y"])
            v["drill"], v["outer"] = round(v["drill"] * k, 6), round(v["outer"] * k, 6)
        for pr in mil_snap["pourBoundaries"]:
            pr["polygon"] = [{"x": to_mil_x(p["x"]), "y": to_mil_y(p["y"])} for p in pr["polygon"]]
        for fc in mil_snap["filledCopper"]:
            fc["polygon"] = [{"x": to_mil_x(p["x"]), "y": to_mil_y(p["y"])} for p in fc["polygon"]]

        norm_mil = load_pcb_snapshot(mil_snap)

        # Identical normalized coordinates, same-number duplicate pads preserved, and IDENTICAL contentDigest!
        self.assertEqual(norm_mm["contentDigest"], norm_mil["contentDigest"])
        j1 = next(c for c in norm_mil["components"] if c["designator"] == "J1")
        gnd_pads = [p for p in j1["pads"] if p["pad"] == "GND"]
        self.assertEqual(len(gnd_pads), 2)
        self.assertNotEqual(gnd_pads[0]["yMm"], gnd_pads[1]["yMm"])

        # Bottom mirror convention check (mirror_180 on 90 deg => (180 - 90) % 360 = 90; test 30 deg => 150)
        mm_rot = copy.deepcopy(mm_snap)
        mm_rot["components"][1]["rotation"] = 30.0
        norm_rot = load_pcb_snapshot(mm_rot)
        r1 = next(c for c in norm_rot["components"] if c["designator"] == "R1")
        self.assertEqual(r1["rotationDeg"], 30.0)
        self.assertEqual(r1["effectiveRotationDeg"], 150.0)

    def test_pagination_mismatch_stale_pour_and_missing_sections(self) -> None:
        # 1) Pagination missing page (expected 10 tracks, only got 2) MUST fail
        s_page = _base_2layer_mm()
        s_page["extraction"]["expectedCounts"]["tracks"] = 10
        rep = validate_snapshot(s_page)
        self.assertFalse(rep["ok"])
        self.assertTrue(any(f["code"] == "PAGINATION_COUNT_MISMATCH" for f in rep["fails"]))
        self.assertFalse(rep["completeness"]["supportsAnalysis"]["traceAudit"])

        # 2) Stale pour boundary vs filledCopper: copperFillAudit MUST be False
        s_stale = _base_2layer_mm()
        s_stale["pourBoundaries"][0]["state"] = "stale"
        rep_stale = validate_snapshot(s_stale, strict=True)
        self.assertFalse(rep_stale["ok"])
        self.assertFalse(rep_stale["completeness"]["supportsAnalysis"]["copperFillAudit"])
        self.assertTrue(any(f["code"] == "POUR_NOT_REBUILT" for f in rep_stale["fails"]))

        # 3) Missing copper layer MUST fail and block traceAudit + copperFillAudit
        s_miss_ly = _base_2layer_mm()
        s_miss_ly["extraction"]["extractedLayers"] = ["top"]
        rep_ly = validate_snapshot(s_miss_ly)
        self.assertFalse(rep_ly["ok"])
        self.assertIn("bottom", rep_ly["completeness"]["missingCopperLayers"])
        self.assertFalse(rep_ly["completeness"]["supportsAnalysis"]["traceAudit"])

        # 4) Explicit extraction.missing prevents empty array [] from masquerading as complete!
        s_unext = _base_2layer_mm()
        s_unext["tracks"] = []
        s_unext["extraction"]["missing"] = ["tracks"]
        del s_unext["extraction"]["expectedCounts"]["tracks"]
        rep_unext = validate_snapshot(s_unext, strict=True)
        self.assertIn("tracks", rep_unext["completeness"]["missingSections"])
        self.assertIsNone(rep_unext["snapshot"]["tracks"])
        self.assertFalse(rep_unext["completeness"]["supportsAnalysis"]["traceAudit"])

    def test_legacy_pcb_baseline_backward_compatibility_and_cli(self) -> None:
        legacy = {
            "unit": "mm",
            "origin": {"x": 0, "y": 0},
            "components": [
                {
                    "designator": "R1",
                    "footprint": "R0603",
                    "layer": "top",
                    "x": 10.0,
                    "y": 5.0,
                    "rotation": 0.0,
                    "mountType": "smd",
                    "pads": [
                        {"pad": "1", "net": "VCC", "type": "smd"},
                        {"pad": "2", "net": "GND", "type": "smd"},
                    ],
                }
            ],
        }
        rep = validate_snapshot(legacy)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["completeness"]["isLegacyBaseline"])
        self.assertTrue(rep["completeness"]["supportsAnalysis"]["pcbAudit"])
        self.assertFalse(rep["completeness"]["supportsAnalysis"]["traceAudit"])
        self.assertFalse(rep["completeness"]["supportsAnalysis"]["keepoutAudit"])
        self.assertFalse(rep["completeness"]["supportsAnalysis"]["verticalViaLength"])

        # Also verify legacy pcb-audit CLI accepts BOTH legacy AND v1.0 snapshots!
        with tempfile.TemporaryDirectory() as td:
            p_v1 = Path(td) / "snap_v1.json"
            p_v1.write_text(json.dumps(_base_2layer_mm()), encoding="utf-8")
            p_nl = Path(td) / "netlist.json"
            p_nl.write_text(
                json.dumps(
                    {
                        "components": {"J1": {"designator": "J1"}, "R1": {"designator": "R1"}},
                        "nets": {
                            "SIG1": [{"designator": "J1", "pin": "1"}, {"designator": "R1", "pin": "1"}],
                            "GND": [{"designator": "J1", "pin": "GND"}, {"designator": "R1", "pin": "2"}],
                        },
                    }
                ),
                encoding="utf-8",
            )
            r_sc = subprocess.run([sys.executable, str(AUDIT_PY), "snapshot-check", str(p_v1), "--strict"], capture_output=True, text=True)
            self.assertEqual(r_sc.returncode, 0, r_sc.stdout + r_sc.stderr)
            r_pa = subprocess.run([sys.executable, str(AUDIT_PY), "pcb-audit", "--pcb-ref", str(p_v1), "--netlist", str(p_nl)], capture_output=True, text=True)
            self.assertEqual(r_pa.returncode, 0, r_pa.stdout + r_pa.stderr)

    def test_round1_regressions_idempotent_reload_no_fabricated_dims_and_digest_invariance(self) -> None:
        # B8.1: Reloading a normalized snapshot with missingLayers preserves ok=False & contentDigest!
        s_miss = _base_2layer_mm()
        s_miss["extraction"]["extractedLayers"] = ["top"]
        r1 = validate_snapshot(s_miss)
        self.assertFalse(r1["ok"])
        r2 = validate_snapshot(r1["snapshot"])
        self.assertFalse(r2["ok"])
        self.assertEqual(r1["contentDigest"], r2["contentDigest"])
        self.assertEqual(r2["completeness"]["missingCopperLayers"], ["bottom"])

        # B8.2: Reloading normalized legacy baseline succeeds cleanly
        legacy = {
            "unit": "mm",
            "components": [{"designator": "R1", "layer": "top", "x": 1, "y": 2, "rotation": 0, "pads": [{"pad": "1", "net": "A"}]}],
        }
        leg_norm = load_pcb_snapshot(legacy)
        leg_reload = load_pcb_snapshot(leg_norm)
        self.assertEqual(leg_norm["contentDigest"], leg_reload["contentDigest"])

        # B8.3: Missing pourBoundaries MUST keep copperFillAudit=False
        s_nopour = _base_2layer_mm()
        del s_nopour["pourBoundaries"]
        r_np = validate_snapshot(s_nopour)
        self.assertFalse(r_np["completeness"]["supportsAnalysis"]["copperFillAudit"])

        # B8.4: Omitted track width / via drill MUST remain None (never fabricated!)
        s_nodim = _base_2layer_mm()
        del s_nodim["tracks"][0]["width"]
        del s_nodim["vias"][0]["drill"]
        del s_nodim["vias"][0]["outer"]
        n_nodim = load_pcb_snapshot(s_nodim)
        self.assertIsNone(n_nodim["tracks"][0]["widthMm"])
        self.assertIsNone(n_nodim["vias"][0]["drillMm"])
        self.assertIsNone(n_nodim["vias"][0]["outerMm"])

        # B8.5: expectedCounts.nets works cleanly
        s_ec = _base_2layer_mm()
        s_ec["extraction"]["expectedCounts"]["nets"] = 2
        self.assertTrue(validate_snapshot(s_ec)["ok"])

        # NB1: cw_deg 270 == ccw_deg 90, rotated/reversed polygon winding, and reversed arc sweep hash identically!
        s_a = _base_2layer_mm()
        s_a["arcs"] = [{"id": "a1", "net": "SIG1", "layer": "top", "cx": 5, "cy": 5, "radius": 2, "startAngleDeg": 0, "endAngleDeg": 90, "width": 0.2}]
        s_a["components"][0]["rotation"] = 90.0
        s_a["components"][1]["layer"] = "top"
        s_a["components"][1]["rotation"] = 90.0
        s_a["extraction"]["expectedCounts"]["arcs"] = 1

        s_b = copy.deepcopy(s_a)
        s_b["rotationConvention"] = "cw_deg"
        s_b["components"][0]["rotation"] = 270.0
        s_b["components"][1]["rotation"] = 270.0
        s_b["boardOutline"]["polygon"] = list(reversed(s_b["boardOutline"]["polygon"][2:] + s_b["boardOutline"]["polygon"][:2]))
        s_b["arcs"][0]["startAngleDeg"] = 90
        s_b["arcs"][0]["endAngleDeg"] = 0
        self.assertEqual(load_pcb_snapshot(s_a)["contentDigest"], load_pcb_snapshot(s_b)["contentDigest"])

        # NB1: Missing arcs section disables traceAudit
        s_noarc = _base_2layer_mm()
        del s_noarc["arcs"]
        del s_noarc["extraction"]["expectedCounts"]["arcs"]
        self.assertFalse(load_pcb_snapshot(s_noarc)["completeness"]["supportsAnalysis"]["traceAudit"])

    def test_round2_regressions_mil_reload_idempotency_nets_required_and_strict_ints(self) -> None:
        # B3: Reloading a mil snapshot with non-zero origin preserves exact contentDigest & originMm!
        s_mil = _base_2layer_mm()
        s_mil["unit"] = "mil"
        s_mil["origin"] = {"x": 100.0, "y": 200.0}
        s_mil["arcs"] = [{"id": "a1", "net": "SIG1", "layer": "top", "cx": 120.0, "cy": 220.0, "radius": 50.0, "startAngleDeg": 0.0, "endAngleDeg": 90.0, "width": 10.0}]
        s_mil["extraction"]["expectedCounts"]["arcs"] = 1
        n1 = load_pcb_snapshot(s_mil)
        n2 = load_pcb_snapshot(n1)
        self.assertEqual(n1["contentDigest"], n2["contentDigest"])
        self.assertEqual(n1["originMm"], n2["originMm"])
        self.assertAlmostEqual(n2["originMm"]["x"], 2.54, places=3)

        # B1: Missing 'nets' disables traceAudit!
        s_nonets = _base_2layer_mm()
        del s_nonets["nets"]
        self.assertFalse(load_pcb_snapshot(s_nonets)["completeness"]["supportsAnalysis"]["traceAudit"])

        # B2: Malformed drc dicts mark drcAudit=False!
        for bad_drc in ({}, {"errorCount": None}, {"errors": "5 shorts"}, {"errorCount": False}, {"errorCount": -1}, {"errorCount": 0, "shortCount": None}):
            sd = _base_2layer_mm()
            sd["drc"] = bad_drc
            self.assertFalse(load_pcb_snapshot(sd)["completeness"]["supportsAnalysis"]["drcAudit"], f"bad_drc={bad_drc}")

        # NB4: mechanicalLocks rotation canonicalized under cw_deg -> identical contentDigest!
        s_ccw = _base_2layer_mm()
        s_ccw["mechanicalLocks"][0]["rotation"] = 90.0
        s_ccw["components"][0]["rotation"] = 90.0
        s_ccw["components"][1]["layer"] = "top"
        s_ccw["components"][1]["rotation"] = 90.0
        s_cw = copy.deepcopy(s_ccw)
        s_cw["rotationConvention"] = "cw_deg"
        s_cw["mechanicalLocks"][0]["rotation"] = 270.0
        s_cw["components"][0]["rotation"] = 270.0
        s_cw["components"][1]["rotation"] = 270.0
        self.assertEqual(load_pcb_snapshot(s_ccw)["contentDigest"], load_pcb_snapshot(s_cw)["contentDigest"])

        # NB6: Reject bool & negative ints in stackup / expectedCounts
        s_bad_int = _base_2layer_mm()
        s_bad_int["extraction"]["expectedCounts"]["tracks"] = -2
        with self.assertRaises(ValueError):
            load_pcb_snapshot(s_bad_int)
        s_bool_ly = _base_2layer_mm()
        s_bool_ly["stackup"]["copperLayerCount"] = True
        with self.assertRaises(ValueError):
            load_pcb_snapshot(s_bool_ly)


if __name__ == "__main__":
    unittest.main()
