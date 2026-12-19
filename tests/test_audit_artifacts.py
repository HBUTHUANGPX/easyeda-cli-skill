#!/usr/bin/env python3
"""Offline unittest suite for scripts/audit_artifacts.py covering Issues #1, #2, #5, #6 and Round-1 audit fixes."""

from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
AUDIT_PATH = SKILL_ROOT / "scripts" / "audit_artifacts.py"

spec = importlib.util.spec_from_file_location("audit_artifacts", AUDIT_PATH)
assert spec and spec.loader
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def run_cli(*argv: str):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = audit.main(list(argv))
    return rc, buf.getvalue()


class TestAuditArtifacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    # -------------------------------------------------------------- Issue #1 -

    def test_issue1_pinInfoMap_reproducer_edge_cases_and_pinmap_guards(self):
        # Exact minimal reproducer from Issue #1
        repro = {
            "version": "2.0.0",
            "components": {
                "gge1": {"props": {"Designator": "R1"}, "pinInfoMap": {"1": {"number": "1", "net": "SIGNAL"}}}
            },
        }
        p_repro = self.root / "repro.json"
        p_repro.write_text(json.dumps(repro), encoding="utf-8")
        rc, out = run_cli("netlist", str(p_repro))
        self.assertEqual(rc, 1)
        d = json.loads(out)
        self.assertEqual((d["componentCount"], d["netCount"], d["parsedPinCount"], d["connectedPinCount"]), (1, 1, 1, 1))
        self.assertIn("SINGLE_PIN_NAMED_NET", [f["code"] for f in d["fails"]])

        # Empty pinInfoMap: {} must fall back to non-empty `pins`, AND integer pin 0 + non-numeric A1/B12/EPAD work!
        pos = {
            "version": "2.0.0",
            "components": {
                "u1": {
                    "props": {"Designator": "U1"},
                    "pinInfoMap": {
                        "0": {"number": 0, "name": "GND0", "net": "GND"},
                        "A1": {"number": "A1", "name": "VDD", "net": "3V3"},
                        "B12": {"number": "B12", "name": "SDA", "net": "I2C_SDA"},
                        "EPAD": {"number": "EPAD", "name": "GND", "net": "GND"},
                        "C3": {"number": "C3", "name": "NC_PIN", "net": ""},
                        "C4": {"number": "C4", "name": "UNUSED", "net": "NC"},
                    },
                },
                "r1": {
                    "props": {"Designator": "R1"},
                    "pinInfoMap": {},
                    "pins": {"1": "3V3", "2": "I2C_SDA"},
                },
                "c1": {
                    "props": {"Designator": "C1"},
                    "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}},
                },
            },
        }
        p_pos = self.root / "pos_mixed.json"
        p_pos.write_text(json.dumps(pos), encoding="utf-8")
        rc_p, out_p = run_cli("netlist", str(p_pos))
        self.assertEqual(rc_p, 0, out_p)
        dp = json.loads(out_p)
        self.assertEqual((dp["componentCount"], dp["netCount"], dp["parsedPinCount"], dp["connectedPinCount"], dp["unconnectedPinCount"]), (3, 3, 10, 8, 2))

        # Shared parser pinmap verification (pin 0, A1, B12, EPAD)
        rc_pm, out_pm = run_cli("pinmap", str(p_pos), "--mcu", "U1", "--format", "json")
        self.assertEqual(rc_pm, 0)
        dpm = json.loads(out_pm)
        self.assertEqual(dpm["pinCount"], 4)
        pin_map = {item["pin"]: (item["pinName"], item["net"]) for item in dpm["pins"]}
        self.assertEqual(pin_map["0"], ("GND0", "GND"))
        self.assertEqual(pin_map["A1"], ("VDD", "3V3"))
        self.assertEqual(pin_map["B12"], ("SDA", "I2C_SDA"))

        # Round-1 [B-6]: pinmap MUST reject partial parse failures instead of truncating silently
        p_bad_pm = self.root / "bad_pm.json"
        p_bad_pm.write_text(json.dumps({"components": {"u1": {"props": {"Designator": "U1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": 12345}}}}), encoding="utf-8")
        out_hdr = self.root / "should_not_exist.h"
        rc_bpm, out_bpm = run_cli("pinmap", str(p_bad_pm), "--mcu", "U1", "--out", str(out_hdr))
        self.assertEqual(rc_bpm, 1)
        self.assertFalse(out_hdr.exists())
        self.assertFalse(json.loads(out_bpm)["ok"])

        # Round-1 [B-7]: canonical empty net arrays & completely empty netlists MUST NOT silently PASS
        for name, obj in [
            ("empty_net_arr.json", {"components": [{"designator": "R1"}], "nets": {"3V3": []}}),
            ("empty_comps.json", {"components": {}}),
            ("empty_canon.json", {"components": [], "nets": {}}),
        ]:
            fp = self.root / name
            fp.write_text(json.dumps(obj), encoding="utf-8")
            rc_e, _ = run_cli("netlist", str(fp))
            self.assertEqual(rc_e, 1, f"{name} should fail")

        # Round-1 [B-8]: non-scalar net, unrecognized pin dict, JSON array root, and malformed Protel2 MUST fail
        p_ns = self.root / "non_scalar.json"
        p_ns.write_text(json.dumps({"components": {"r1": {"props": {"Designator": "R1"}, "pinInfoMap": {"1": {"number": "1", "net": {"name": "3V3"}}, "2": {"foo": "bar"}}}}}), encoding="utf-8")
        rc_ns, out_ns = run_cli("netlist", str(p_ns))
        self.assertEqual(rc_ns, 1)
        self.assertIn("PARTIAL_PARSE_FAILURE", [f["code"] for f in json.loads(out_ns)["fails"]])

        p_arr = self.root / "arr.json"
        p_arr.write_text('[\n  {"a": 1}\n]\n', encoding="utf-8")
        rc_arr, _ = run_cli("netlist", str(p_arr))
        self.assertEqual(rc_arr, 2)

        p_bad_pr = self.root / "bad.net"
        p_bad_pr.write_text("[\nR1\nR0402\n]\n(\n3V3\nR1-\n-1\n", encoding="utf-8")
        rc_bpr, out_bpr = run_cli("netlist", str(p_bad_pr))
        self.assertEqual(rc_bpr, 1)
        self.assertIn("PARTIAL_PARSE_FAILURE", [f["code"] for f in json.loads(out_bpr)["fails"]])

        # Component missing BOTH pinInfoMap and pins -> PARTIAL_PARSE_FAILURE (restored regression test)
        p_missing_pins = self.root / "missing_pins.json"
        p_missing_pins.write_text(json.dumps({
            "version": "2.0.0",
            "components": {
                "r1": {"props": {"Designator": "R1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}}},
                "r2": {"props": {"Designator": "R2"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}}},
                "bad": {"props": {"Designator": "U99"}},
            },
        }), encoding="utf-8")
        rc_mp, out_mp = run_cli("netlist", str(p_missing_pins))
        self.assertEqual(rc_mp, 1)
        self.assertIn("PARTIAL_PARSE_FAILURE", [f["code"] for f in json.loads(out_mp)["fails"]])

        # Round-2 [B-3]: active parts NTC1 / HDR1 / HALL1 MUST NOT be skipped by mechanical regex!
        p_active_h = self.root / "active_h.json"
        p_active_h.write_text(json.dumps({
            "version": "2.0.0",
            "components": {
                "c1": {"props": {"Designator": "NTC1"}, "pinInfoMap": {"1": {"number": "1", "net": "TEMP_ORPHAN"}}},
                "c2": {"props": {"Designator": "HALL1"}, "pinInfoMap": {"1": {"number": "1", "net": "HALL_ORPHAN"}}},
                "c3": {"props": {"Designator": "TP1"}, "pinInfoMap": {"1": {"number": "1", "net": "TP_SINGLE"}}},
            },
        }), encoding="utf-8")
        rc_ah, out_ah = run_cli("netlist", str(p_active_h))
        self.assertEqual(rc_ah, 1)
        ah_nets = sorted(f["net"] for f in json.loads(out_ah)["fails"] if f["code"] == "SINGLE_PIN_NAMED_NET")
        self.assertEqual(ah_nets, ["HALL_ORPHAN", "TEMP_ORPHAN"])  # TP1 exempted, NTC1 & HALL1 caught!

        # Pure mechanical exemption works ONLY when explicitly requested
        mech = {"version": "2.0.0", "components": {"h1": {"props": {"Designator": "H1"}, "pinInfoMap": {"1": {"number": "1", "net": ""}}}}}
        p_mech = self.root / "mech.json"
        p_mech.write_text(json.dumps(mech), encoding="utf-8")
        self.assertEqual(run_cli("netlist", str(p_mech))[0], 1)
        rc_m1, out_m1 = run_cli("netlist", str(p_mech), "--allow-mechanical-only")
        self.assertEqual(rc_m1, 0, out_m1)
        self.assertTrue(json.loads(out_m1)["exemptedMechanicalOnly"])

    def test_netlist_all_three_formats_and_bus_exclusion(self):
        ee = {
            "components": {
                "c1": {
                    "props": {"Designator": "U1"},
                    "pins": {
                        "1": {"net": "GPIO0", "name": "PA0"}, "2": {"net": "GPIO1", "name": "PA1"},
                        "3": {"net": "USB_DP", "name": "PA11"}, "4": {"net": "USB_DM", "name": "PA12"},
                        "5": {"net": "I2C_SDA", "name": "PB7"}, "6": {"net": "I2C_SCL", "name": "PB6"},
                        "7": {"net": "ORPHAN_SIG", "name": "PC13"},
                    },
                },
                "c2": {"props": {"Designator": "U2"}, "pins": {"1": "GPIO0", "2": "GPIO1", "3": "USB_DP", "4": "USB_DM", "5": "IIC_SDA", "6": "I2C_SCL"}},
                "c3": {"props": {"Designator": "R1"}, "pins": {"1": "I2C_SDA", "2": "IIC_SDA"}},
            }
        }
        p_ee = self.root / "ee.json"
        p_ee.write_text(json.dumps(ee), encoding="utf-8")
        rc, out = run_cli("netlist", str(p_ee))
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual([f["net"] for f in data["fails"] if f["code"] == "SINGLE_PIN_NAMED_NET"], ["ORPHAN_SIG"])
        typo_pairs = [tuple(sorted(w["nets"])) for w in data["warnings"] if w["code"] == "POSSIBLE_NET_TYPO"]
        self.assertIn(("I2C_SDA", "IIC_SDA"), typo_pairs)
        for pair in typo_pairs:
            self.assertNotIn(pair, [("GPIO0", "GPIO1"), ("USB_DM", "USB_DP"), ("I2C_SCL", "I2C_SDA")])

        # Positive Protel2 .net format (restored regression test)
        protel = "\n".join(["[", "R1", "R0402", "10k", "]", "[", "C1", "C0402", "100nF", "]", "(", "3V3", "R1-1", "C1-1", ")", "(", "GND", "R1-2", "C1-2", ")"])
        p_pr = self.root / "board.net"
        p_pr.write_text(protel, encoding="utf-8")
        rc2, out2 = run_cli("netlist", str(p_pr))
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(out2)["format"], "protel2")

        # Positive canonical-json format (restored regression test)
        canon = {"components": [{"designator": "U1"}], "nets": {"3V3": [{"designator": "U1", "pin": "1", "pinName": "VDD"}, {"designator": "C1", "pin": "1"}]}}
        p_cn = self.root / "canon.json"
        p_cn.write_text(json.dumps(canon), encoding="utf-8")
        rc3, out3 = run_cli("netlist", str(p_cn))
        self.assertEqual(rc3, 0)
        self.assertEqual(json.loads(out3)["format"], "canonical-json")

        # pinmap --format c --out board_pins.h export (restored regression test)
        hdr_out = self.root / "board_pins.h"
        rc_h, _ = run_cli("pinmap", str(p_cn), "--mcu", "U1", "--format", "c", "--out", str(hdr_out))
        self.assertEqual(rc_h, 0)
        self.assertIn("#define PIN_U1_3V3", hdr_out.read_text(encoding="utf-8"))

    # -------------------------------------------------------------- Issue #2 -

    def test_issue2_bom_cpl_strict_numeric_headers_and_bounds(self):
        # Round-1 [B-9] & [NB-8]: header unit parsing must not mis-scale millimeter / "in mm" / underscores!
        self.assertAlmostEqual(audit.parse_length_mm("10", "Mid X (millimeter)"), 10.0, places=4)
        self.assertAlmostEqual(audit.parse_length_mm("10", "X Position in mm"), 10.0, places=4)
        self.assertAlmostEqual(audit.parse_length_mm("1", "Mid X_in"), 25.4, places=4)
        self.assertAlmostEqual(audit.parse_length_mm("100", "Mid X(mil)"), 2.54, places=4)
        self.assertIsNone(audit.parse_length_mm("1_000", "Mid X(mm)"))
        self.assertIsNone(audit.parse_rotation_deg("1_80"))

        bom_p = self.root / "b.csv"
        bom_p.write_text('Designator,Footprint,Quantity,Supplier Part,Comment\nD1,LED0805,1,C72037,"Red LED,\n0805"\n', encoding="utf-8")

        cases = [
            ("35,6,0", 0, []),
            ("99,6,0", 1, ["CPL_OUT_OF_BOUNDS"]),
            ("invalid,6,0", 1, ["INVALID_CPL_VALUE"]),
            ("35,6,invalid", 1, ["INVALID_CPL_VALUE"]),
            ("invalid,99,0", 1, ["INVALID_CPL_VALUE", "CPL_OUT_OF_BOUNDS"]),
            ("NaN,6,0", 1, ["INVALID_CPL_VALUE"]),
            ("35,Inf,0", 1, ["INVALID_CPL_VALUE"]),
            ("35,6,-Inf", 1, ["INVALID_CPL_VALUE"]),
            ("35,6,", 1, ["INVALID_CPL_VALUE"]),
            ("1.0in,500mil,-90", 0, []),
        ]
        for row_spec, exp_rc, exp_codes in cases:
            cpl_p = self.root / "c.csv"
            cpl_p.write_text(f"Designator,X (mm),Y (mm),Rotation,Layer\nD1,{row_spec},T\n", encoding="utf-8")
            rc, out = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_p), "--board-bbox", "0,0,42,28")
            self.assertEqual(rc, exp_rc, f"Case {row_spec} failed: {out}")
            d = json.loads(out)
            self.assertEqual(d["orientationVerification"], "unverified_no_pcb_baseline")
            got_codes = [f["code"] for f in d["fails"] if isinstance(f, dict)]
            for ec in exp_codes:
                self.assertIn(ec, got_codes)
            if row_spec == "invalid,99,0":
                inv = [f for f in d["fails"] if f["code"] == "INVALID_CPL_VALUE"][0]
                self.assertEqual((inv["row"], inv["designator"], inv["column"], inv["rawValue"]), (2, "D1", "X (mm)", "invalid"))

        # Round-1 [B-10]: unparseable --gerber outline fails; inverted/NaN --board-bbox rejected; missing BOM Supplier Part flagged
        bad_g_dir = self.root / "bad_gerber"
        bad_g_dir.mkdir()
        (bad_g_dir / "board.GTL").write_text("G04 x*", encoding="utf-8")
        cpl_ok = self.root / "c_ok.csv"
        cpl_ok.write_text("Designator,Mid X,Mid Y,Rotation,Layer\nD1,10,10,0,T\n", encoding="utf-8")
        rc_bg, out_bg = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_ok), "--gerber", str(bad_g_dir))
        self.assertEqual(rc_bg, 1)
        self.assertIn("GERBER_OUTLINE_UNPARSEABLE", [f["code"] for f in json.loads(out_bg)["fails"]])

        self.assertEqual(run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_ok), "--board-bbox", "42,28,0,0")[0], 2)
        self.assertEqual(run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_ok), "--board-bbox", "0,0,NaN,28")[0], 2)

        bom_no_lcsc = self.root / "bom_no_lcsc.csv"
        bom_no_lcsc.write_text("Designator,Footprint,是否贴片\nD1,LED0805,否\n", encoding="utf-8")
        rc_nl, out_nl = run_cli("bom-cpl", "--bom", str(bom_no_lcsc), "--cpl", str(cpl_ok))
        self.assertEqual(rc_nl, 1)
        dnl = json.loads(out_nl)
        self.assertFalse(dnl["bomFormatValidationPassed"])
        self.assertIn("D1", dnl["dnpOrMechanicalExcluded"])

        # Restored test: missing required Rotation column in CPL fails explicitly
        cpl_no_rot = self.root / "c_no_rot.csv"
        cpl_no_rot.write_text("Designator,Mid X,Mid Y,Layer\nD1,10,10,T\n", encoding="utf-8")
        rc_nr, out_nr = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_no_rot))
        self.assertEqual(rc_nr, 1)
        self.assertIn("MISSING_REQUIRED_COLUMN", [f["code"] for f in json.loads(out_nr)["fails"]])

        # Round-2 [B-6]: Do_Not_Populate column must NOT invert Yes/No!
        bom_dnp_us = self.root / "bom_dnp_us.csv"
        bom_dnp_us.write_text(
            "Designator,Footprint,Supplier Part,Do_Not_Populate\n"
            "D1,LED0805,C72037,No\n"
            "R99,R0603,,Yes\n",
            encoding="utf-8",
        )
        rc_du, out_du = run_cli("bom-cpl", "--bom", str(bom_dnp_us), "--cpl", str(cpl_ok))
        self.assertEqual(rc_du, 0, out_du)
        ddu = json.loads(out_du)
        self.assertEqual(ddu["activeBomCount"], 1)
        self.assertEqual(ddu["dnpOrMechanicalExcluded"], ["R99"])

    def test_bom_cpl_utf16le_tsv_and_pcb_ref_tht_exemption(self):
        # Round-1 [B-13] & [NB-4]: bom-cpl --pcb-ref must NOT fail MISSING_IN_CPL on PCB-declared THT or DNP parts!
        bom_txt = (
            "位号\t数量\t值\t封装\t立创商城编号\n"
            "R1,R2\t2\t10k\tR0402\tC25744\n"
            "J1\t1\tHDR1x2\tHDR_THT\tC124375\n"
            "R99\t1\tDNP\tR0402\t\n"
        )
        cpl_txt = (
            "位号\t中心X(mil)\t中心Y(mil)\t图层\t旋转\n"
            "R1\t1000\t1000\t顶层\t180\n"
            "R2\t1500\t1000\tTop\t-90\n"
        )
        bom_p, cpl_p = self.root / "BOM.csv", self.root / "CPL.csv"
        bom_p.write_bytes(bom_txt.encode("utf-16"))
        cpl_p.write_bytes(cpl_txt.encode("utf-16"))

        pcb_ref = {
            "unit": "mil",
            "origin": {"offsetX": 0.0, "offsetY": 0.0},
            "centerMode": "mid",
            "bottomMirrorConvention": "none",
            "components": [
                {"designator": "R1", "footprint": "R_0603_1608Metric", "layer": "top", "x": 1000, "y": 1000, "rotation": 0, "mountType": "smd"},
                {"designator": "R2", "footprint": "C0805_L2.0-W1.3-H1.1", "layer": "top", "x": 1500, "y": 1000, "rotation": 270, "mountType": "smd"},
                {"designator": "J1", "footprint": "HDR_THT", "layer": "top", "x": 200, "y": 200, "rotation": 0, "mountType": "tht"},
                # Round-2 [B-2]: BOM-declared DNP part R99 still has SMD pads on PCB -> MUST NOT falsely fail PCB_CPL_MISMATCH!
                {"designator": "R99", "footprint": "R0402", "layer": "top", "x": 500, "y": 500, "rotation": 0, "mountType": "smd"},
            ],
        }
        p_pcb = self.root / "pcb_mil.json"
        p_pcb.write_text(json.dumps(pcb_ref), encoding="utf-8")

        rc, out = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_p), "--pcb-ref", str(p_pcb), "--allow-symmetric-180")
        self.assertEqual(rc, 0, out)
        d = json.loads(out)
        self.assertEqual(d["orientationVerification"], "verified_against_pcb_baseline")
        self.assertIn("J1", d["skippedPcbThtOrDnp"])

        # Round-1 [B-14]: invalid CPL rotation MUST NOT report orientationVerification == verified_against_pcb_baseline!
        cpl_bad_rot = self.root / "cpl_bad_rot.csv"
        cpl_bad_rot.write_text("Designator,Mid X(mil),Mid Y(mil),Layer,Rotation\nR1,1000,1000,T,invalid\nR2,1500,1000,T,270\n", encoding="utf-8")
        rc_br, out_br = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_bad_rot), "--pcb-ref", str(p_pcb))
        self.assertEqual(rc_br, 1)
        self.assertEqual(json.loads(out_br)["orientationVerification"], "failed_cpl_format")

    # -------------------------------------------------------------- Issue #6 -

    def test_issue6_pcb_audit_pad_nets_orientation_offsets_and_strict_validation(self):
        sch_nl = {
            "version": "2.0.0",
            "components": {
                "d1": {"props": {"Designator": "D1"}, "pinInfoMap": {"1": {"number": "1", "net": "LED_A"}, "2": {"number": "2", "net": "GND"}}},
                "q1": {"props": {"Designator": "Q1"}, "pinInfoMap": {"1": {"number": "1", "net": "GATE"}, "2": {"number": "2", "net": "GND"}, "3": {"number": "3", "net": "LED_A"}}},
                "r1": {"props": {"Designator": "R1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GATE"}}},
                "c1": {"props": {"Designator": "C1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}}},
                "j1": {"props": {"Designator": "J1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}}},
                "u1": {"props": {"Designator": "U1"}, "pinInfoMap": {"0": {"number": 0, "net": "GND"}, "1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}, "3": {"number": "3", "net": ""}}},
            },
        }
        p_nl = self.root / "sch.json"
        p_nl.write_text(json.dumps(sch_nl), encoding="utf-8")

        # Non-zero origin (10, 5) mm + negate bottom mirror + offset config for U1 (+90 deg)
        pcb_base = {
            "unit": "mm",
            "origin": {"x": 10.0, "y": 5.0},
            "centerMode": "pad_bbox_center",
            "bottomMirrorConvention": "negate",
            "components": [
                {"designator": "D1", "footprint": "LED0805", "layer": "top", "x": 20.0, "y": 15.0, "rotation": 0.0, "mountType": "smd", "polaritySensitive": True,
                 "pads": [{"pad": "1", "net": "LED_A"}, {"pad": "2", "net": "GND"}]},
                {"designator": "Q1", "footprint": "SOT-23", "layer": "top", "x": 30.0, "y": 15.0, "rotation": 270.0, "mountType": "smd",
                 "pads": [{"pad": "1", "net": "GATE"}, {"pad": "2", "net": "GND"}, {"pad": "3", "net": "LED_A"}]},
                {"designator": "R1", "footprint": "R0603", "layer": "top", "x": 25.0, "y": 20.0, "rotation": 0.0, "mountType": "smd",
                 "pads": [{"pad": "1", "net": "3V3"}, {"pad": "2", "net": "GATE"}]},
                # Bottom cap rot=30 -> negate => 330 deg
                {"designator": "C1", "footprint": "C0603", "layer": "bottom", "x": 28.0, "y": 17.0, "rotation": 30.0, "mountType": "smd",
                 "pads": [{"pad": "1", "net": "3V3"}, {"pad": "2", "net": "GND"}]},
                {"designator": "J1", "footprint": "HDR_1x2_THT", "layer": "top", "x": 15.0, "y": 10.0, "rotation": 0.0, "mountType": "tht",
                 "pads": [{"pad": "1", "net": "3V3", "type": "tht"}, {"pad": "2", "net": "GND", "type": "tht"}]},
                {"designator": "U1", "footprint": "MIXED_QFN", "layer": "top", "x": 40.0, "y": 17.0, "rotation": 0.0, "mountType": "mixed",
                 "pads": [
                     {"number": 0, "net": "GND", "type": "smd"},
                     {"pad": "1", "net": "3V3", "type": "smd"},
                     {"pad": "2", "net": "GND", "type": "smd"},
                     {"pad": "2", "net": "GND", "type": "smd"},
                     {"pad": "3", "net": "", "type": "smd"},
                     {"pad": "SH", "net": "", "type": "npth"},
                 ]},
            ],
        }
        p_pcb = self.root / "pcb.json"
        p_pcb.write_text(json.dumps(pcb_base), encoding="utf-8")
        p_off = self.root / "offsets.json"
        p_off.write_text(json.dumps({"byFootprint": {"MIXED_QFN": 90}}), encoding="utf-8")

        cpl_ok = self.root / "cpl_ok.csv"
        cpl_ok.write_text(
            "Designator,Mid X,Mid Y,Rotation,Layer\n"
            "D1,10.0,10.0,360,T\n"
            "Q1,20.0,10.0,-90,T\n"
            "R1,15.0,15.0,180,T\n"
            "C1,18.0,12.0,330,B\n"
            "U1,30.0,12.0,90,T\n",
            encoding="utf-8",
        )
        rc_ok, out_ok = run_cli(
            "pcb-audit", "--pcb-ref", str(p_pcb), "--netlist", str(p_nl), "--cpl", str(cpl_ok),
            "--offset-config", str(p_off), "--allow-symmetric-180"
        )
        self.assertEqual(rc_ok, 0, out_ok)

        # Restored test: bottomMirrorConvention == "mirror_180" (C1 bottom rot=30 -> 150 deg)
        pcb_m180 = json.loads(json.dumps(pcb_base))
        pcb_m180["bottomMirrorConvention"] = "mirror_180"
        p_m180 = self.root / "pcb_m180.json"
        p_m180.write_text(json.dumps(pcb_m180), encoding="utf-8")
        cpl_m180 = self.root / "cpl_m180.csv"
        cpl_m180.write_text(
            "Designator,Mid X,Mid Y,Rotation,Layer\n"
            "D1,10.0,10.0,360,T\nQ1,20.0,10.0,-90,T\nR1,15.0,15.0,180,T\nC1,18.0,12.0,150,B\nU1,30.0,12.0,90,T\n",
            encoding="utf-8",
        )
        self.assertEqual(run_cli("pcb-audit", "--pcb-ref", str(p_m180), "--cpl", str(cpl_m180), "--offset-config", str(p_off), "--allow-symmetric-180")[0], 0)

        # Round-2 [B-4]: empty PCB baseline MUST fail (exit 2), never silently pass!
        p_empty_pcb = self.root / "empty_pcb.json"
        p_empty_pcb.write_text('{"unit":"mm","components":[]}', encoding="utf-8")
        self.assertEqual(run_cli("pcb-audit", "--pcb-ref", str(p_empty_pcb), "--cpl", str(cpl_ok))[0], 2)

        # Round-2 [B-3] & [NB-1]: active NTC1 is audited (not skipped as mechanical) and RN1 is NOT 180-deg exempt!
        pcb_ntc_rn = {
            "unit": "mm",
            "components": [
                {"designator": "NTC1", "footprint": "R0603", "layer": "top", "x": 5, "y": 5, "rotation": 0, "mountType": "smd"},
                {"designator": "RN1", "footprint": "R0603", "layer": "top", "x": 8, "y": 5, "rotation": 0, "mountType": "smd"},
            ],
        }
        p_nr2 = self.root / "pcb_ntc_rn.json"
        p_nr2.write_text(json.dumps(pcb_ntc_rn), encoding="utf-8")
        cpl_nr2 = self.root / "cpl_nr2.csv"
        cpl_nr2.write_text("Designator,Mid X,Mid Y,Rotation,Layer\nNTC1,9,5,0,T\nRN1,8,5,180,T\n", encoding="utf-8")
        rc_nr2, out_nr2 = run_cli("pcb-audit", "--pcb-ref", str(p_nr2), "--cpl", str(cpl_nr2), "--allow-symmetric-180")
        self.assertEqual(rc_nr2, 1)
        mm_nr2 = [(m["designator"], m["field"]) for m in json.loads(out_nr2)["cplAudit"]["mismatches"]]
        self.assertIn(("NTC1", "xMm"), mm_nr2)
        self.assertIn(("RN1", "rotationDeg"), mm_nr2)

        # Round-1 [B-15]: duplicate PCB pads with one connected + one floating MUST fail duplicatePadConflict!
        pcb_float_dup = json.loads(json.dumps(pcb_base))
        pcb_float_dup["components"][5]["pads"][3] = {"pad": "2", "net": "", "type": "smd"}
        p_fd = self.root / "pcb_float_dup.json"
        p_fd.write_text(json.dumps(pcb_float_dup), encoding="utf-8")
        rc_fd, out_fd = run_cli("pcb-audit", "--pcb-ref", str(p_fd), "--netlist", str(p_nl))
        self.assertEqual(rc_fd, 1)
        self.assertIn("duplicatePadConflict", [m["field"] for m in json.loads(out_fd)["padNetAudit"]["mismatches"]])

        # Round-1 [B-14]: missing x/y/rotation in baseline MUST fail, and invalid unit / NaN rejected (exit 2)
        pcb_null_rot = json.loads(json.dumps(pcb_base))
        pcb_null_rot["components"][0]["rotation"] = None
        p_nr = self.root / "pcb_null_rot.json"
        p_nr.write_text(json.dumps(pcb_null_rot), encoding="utf-8")
        self.assertEqual(run_cli("pcb-audit", "--pcb-ref", str(p_nr), "--cpl", str(cpl_ok))[0], 1)

        pcb_bad_unit = json.loads(json.dumps(pcb_base))
        pcb_bad_unit["unit"] = "10mil"
        p_bu = self.root / "pcb_bad_unit.json"
        p_bu.write_text(json.dumps(pcb_bad_unit), encoding="utf-8")
        self.assertEqual(run_cli("pcb-audit", "--pcb-ref", str(p_bu), "--cpl", str(cpl_ok))[0], 2)

        # Inject D1 reversed 180°, R1 shifted 2.5mm, Q1 pins 1&2 swapped -> ALL detected!
        cpl_bad = self.root / "cpl_bad.csv"
        cpl_bad.write_text(
            "Designator,Mid X,Mid Y,Rotation,Layer\n"
            "D1,10.0,10.0,180,T\nQ1,20.0,10.0,270,T\nR1,17.5,15.0,0,T\nC1,18.0,12.0,330,B\nU1,30.0,12.0,90,T\n",
            encoding="utf-8",
        )
        pcb_swapped = json.loads(json.dumps(pcb_base))
        pcb_swapped["components"][1]["pads"] = [{"pad": "1", "net": "GND"}, {"pad": "2", "net": "GATE"}, {"pad": "3", "net": "LED_A"}]
        p_sw = self.root / "pcb_sw.json"
        p_sw.write_text(json.dumps(pcb_swapped), encoding="utf-8")
        rc_b, out_b = run_cli("pcb-audit", "--pcb-ref", str(p_sw), "--netlist", str(p_nl), "--cpl", str(cpl_bad), "--offset-config", str(p_off), "--allow-symmetric-180")
        self.assertEqual(rc_b, 1)
        db = json.loads(out_b)
        self.assertIn(("Q1", "1"), [(m["designator"], m["pad"]) for m in db["padNetAudit"]["mismatches"]])
        self.assertIn(("D1", "rotationDeg"), [(m["designator"], m["field"]) for m in db["cplAudit"]["mismatches"]])
        self.assertIn(("R1", "xMm"), [(m["designator"], m["field"]) for m in db["cplAudit"]["mismatches"]])

    # -------------------------------------------------------------- Issue #5 -

    def test_issue5_component_integrity_real_shapes_nc_short_and_added(self):
        # Round-1 [B-11]: real SCH_SourcePrimitiveComponent.get `{ok, value}` with `properties` dict & list `pins`!
        before_real = {
            "ok": True,
            "value": {
                "designator": "D1",
                "properties": {
                    "Device": {"uuid": "dev-c72037"},
                    "Symbol": "sym-led",
                    "Footprint": "LED0805",
                    "Supplier Part": "C72037",
                },
                "pins": [
                    {"pinNumber": "1", "net": "LED_A"},
                    {"pinNumber": "2", "net": "GND"},
                    {"pinNumber": "3", "net": ""},
                ],
            },
        }
        p_bef = self.root / "before_real.json"
        p_bef.write_text(json.dumps(before_real), encoding="utf-8")

        # 1) Normal move -> PASS
        p_ok = self.root / "after_ok.json"
        p_ok.write_text(json.dumps(before_real), encoding="utf-8")
        self.assertEqual(run_cli("component-integrity", "--before", str(p_bef), "--after", str(p_ok))[0], 0)

        # 2) Cleared properties (including empty dict `{}`) -> FAIL / BLOCK ECO!
        after_wiped = json.loads(json.dumps(before_real))
        after_wiped["value"]["properties"]["Device"] = {}
        after_wiped["value"]["properties"]["Footprint"] = ""
        after_wiped["value"]["properties"]["Supplier Part"] = ""
        p_wiped = self.root / "after_wiped.json"
        p_wiped.write_text(json.dumps(after_wiped), encoding="utf-8")
        rc_w, out_w = run_cli("component-integrity", "--before", str(p_bef), "--after", str(p_wiped))
        self.assertEqual(rc_w, 1)
        dw = json.loads(out_w)
        self.assertTrue(dw["blockEco"])
        self.assertEqual(sorted(f["field"] for f in dw["fails"] if f["code"] == "ASSOCIATION_LOST"), ["device", "footprint", "supplierPart"])

        # 3) Round-1 [B-12]: NC pin 3 accidentally shorted to GND -> FAIL!
        after_short = json.loads(json.dumps(before_real))
        after_short["value"]["pins"][2]["net"] = "GND"
        p_sh = self.root / "after_short.json"
        p_sh.write_text(json.dumps(after_short), encoding="utf-8")
        rc_sh, out_sh = run_cli("component-integrity", "--before", str(p_bef), "--after", str(p_sh))
        self.assertEqual(rc_sh, 1)
        self.assertIn("PIN_NET_CHANGED", [f["code"] for f in json.loads(out_sh)["fails"]])

        # 4) Unexpected added component fails unless --allow-added passed; deliberate swap fails WITHOUT --expected-swap and passes WITH it!
        b_multi = {"components": {"g1": {"props": {"Designator": "D1", "Device": "d1", "Symbol": "s1", "Footprint": "f1", "Supplier Part": "C72037"}, "pinInfoMap": {"1": {"number": "1", "net": "A"}}}}}
        a_swap_only = {"components": {"g1": {"props": {"Designator": "D1", "Device": "d2", "Symbol": "s1", "Footprint": "f1", "Supplier Part": "C84256"}, "pinInfoMap": {"1": {"number": "1", "net": "A"}}}}}
        a_multi = {"components": {
            "g1": {"props": {"Designator": "D1", "Device": "d2", "Symbol": "s1", "Footprint": "f1", "Supplier Part": "C84256"}, "pinInfoMap": {"1": {"number": "1", "net": "A"}}},
            "g2": {"props": {"Designator": "R9", "Device": "r1", "Symbol": "sr", "Footprint": "fr", "Supplier Part": "C25744"}, "pinInfoMap": {"1": {"number": "1", "net": "A"}}},
        }}
        p_bm, p_as, p_am = self.root / "bm.json", self.root / "as.json", self.root / "am.json"
        p_bm.write_text(json.dumps(b_multi), encoding="utf-8")
        p_as.write_text(json.dumps(a_swap_only), encoding="utf-8")
        p_am.write_text(json.dumps(a_multi), encoding="utf-8")
        self.assertEqual(run_cli("component-integrity", "--before", str(p_bm), "--after", str(p_as))[0], 1)  # restored: swap without --expected-swap FAILS
        self.assertEqual(run_cli("component-integrity", "--before", str(p_bm), "--after", str(p_as), "--expected-swap", "D1")[0], 0)
        self.assertEqual(run_cli("component-integrity", "--before", str(p_bm), "--after", str(p_am), "--expected-swap", "D1")[0], 1)
        self.assertEqual(run_cli("component-integrity", "--before", str(p_bm), "--after", str(p_am), "--expected-swap", "D1", "--allow-added", "R9")[0], 0)

        # 5) Round-2 [B-5]: double `{ok, value}` envelope AND multi-unit IC (`U1A`+`U1B` sharing Designator "U1")!
        dbl_bef = {"ok": True, "value": before_real}
        dbl_aft = {"ok": True, "value": after_wiped}
        p_db, p_da = self.root / "dbl_b.json", self.root / "dbl_a.json"
        p_db.write_text(json.dumps(dbl_bef), encoding="utf-8")
        p_da.write_text(json.dumps(dbl_aft), encoding="utf-8")
        rc_dbl, out_dbl = run_cli("component-integrity", "--before", str(p_db), "--after", str(p_da))
        self.assertEqual(rc_dbl, 1)
        self.assertEqual(json.loads(out_dbl)["beforeCount"], 1)  # no phantom "ok" component!

        mu_bef = {"components": {
            "gge1": {"props": {"Designator": "U1", "Device": "d1", "Symbol": "s1", "Footprint": "f1", "Supplier Part": "C6986"}, "pinInfoMap": {"1": {"number": "1", "net": "IN1"}}},
            "gge2": {"props": {"Designator": "U1", "Device": "d1", "Symbol": "s1", "Footprint": "f1", "Supplier Part": "C6986"}, "pinInfoMap": {"5": {"number": "5", "net": "OUT2"}}},
        }}
        mu_aft = json.loads(json.dumps(mu_bef))
        mu_aft["components"]["gge1"]["pinInfoMap"]["1"]["net"] = ""  # dropped pin 1 on first sub-unit!
        p_mub, p_mua = self.root / "mub.json", self.root / "mua.json"
        p_mub.write_text(json.dumps(mu_bef), encoding="utf-8")
        p_mua.write_text(json.dumps(mu_aft), encoding="utf-8")
        rc_mu, out_mu = run_cli("component-integrity", "--before", str(p_mub), "--after", str(p_mua))
        self.assertEqual(rc_mu, 1)
        self.assertIn("PIN_NET_CHANGED", [f["code"] for f in json.loads(out_mu)["fails"]])

    # ---------------------------------------------- Gerber / Diff / Manifest -

    def test_gerber_mm_and_inch_and_smt(self):
        z_mm = self.root / "gerber_4l.zip"
        gko_mm = "%MOMM*%\n%FSLAX45Y45*%\nX0Y0D02*\nX5000000D01*\nY3000000D01*\nX0D01*\nY0D01*\nM02*\n"
        drl = "M48\nMETRIC\nX10.0Y10.0\nX20.0Y20.0\nM30\n"
        with zipfile.ZipFile(z_mm, "w") as zf:
            for name, body in [
                ("Gerber_TopLayer.GTL", "G04 top*"), ("Gerber_BottomLayer.GBL", "G04 bot*"),
                ("Gerber_InnerLayer1.G1", "G04 in1*"), ("Gerber_InnerLayer2.G2", "G04 in2*"),
                ("Gerber_TopSolderMaskLayer.GTS", "G04 gts*"), ("Gerber_BottomSolderMaskLayer.GBS", "G04 gbs*"),
                ("Gerber_TopSilkscreenLayer.GTO", "G04 gto*"), ("Gerber_TopPasteMaskLayer.GTP", "G04 gtp*"),
                ("Gerber_BoardOutlineLayer.GKO", gko_mm), ("Drill/Drill_PTH_Through.DRL", drl), ("../evil.txt", "ignored"),
            ]:
                zf.writestr(name, body)
        rc, out = run_cli("gerber", str(z_mm), "--layers", "4", "--smt")
        self.assertEqual(rc, 0, out)
        d = json.loads(out)
        self.assertEqual((d["outlineBBox"]["widthMm"], d["outlineBBox"]["heightMm"], d["drillHits"]), (50.0, 30.0, 2))

        # Restored INCH 3:5 + --smt missing paste failure test
        z_in = self.root / "gerber_in.zip"
        gko_in = "%MOIN*%\n%FSLAX35Y35*%\nX0Y0D02*\nX500000D01*\nY200000D01*\nX0D01*\nY0D01*\nM02*\n"
        with zipfile.ZipFile(z_in, "w") as zf:
            for name, body in [("board.GTL", "x"), ("board.GBL", "x"), ("board.GTS", "x"), ("board.GBS", "x"), ("board.GKO", gko_in), ("board.DRL", drl)]:
                zf.writestr(name, body)
        rc_in, out_in = run_cli("gerber", str(z_in), "--layers", "2")
        self.assertEqual(rc_in, 0)
        self.assertAlmostEqual(json.loads(out_in)["outlineBBox"]["widthMm"], 127.0, places=2)
        self.assertEqual(run_cli("gerber", str(z_in), "--layers", "2", "--smt")[0], 1)

    def test_v3_log_diff_and_manifest_self_exclude(self):
        old_dir, new_dir = self.root / "old_proj", self.root / "new_proj"
        (old_dir / "sch").mkdir(parents=True)
        (new_dir / "sch").mkdir(parents=True)
        # Restored full multi-DOCHEAD + added/removed/changed V3 diff test
        (old_dir / "sch" / "p1.esch2").write_text(
            '{"type":"DOCHEAD","id":"doc1","ticket":1}||{"uuid":"doc1","client":"a"}|\n'
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":10,"y":20}|\n'
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"R1"}|\n'
            '{"type":"ATTR","id":"a2","ticket":1}||{"parentId":"e1","key":"Value","value":"10k"}|\n'
            '{"type":"COMPONENT","id":"e2","ticket":1}||{"x":30,"y":20}|\n'
            '{"type":"ATTR","id":"a3","ticket":1}||{"parentId":"e2","key":"Designator","value":"C1"}|\n'
            '{"type":"DOCHEAD","id":"doc2","ticket":1}||{"uuid":"doc2","client":"a"}|\n'
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":50,"y":50}|\n'
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"U1"}',
            encoding="utf-8",
        )
        (new_dir / "sch" / "p1.esch2").write_text(
            '{"type":"DOCHEAD","id":"doc1","ticket":1}||{"uuid":"doc1","client":"a"}|\n'
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":10,"y":20}|\n'
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"R1"}|\n'
            '{"type":"ATTR","id":"a2","ticket":1}||{"parentId":"e1","key":"Value","value":"10k"}|\n'
            '{"type":"ATTR","id":"a2","ticket":2}||{"parentId":"e1","key":"Value","value":"4.7k"}|\n'
            '{"type":"COMPONENT","id":"e2","ticket":1}||{"x":30,"y":20}|\n'
            '{"type":"COMPONENT","id":"e2","ticket":2}|||\n'
            '{"type":"COMPONENT","id":"e3","ticket":1}||{"x":70,"y":20}|\n'
            '{"type":"ATTR","id":"a9","ticket":1}||{"parentId":"e3","key":"Designator","value":"R2"}|\n'
            '{"type":"DOCHEAD","id":"doc2","ticket":1}||{"uuid":"doc2","client":"a"}|\n'
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":50,"y":50}|\n'
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"U1"}',
            encoding="utf-8",
        )
        rc, out = run_cli("diff", str(old_dir), str(new_dir))
        self.assertEqual(rc, 0)
        dd = json.loads(out)
        self.assertEqual(dd["components"]["added"], ["R2"])
        self.assertEqual(dd["components"]["removed"], ["C1"])
        self.assertEqual(dd["components"]["changed"][0]["new"]["value"], "4.7k")

        rel_dir = self.root / "rel"
        rel_dir.mkdir()
        (rel_dir / "Gerber.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        man_out = rel_dir / "release_manifest.json"
        rc_m, out_m = run_cli("manifest", str(rel_dir), "--out", str(man_out))
        self.assertEqual(rc_m, 0)
        self.assertEqual([f["path"] for f in json.loads(out_m)["files"]], ["Gerber.zip"])


if __name__ == "__main__":
    unittest.main()
