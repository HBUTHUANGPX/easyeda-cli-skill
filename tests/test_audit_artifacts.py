#!/usr/bin/env python3
"""Offline unittest suite for scripts/audit_artifacts.py (stdlib-only)."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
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

    def test_netlist_all_three_formats_and_bus_exclusion(self):
        # 1) EasyEDA Pro JSON (components[].pins) with bus nets + complementary pairs + typo + single-pin fail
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
                        "5": "IIC_SDA",  # intentional typo twin of I2C_SDA
                        "6": "I2C_SCL",
                    },
                },
                "c3": {
                    "props": {"Designator": "R1", "Value": "4.7k"},
                    "pins": {"1": "I2C_SDA", "2": "IIC_SDA"},
                },
            }
        }
        p_ee = self.root / "ee.json"
        p_ee.write_text(json.dumps(ee), encoding="utf-8")
        rc, out = run_cli("netlist", str(p_ee))
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["format"], "easyeda-json")
        fail_nets = [f["net"] for f in data["fails"] if f["code"] == "SINGLE_PIN_NAMED_NET"]
        self.assertEqual(fail_nets, ["ORPHAN_SIG"])
        typo_pairs = [tuple(sorted(w["nets"])) for w in data["warnings"] if w["code"] == "POSSIBLE_NET_TYPO"]
        self.assertIn(("I2C_SDA", "IIC_SDA"), typo_pairs)
        # Ensure GPIO0/GPIO1, USB_DP/USB_DM, I2C_SDA/I2C_SCL did NOT trigger false positives
        for pair in typo_pairs:
            self.assertNotEqual(pair, ("GPIO0", "GPIO1"))
            self.assertNotEqual(pair, ("USB_DM", "USB_DP"))
            self.assertNotEqual(pair, ("I2C_SCL", "I2C_SDA"))

        # 2) Protel2 .net format (clean pass)
        protel = "\n".join([
            "[", "R1", "R0402", "10k", "]",
            "[", "C1", "C0402", "100nF", "]",
            "(", "3V3", "R1-1", "C1-1", ")",
            "(", "GND", "R1-2", "C1-2", ")",
        ])
        p_pr = self.root / "board.net"
        p_pr.write_text(protel, encoding="utf-8")
        rc2, out2 = run_cli("netlist", str(p_pr))
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(out2)["format"], "protel2")

        # 3) Canonical JSON format (clean pass)
        canon = {"components": [{"designator": "U1"}], "nets": {"3V3": [{"designator": "U1", "pin": "1", "pinName": "VDD"}, {"designator": "C1", "pin": "1"}]}}
        p_cn = self.root / "canon.json"
        p_cn.write_text(json.dumps(canon), encoding="utf-8")
        rc3, out3 = run_cli("netlist", str(p_cn))
        self.assertEqual(rc3, 0)
        self.assertEqual(json.loads(out3)["format"], "canonical-json")

    def test_gerber_mm_and_inch_and_smt(self):
        # 4-layer MM 4:5 Gerber ZIP with nested Drill/ and Zip Slip member ignored
        z_mm = self.root / "gerber_4l.zip"
        gko_mm = (
            "%MOMM*%\n%FSLAX45Y45*%\n"
            "X0Y0D02*\nX5000000D01*\nY3000000D01*\nX0D01*\nY0D01*\nM02*\n"
        )
        drl = "M48\nMETRIC\nX10.0Y10.0\nX20.0Y20.0\nM30\n"
        with zipfile.ZipFile(z_mm, "w") as zf:
            for name, body in [
                ("Gerber_TopLayer.GTL", "G04 top*"),
                ("Gerber_BottomLayer.GBL", "G04 bot*"),
                ("Gerber_InnerLayer1.G1", "G04 in1*"),
                ("Gerber_InnerLayer2.G2", "G04 in2*"),
                ("Gerber_TopSolderMaskLayer.GTS", "G04 gts*"),
                ("Gerber_BottomSolderMaskLayer.GBS", "G04 gbs*"),
                ("Gerber_TopSilkscreenLayer.GTO", "G04 gto*"),
                ("Gerber_TopPasteMaskLayer.GTP", "G04 gtp*"),
                ("Gerber_BoardOutlineLayer.GKO", gko_mm),
                ("Drill/Drill_PTH_Through.DRL", drl),
                ("../evil.txt", "ignored"),
            ]:
                zf.writestr(name, body)
        rc, out = run_cli("gerber", str(z_mm), "--layers", "4", "--smt")
        self.assertEqual(rc, 0, out)
        d = json.loads(out)
        self.assertEqual(d["outlineBBox"]["widthMm"], 50.0)
        self.assertEqual(d["outlineBBox"]["heightMm"], 30.0)
        self.assertEqual(d["drillHits"], 2)

        # 2-layer INCH 3:5 Gerber ZIP (>100 mm triggers promotional warning)
        z_in = self.root / "gerber_in.zip"
        gko_in = "%MOIN*%\n%FSLAX35Y35*%\nX0Y0D02*\nX500000D01*\nY200000D01*\nX0D01*\nY0D01*\nM02*\n"  # 5 in = 127 mm
        with zipfile.ZipFile(z_in, "w") as zf:
            for name, body in [
                ("board.GTL", "x"), ("board.GBL", "x"),
                ("board.GTS", "x"), ("board.GBS", "x"),
                ("board.GKO", gko_in), ("board.DRL", drl),
            ]:
                zf.writestr(name, body)
        rc_in, out_in = run_cli("gerber", str(z_in), "--layers", "2")
        self.assertEqual(rc_in, 0)
        d_in = json.loads(out_in)
        self.assertAlmostEqual(d_in["outlineBBox"]["widthMm"], 127.0, places=2)
        self.assertTrue(any("100x100" in w for w in d_in["warnings"]))

        # --smt fails when both paste layers missing
        rc_smt, _ = run_cli("gerber", str(z_in), "--layers", "2", "--smt")
        self.assertEqual(rc_smt, 1)

    def test_bom_cpl_utf16le_tsv_multidesignator_and_bbox(self):
        # UTF-16LE + TAB BOM with grouped designators, DNP, mounting hole, Chinese headers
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
            "R2\t500mil\t500mil\tTop\t0\n"
            "U1\t25.0mm\t15.0mm\tT\t180\n"
            "MH1\t3.0mm\t3.0mm\tT\t0\n"
        )
        bom_p = self.root / "BOM.csv"
        cpl_p = self.root / "CPL.csv"
        bom_p.write_bytes(bom_txt.encode("utf-16"))  # writes UTF-16LE BOM!
        cpl_p.write_bytes(cpl_txt.encode("utf-16"))

        rc, out = run_cli("bom-cpl", "--bom", str(bom_p), "--cpl", str(cpl_p), "--board-bbox", "0,0,50,30")
        self.assertEqual(rc, 0, out)
        d = json.loads(out)
        self.assertEqual(d["activeBomCount"], 3)
        self.assertEqual(d["activeCplCount"], 3)
        self.assertIn("R99", d["dnpOrMechanicalExcluded"])
        self.assertIn("MH1", d["dnpOrMechanicalExcluded"])
        self.assertEqual(d["smtRotationWatchlistCount"], 1)
        self.assertEqual(d["smtRotationWatchlist"][0]["designator"], "U1")

    def test_v3_log_diff_with_triple_pipe_and_multi_dochead(self):
        # Verify: ||| tombstone, ||"" tombstone, DELETE_DOC, no trailing | on last line,
        # multi-DOCHEAD (doc_uuid, type, id) scoping, and ATTR->COMPONENT join!
        old_dir = self.root / "old_proj"
        new_dir = self.root / "new_proj"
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
            # Same record id "e1" in doc2 must NOT overwrite doc1!
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":50,"y":50}|',
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"U1"}',  # no trailing |
        ])
        new_esch = "\n".join([
            '{"type":"DOCHEAD","id":"doc1","ticket":1}||{"uuid":"doc1","client":"a"}|',
            '{"type":"COMPONENT","id":"e1","ticket":1}||{"x":10,"y":20}|',
            '{"type":"ATTR","id":"a1","ticket":1}||{"parentId":"e1","key":"Designator","value":"R1"}|',
            '{"type":"ATTR","id":"a2","ticket":1}||{"parentId":"e1","key":"Value","value":"10k"}|',
            '{"type":"ATTR","id":"a2","ticket":2}||{"parentId":"e1","key":"Value","value":"4.7k"}|',
            # Real EasyEDA v4.1.128 deletion syntax: |||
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
        self.assertEqual(len(d["components"]["changed"]), 1)
        self.assertEqual(d["components"]["changed"][0]["designator"], "R1")
        self.assertEqual(d["components"]["changed"][0]["old"]["value"], "10k")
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
        self.assertIn('"PA7"', hdr)

        # Manifest must exclude --out itself even when inside release dir
        rel_dir = self.root / "rel"
        (rel_dir / "Gerber.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        man_out = rel_dir / "release_manifest.json"
        rc_m, out_m = run_cli("manifest", str(rel_dir), "--out", str(man_out))
        self.assertEqual(rc_m, 0)
        dm = json.loads(out_m)
        paths = [f["path"] for f in dm["files"]]
        self.assertNotIn("release_manifest.json", paths)
        self.assertEqual(paths, ["Gerber.zip", "board_pins.h"])


if __name__ == "__main__":
    unittest.main()
