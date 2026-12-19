#!/usr/bin/env python3
"""Offline unittest suite for scripts/audit_artifacts.py covering Issues #1, #2, #5, #6 and core audits."""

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

    def test_issue1_pinInfoMap_reproducer_and_zero_net_guard(self):
        # Exact minimal reproducer from Issue #1: must detect 1 net and trigger SINGLE_PIN_NAMED_NET (exit 1)
        repro = {
            "version": "2.0.0",
            "components": {
                "gge1": {
                    "props": {"Designator": "R1"},
                    "pinInfoMap": {"1": {"number": "1", "net": "SIGNAL"}},
                }
            },
        }
        p_repro = self.root / "repro.json"
        p_repro.write_text(json.dumps(repro), encoding="utf-8")
        rc, out = run_cli("netlist", str(p_repro))
        self.assertEqual(rc, 1)
        d = json.loads(out)
        self.assertEqual(d["componentCount"], 1)
        self.assertEqual(d["netCount"], 1)
        self.assertEqual(d["parsedPinCount"], 1)
        self.assertEqual(d["connectedPinCount"], 1)
        self.assertIn("SINGLE_PIN_NAMED_NET", [f["code"] for f in d["fails"]])

        # Positive two-ended pinInfoMap with non-numeric pins (A1, B12, EPAD) + empty/NC pins -> PASS
        pos = {
            "version": "2.0.0",
            "components": {
                "u1": {
                    "props": {"Designator": "U1"},
                    "pinInfoMap": {
                        "A1": {"number": "A1", "name": "VDD", "net": "3V3"},
                        "B12": {"number": "B12", "name": "SDA", "net": "I2C_SDA"},
                        "EPAD": {"number": "EPAD", "name": "GND", "net": "GND"},
                        "C3": {"number": "C3", "name": "NC_PIN", "net": ""},
                        "C4": {"number": "C4", "name": "UNUSED", "net": "NC"},
                    },
                },
                "r1": {
                    "props": {"Designator": "R1"},
                    # Mix legacy `pins` format in the same file to test hybrid compatibility!
                    "pins": {"1": "3V3", "2": "I2C_SDA"},
                },
                "c1": {
                    "props": {"Designator": "C1"},
                    "pinInfoMap": {
                        "1": {"number": "1", "net": "3V3"},
                        "2": {"number": "2", "net": "GND"},
                    },
                },
            },
        }
        p_pos = self.root / "pos_mixed.json"
        p_pos.write_text(json.dumps(pos), encoding="utf-8")
        rc_p, out_p = run_cli("netlist", str(p_pos))
        self.assertEqual(rc_p, 0, out_p)
        dp = json.loads(out_p)
        self.assertEqual(dp["componentCount"], 3)
        self.assertEqual(dp["netCount"], 3)
        self.assertEqual(dp["parsedPinCount"], 9)
        self.assertEqual(dp["connectedPinCount"], 7)
        self.assertEqual(dp["unconnectedPinCount"], 2)

        # Shared parser verification via pinmap on pinInfoMap with non-numeric pins A1 / B12 / EPAD
        rc_pm, out_pm = run_cli("pinmap", str(p_pos), "--mcu", "U1", "--format", "json")
        self.assertEqual(rc_pm, 0)
        dpm = json.loads(out_pm)
        self.assertEqual(dpm["pinCount"], 3)
        pin_map = {item["pin"]: (item["pinName"], item["net"]) for item in dpm["pins"]}
        self.assertEqual(pin_map["A1"], ("VDD", "3V3"))
        self.assertEqual(pin_map["B12"], ("SDA", "I2C_SDA"))
        self.assertEqual(pin_map["EPAD"], ("GND", "GND"))

        # Zero valid nets on non-empty design MUST fail unless --allow-mechanical-only is explicitly passed
        mech = {
            "version": "2.0.0",
            "components": {
                "h1": {"props": {"Designator": "H1"}, "pinInfoMap": {"1": {"number": "1", "net": ""}}},
            },
        }
        p_mech = self.root / "mech.json"
        p_mech.write_text(json.dumps(mech), encoding="utf-8")
        rc_m0, out_m0 = run_cli("netlist", str(p_mech))
        self.assertEqual(rc_m0, 1)
        self.assertIn("ZERO_VALID_NETS", [f["code"] for f in json.loads(out_m0)["fails"]])
        rc_m1, out_m1 = run_cli("netlist", str(p_mech), "--allow-mechanical-only")
        self.assertEqual(rc_m1, 0, out_m1)
        self.assertTrue(json.loads(out_m1)["exemptedMechanicalOnly"])

        # Partial parse failure (component missing pinInfoMap/pins) MUST NOT silently pass
        partial = {
            "version": "2.0.0",
            "components": {
                "r1": {"props": {"Designator": "R1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}}},
                "r2": {"props": {"Designator": "R2"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}}},
                "bad": {"props": {"Designator": "U99"}},  # no pinInfoMap or pins!
            },
        }
        p_part = self.root / "partial.json"
        p_part.write_text(json.dumps(partial), encoding="utf-8")
        rc_pt, out_pt = run_cli("netlist", str(p_part))
        self.assertEqual(rc_pt, 1)
        self.assertIn("PARTIAL_PARSE_FAILURE", [f["code"] for f in json.loads(out_pt)["fails"]])

    def test_netlist_all_three_formats_and_bus_exclusion(self):
        ee = {
            "components": {
                "c1": {
                    "props": {"Designator": "U1", "Value": "MCU"},
                    "pins": {
                        "1": {"net": "GPIO0", "name": "PA0"},
                        "2": {"net": "GPIO1", "name": "PA1"},
                        "3": {"net": "USB_DP", "name": "PA11"},
                        "4": {"net": "USB_DM", "name": "PA12"},
                        "5": {"net": "I2C_SDA", "name": "PB7"},
                        "6": {"net": "I2C_SCL", "name": "PB6"},
                        "7": {"net": "ORPHAN_SIG", "name": "PC13"},
                    },
                },
                "c2": {
                    "props": {"Designator": "U2", "Value": "IMU"},
                    "pins": {
                        "1": "GPIO0",
                        "2": "GPIO1",
                        "3": "USB_DP",
                        "4": "USB_DM",
                        "5": "IIC_SDA",
                        "6": "I2C_SCL",
                    },
                },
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

        protel = "\n".join(["[", "R1", "R0402", "10k", "]", "[", "C1", "C0402", "100nF", "]", "(", "3V3", "R1-1", "C1-1", ")", "(", "GND", "R1-2", "C1-2", ")"])
        p_pr = self.root / "board.net"
        p_pr.write_text(protel, encoding="utf-8")
        rc2, out2 = run_cli("netlist", str(p_pr))
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(out2)["format"], "protel2")

        canon = {"components": [{"designator": "U1"}], "nets": {"3V3": [{"designator": "U1", "pin": "1", "pinName": "VDD"}, {"designator": "C1", "pin": "1"}]}}
        p_cn = self.root / "canon.json"
        p_cn.write_text(json.dumps(canon), encoding="utf-8")
        rc3, out3 = run_cli("netlist", str(p_cn))
        self.assertEqual(rc3, 0)
        self.assertEqual(json.loads(out3)["format"], "canonical-json")

    # -------------------------------------------------------------- Issue #2 -

    def test_issue2_bom_cpl_strict_numeric_and_independent_axis_bounds(self):
        bom_p = self.root / "b.csv"
        bom_p.write_text("Designator,Footprint,Quantity,Supplier Part\nD1,LED0805,1,C72037\n", encoding="utf-8")

        cases = [
            ("35,6,0", 0, []),
            ("99,6,0", 1, ["CPL_OUT_OF_BOUNDS"]),
            ("invalid,6,0", 1, ["INVALID_CPL_VALUE"]),
            ("35,6,invalid", 1, ["INVALID_CPL_VALUE"]),
            # MUST report BOTH invalid X AND out-of-bounds Y!
            ("invalid,99,0", 1, ["INVALID_CPL_VALUE", "CPL_OUT_OF_BOUNDS"]),
            ("NaN,6,0", 1, ["INVALID_CPL_VALUE"]),
            ("35,Inf,0", 1, ["INVALID_CPL_VALUE"]),
            ("35,6,-Inf", 1, ["INVALID_CPL_VALUE"]),
            ("35,6,", 1, ["INVALID_CPL_VALUE"]),
            # Valid unit suffixes (inch, mil, mm) and negative angle
            ("1.0in,500mil,-90", 0, []),
        ]
        for row_spec, exp_rc, exp_codes in cases:
            cpl_p = self.root / "c.csv"
            cpl_p.write_text(f"Designator,Mid X,Mid Y,Rotation,Layer\nD1,{row_spec},T\n", encoding="utf-8")
            rc, out = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_p), "--board-bbox", "0,0,42,28")
            self.assertEqual(rc, exp_rc, f"Case {row_spec} failed: {out}")
            d = json.loads(out)
            self.assertEqual(d["orientationVerification"], "unverified_no_pcb_baseline")
            got_codes = [f["code"] for f in d["fails"] if isinstance(f, dict)]
            for ec in exp_codes:
                self.assertIn(ec, got_codes, f"Case {row_spec} missing {ec} in {d['fails']}")
            if row_spec == "invalid,99,0":
                inv = [f for f in d["fails"] if f["code"] == "INVALID_CPL_VALUE"][0]
                self.assertEqual((inv["row"], inv["designator"], inv["column"], inv["rawValue"]), (2, "D1", "Mid X", "invalid"))
                oob = [f for f in d["fails"] if f["code"] == "CPL_OUT_OF_BOUNDS"][0]
                self.assertEqual((oob["row"], oob["designator"], oob["axis"]), (2, "D1", "Y"))

        # Missing required Rotation column fails explicitly
        cpl_missing = self.root / "c_missing.csv"
        cpl_missing.write_text("Designator,Mid X,Mid Y,Layer\nD1,35,6,T\n", encoding="utf-8")
        rc_m, out_m = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_missing))
        self.assertEqual(rc_m, 1)
        self.assertIn("MISSING_REQUIRED_COLUMN", [f["code"] for f in json.loads(out_m)["fails"]])

    def test_bom_cpl_utf16le_tsv_multidesignator_and_bbox(self):
        bom_txt = (
            "位号\t数量\t值\t封装\t立创商城编号\n"
            "R1,R2\t2\t10k\tR0402\tC25744\n"
            "U1\t1\tCH32V203\tQFN48\tC2999999\n"
            "R99\t1\tDNP\tR0402\t\n"
            "MH1\t1\tM3\tHole_3.2mm\t\n"
        )
        cpl_txt = (
            "位号\t中心X\t中心Y\t图层\t旋转\n"
            "R1\t10.0mm\t15.0mm\t顶层\t90\n"
            "R2\t500mil\t500mil\tTop\t-90\n"
            "U1\t25.0mm\t15.0mm\tT\t180\n"
            "MH1\t3.0mm\t3.0mm\tT\t0\n"
        )
        bom_p = self.root / "BOM.csv"
        cpl_p = self.root / "CPL.csv"
        bom_p.write_bytes(bom_txt.encode("utf-16"))
        cpl_p.write_bytes(cpl_txt.encode("utf-16"))

        rc, out = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_p), "--board-bbox", "0,0,50,30")
        self.assertEqual(rc, 0, out)
        d = json.loads(out)
        self.assertEqual(d["activeBomCount"], 3)
        self.assertEqual(d["activeCplCount"], 3)
        self.assertIn("R99", d["dnpOrMechanicalExcluded"])
        self.assertIn("MH1", d["dnpOrMechanicalExcluded"])

    # -------------------------------------------------------------- Issue #6 -

    def test_issue6_pcb_baseline_pad_nets_orientation_and_mixed_parts(self):
        sch_nl = {
            "version": "2.0.0",
            "components": {
                "d1": {"props": {"Designator": "D1"}, "pinInfoMap": {"1": {"number": "1", "net": "LED_A"}, "2": {"number": "2", "net": "GND"}}},
                "q1": {"props": {"Designator": "Q1"}, "pinInfoMap": {"1": {"number": "1", "net": "GATE"}, "2": {"number": "2", "net": "GND"}, "3": {"number": "3", "net": "LED_A"}}},
                "r1": {"props": {"Designator": "R1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GATE"}}},
                "c1": {"props": {"Designator": "C1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}}},
                "j1": {"props": {"Designator": "J1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}}},
                "u1": {"props": {"Designator": "U1"}, "pinInfoMap": {"1": {"number": "1", "net": "3V3"}, "2": {"number": "2", "net": "GND"}, "3": {"number": "3", "net": ""}}},
            },
        }
        p_nl = self.root / "sch.json"
        p_nl.write_text(json.dumps(sch_nl), encoding="utf-8")

        pcb_base = {
            "unit": "mm",
            "origin": {"x": 0.0, "y": 0.0},
            "centerMode": "component_origin",
            "bottomMirrorConvention": "mirror_180",
            "components": [
                {"designator": "D1", "footprint": "LED0805", "layer": "top", "x": 10.0, "y": 10.0, "rotation": 0.0, "mountType": "smd", "polaritySensitive": True,
                 "pads": [{"pad": "1", "net": "LED_A"}, {"pad": "2", "net": "GND"}]},
                {"designator": "Q1", "footprint": "SOT-23", "layer": "top", "x": 20.0, "y": 10.0, "rotation": 270.0, "mountType": "smd",
                 "pads": [{"pad": "1", "net": "GATE"}, {"pad": "2", "net": "GND"}, {"pad": "3", "net": "LED_A"}]},
                {"designator": "R1", "footprint": "R0603", "layer": "top", "x": 15.0, "y": 15.0, "rotation": 0.0, "mountType": "smd",
                 "pads": [{"pad": "1", "net": "3V3"}, {"pad": "2", "net": "GATE"}]},
                # Bottom-layer cap: PCB rot=30 => mirror_180 expects (180-30)=150 in CPL
                {"designator": "C1", "footprint": "C0603", "layer": "bottom", "x": 18.0, "y": 12.0, "rotation": 30.0, "mountType": "smd",
                 "pads": [{"pad": "1", "net": "3V3"}, {"pad": "2", "net": "GND"}]},
                # Normal THT header: skipped cleanly when absent from SMT CPL
                {"designator": "J1", "footprint": "HDR_1x2_THT", "layer": "top", "x": 5.0, "y": 5.0, "rotation": 0.0, "mountType": "tht",
                 "pads": [{"pad": "1", "net": "3V3", "type": "tht"}, {"pad": "2", "net": "GND", "type": "tht"}]},
                # Mixed USB/IC part with duplicate GND pads + NC pad 3 + mechanical NPTH shield pad
                {"designator": "U1", "footprint": "MIXED_QFN", "layer": "top", "x": 30.0, "y": 12.0, "rotation": 0.0, "mountType": "mixed",
                 "pads": [
                     {"pad": "1", "net": "3V3", "type": "smd"},
                     {"pad": "2", "net": "GND", "type": "smd"},
                     {"pad": "2", "net": "GND", "type": "smd"},  # duplicate pad same net = OK
                     {"pad": "3", "net": "", "type": "smd"},      # NC pad = OK
                     {"pad": "SH", "net": "", "type": "npth"},    # mechanical NPTH = skipped
                 ]},
            ],
        }
        p_pcb = self.root / "pcb.json"
        p_pcb.write_text(json.dumps(pcb_base), encoding="utf-8")

        # Clean CPL: D1 uses 360 (=0°), Q1 uses -90 (=270°), R1 uses 180 (exempt under --allow-symmetric-180), C1 bottom uses 150
        cpl_ok = self.root / "cpl_ok.csv"
        cpl_ok.write_text(
            "Designator,Mid X,Mid Y,Rotation,Layer\n"
            "D1,10.0,10.0,360,T\n"
            "Q1,20.0,10.0,-90,T\n"
            "R1,15.0,15.0,180,T\n"
            "C1,18.0,12.0,150,B\n"
            "U1,30.0,12.0,0,T\n",
            encoding="utf-8",
        )
        rc_ok, out_ok = run_cli("pcb-audit", "--pcb-ref", str(p_pcb), "--netlist", str(p_nl), "--cpl", str(cpl_ok), "--allow-symmetric-180")
        self.assertEqual(rc_ok, 0, out_ok)
        d_ok = json.loads(out_ok)
        self.assertEqual(d_ok["orientationVerification"], "verified_against_pcb_baseline")
        self.assertIn("J1", d_ok["cplAudit"]["skippedThtOrMechanical"])
        self.assertGreaterEqual(len(d_ok["cplAudit"]["manualAssemblyCheckRequired"]), 3)

        # Now inject 3 real defects: (1) D1 reversed 180° (MUST NOT be exempted even with --allow-symmetric-180!),
        # (2) R1 shifted 2.5mm inside board, (3) Q1 pins 1 & 2 swapped on PCB!
        cpl_bad = self.root / "cpl_bad.csv"
        cpl_bad.write_text(
            "Designator,Mid X,Mid Y,Rotation,Layer\n"
            "D1,10.0,10.0,180,T\n"
            "Q1,20.0,10.0,270,T\n"
            "R1,17.5,15.0,0,T\n"
            "C1,18.0,12.0,150,B\n"
            "U1,30.0,12.0,0,T\n",
            encoding="utf-8",
        )
        pcb_swapped = json.loads(json.dumps(pcb_base))
        pcb_swapped["components"][1]["pads"] = [{"pad": "1", "net": "GND"}, {"pad": "2", "net": "GATE"}, {"pad": "3", "net": "LED_A"}]
        p_pcb_bad = self.root / "pcb_bad.json"
        p_pcb_bad.write_text(json.dumps(pcb_swapped), encoding="utf-8")

        rc_bad, out_bad = run_cli("pcb-audit", "--pcb-ref", str(p_pcb_bad), "--netlist", str(p_nl), "--cpl", str(cpl_bad), "--allow-symmetric-180")
        self.assertEqual(rc_bad, 1)
        d_bad = json.loads(out_bad)
        pad_mm = [(m["designator"], m["pad"]) for m in d_bad["padNetAudit"]["mismatches"]]
        self.assertIn(("Q1", "1"), pad_mm)
        self.assertIn(("Q1", "2"), pad_mm)
        cpl_mm = [(m["designator"], m["field"]) for m in d_bad["cplAudit"]["mismatches"]]
        self.assertIn(("D1", "rotationDeg"), cpl_mm)
        self.assertIn(("R1", "xMm"), cpl_mm)

    # -------------------------------------------------------------- Issue #5 -

    def test_issue5_component_integrity_normal_swap_and_cleared_loss(self):
        before = {
            "components": [
                {
                    "designator": "D1",
                    "device": "dev-c72037",
                    "symbol": "sym-led",
                    "footprint": "LED0805",
                    "supplierPart": "C72037",
                    "pinNets": {"1": "LED_A", "2": "GND"},
                },
                {
                    "designator": "R1",
                    "device": "dev-r10k",
                    "symbol": "sym-r",
                    "footprint": "R0603",
                    "supplierPart": "C25804",
                    "pinNets": {"1": "3V3", "2": "LED_A"},
                },
            ]
        }
        p_bef = self.root / "before.json"
        p_bef.write_text(json.dumps(before), encoding="utf-8")

        # 1) Normal move: all associations & pin nets intact -> PASS
        p_ok = self.root / "after_ok.json"
        p_ok.write_text(json.dumps(before), encoding="utf-8")
        rc_ok, out_ok = run_cli("component-integrity", "--before", str(p_bef), "--after", str(p_ok))
        self.assertEqual(rc_ok, 0)
        self.assertFalse(json.loads(out_ok)["blockEco"])

        # 2) Expected deliberate swap of D1 -> PASS with --expected-swap D1, FAIL without it
        after_swap = json.loads(json.dumps(before))
        after_swap["components"][0]["device"] = "dev-c84256"
        after_swap["components"][0]["supplierPart"] = "C84256"
        p_sw = self.root / "after_swap.json"
        p_sw.write_text(json.dumps(after_swap), encoding="utf-8")
        rc_sw_no, _ = run_cli("component-integrity", "--before", str(p_bef), "--after", str(p_sw))
        self.assertEqual(rc_sw_no, 1)
        rc_sw_ok, _ = run_cli("component-integrity", "--before", str(p_bef), "--after", str(p_sw), "--expected-swap", "D1")
        self.assertEqual(rc_sw_ok, 0)

        # 3) Issue #5 exact failure: D1 moved cleanly in geometry, but Device/Footprint/Supplier Part cleared -> BLOCK ECO!
        after_lost = json.loads(json.dumps(before))
        after_lost["components"][0]["device"] = ""
        after_lost["components"][0]["footprint"] = ""
        after_lost["components"][0]["supplierPart"] = ""
        p_lost = self.root / "after_lost.json"
        p_lost.write_text(json.dumps(after_lost), encoding="utf-8")
        rc_lost, out_lost = run_cli("component-integrity", "--before", str(p_bef), "--after", str(p_lost))
        self.assertEqual(rc_lost, 1)
        dl = json.loads(out_lost)
        self.assertTrue(dl["blockEco"])
        lost_fields = [f["field"] for f in dl["fails"] if f["code"] == "ASSOCIATION_LOST"]
        self.assertEqual(sorted(lost_fields), ["device", "footprint", "supplierPart"])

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

        z_in = self.root / "gerber_in.zip"
        gko_in = "%MOIN*%\n%FSLAX35Y35*%\nX0Y0D02*\nX500000D01*\nY200000D01*\nX0D01*\nY0D01*\nM02*\n"
        with zipfile.ZipFile(z_in, "w") as zf:
            for name, body in [("board.GTL", "x"), ("board.GBL", "x"), ("board.GTS", "x"), ("board.GBS", "x"), ("board.GKO", gko_in), ("board.DRL", drl)]:
                zf.writestr(name, body)
        rc_in, out_in = run_cli("gerber", str(z_in), "--layers", "2")
        self.assertEqual(rc_in, 0)
        self.assertAlmostEqual(json.loads(out_in)["outlineBBox"]["widthMm"], 127.0, places=2)
        rc_smt, _ = run_cli("gerber", str(z_in), "--layers", "2", "--smt")
        self.assertEqual(rc_smt, 1)

    def test_v3_log_diff_with_triple_pipe_and_multi_dochead(self):
        old_dir, new_dir = self.root / "old_proj", self.root / "new_proj"
        (old_dir / "sch").mkdir(parents=True)
        (new_dir / "sch").mkdir(parents=True)
        old_esch = "\n".join([
            '{"type":"DOCHEAD","id":"doc1","ticket":1}||{"uuid":"doc1","client":"a"}|',
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":10,"y":20}|',
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"R1"}|',
            '{"type":"ATTR","id":"a2","ticket":1}||{"parentId":"e1","key":"Value","value":"10k"}|',
            '{"type":"COMPONENT","id":"e2","ticket":1}||{"x":30,"y":20}|',
            '{"type":"ATTR","id":"a3","ticket":1}||{"parentId":"e2","key":"Designator","value":"C1"}|',
            '{"type":"DOCHEAD","id":"doc2","ticket":1}||{"uuid":"doc2","client":"a"}|',
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":50,"y":50}|',
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"U1"}',
        ])
        new_esch = "\n".join([
            '{"type":"DOCHEAD","id":"doc1","ticket":1}||{"uuid":"doc1","client":"a"}|',
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":10,"y":20}|',
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"R1"}|',
            '{"type":"ATTR","id":"a2","ticket":1}||{"parentId":"e1","key":"Value","value":"10k"}|',
            '{"type":"ATTR","id":"a2","ticket":2}||{"parentId":"e1","key":"Value","value":"4.7k"}|',
            '{"type":"COMPONENT","id":"e2","ticket":1}||{"x":30,"y":20}|',
            '{"type":"COMPONENT","id":"e2","ticket":2}|||',
            '{"type":"COMPONENT","id":"e3","ticket":1}||{"x":70,"y":20}|',
            '{"type":"ATTR","id":"a9","ticket":1}||{"parentId":"e3","key":"Designator","value":"R2"}|',
            '{"type":"DOCHEAD","id":"doc2","ticket":1}||{"uuid":"doc2","client":"a"}|',
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":50,"y":50}|',
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"U1"}',
        ])
        (old_dir / "sch" / "p1.esch2").write_text(old_esch, encoding="utf-8")
        (new_dir / "sch" / "p1.esch2").write_text(new_esch, encoding="utf-8")
        rc, out = run_cli("diff", str(old_dir), str(new_dir))
        self.assertEqual(rc, 0)
        d = json.loads(out)
        self.assertEqual(d["components"]["added"], ["R2"])
        self.assertEqual(d["components"]["removed"], ["C1"])
        self.assertEqual(d["components"]["changed"][0]["new"]["value"], "4.7k")

    def test_pinmap_and_manifest_self_exclude(self):
        nl = {
            "components": [{"designator": "U1"}],
            "nets": {
                "3V3": [{"designator": "U1", "pin": "1", "pinName": "VDD"}, {"designator": "C1", "pin": "1"}],
                "SPI1-MOSI": [{"designator": "U1", "pin": "7", "pinName": "PA7"}],
                "GND": [{"designator": "U1", "pin": "2", "pinName": "VSS"}],
            },
        }
        p_nl = self.root / "net.json"
        p_nl.write_text(json.dumps(nl), encoding="utf-8")
        hdr_out = self.root / "rel" / "board_pins.h"
        rc, _ = run_cli("pinmap", str(p_nl), "--mcu", "U1", "--format", "c", "--out", str(hdr_out))
        self.assertEqual(rc, 0)
        hdr = hdr_out.read_text(encoding="utf-8")
        self.assertIn("#define PIN_U1_3V3", hdr)
        self.assertIn("#define PIN_U1_SPI1_MOSI", hdr)

        rel_dir = self.root / "rel"
        (rel_dir / "Gerber.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        man_out = rel_dir / "release_manifest.json"
        rc_m, out_m = run_cli("manifest", str(rel_dir), "--out", str(man_out))
        self.assertEqual(rc_m, 0)
        paths = [f["path"] for f in json.loads(out_m)["files"]]
        self.assertEqual(paths, ["Gerber.zip", "board_pins.h"])


if __name__ == "__main__":
    unittest.main()
