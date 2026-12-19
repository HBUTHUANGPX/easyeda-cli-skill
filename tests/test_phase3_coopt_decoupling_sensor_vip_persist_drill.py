#!/usr/bin/env python3
"""
Comprehensive offline tests for Phase-3 Issues #31-#36:
  - #31: CP4 trial-routing blockage feedback -> movable passives, local reroute
         region, protected objects, 4 controlled variants (fixed seed),
         multi-domain comparison with explicit regressions, isolated-copy gates,
         and advisory-only fallback.
  - #32: Multi-supply-pin decoupling pairing (unpaired vs paired vs shared),
         bulk vs local cap, CP3 vs CP4 real copper detour & floating GND,
         unpaired blocks 20/20 placement, heuristic distance strictly advisory.
  - #33: Dual-IMU lever arm (U2/U3 7.6 mm @ 1000 deg/s -> ~2.315 m/s^2 vs 0),
         tangential accel separate, missing envelope OK, BMM350 CRST cap &
         fastener material audit, revision diff alerts on IMU shift & BOM swap,
         static-geometry physical claims disclaimer.
  - #34: DRC-independent SMT Via-in-Pad (D2.2 2.05x2.19 mm + 0.6096/0.3048 via)
         center vs ring overlap vs clear vs IPC-4761 filled&capped VIP vs
         thermal pad; rotated rect/round/oval/polygon; blind via layer pair;
         external same-net vias present still detects new pad via; autoDeleteForbidden.
  - #35: Project open-path canonicalization & traversal guard, post-save `.eprj3`
         tree audit (duplicate UUID, 312 B empty shell, nested absolute path),
         cross-session reopen consistency (4L vs 2L, thickness, components, copper),
         rejecting API true / single-file format validity as proof.
  - #36: Excellon physical-hole dedup (6->4 synthetic + 225->117 B2 scale),
         Via subset containment, units/zero-mode/G85 slots, diameter/plating/span
         conflicts never blindly merged, ambiguous format CAM review, read-only
         autoDeleteForbidden, CLI `gerber --layers 4 --smt --text`.
"""

from __future__ import annotations

import copy
import json
import math
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_ROOT / "scripts"
AUDIT_CLI = SCRIPTS_DIR / "audit_artifacts.py"

sys.path.insert(0, str(SCRIPTS_DIR))

from pcb_eval import (  # noqa: E402
    analyze_cp4_blockage_feedback,
    analyze_decoupling_pairing,
    audit_excellon_files,
    audit_project_persistence,
    audit_sensor_layout,
    audit_via_in_pad,
    co_optimize_from_cp4_feedback,
    compare_pcb_revisions,
    compare_sensor_revisions,
    explore_layout_candidates,
    generate_pcb_review,
    score_pcb,
    validate_open_project_path,
    verify_reopen_consistency,
)


def _rect_poly(x0: float, y0: float, x1: float, y1: float):
    return [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}]


def _snap_4l(
    *,
    components=None,
    tracks=None,
    vias=None,
    filled_copper=None,
    pour_boundaries=None,
    mechanical_locks=None,
    drc_errors=0,
    unrouted_nets=0,
    extra=None,
    board_w=54.0,
    board_h=28.0,
):
    comps = components or []
    nets = {}
    for c in comps:
        for p in c.get("pads") or []:
            if p.get("net"):
                nets.setdefault(p["net"], []).append(f"{c['designator']}.{p['pad']}")
    stackup = {
        "copperLayerCount": 4,
        "totalThicknessMm": 1.6,
        "layers": [
            {"id": "L1", "name": "L1", "type": "copper", "thicknessMm": 0.035, "copperOz": 1.0},
            {"id": "pp1", "name": "PP1", "type": "dielectric", "thicknessMm": 0.2},
            {"id": "L2", "name": "L2", "type": "copper", "thicknessMm": 0.0175, "copperOz": 0.5},
            {"id": "core", "name": "CORE", "type": "dielectric", "thicknessMm": 1.074},
            {"id": "L3", "name": "L3", "type": "copper", "thicknessMm": 0.0175, "copperOz": 0.5},
            {"id": "pp2", "name": "PP2", "type": "dielectric", "thicknessMm": 0.2},
            {"id": "L4", "name": "L4", "type": "copper", "thicknessMm": 0.035, "copperOz": 1.0},
        ],
    }
    pours = (
        pour_boundaries
        if pour_boundaries is not None
        else [
            {"id": "P_L2", "net": "GND", "layer": "L2", "state": "rebuilt", "polygon": _rect_poly(0, 0, board_w, board_h)},
            {"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, board_w, board_h)},
        ]
    )
    filled = (
        filled_copper
        if filled_copper is not None
        else [
            {"id": "FC_L2", "net": "GND", "layer": "L2", "polygon": _rect_poly(0, 0, board_w, board_h)},
            {"id": "FC_L3", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, board_w, board_h)},
        ]
    )
    snap = {
        "schemaVersion": "pcb-geometry-snapshot/1.0",
        "designId": "phase3_b2_unit",
        "source": {"clientVersion": "4.1.128", "edition": "mainland"},
        "unit": "mm",
        "origin": {"x": 0.0, "y": 0.0},
        "boardOutline": {"polygon": _rect_poly(0, 0, board_w, board_h)},
        "slots": [],
        "stackup": stackup,
        "keepouts": [],
        "mechanicalLocks": mechanical_locks or [],
        "components": comps,
        "nets": nets,
        "tracks": tracks or [],
        "arcs": [],
        "vias": vias or [],
        "pourBoundaries": pours,
        "filledCopper": filled,
        "silkscreen": [],
        "drc": {"source": "PCB_Drc.checkDetailed", "errorCount": drc_errors, "warningCount": 0, "unroutedCount": unrouted_nets, "errors": []},
        "extraction": {"extractedLayers": ["L1", "L2", "L3", "L4"], "missingLayers": [], "missing": []},
    }
    if extra:
        snap.update(extra)
    return snap


def _pad(num, x, y, net, *, layer="L1", pad_type="smd", pin_name=None, w=0.8, h=0.8, shape=None, rot=None, polygon=None, thermal=False, exemption=None):
    d = {"pad": str(num), "net": net, "type": pad_type, "layer": layer, "x": float(x), "y": float(y), "width": float(w), "height": float(h)}
    if pin_name is not None:
        d["pinName"] = pin_name
    if shape is not None:
        d["shape"] = shape
    if rot is not None:
        d["rotationDeg"] = float(rot)
    if polygon is not None:
        d["polygon"] = polygon
    if thermal:
        d["thermalPad"] = True
    if exemption is not None:
        d["processExemption"] = exemption
    return d


def _comp(des, x, y, pads, *, layer="L1", rot=0.0, value="", mpn=None, material=None, locked=False, w=1.6, h=1.6, extra=None):
    d = {
        "designator": des,
        "footprint": "FP_0603" if des.startswith(("R", "C")) else "QFN_16",
        "layer": layer,
        "x": float(x),
        "y": float(y),
        "rotation": float(rot),
        "mountType": "smd",
        "value": value,
        "locked": locked,
        "bodyBBox": {"xmin": x - w / 2, "ymin": y - h / 2, "xmax": x + w / 2, "ymax": y + h / 2},
        "courtyardBBox": {"xmin": x - w / 2 - 0.1, "ymin": y - h / 2 - 0.1, "xmax": x + w / 2 + 0.1, "ymax": y + h / 2 + 0.1},
        "pads": pads,
    }
    if mpn is not None:
        d["mpn"] = mpn
    if material is not None:
        d["material"] = material
    if extra:
        d.update(extra)
    return d


def _trk(tid, net, x1, y1, x2, y2, *, layer="L1", width=0.2):
    return {"id": tid, "net": net, "layer": layer, "width": float(width), "x1": float(x1), "y1": float(y1), "x2": float(x2), "y2": float(y2)}


def _via(vid, net, x, y, *, layers=("L1", "L4"), dia=0.6096, drill=0.3048, via_type=None, exemption=None):
    d = {"id": vid, "net": net, "x": float(x), "y": float(y), "outer": float(dia), "drill": float(drill), "layers": list(layers)}
    if via_type:
        d["viaType"] = via_type
    if exemption:
        d["processExemption"] = exemption
    return d


class TestIssue31Cp4CoOptimization(unittest.TestCase):
    """Issue #31: CP4 blockage feedback -> movable passives, 4 variants, regressions, isolated-copy gates."""

    def _build_fsync_board(self):
        # Dual IMU U2/U3 locked at (40.8, 9.5) and (40.8, 17.1) with FSYNC pads at (41.05, 10.76) & (41.05, 18.36)
        # B1-like R10 (40.30, 5.80) @ 0 deg and R11 (37.95, 14.40) @ 90 deg; C25/C28 nearby; unrelated CAN/LED on left
        u1 = _comp(
            "U1",
            22.0,
            14.0,
            [
                _pad("1", 23.0, 13.0, "SYNC", pin_name="TIM_SYNC"),
                _pad("2", 23.0, 15.0, "SCL", pin_name="I2C_SCL"),
                _pad("3", 21.0, 14.0, "VDD", pin_name="VDD"),
                _pad("4", 21.0, 15.5, "GND", pin_name="GND", pad_type="tht"),
            ],
            locked=True,
            w=4.0,
            h=4.0,
        )
        u2 = _comp(
            "U2",
            40.8,
            9.5,
            [
                _pad("1", 41.05, 10.76, "FS1", pin_name="FSYNC"),
                _pad("2", 39.8, 9.5, "SCL", pin_name="SCL"),
                _pad("3", 41.8, 9.5, "VDD", pin_name="VDD"),
                _pad("4", 41.8, 8.5, "GND", pin_name="GND", pad_type="tht"),
            ],
            locked=True,
            w=3.0,
            h=3.0,
        )
        u3 = _comp(
            "U3",
            40.8,
            17.1,
            [
                _pad("1", 41.05, 18.36, "FS2", pin_name="FSYNC"),
                _pad("2", 39.8, 17.1, "SCL", pin_name="SCL"),
                _pad("3", 41.8, 17.1, "VDD", pin_name="VDD"),
                _pad("4", 41.8, 16.1, "GND", pin_name="GND", pad_type="tht"),
            ],
            locked=True,
            w=3.0,
            h=3.0,
        )
        r10 = _comp("R10", 40.30, 5.80, [_pad("1", 39.55, 5.80, "SYNC"), _pad("2", 41.05, 5.80, "FS1")], rot=0.0, value="33R", w=1.6, h=0.8)
        r11 = _comp("R11", 37.95, 14.40, [_pad("1", 37.95, 13.65, "SYNC"), _pad("2", 37.95, 15.15, "FS2")], rot=90.0, value="33R", w=0.8, h=1.6)
        c25 = _comp("C25", 38.6, 11.2, [_pad("1", 38.6, 10.7, "VDD"), _pad("2", 38.6, 11.7, "GND", pad_type="tht")], value="100nF", w=1.2, h=1.2)
        c28 = _comp("C28", 38.6, 19.0, [_pad("1", 38.6, 18.5, "VDD"), _pad("2", 38.6, 19.5, "GND", pad_type="tht")], value="100nF", w=1.2, h=1.2)
        # Unrelated far-left region (MUST stay protected & untouched!)
        j1 = _comp("J1", 4.0, 14.0, [_pad("1", 4.0, 13.5, "UNREL_SIG"), _pad("2", 4.0, 14.5, "GND", pad_type="tht")], locked=True, w=2.0, h=3.0)
        r99 = _comp("R99", 8.0, 13.5, [_pad("1", 7.25, 13.5, "UNREL_SIG"), _pad("2", 8.75, 13.5, "GND", pad_type="tht")], value="10k", w=1.6, h=0.8)

        tracks = [
            _trk("T_SYNC1", "SYNC", 23.0, 13.0, 39.55, 5.80),
            _trk("T_SYNC2", "SYNC", 23.0, 13.0, 37.95, 13.65),
            # FS1 has 2 vias + detour (5.01+ mm)
            _trk("T_FS1_A", "FS1", 41.05, 5.80, 41.05, 7.20, layer="L1"),
            _trk("T_FS1_B", "FS1", 41.05, 7.20, 41.05, 9.80, layer="L4"),
            _trk("T_FS1_C", "FS1", 41.05, 9.80, 41.05, 10.76, layer="L1"),
            # FS2 has 2 vias + detour (6.37+ mm)
            _trk("T_FS2_A", "FS2", 37.95, 15.15, 37.95, 16.50, layer="L1"),
            _trk("T_FS2_B", "FS2", 37.95, 16.50, 41.05, 17.50, layer="L4"),
            _trk("T_FS2_C", "FS2", 41.05, 17.50, 41.05, 18.36, layer="L1"),
            # SCL clean short
            _trk("T_SCL1", "SCL", 23.0, 15.0, 39.8, 9.5),
            _trk("T_SCL2", "SCL", 39.8, 9.5, 39.8, 17.1),
            # VDD
            _trk("T_VDD1", "VDD", 21.0, 14.0, 38.6, 10.7),
            _trk("T_VDD2", "VDD", 38.6, 10.7, 41.8, 9.5),
            _trk("T_VDD3", "VDD", 38.6, 10.7, 38.6, 18.5),
            _trk("T_VDD4", "VDD", 38.6, 18.5, 41.8, 17.1),
            # Unrelated left net
            _trk("T_UNREL", "UNREL_SIG", 4.0, 13.5, 7.25, 13.5),
        ]
        vias = [
            _via("V_FS1_1", "FS1", 41.05, 7.20),
            _via("V_FS1_2", "FS1", 41.05, 9.80),
            _via("V_FS2_1", "FS2", 37.95, 16.50),
            _via("V_FS2_2", "FS2", 41.05, 17.50),
        ]
        return _snap_4l(
            components=[u1, u2, u3, r10, r11, c25, c28, j1, r99],
            tracks=tracks,
            vias=vias,
            mechanical_locks=[
                {"designator": "U1", "x": 22.0, "y": 14.0, "rotation": 0.0},
                {"designator": "U2", "x": 40.8, "y": 9.5, "rotation": 0.0},
                {"designator": "U3", "x": 40.8, "y": 17.1, "rotation": 0.0},
                {"designator": "J1", "x": 4.0, "y": 14.0, "rotation": 0.0},
            ],
            extra={
                "seriesComponents": [
                    {"designator": "R10", "role": "series_termination", "direction": ["SYNC", "FS1"], "sourceEndpoint": "U1.1"},
                    {"designator": "R11", "role": "series_termination", "direction": ["SYNC", "FS2"], "sourceEndpoint": "U1.1"},
                ]
            },
        )

    def test_cp4_feedback_4_variants_regressions_protected_digest_and_advisory_fallback(self):
        snap = self._build_fsync_board()
        fb_input = {
            "affectedNets": ["FS1", "FS2"],
            "blockedEndpoints": [
                {"net": "FS1", "pad": "U2.1", "xMm": 41.05, "yMm": 10.76, "reason": "R10 vertical detour + 2 vias"},
                {"net": "FS2", "pad": "U3.1", "xMm": 41.05, "yMm": 18.36, "reason": "R11 90deg exit blocked + 2 vias"},
            ],
            "viaHops": [
                {"net": "FS1", "xMm": 41.05, "yMm": 7.20},
                {"net": "FS2", "xMm": 37.95, "yMm": 16.50},
            ],
        }

        # 1. Feedback infers movable resistors (R10/R11), coupled caps (C25/C28), local region & protected objects
        fb = analyze_cp4_blockage_feedback(snap, cp4_evidence=fb_input)
        mov_res = {m["designator"] for m in fb["movableResistors"]}
        self.assertIn("R10", mov_res)
        self.assertIn("R11", mov_res)
        self.assertIn("U2", fb["protectedComponents"])
        self.assertIn("U3", fb["protectedComponents"])
        self.assertIn("J1", fb["protectedComponents"])
        self.assertIn("UNREL_SIG", fb["untouchedUnrelatedNets"])

        # 2. Without trial_router -> advisory_only_no_router (never mutates user design)
        adv = co_optimize_from_cp4_feedback(snap, cp4_evidence=fb_input, seed=42, trial_router=None)
        self.assertEqual(adv["mode"], "advisory_only_no_router")
        self.assertFalse(adv["userDesignModified"])
        self.assertEqual({v["mode"] for v in adv["variants"]}, {"baseline", "move_resistors_only", "move_resistors_and_caps", "reroute_only"})
        self.assertEqual(adv["recommendedCandidateId"], "baseline")

        # 3. With isolated-copy trial_router: move_resistors_and_caps improves FS1/FS2 to 0 vias on L1,
        #    while slightly elongating SCL (explicitly tracked in `regressions`!), and reroute_only violates
        #    unrelated net UNREL_SIG (must be REJECTED by protected digest gate!).
        def _mock_router(iso_snap, scope):
            mode = scope.get("cooptMode")
            s = copy.deepcopy(iso_snap)
            s.pop("contentDigest", None)
            if mode == "reroute_only":
                # Deliberately tamper with UNREL_SIG outside local window -> MUST BE REJECTED!
                for t in s["tracks"]:
                    if t["net"] == "UNREL_SIG":
                        t["x2Mm"] = 7.25
                        t["y2Mm"] = 14.5
                return {"status": "completed", "snapshot": s}
            if mode in ("move_resistors_only", "move_resistors_and_caps"):
                r10_p = {p["pad"]: p for c in s["components"] if c["designator"] == "R10" for p in c["pads"]}
                r11_p = {p["pad"]: p for c in s["components"] if c["designator"] == "R11" for p in c["pads"]}
                new_tracks = [t for t in s["tracks"] if t["net"] not in ("FS1", "FS2", "SYNC", "SCL")]
                new_tracks.extend(
                    [
                        _trk("T_S1", "SYNC", 23.0, 13.0, r10_p["1"]["xMm"], r10_p["1"]["yMm"]),
                        _trk("T_S2", "SYNC", 23.0, 13.0, r11_p["1"]["xMm"], r11_p["1"]["yMm"]),
                        _trk("T_FS1_DIR", "FS1", r10_p["2"]["xMm"], r10_p["2"]["yMm"], 41.05, 10.76, layer="L1"),
                        _trk("T_FS2_DIR", "FS2", r11_p["2"]["xMm"], r11_p["2"]["yMm"], 41.05, 18.36, layer="L1"),
                        # Slight SCL detour (cost trade-off like B1->B2!)
                        _trk("T_SCL_1A", "SCL", 23.0, 15.0, 32.0, 13.0, layer="L1"),
                        _trk("T_SCL_1B", "SCL", 32.0, 13.0, 39.8, 9.5, layer="L1"),
                        _trk("T_SCL_2", "SCL", 39.8, 9.5, 39.8, 17.1, layer="L1"),
                    ]
                )
                s["tracks"] = new_tracks
                s["vias"] = []
                return {"status": "completed", "snapshot": s}
            return {"status": "completed", "snapshot": s}

        res1 = co_optimize_from_cp4_feedback(snap, cp4_evidence=fb_input, seed=42, trial_router=_mock_router)
        res2 = co_optimize_from_cp4_feedback(snap, cp4_evidence=fb_input, seed=42, trial_router=_mock_router)
        # Reproducible under fixed seed
        self.assertEqual(res1["recommendedCandidateId"], res2["recommendedCandidateId"])
        by_mode = {v["mode"]: v for v in res1["variants"]}
        # reroute_only tampered with UNREL_SIG -> MUST be rejected
        self.assertFalse(by_mode["reroute_only"]["accepted"])
        self.assertTrue(any("UNREL_SIG" in r or "unrelated" in r.lower() for r in by_mode["reroute_only"]["rejectionReasons"]))
        # move_resistors_and_caps accepted, shows improvements & explicit SCL regression if SCL grew
        self.assertTrue(by_mode["move_resistors_and_caps"]["accepted"])
        self.assertGreater(len(by_mode["move_resistors_and_caps"]["improvements"]), 0)
        self.assertTrue(any("scl" in json.dumps(r).lower() or "i2c" in json.dumps(r).lower() for r in by_mode["move_resistors_and_caps"]["regressions"]))

        # 4. explore_layout_candidates integrates cp4_feedback seamlessly
        exp = explore_layout_candidates(snap, seed=42, cp4_feedback=fb_input)
        self.assertIn("cp4CoOptimization", exp)
        self.assertEqual(exp["cp4CoOptimization"]["mode"], "advisory_only_no_router")


class TestIssue32DecouplingPairing(unittest.TestCase):
    """Issue #32: Multi-supply-pin decoupling pairing, shared auth, bulk cap, CP4 detour/open GND, 20/20 block."""

    def _build_two_vdd_board(self, *, c2_x=7.0, with_copper=False, detour_c1=False, open_c2_gnd=False, bulk_c2=False, explicit_pairs=None, shared_caps=None):
        u1 = _comp(
            "U1",
            10.0,
            5.0,
            [
                _pad("1", 5.0, 5.0, "VDD", pin_name="VDD1"),
                _pad("2", 15.0, 5.0, "VDD", pin_name="VDD2"),
                _pad("3", 10.0, 8.0, "GND", pin_name="GND", pad_type="tht"),
            ],
            w=12.0,
            h=5.0,
        )
        c1 = _comp("C1", 6.0, 4.0, [_pad("1", 6.0, 5.0, "VDD"), _pad("2", 6.0, 3.0, "GND", pad_type="tht")], value="100nF", w=1.0, h=2.4)
        c2_gnd_type = "smd" if open_c2_gnd else "tht"
        c2 = _comp(
            "C2",
            c2_x,
            4.0,
            [_pad("1", c2_x, 5.0, "VDD"), _pad("2", c2_x, 3.0, "GND", pad_type=c2_gnd_type)],
            value="10uF" if bulk_c2 else "100nF",
            w=1.0,
            h=2.4,
        )
        tracks = []
        if with_copper:
            if detour_c1:
                # Pad center distance is only 1.0 mm, but copper detours 16 mm!
                tracks.extend(
                    [
                        _trk("T_D1", "VDD", 5.0, 5.0, 5.0, 12.5),
                        _trk("T_D2", "VDD", 5.0, 12.5, 6.0, 12.5),
                        _trk("T_D3", "VDD", 6.0, 12.5, 6.0, 5.0),
                    ]
                )
            else:
                tracks.append(_trk("T_C1", "VDD", 5.0, 5.0, 6.0, 5.0))
            tracks.append(_trk("T_C2", "VDD", 6.0, 5.0, c2_x, 5.0))
            tracks.append(_trk("T_U2", "VDD", c2_x, 5.0, 15.0, 5.0))

        extra = {}
        if explicit_pairs is not None:
            extra["decouplingPairs"] = explicit_pairs
        if shared_caps is not None:
            extra.setdefault("decouplingConfig", {})["sharedCaps"] = shared_caps

        return _snap_4l(components=[u1, c1, c2], tracks=tracks, extra=extra)

    def test_unpaired_vs_paired_vs_shared_and_cp4_counterexamples(self):
        # 1. Unpaired at CP3 (2nd cap moved to (7,5)): U1.2 is unpaired & cannot get full 20/20 placement!
        s_unp = self._build_two_vdd_board(c2_x=7.0, with_copper=False)
        d_unp = analyze_decoupling_pairing(s_unp, stage="CP3")
        self.assertEqual(d_unp["requiredPowerPinCount"], 2)
        self.assertEqual(d_unp["confirmedPairCount"], 0)
        self.assertEqual(d_unp["unpairedPinCount"], 2)
        self.assertFalse(d_unp["decouplingPassed"])
        sc_unp = score_pcb(s_unp, stage="CP3")
        place_earned = sum(m["earnedPoints"] for m in sc_unp["softMetrics"] if m["category"] == "placement")
        self.assertLess(place_earned, 20.0)

        # 2. Explicit 1-to-1 pairing at CP3 -> verified_paired, advisory distance never becomes hard limit
        s_pair = self._build_two_vdd_board(
            c2_x=16.0,
            with_copper=False,
            explicit_pairs=[
                {"icPowerPad": "U1.1", "capDesignator": "C1"},
                {"icPowerPad": "U1.2", "capDesignator": "C2"},
            ],
        )
        d_pair = analyze_decoupling_pairing(s_pair, stage="CP3")
        self.assertEqual(d_pair["confirmedPairCount"], 2)
        self.assertTrue(d_pair["decouplingPassed"])
        for adv in d_pair["advisories"]:
            self.assertFalse(adv["isHardLimit"])

        # 3. Shared capacitor WITHOUT authorization -> conflict; WITH authorization -> allowed
        s_share_unauth = self._build_two_vdd_board(
            c2_x=7.0,
            explicit_pairs=[
                {"icPowerPad": "U1.1", "capDesignator": "C1"},
                {"icPowerPad": "U1.2", "capDesignator": "C1"},
            ],
        )
        d_sh_no = analyze_decoupling_pairing(s_share_unauth, stage="CP3")
        self.assertGreaterEqual(len(d_sh_no["conflicts"]), 1)
        self.assertFalse(d_sh_no["decouplingPassed"])

        s_share_auth = self._build_two_vdd_board(
            c2_x=7.0,
            explicit_pairs=[
                {"icPowerPad": "U1.1", "capDesignator": "C1", "sharedAllowed": True},
                {"icPowerPad": "U1.2", "capDesignator": "C1", "sharedAllowed": True},
            ],
        )
        d_sh_yes = analyze_decoupling_pairing(s_share_auth, stage="CP3")
        self.assertEqual(len(d_sh_yes["conflicts"]), 0)
        self.assertTrue(d_sh_yes["decouplingPassed"])

        # 4. CP4 counterexamples: (a) near pad but long copper detour, (b) open/floating cap GND, (c) bulk cap
        s_detour = self._build_two_vdd_board(
            c2_x=16.0,
            with_copper=True,
            detour_c1=True,
            explicit_pairs=[{"icPowerPad": "U1.1", "capDesignator": "C1"}, {"icPowerPad": "U1.2", "capDesignator": "C2"}],
        )
        d_det = analyze_decoupling_pairing(s_detour, stage="CP4")
        self.assertTrue(any(f["code"] == "NEAR_PAD_LONG_COPPER_DETOUR" for f in d_det["cp4Findings"]))
        self.assertFalse(d_det["decouplingPassed"])

        s_open_gnd = self._build_two_vdd_board(
            c2_x=16.0,
            with_copper=True,
            open_c2_gnd=True,
            explicit_pairs=[{"icPowerPad": "U1.1", "capDesignator": "C1"}, {"icPowerPad": "U1.2", "capDesignator": "C2"}],
        )
        d_og = analyze_decoupling_pairing(s_open_gnd, stage="CP4")
        self.assertTrue(any(f["code"] == "CAP_GND_OPEN_OR_FLOATING" for f in d_og["cp4Findings"]))
        self.assertFalse(d_og["decouplingPassed"])

        s_bulk = self._build_two_vdd_board(c2_x=16.0, bulk_c2=True)
        d_bulk = analyze_decoupling_pairing(s_bulk, stage="CP3")
        self.assertTrue(any(b["designator"] == "C2" for b in d_bulk["bulkCapCandidates"]))


class TestIssue33SensorLayout(unittest.TestCase):
    """Issue #33: Dual-IMU lever arm kinematics + magnetometer CRST/fastener material + revision alerts."""

    def _build_sensor_board(self, *, u3_y=17.1, c32_material="non_magnetic_np0", c32_nonmag=True, c32_pulse=True, c32_mpn="C0G_NM_2U2", fastener_mat="brass_non_magnetic"):
        u2 = _comp("U2", 40.8, 9.5, [_pad("1", 40.8, 9.5, "VDD"), _pad("2", 40.8, 10.2, "GND", pad_type="tht")], value="ICM42688P", extra={"componentRole": "imu"})
        u3 = _comp("U3", 40.8, u3_y, [_pad("1", 40.8, u3_y, "VDD"), _pad("2", 40.8, u3_y + 0.7, "GND", pad_type="tht")], value="ICM42688P", extra={"componentRole": "imu"})
        u4 = _comp(
            "U4",
            50.0,
            14.0,
            [_pad("1", 49.5, 14.0, "MAG_CRST", pin_name="CRST"), _pad("2", 50.5, 14.0, "GND", pad_type="tht")],
            value="BMM350",
            extra={"componentRole": "magnetometer"},
        )
        c32 = _comp(
            "C32",
            48.2,
            14.0,
            [_pad("1", 48.5, 14.0, "MAG_CRST"), _pad("2", 47.9, 14.0, "GND", pad_type="tht")],
            value="2.2uF",
            mpn=c32_mpn,
            material=c32_material,
            extra={"nonMagneticVerified": c32_nonmag, "pulseCurrentCapable": c32_pulse},
        )
        return _snap_4l(
            components=[u2, u3, u4, c32],
            tracks=[_trk("T_CRST", "MAG_CRST", 48.5, 14.0, 49.5, 14.0)],
            extra={
                "fasteners": [{"id": "H1", "xMm": 51.0, "yMm": 16.0, "material": fastener_mat}],
            },
        )

    def test_dual_imu_centripetal_kinematics_magnetometer_and_revision_diff(self):
        snap_a = self._build_sensor_board()

        # 1. Angular velocity 1000 deg/s perpendicular to Y baseline (along Z: [0,0,1000]):
        #    |w x (w x r)| = (1000 * pi / 180)^2 * 0.0076 m = 2.3150 m/s^2!
        res_perp = audit_sensor_layout(
            snap_a,
            mechanical_specs={"imuAxisSpecs": [{"designator": "U2"}, {"designator": "U3"}]},
            magnetometer_specs=[{"designator": "U4", "crstCapDesignator": "C32"}],
            motion_envelope={"angularVelocityDegS": [0.0, 0.0, 1000.0], "angularAccelerationDegS2": [0.0, 0.0, 500.0]},
        )
        pair = res_perp["imuPairs"][0]
        self.assertAlmostEqual(pair["baselineDistanceMm"], 7.6, places=4)
        self.assertTrue(pair["sensingCenterEstimated"])
        expected_cent = ((1000.0 * math.pi / 180.0) ** 2) * 0.0076
        self.assertAlmostEqual(pair["centripetalAccelDiffMagMs2"], expected_cent, places=3)
        self.assertAlmostEqual(pair["centripetalAccelDiffMagMs2"], 2.315, places=2)
        self.assertGreater(pair["tangentialAccelDiffMagMs2"], 0.0)

        # 2. Angular velocity PARALLEL to baseline (along Y: [0, 1000, 0]) -> centripetal diff == 0.0!
        res_par = audit_sensor_layout(
            snap_a,
            mechanical_specs={"imuAxisSpecs": [{"designator": "U2"}, {"designator": "U3"}]},
            motion_envelope={"angularVelocityDegS": [0.0, 1000.0, 0.0]},
        )
        self.assertAlmostEqual(res_par["imuPairs"][0]["centripetalAccelDiffMagMs2"], 0.0, places=5)

        # 3. Missing motion envelope -> does NOT fail; static geometry disclaims magnetic/vibration/temp-drift!
        res_no_env = audit_sensor_layout(
            snap_a,
            mechanical_specs={"imuAxisSpecs": [{"designator": "U2"}, {"designator": "U3"}]},
            magnetometer_specs=[{"designator": "U4", "crstCapDesignator": "C32"}],
        )
        self.assertTrue(res_no_env["ok"])
        self.assertEqual(res_no_env["imuPairs"][0]["motionEnvelopeStatus"], "unverified_missing_motion_envelope")
        for claim in ("magnetic_accuracy", "vibration_rating", "temperature_drift"):
            self.assertIn(claim, res_no_env["unverifiedPhysicalClaims"])

        # 4. Revision B: move U3 by 1 mm in Y, swap C32 to same-footprint unknown material, fastener to unknown -> alerts!
        snap_b = self._build_sensor_board(u3_y=18.1, c32_material=None, c32_nonmag=None, c32_pulse=None, c32_mpn="GENERIC_2U2", fastener_mat="unknown")
        res_b = audit_sensor_layout(
            snap_b,
            mechanical_specs={"imuAxisSpecs": [{"designator": "U2"}, {"designator": "U3"}]},
            magnetometer_specs=[{"designator": "U4", "crstCapDesignator": "C32"}],
        )
        self.assertEqual(res_b["magnetometerAudits"][0]["crstCapacitors"][0]["verificationStatus"], "unverified")
        self.assertEqual(res_b["magnetometerAudits"][0]["fasteners"][0]["verificationStatus"], "unverified")
        alerts = compare_sensor_revisions(res_no_env["revisionFingerprint"], res_b["revisionFingerprint"])
        codes = {a["code"] for a in alerts}
        self.assertIn("FIRMWARE_CALIBRATION_RECHECK_REQUIRED", codes)
        self.assertIn("DUAL_IMU_LEVER_ARM_CHANGED", codes)
        self.assertIn("SENSOR_MATERIAL_CHANGE_REVIEW_REQUIRED", codes)

        # Also verify end-to-end compare_pcb_revisions propagates sensorRevisionAlerts!
        ms = {"imuAxisSpecs": [{"designator": "U2"}, {"designator": "U3"}], "magnetometers": [{"designator": "U4", "crstCapDesignator": "C32"}]}
        rev_a = generate_pcb_review(snap_a, revision_label="revA", assembly_profile="robot_board", mechanical_specs=ms)
        rev_b = generate_pcb_review(snap_b, revision_label="revB", assembly_profile="robot_board", mechanical_specs=ms)
        diff_ab = compare_pcb_revisions(rev_a, rev_b)
        diff_codes = {a["code"] for a in diff_ab["sensorRevisionAlerts"]}
        self.assertIn("FIRMWARE_CALIBRATION_RECHECK_REQUIRED", diff_codes)
        self.assertIn("SENSOR_MATERIAL_CHANGE_REVIEW_REQUIRED", diff_codes)


class TestIssue34ViaInPad(unittest.TestCase):
    """Issue #34: DRC-independent SMT Via-in-Pad (D2.2 2.05x2.19 mm, shapes, exemptions, external vias)."""

    def _build_d2_board(self, vias, *, fab_process=None, pad_shape="rect", pad_rot=0.0, pad_poly=None, thermal=False):
        d2 = _comp(
            "D2",
            11.50,
            2.50,
            [_pad("2", 11.50, 2.50, "GND", layer="L1", w=2.05, h=2.19, shape=pad_shape, rot=pad_rot, polygon=pad_poly, thermal=thermal)],
            w=3.0,
            h=3.0,
        )
        extra = {"fabricationProcess": fab_process} if fab_process else {}
        return _snap_4l(components=[d2], vias=vias, drc_errors=0, unrouted_nets=0, extra=extra)

    def test_d2_center_edge_clear_filled_capped_shapes_blind_and_external_vias(self):
        ext_vias = [_via("V_EXT1", "GND", 15.0, 2.50), _via("V_EXT2", "GND", 16.5, 2.50)]

        # 1. Center inside pad even with 2 external GND vias & DRC=0 -> DRILL_IN_SMT_PAD!
        s_center = self._build_d2_board(ext_vias + [_via("V_INPAD", "GND", 11.50, 2.50)])
        r_center = audit_via_in_pad(s_center)
        self.assertFalse(r_center["ok"])
        self.assertTrue(r_center["drcIndependent"])
        self.assertTrue(r_center["autoDeleteForbidden"])
        self.assertEqual(r_center["summary"]["drillInPadCount"], 1)
        f0 = r_center["findings"][0]
        self.assertEqual(f0["code"], "DRILL_IN_SMT_PAD")
        self.assertEqual(f0["padRef"], "D2.2")
        self.assertEqual(f0["externalSameNetVias"], ["V_EXT1", "V_EXT2"])
        self.assertTrue(f0["autoDeleteForbidden"])

        # 2. Center just outside pad (x = 11.50 + 1.025 + 0.22 = 12.745 -> drill radius 0.1524 clear, ring radius 0.3048 overlaps!)
        s_ring = self._build_d2_board(ext_vias + [_via("V_RING", "GND", 12.745, 2.50)])
        r_ring = audit_via_in_pad(s_ring)
        self.assertFalse(r_ring["ok"])
        self.assertEqual(r_ring["summary"]["drillInPadCount"], 0)
        self.assertEqual(r_ring["summary"]["annularRingOverlapCount"], 1)
        self.assertEqual(r_ring["findings"][0]["code"], "VIA_RING_OVERLAPS_SMT_PAD")

        # 3. Completely clear (x = 13.0) -> PASS
        s_clear = self._build_d2_board(ext_vias + [_via("V_CLR", "GND", 13.0, 2.50)])
        r_clear = audit_via_in_pad(s_clear)
        self.assertTrue(r_clear["ok"])
        self.assertEqual(r_clear["summary"]["findingCount"], 0)

        # 4. Confirmed IPC-4761 Type VII filled & capped VIP -> exempted, ok=True
        s_vip_ok = self._build_d2_board(
            ext_vias + [_via("V_VIP", "GND", 11.50, 2.50, via_type="filled_and_capped")],
            fab_process={"vippoAllowed": True, "viaInPadType": "IPC-4761-VII", "filledAndCappedConfirmed": True},
        )
        r_vip_ok = audit_via_in_pad(s_vip_ok)
        self.assertTrue(r_vip_ok["ok"])
        self.assertEqual(r_vip_ok["summary"]["exemptedVipCount"], 1)

        # 5. Thermal pad via with confirmed thermalPadViasAllowed -> separated into thermalPadVias
        s_therm = self._build_d2_board([_via("V_TH", "GND", 11.50, 2.50)], thermal=True, fab_process={"thermalPadViasAllowed": True})
        r_therm = audit_via_in_pad(s_therm)
        self.assertTrue(r_therm["ok"])
        self.assertEqual(r_therm["summary"]["thermalPadViaCount"], 1)

        # 6. Blind via only on L3-L4 does NOT intersect Top (L1) SMT pad!
        s_blind = self._build_d2_board([_via("V_BLIND", "GND", 11.50, 2.50, layers=("L3", "L4"))])
        r_blind = audit_via_in_pad(s_blind)
        self.assertTrue(r_blind["ok"])

        # 7. Rotated rectangle (45 deg), circle, oval, and custom polygon pads
        for shape, rot, poly in (
            ("rect", 45.0, None),
            ("circle", 0.0, None),
            ("oval", 30.0, None),
            ("polygon", 0.0, _rect_poly(10.5, 1.5, 12.5, 3.5)),
        ):
            s_sh = self._build_d2_board([_via("V_SH", "GND", 11.50, 2.50)], pad_shape=shape, pad_rot=rot, pad_poly=poly)
            r_sh = audit_via_in_pad(s_sh)
            self.assertFalse(r_sh["ok"], f"shape={shape} rot={rot} should catch via in pad")


class TestIssue35ProjectPersistence(unittest.TestCase):
    """Issue #35: Canonical open-path guard, post-save .eprj3 tree audit, cross-session reopen consistency."""

    def test_path_guard_tree_anomalies_and_reopen_consistency(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "allowed_projects"
            proj = root / "BoardB2"
            (proj / "pcb").mkdir(parents=True)
            (proj / "work" / "tmp").mkdir(parents=True)
            eprj = proj / "BoardB2.eprj3"
            eprj.write_text('{"name":"BoardB2","version":"3.0"}\n', encoding="utf-8")
            pcb_ok = proj / "pcb" / "PCB1.epcb2"
            pcb_ok.write_text('["DOCHEAD",{"uuid":"u-pcb-001"}]\n' + "X" * 1200 + "\n", encoding="utf-8")

            # 1. Normal canonical path -> PASS, zero false positives
            g_ok = validate_open_project_path(str(eprj), allowed_roots=[str(root)])
            self.assertTrue(g_ok["ok"])
            a_ok = audit_project_persistence(proj)
            self.assertTrue(a_ok["ok"])
            self.assertFalse(a_ok["exportBlocked"])

            # 2. Relative traversal `..` -> REJECTED!
            bad_rel = str(proj / "work" / "tmp" / ".." / ".." / "BoardB2.eprj3")
            g_rel = validate_open_project_path(bad_rel, allowed_roots=[str(root)])
            self.assertFalse(g_rel["ok"])
            self.assertEqual(g_rel["code"], "RELATIVE_PARENT_SEGMENT_BLOCKED")

            # 3. Symlink escape outside allowed_roots -> REJECTED!
            outside = Path(td) / "outside_secret"
            outside.mkdir()
            outside_eprj = outside / "Other.eprj3"
            outside_eprj.write_text("{}", encoding="utf-8")
            sym = root / "escape_link.eprj3"
            sym.symlink_to(outside_eprj)
            g_sym = validate_open_project_path(str(sym), allowed_roots=[str(root)])
            self.assertFalse(g_sym["ok"])
            self.assertEqual(g_sym["code"], "OUTSIDE_ALLOWED_ROOTS")

            # 4. Simulated corrupted post-save tree: 312 B empty-shell target + duplicate UUID inside nested absolute path!
            pcb_ok.write_text('["DOCHEAD",{"uuid":"u-pcb-001"}]\n' + "A" * 270, encoding="utf-8")  # <= 512 bytes
            nested_dir = proj / "var" / "nested_copy" / "pcb"
            nested_dir.mkdir(parents=True)
            nested_pcb = nested_dir / "PCB1.epcb2"
            nested_pcb.write_text('["DOCHEAD",{"uuid":"u-pcb-001"}]\n' + "Z" * 4000 + "\n", encoding="utf-8")

            orig_shell_bytes = pcb_ok.read_bytes()
            a_bad = audit_project_persistence(proj)
            self.assertFalse(a_bad["ok"])
            self.assertTrue(a_bad["exportBlocked"])
            self.assertTrue(a_bad["silentOverwriteForbidden"])
            codes = {x["code"] for x in a_bad["anomalies"]}
            self.assertIn("EMPTY_SHELL_TARGET_PCB", codes)
            self.assertIn("DUPLICATE_DOCUMENT_UUID", codes)
            self.assertIn("NESTED_ABSOLUTE_PATH_ARTIFACT", codes)
            self.assertGreater(len(a_bad["recoveryInfo"]), 0)
            # Read-only guarantee: original file untouched!
            self.assertEqual(pcb_ok.read_bytes(), orig_shell_bytes)

            # 5. Reopen consistency: 4-layer saved vs 2-layer reopened (even with API true & single-file format valid!) -> FAIL!
            exp_4l = {
                "copperLayerCount": 4,
                "copperLayerOrder": ["top", "in1", "in2", "bottom"],
                "dielectricThicknessesMm": [0.2, 1.074, 0.2],
                "componentCount": 45,
                "trackCount": 210,
                "arcCount": 4,
                "viaCount": 108,
                "apiSaveReturnedTrue": True,
                "singleFileFormatValid": True,
            }
            got_2l = {
                "copperLayerCount": 2,
                "copperLayerOrder": ["top", "bottom"],
                "dielectricThicknessesMm": [1.53],
                "componentCount": 45,
                "trackCount": 190,
                "arcCount": 4,
                "viaCount": 108,
                "apiSaveReturnedTrue": True,
                "singleFileFormatValid": True,
            }
            reopen_bad = verify_reopen_consistency(exp_4l, got_2l)
            self.assertFalse(reopen_bad["ok"])
            self.assertTrue(reopen_bad["apiTrueInsufficient"])
            self.assertTrue(reopen_bad["singleFileFormatValidInsufficient"])
            mcodes = {m["code"] for m in reopen_bad["mismatches"]}
            self.assertIn("STACKUP_LAYER_COUNT_MISMATCH", mcodes)
            self.assertIn("STACKUP_DIELECTRIC_THICKNESS_MISMATCH", mcodes)
            self.assertIn("REOPEN_TRACK_COUNT_MISMATCH", mcodes)

            reopen_ok = verify_reopen_consistency(exp_4l, exp_4l)
            self.assertTrue(reopen_ok["ok"])


class TestIssue36ExcellonDrillAudit(unittest.TestCase):
    """Issue #36: Excellon physical-hole dedup (6->4 & 225->117), Via subset, conflicts, slots, CAM review."""

    def _make_metric_drl(self, tools, hits_by_tool):
        lines = ["M48", ";FILE_FORMAT=3:3", "METRIC,TZ"]
        for tcode, diam in tools:
            lines.append(f"{tcode}C{diam:.5f}")
        lines.append("%")
        for tcode, hits in hits_by_tool:
            lines.append(tcode)
            for h in hits:
                if len(h) == 4:
                    lines.append(f"X{h[0]:.3f}Y{h[1]:.3f}G85X{h[2]:.3f}Y{h[3]:.3f}")
                else:
                    lines.append(f"X{h[0]:.3f}Y{h[1]:.3f}")
        lines.append("M30")
        return "\n".join(lines) + "\n"

    def test_synthetic_6_to_4_b2_225_to_117_conflicts_slots_and_cli_gerber(self):
        # 1. Exact Issue #36 synthetic repro: 6 drill records -> 4 physical holes, 2 duplicates, Via subset!
        pth = self._make_metric_drl(
            [("T01", 0.3048), ("T02", 1.10002)],
            [("T01", [(1.0, 1.0), (2.0, 2.0)]), ("T02", [(3.0, 3.0)])],
        )
        via = self._make_metric_drl(
            [("T01", 0.3048)],
            [("T01", [(1.0, 1.0), (2.0, 2.0)])],
        )
        npth = self._make_metric_drl(
            [("T01", 2.2)],
            [("T01", [(5.0, 5.0)])],
        )
        rep = audit_excellon_files(
            [
                ("Drill_PTH_Through.DRL", pth),
                ("Drill_PTH_Through_Via.DRL", via),
                ("Drill_NPTH_Through.DRL", npth),
            ]
        )
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["readOnly"])
        self.assertTrue(rep["autoDeleteForbidden"])
        self.assertEqual(rep["totalDrillRecordCount"], 6)
        self.assertEqual(rep["uniquePhysicalHoleCount"], 4)
        self.assertEqual(rep["duplicateRecordCount"], 2)
        self.assertEqual(rep["pthPhysicalHoleCount"], 3)
        self.assertEqual(rep["npthPhysicalHoleCount"], 1)
        self.assertTrue(
            any(
                sr["subsetFile"] == "Drill_PTH_Through_Via.DRL" and sr["supersetFile"] == "Drill_PTH_Through.DRL" and sr["matchedPhysicalHoles"] == 2
                for sr in rep["subsetRelationships"]
            )
        )

        # 2. B2 scale: 113 PTH (108 vias + 5 headers) + 108 Via + 4 NPTH = 225 records -> 117 unique physical holes!
        via_coords = [(round(2.0 + (i % 18) * 2.0, 3), round(2.0 + (i // 18) * 3.0, 3)) for i in range(108)]
        hdr_coords = [(45.0, round(4.0 + i * 2.54, 3)) for i in range(5)]
        mnt_coords = [(3.0, 3.0), (51.0, 3.0), (51.0, 25.0), (3.0, 25.0)]
        b2_rep = audit_excellon_files(
            [
                ("Drill_PTH_Through.DRL", self._make_metric_drl([("T01", 0.3048), ("T02", 1.1)], [("T01", via_coords), ("T02", hdr_coords)])),
                ("Drill_PTH_Through_Via.DRL", self._make_metric_drl([("T01", 0.3048)], [("T01", via_coords)])),
                ("Drill_NPTH_Through.DRL", self._make_metric_drl([("T01", 2.2)], [("T01", mnt_coords)])),
            ]
        )
        self.assertEqual(b2_rep["totalDrillRecordCount"], 225)
        self.assertEqual(b2_rep["uniquePhysicalHoleCount"], 117)
        self.assertEqual(b2_rep["duplicateRecordCount"], 108)
        self.assertEqual(b2_rep["viaSubsetPhysicalHoleCount"], 108)

        # 3. Conflicts: different diameter or plating or layer span MUST NOT be blindly merged!
        conf_rep = audit_excellon_files(
            [
                ("Drill_PTH_Through.DRL", self._make_metric_drl([("T01", 0.3)], [("T01", [(1.0, 1.0), (2.0, 2.0)])])),
                ("Drill_PTH_Through_Extra.DRL", self._make_metric_drl([("T01", 0.8)], [("T01", [(1.0, 1.0)])])),
                ("Drill_NPTH_Through.DRL", self._make_metric_drl([("T01", 0.3)], [("T01", [(2.0, 2.0)])])),
                ("Drill_PTH_L1-L2.DRL", self._make_metric_drl([("T01", 0.3)], [("T01", [(1.0, 1.0)])])),
            ]
        )
        self.assertFalse(conf_rep["ok"])
        self.assertTrue(conf_rep["camReviewRequired"])
        ccodes = {c["code"] for c in conf_rep["conflicts"]}
        self.assertIn("DRILL_DIAMETER_CONFLICT", ccodes)
        self.assertIn("DRILL_PLATING_CONFLICT", ccodes)
        # Same XY on different layer span (L1-L2 vs through) stays a separate physical hole (not merged!)
        self.assertEqual(conf_rep["uniquePhysicalHoleCount"], 5)

        # 4. G85 slot + INCH TZ parsing + unconfirmed format CAM review
        slot_rep = audit_excellon_files(
            [("Drill_NPTH_Slots.DRL", self._make_metric_drl([("T01", 1.0)], [("T01", [(10.0, 10.0, 14.0, 10.0)])]))]
        )
        self.assertEqual(slot_rep["slotCount"], 1)
        self.assertEqual(slot_rep["uniquePhysicalHoleCount"], 1)

        ambig_rep = audit_excellon_files([("Mystery.DRL", "M48\nT01C0.3\n%\nT01\nX001000Y002000\nM30\n")])
        self.assertFalse(ambig_rep["formatConfirmed"])
        self.assertTrue(ambig_rep["camReviewRequired"])

        # 5. End-to-end CLI `gerber sample.zip --layers 4 --smt --text` on a 4-layer Gerber ZIP
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / "sample_4l.zip"
            outline_gbr = "%MOMM*%\n%FSLAX36Y36*%\nX0Y0D02*\nX54000000Y0D01*\nX54000000Y28000000D01*\nX0Y28000000D01*\nX0Y0D01*\nM02*\n"
            dummy_gbr = "%MOMM*%\n%FSLAX36Y36*%\nX1000000Y1000000D02*\nX5000000Y5000000D01*\nM02*\n"
            with zipfile.ZipFile(zp, "w") as zf:
                for name in (
                    "Gerber_TopLayer.GTL",
                    "Gerber_InnerLayer1.G1",
                    "Gerber_InnerLayer2.G2",
                    "Gerber_BottomLayer.GBL",
                    "Gerber_TopSolderMaskLayer.GTS",
                    "Gerber_BottomSolderMaskLayer.GBS",
                    "Gerber_TopSilkscreenLayer.GTO",
                    "Gerber_BottomSilkscreenLayer.GBO",
                    "Gerber_TopPasteMaskLayer.GTP",
                    "Gerber_BottomPasteMaskLayer.GBP",
                ):
                    zf.writestr(name, dummy_gbr)
                zf.writestr("Gerber_BoardOutlineLayer.GKO", outline_gbr)
                zf.writestr("Drill_PTH_Through.DRL", pth)
                zf.writestr("Drill_PTH_Through_Via.DRL", via)
                zf.writestr("Drill_NPTH_Through.DRL", npth)

            orig_zip_bytes = zp.read_bytes()
            p_json = subprocess.run(
                [sys.executable, str(AUDIT_CLI), "gerber", str(zp), "--layers", "4", "--smt"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_json.returncode, 0, p_json.stderr)
            out = json.loads(p_json.stdout)
            self.assertEqual(out["drillRecordCount"], 6)
            self.assertEqual(out["uniquePhysicalHoleCount"], 4)
            self.assertEqual(out["duplicateRecordCount"], 2)
            # Read-only guarantee: ZIP file bytes unchanged
            self.assertEqual(zp.read_bytes(), orig_zip_bytes)

            p_txt = subprocess.run(
                [sys.executable, str(AUDIT_CLI), "gerber", str(zp), "--layers", "4", "--smt", "--text"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_txt.returncode, 0, p_txt.stderr)
            self.assertIn("4", p_txt.stdout)
            self.assertIn("6", p_txt.stdout)


class TestPhase3NewCliSubcommands(unittest.TestCase):
    """Smoke-test all 4 new Phase-3 CLI subcommands end-to-end."""

    def test_via_in_pad_sensor_audit_decoupling_audit_and_project_audit_cli(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            snap = _snap_4l(
                components=[
                    _comp("D2", 11.5, 2.5, [_pad("2", 11.5, 2.5, "GND", w=2.05, h=2.19)]),
                    _comp("U2", 40.8, 9.5, [_pad("1", 40.8, 9.5, "VDD", pin_name="VDD"), _pad("2", 40.8, 10.5, "GND", pad_type="tht")], value="ICM42688P", extra={"componentRole": "imu"}),
                    _comp("C1", 42.0, 9.5, [_pad("1", 42.0, 9.5, "VDD"), _pad("2", 42.0, 10.5, "GND", pad_type="tht")], value="100nF"),
                ],
                vias=[_via("V1", "GND", 11.5, 2.5)],
            )
            sp = td_p / "snap.json"
            sp.write_text(json.dumps(snap), encoding="utf-8")

            # via-in-pad -> exit 1 (catches V1 in D2.2)
            p_vip = subprocess.run([sys.executable, str(AUDIT_CLI), "via-in-pad", str(sp)], capture_output=True, text=True, check=False)
            self.assertEqual(p_vip.returncode, 1)
            self.assertEqual(json.loads(p_vip.stdout)["summary"]["drillInPadCount"], 1)

            # sensor-audit -> exit 0
            p_sen = subprocess.run([sys.executable, str(AUDIT_CLI), "sensor-audit", str(sp)], capture_output=True, text=True, check=False)
            self.assertEqual(p_sen.returncode, 0, p_sen.stderr)
            self.assertEqual(json.loads(p_sen.stdout)["summary"]["imuCount"], 1)

            # decoupling-audit -> exit 1 (unpaired U2.1)
            p_dec = subprocess.run([sys.executable, str(AUDIT_CLI), "decoupling-audit", str(sp), "--stage", "CP3"], capture_output=True, text=True, check=False)
            self.assertEqual(p_dec.returncode, 1)
            self.assertEqual(json.loads(p_dec.stdout)["unpairedPinCount"], 1)

            # project-audit -> clean project exit 0
            proj = td_p / "demo_proj"
            (proj / "pcb").mkdir(parents=True)
            eprj = proj / "demo.eprj3"
            eprj.write_text('{"name":"demo"}\n', encoding="utf-8")
            (proj / "pcb" / "PCB1.epcb2").write_text('["DOCHEAD",{"uuid":"u1"}]\n' + "X" * 800, encoding="utf-8")
            p_prj = subprocess.run(
                [sys.executable, str(AUDIT_CLI), "project-audit", str(proj), "--open-path", str(eprj), "--allowed-root", str(td_p)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_prj.returncode, 0, p_prj.stderr)
            prj_out = json.loads(p_prj.stdout)
            self.assertTrue(prj_out["ok"])
            self.assertEqual(prj_out["mode"], "combined")


class TestPhase3Round1RegressionsB(unittest.TestCase):
    """Explicit regressions for every Round 1 Auditor B blocking finding (B-31 to B-36)."""

    def test_b31_open_net_fix_improvement_seed_order_malformed_and_integrity_rejection(self):
        # Baseline has an open net; router candidate closes it (copper increases, openNetCount drops 1 -> 0)
        base = _snap_4l(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "SIG_A"), _pad("2", 10, 12, "VDD", pin_name="VDD"), _pad("3", 10, 14, "GND", pad_type="tht")]),
                _comp("C1", 13, 12, [_pad("1", 13, 12, "VDD"), _pad("2", 13, 14, "GND", pad_type="tht")], value="100nF"),
                _comp("U2", 25, 10, [_pad("1", 25, 10, "SIG_A"), _pad("2", 25, 14, "GND", pad_type="tht")]),
            ],
            tracks=[_trk("T_VDD", "VDD", 10, 12, 13, 12)],  # SIG_A is OPEN!
            extra={"keepouts": [{"id": "KO1", "layer": "all", "polygon": _rect_poly(0, 20, 5, 25)}]},
        )
        fb = {"affectedNets": ["SIG_A"], "blockedEndpoints": ["C1"], "obstacles": [{"xMin": 11, "yMin": 8, "xMax": 16, "yMax": 15}]}

        def _fake_router_close_open(variant_snap, _meta):
            out = copy.deepcopy(variant_snap)
            out["tracks"].append(_trk("T_SIG_A", "SIG_A", 10, 10, 25, 10))
            return {"status": "completed", "snapshot": out}

        co_ok = co_optimize_from_cp4_feedback(base, cp4_evidence=fb, seed=42, trial_router=_fake_router_close_open)
        self.assertEqual(co_ok["mode"], "cp4_verified_co_optimization")
        self.assertNotEqual(co_ok["recommendedCandidateId"], "baseline")
        rec = next(v for v in co_ok["variants"] if v["candidateId"] == co_ok["recommendedCandidateId"])
        self.assertFalse(any(r.get("domain") == "routed_length" for r in rec["regressions"]))
        self.assertTrue(any(imp.get("domain") == "connectivity" for imp in rec["improvements"]))

        # Malformed router output must NOT crash and must be cleanly marked invalid
        def _bad_router(_variant_snap, _meta):
            return {"status": "completed", "snapshot": {"schemaVersion": "pcb-geometry-snapshot/1.0", "unit": "bogus_unit"}}

        co_bad = co_optimize_from_cp4_feedback(base, cp4_evidence=fb, seed=42, trial_router=_bad_router)
        self.assertEqual(co_bad["recommendedCandidateId"], "baseline")
        non_base_bad = [v for v in co_bad["variants"] if v["candidateId"] != "baseline"]
        self.assertTrue(all((not v["accepted"]) and any(str(r).startswith("MALFORMED_ROUTER_SNAPSHOT:") for r in v["rejectionReasons"]) for v in non_base_bad))

        # Router dropping keepouts must be rejected by _constraints_and_nets_preserved
        def _drop_keepouts_router(variant_snap, _meta):
            out = copy.deepcopy(variant_snap)
            out["keepouts"] = []
            return {"status": "completed", "snapshot": out}

        co_ko = co_optimize_from_cp4_feedback(base, cp4_evidence=fb, seed=42, trial_router=_drop_keepouts_router)
        self.assertEqual(co_ko["recommendedCandidateId"], "baseline")
        non_base_ko = [v for v in co_ko["variants"] if v["candidateId"] != "baseline"]
        self.assertTrue(all((not v["accepted"]) and any("CONSTRAINTS_OR_NETS_MUTATED_BY_ROUTER:" in str(r) for r in v["rejectionReasons"]) for v in non_base_ko))

        # Seed determinism: identical seed repeats identically, distinct seeds explore distinct cap shift offsets
        co_s1 = co_optimize_from_cp4_feedback(base, cp4_evidence=fb, seed=1)
        pos1 = [v.get("changes") for v in co_s1["variants"]]
        self.assertEqual(pos1, [v.get("changes") for v in co_optimize_from_cp4_feedback(base, cp4_evidence=fb, seed=1)["variants"]])
        seen_moves = {json.dumps([v.get("changes") for v in co_optimize_from_cp4_feedback(base, cp4_evidence=fb, seed=sd)["variants"]]) for sd in range(1, 12)}
        self.assertGreaterEqual(len(seen_moves), 2)

    def test_b32_unnamed_second_vdd_parallel_caps_value_regex_power_plane_and_cli_roles(self):
        # 1. Second unnamed VDD pin MUST NOT be dropped; blocks 20/20 placement credit!
        snap_2pin = _snap_4l(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 9, "VDD"), _pad("8", 10, 11, "VDD"), _pad("4", 10, 14, "GND", pad_type="tht")]),
                _comp("C1", 12, 9, [_pad("1", 12, 9, "VDD"), _pad("2", 12, 11, "GND", pad_type="tht")], value="0402 100nF"),
            ],
            tracks=[_trk("T1", "VDD", 10, 9, 12, 9)],
            extra={"decouplingPairs": [{"icPowerPad": "U1.1", "capacitor": "C1"}]},
        )
        d_rep = analyze_decoupling_pairing(snap_2pin, stage="CP3")
        self.assertEqual(d_rep["requiredPowerPinCount"], 2)
        self.assertEqual(d_rep["unpairedPinCount"], 1)
        self.assertAlmostEqual(d_rep["pairings"][0]["capacitanceUf"], 0.1, places=4)
        sc_2pin = score_pcb(snap_2pin)
        pl_m = next(m for m in sc_2pin["softMetrics"] if m["id"] == "placement.decoupling_pairing")
        self.assertLess(pl_m["earnedPoints"], pl_m["weight"])

        # 2. Parallel local caps (100nF + 4u7) on 1 pin + CP4 inner power plane (no explicit track) -> verified_paired!
        snap_par = _snap_4l(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "3V3_CORE", pin_name="VDD", pad_type="tht"), _pad("2", 10, 12, "GND", pad_type="tht")]),
                _comp("C1", 12, 10, [_pad("1", 12, 10, "3V3_CORE", pad_type="tht"), _pad("2", 12, 12, "GND", pad_type="tht")], value="0402 100nF"),
                _comp("C2", 14, 10, [_pad("1", 14, 10, "3V3_CORE", pad_type="tht"), _pad("2", 14, 12, "GND", pad_type="tht")], value="4u7"),
            ],
            filled_copper=[
                {"id": "FC_L2", "net": "GND", "layer": "L2", "polygon": _rect_poly(0, 0, 54, 28)},
                {"id": "FC_L3", "net": "3V3_CORE", "layer": "L3", "polygon": _rect_poly(0, 0, 54, 28)},
            ],
            pour_boundaries=[
                {"id": "P_L2", "net": "GND", "layer": "L2", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)},
                {"id": "P_L3", "net": "3V3_CORE", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)},
            ],
            extra={"decouplingPairs": [{"icPowerPad": "U1.1", "capacitor": "C1"}, {"icPowerPad": "U1.1", "capacitor": "C2"}]},
        )
        d_par = analyze_decoupling_pairing(snap_par, stage="CP4")
        self.assertTrue(d_par["decouplingPassed"])
        self.assertEqual(d_par["decouplingStatus"], "verified_paired")
        self.assertAlmostEqual(next(p["capacitanceUf"] for p in d_par["pairings"] if p["capDesignator"] == "C2"), 4.7, places=2)

        # 3. CLI --declared-roles flag on decoupling-audit
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "s.json"
            rp = Path(td) / "roles.json"
            snap_alias = _snap_4l(
                components=[_comp("U1", 10, 10, [_pad("1", 10, 10, "S33"), _pad("2", 10, 12, "GND", pad_type="tht")])],
            )
            sp.write_text(json.dumps(snap_alias), encoding="utf-8")
            rp.write_text(json.dumps({"S33": "power_rail"}), encoding="utf-8")
            p = subprocess.run(
                [sys.executable, str(AUDIT_CLI), "decoupling-audit", str(sp), "--declared-roles", str(rp), "--stage", "CP3"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p.returncode, 1)
            self.assertEqual(json.loads(p.stdout)["requiredPowerPinCount"], 1)

    def test_b33_biot_savart_bottom_imu_3d_rotation_lcsc_material_and_aliases(self):
        # Biot-Savart: 1 A at 1.0 mm -> 200.0 uT (and -1 A -> 200.0 uT)
        # Bottom-mounted IMU U2(bottom, rot=0) + Top-mounted U3(top, rot=90) -> exact R_a^T @ R_b
        snap = _snap_4l(
            components=[
                _comp("U2", 10.0, 10.0, [_pad("1", 10.0, 10.0, "VDD")], layer="L4", rot=0.0, value="ICM42688P", extra={"componentRole": "imu"}),
                _comp("U3", 20.0, 10.0, [_pad("1", 20.0, 10.0, "VDD")], layer="L1", rot=90.0, value="ICM42688P", extra={"componentRole": "imu"}),
                _comp("U4", 30.0, 10.0, [_pad("1", 30.0, 10.0, "VDD")], layer="L1", value="BMM350", extra={"componentRole": "magnetometer"}),
                _comp("C32", 31.5, 10.0, [_pad("1", 31.5, 10.0, "CRST"), _pad("2", 31.5, 11.0, "GND")], value="2.2uF", extra={"lcsc": "C111111", "material": "non_magnetic_c0g"}),
                _comp("H1", 33.0, 10.0, [_pad("1", 33.0, 10.0, "GND", pad_type="tht")], value="M2_STANDOFF", extra={"componentRole": "fastener", "material": "brass_non_magnetic"}),
            ],
            tracks=[_trk("T_PWR", "VBUS_1A", 30.0, 11.0, 35.0, 11.0, layer="L1")],
        )
        specs = {
            "imus": [
                {"designator": "U2", "sensingCenterOffsetMm": [1.0, 2.0, 0.5]},
                {"designator": "U3", "sensingCenterOffsetMm": [0.0, 0.0, 0.0]},
            ],
            "magnetometerSpecs": [{"designator": "U4", "crstDesignator": "C32"}],
            "nearbyCurrentAmps": {"VBUS_1A": -1.0},
            "motionEnvelope": {"angularVelocityDegPerSec": [0.0, 0.0, 1000.0], "angularAccelDegPerSec2": [0.0, 0.0, 5000.0]},
        }
        rep = audit_sensor_layout(snap, mechanical_specs=specs)
        # Biot-Savart: d_tr = 1.0 mm, I = -1.0 A -> 200.0 uT
        mag = rep["magnetometerAudits"][0]
        self.assertAlmostEqual(mag["nearbyPowerOrCurrentPaths"][0]["screeningFieldUt"], 200.0, places=1)
        # brass_non_magnetic fastener should be confirmed non-magnetic (zero error on H1)
        h1_rec = next(f for f in mag["fasteners"] if f["id"] == "H1")
        self.assertEqual(h1_rec["verificationStatus"], "verified")
        # Bottom-mounted U2(rot=0, bottom) flips Y and Z: offset [1, 2, 0.5] -> board [10+1, 10-2, -0.5] = [11, 8, -0.5]
        u2_rec = next(i for i in rep["imuNodes"] if i["designator"] == "U2")
        self.assertAlmostEqual(u2_rec["effectiveSensingCenterMm"]["xMm"], 11.0, places=3)
        self.assertAlmostEqual(u2_rec["effectiveSensingCenterMm"]["yMm"], 8.0, places=3)
        self.assertAlmostEqual(u2_rec["effectiveSensingCenterMm"]["zMm"], -0.5, places=3)
        self.assertIn("sensorToBoardRotationMatrix", u2_rec)
        self.assertIn("boardToSensorRotationMatrix", u2_rec)
        # Exact R_rel = R_u2^T @ R_u3: R_u2 = diag(1,-1,-1), R_u3 = [[0,-1,0],[1,0,0],[0,0,1]] -> [[0,-1,0],[-1,0,0],[0,0,-1]]
        r_rel = rep["imuPairs"][0]["relativeRotationMatrix"]
        self.assertEqual(r_rel, [[0.0, -1.0, 0.0], [-1.0, 0.0, 0.0], [0.0, 0.0, -1.0]])

        # LCSC-only BOM swap & IMU removal revision alerts
        snap_rev2 = copy.deepcopy(snap)
        for c in snap_rev2["components"]:
            if c["designator"] == "C32":
                c["lcsc"] = "C999999"
        snap_rev2["components"] = [c for c in snap_rev2["components"] if c["designator"] != "U3"]
        rep2 = audit_sensor_layout(snap_rev2, mechanical_specs=specs)
        alerts = compare_sensor_revisions(rep["revisionFingerprint"], rep2["revisionFingerprint"])
        acodes = {a["code"] for a in alerts}
        self.assertIn("SENSOR_MATERIAL_CHANGE_REVIEW_REQUIRED", acodes)
        self.assertIn("FIRMWARE_CALIBRATION_RECHECK_REQUIRED", acodes)
        self.assertTrue(any("U3" in a.get("message", "") for a in alerts if a["code"] == "FIRMWARE_CALIBRATION_RECHECK_REQUIRED"))

    def test_b34_4layer_bottom_l4_smt_pad_and_cross_net_never_exempted(self):
        # 4-layer bottom L4 SMT pad + cross-net short via with vippoAllowed=True MUST NEVER be exempted!
        snap_bot = _snap_4l(
            components=[_comp("D2", 11.5, 2.5, [_pad("2", 11.5, 2.5, "GND", layer="L4", w=2.05, h=2.19)], layer="L4")],
            vias=[_via("V_SHORT", "3V3", 11.5, 2.5, layers=("L1", "L4"), dia=0.6, drill=0.3)],
            extra={"fabricationProcess": {"viaInPadAllowed": True, "filledAndCappedConfirmed": True}},
        )
        r_bot = audit_via_in_pad(snap_bot)
        self.assertFalse(r_bot["ok"])
        self.assertEqual(r_bot["summary"]["checkedSmtPadCount"], 1)
        self.assertEqual(r_bot["summary"]["findingCount"], 1)
        self.assertEqual(r_bot["summary"]["exemptedVipCount"], 0)
        self.assertFalse(r_bot["findings"][0]["sameNet"])
        self.assertEqual(r_bot["findings"][0]["code"], "DRILL_IN_SMT_PAD")
        self.assertEqual(r_bot["findings"][0]["processStatus"], "different_net_short_forbidden")

        # Missing drillMm on center_inside via still flagged as DRILL_IN_SMT_PAD
        snap_nodrill = _snap_4l(
            components=[_comp("D2", 11.5, 2.5, [_pad("2", 11.5, 2.5, "GND", layer="L1", w=2.05, h=2.19)])],
            vias=[{"id": "V_ND", "net": "GND", "x": 11.5, "y": 2.5, "diameter": 0.6, "layers": ["L1", "L4"]}],
        )
        r_nd = audit_via_in_pad(snap_nodrill)
        self.assertFalse(r_nd["ok"])
        self.assertEqual(r_nd["findings"][0]["code"], "DRILL_IN_SMT_PAD")

    def test_b35_v3_pipe_format_combined_project_audit_and_aliases(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            proj = td_p / "v3_proj"
            (proj / "pcb").mkdir(parents=True)
            (proj / "var" / "dup" / "pcb").mkdir(parents=True)
            eprj = proj / "v3_proj.eprj3"
            eprj.write_text('{"name":"v3_proj","pcbs":{"PCB1":"MainBoard"}}\n', encoding="utf-8")
            # Real EasyEDA Pro pipe-delimited V3 .epcb2 format!
            (proj / "pcb" / "PCB1.epcb2").write_text('{"type":"DOCHEAD","id":"u-v3-pipe"}||{"ver":"3"}\n', encoding="utf-8")
            (proj / "var" / "dup" / "pcb" / "PCB1.epcb2").write_text(
                '{"type":"DOCHEAD","id":"u-v3-pipe"}||{"ver":"3"}\n' + '{"type":"TRACK","id":"t1"}||1||2\n' * 80,
                encoding="utf-8",
            )
            # Combined CLI: valid --open-path + corrupted <project> MUST run BOTH and exit 1!
            p_comb = subprocess.run(
                [sys.executable, str(AUDIT_CLI), "project-audit", str(proj), "--open-path", str(eprj), "--allowed-root", str(td_p)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_comb.returncode, 1)
            out_c = json.loads(p_comb.stdout)
            self.assertEqual(out_c["mode"], "combined")
            self.assertTrue(out_c["checks"]["open_path_guard"]["ok"])
            self.assertFalse(out_c["checks"]["tree_persistence"]["ok"])
            codes = {a["code"] for a in out_c["checks"]["tree_persistence"]["anomalies"]}
            self.assertIn("DUPLICATE_DOCUMENT_UUID", codes)
            self.assertIn("EMPTY_SHELL_TARGET_PCB", codes)

            # Single-sided --expected-state without --reopened-state MUST fail fast (exit 2)
            st = td_p / "st.json"
            st.write_text(json.dumps({"copperLayerCount": 4, "copperLayerOrder": ["top", "in1", "in2", "bottom"]}), encoding="utf-8")
            p_half = subprocess.run(
                [sys.executable, str(AUDIT_CLI), "project-audit", "--expected-state", str(st)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_half.returncode, 2)

            # Aliases --before-snapshot / --after-reopen-snapshot work cleanly
            p_alias = subprocess.run(
                [sys.executable, str(AUDIT_CLI), "project-audit", "--before-snapshot", str(st), "--after-reopen-snapshot", str(st)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_alias.returncode, 0, p_alias.stderr)
            self.assertTrue(json.loads(p_alias.stdout)["ok"])

    def test_b36_timestamp_dir_span_incremental_unconfirmed_subset_tol_and_drill_info_txt(self):
        # 1. Timestamped parent dir 2026-12-19 MUST NOT become layerSpan L12-L2026!
        drl_ok = "M48\n;FILE_FORMAT=3:3\nMETRIC,TZ\nT01C0.30000\n%\nT01\nX0010049Y0020000\nM30\n"
        drl_via = "M48\n;FILE_FORMAT=3:3\nMETRIC,TZ\nT01C0.30000\n%\nT01\nX0010051Y0020000\nM30\n"
        # Notice 1.0049 vs 1.0051: 0.0002 mm apart (across 0.01 mm grid boundary!) -> MUST still match & be subset!
        rep = audit_excellon_files([
            ("Gerber_PCB1_2026-12-19/Drill_PTH_Through.DRL", drl_ok),
            ("Gerber_PCB1_2026-12-19/Drill_PTH_Through_Via.DRL", drl_via),
        ], coord_tol_mm=0.05)
        self.assertEqual(rep["uniquePhysicalHoleCount"], 1)
        self.assertEqual(rep["byFile"][0]["layerSpan"], "through")
        self.assertTrue(any(sr["subsetFile"].endswith("Drill_PTH_Through_Via.DRL") for sr in rep["subsetRelationships"]))

        # 2. ICI,ON / G91 / M15 / G02 MUST mark formatConfirmed=False & camReviewRequired=True
        for bad_hdr, bad_body in [
            ("M48\nMETRIC,TZ\nICI,ON\nT01C0.30\n%\n", "T01\nX1.0Y1.0\nM30\n"),
            ("M48\nMETRIC,TZ\nT01C0.30\n%\n", "G91\nT01\nX1.0Y1.0\nM30\n"),
            ("M48\nMETRIC,TZ\nT01C0.30\n%\n", "T01\nM15\nX1.0Y1.0\nM16\nM30\n"),
            ("M48\nMETRIC,TZ\nT01C0.30\n%\n", "T01\nG02X1.0Y1.0I0.5J0.0\nM30\n"),
        ]:
            r_bad = audit_excellon_files([("Drill_PTH.DRL", bad_hdr + bad_body)])
            self.assertFalse(r_bad["byFile"][0]["formatConfirmed"])
            self.assertTrue(r_bad["camReviewRequired"])

        # 3. Drill_Info.txt plain text MUST NOT be misclassified as an Excellon drill file in `gerber`
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / "g.zip"
            dummy_gbr = "%MOMM*%\n%FSLAX45Y45*%\nX0Y0D02*\nX1000000Y1000000D01*\nM02*\n"
            with zipfile.ZipFile(zp, "w") as zf:
                for nm in ("Gerber_TopLayer.GTL", "Gerber_BottomLayer.GBL", "Gerber_TopSolderMaskLayer.GTS", "Gerber_BottomSolderMaskLayer.GBS", "Gerber_TopSilkscreenLayer.GTO", "Gerber_BottomSilkscreenLayer.GBO", "Gerber_BoardOutlineLayer.GKO"):
                    zf.writestr(nm, dummy_gbr)
                zf.writestr("Drill_PTH_Through.DRL", drl_ok)
                zf.writestr("Drill_Info.txt", "This is a README note about drill diameters.\n")
            p = subprocess.run([sys.executable, str(AUDIT_CLI), "gerber", str(zp), "--layers", "2"], capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["drillRecordCount"], 1)
            self.assertFalse(out["drillAudit"]["camReviewRequired"])

    def test_r2_31_1_tie_break_never_bypasses_evidence_comparable_and_polish_checks(self):
        # R2-31.1: Rank #2 candidate missing return-path evidence MUST NEVER steal recommendation from Rank #1!
        base_2l = _snap_4l(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "SIG_A"), _pad("2", 10, 14, "GND", pad_type="tht")]),
                _comp("U2", 25, 10, [_pad("1", 25, 10, "SIG_A"), _pad("2", 25, 14, "GND", pad_type="tht")]),
            ],
            tracks=[_trk("T_GND", "GND", 10, 14, 25, 14, layer="bottom")],  # SIG_A open -> baseline HARD_FAIL
            filled_copper=[],
            pour_boundaries=[],
        )
        base_2l["stackup"] = {
            "layers": [
                {"id": "top", "type": "copper", "thicknessMm": 0.035},
                {"id": "core", "type": "dielectric", "thicknessMm": 1.53},
                {"id": "bottom", "type": "copper", "thicknessMm": 0.035},
            ]
        }
        base_2l["extraction"]["extractedLayers"] = ["top", "bottom"]

        def _asymmetric_evidence_router(variant_snap, meta):
            out = copy.deepcopy(variant_snap)
            mode = meta.get("cooptMode")
            if mode == "move_resistors_only":
                # Full evidence: adds rebuilt GND pour with a split
                out["tracks"].append(_trk("T_SIG_A", "SIG_A", 10, 10, 25, 10, layer="top"))
                out["pourBoundaries"] = [{"id": "P_BOT", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)}]
                out["filledCopper"] = [
                    {"id": "FC_A", "net": "GND", "layer": "bottom", "polygon": _rect_poly(0, 0, 16, 28)},
                    {"id": "FC_B", "net": "GND", "layer": "bottom", "polygon": _rect_poly(19, 0, 54, 28)},
                ]
            else:
                # Missing return_path evidence (no GND pours), closes SIG_A with mild detour matching score!
                out["tracks"].extend([
                    _trk("T_SIG_A1", "SIG_A", 10, 10, 17.5, 10.8224, layer="top"),
                    _trk("T_SIG_A2", "SIG_A", 17.5, 10.8224, 25, 10, layer="top"),
                ])
            return {"status": "completed", "snapshot": out}

        co = co_optimize_from_cp4_feedback(base_2l, seed=42, trial_router=_asymmetric_evidence_router)
        self.assertFalse(co["comparison"]["evidenceComparable"])
        self.assertIsNone(co["comparison"]["autoWinner"])
        # Must NOT bypass evidenceComparable=False to recommend missing-evidence reroute_only!
        self.assertEqual(co["recommendedCandidateId"], "baseline")

        # Polish #2: Identical-size Via vs Through files emit strictly single-direction Via <= Through
        drl_same = "M48\n;FILE_FORMAT=3:3\nMETRIC,TZ\nT01C0.30000\n%\nT01\nX0010000Y0020000\nM30\n"
        ex_same = audit_excellon_files([
            ("Drill_PTH_Through.DRL", drl_same),
            ("Drill_PTH_Through_Via.DRL", drl_same),
        ])
        self.assertEqual(len(ex_same["subsetRelationships"]), 1)
        self.assertEqual(ex_same["subsetRelationships"][0]["subsetFile"], "Drill_PTH_Through_Via.DRL")
        self.assertEqual(ex_same["subsetRelationships"][0]["supersetFile"], "Drill_PTH_Through.DRL")

        # Polish #4: explicit nonMagneticVerified=False is NEVER overridden by material="brass"
        snap_nm = _snap_4l(
            components=[
                _comp("U4", 30.0, 10.0, [_pad("1", 30.0, 10.0, "VDD")], value="BMM350", extra={"componentRole": "magnetometer"}),
                _comp("H1", 33.0, 10.0, [_pad("1", 33.0, 10.0, "GND", pad_type="tht")], value="M2", extra={"componentRole": "fastener", "material": "brass", "nonMagneticVerified": False}),
            ],
        )
        sr_nm = audit_sensor_layout(snap_nm)
        h1_nm = next(f for f in sr_nm["magnetometerAudits"][0]["fasteners"] if f["id"] == "H1")
        self.assertEqual(h1_nm["verificationStatus"], "unverified")


if __name__ == "__main__":
    unittest.main()
