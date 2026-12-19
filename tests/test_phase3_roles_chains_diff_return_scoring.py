#!/usr/bin/env python3
"""
Comprehensive offline tests for Phase-3 Issues #25-#30:
  - #25: Unified net-role table (routing-strategy + pcb-score), BOOT0 vs bootstrap,
         unknown net autoroute block, alias invariance, scoring critical-net union.
  - #26: Directed logical signal chains across series resistors (CK2A->R7->SCK2,
         SYNC->R10/R11->FS1/FS2), physical net boundary preservation, DNP break,
         shunt/cap/active non-traversal, chain locking & single-count scoring.
  - #27: Differential-pair trunk vs termination/TVS/DNP stub separation, 4-pin CMC,
         moving vias onto trunk, uncoupled/spacing/ref layers, forbidding auto
         length-tune/impedance claims without budget or stackup.
  - #28: Unified 4-layer reference-layer selection (L1/L2/L3/L4 0.2/1.074/0.2 mm),
         remote-only L2 vs L3 solid vs antipad vs slot, BIAS 0.03 mm same-net via
         exit, segmentation invariance, shared eventId across 3 consumers.
  - #29: Non-saturating rational decay curve (35->10->3->0 discrimination),
         normalized weighting, segmentation anti-gaming, hard-fail supremacy,
         marginal deduction & legacy builtin-1.0 replay.
  - #30: Geometric comparability vs engineering release eligibility, 4-state
         applicability, board-profile required-evidence gating, 3 coverage ratios,
         4-layer default_2layer_v1 warning & anti-gaming profile-switch block.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_ROOT / "scripts"
FIXTURES_DIR = SKILL_ROOT / "tests" / "fixtures"
AUDIT_CLI = SCRIPTS_DIR / "audit_artifacts.py"

sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(FIXTURES_DIR))

from generate_555_benchmark import build_555_benchmark_snapshot  # noqa: E402
from pcb_eval import (  # noqa: E402
    analyze_differential_pairs,
    analyze_return_path,
    analyze_signal_chains,
    analyze_traces,
    apply_trace_optimizations,
    build_routing_strategy,
    classify_pcb_nets,
    compare_pcb_candidates,
    plan_trace_optimizations,
    score_pcb,
)


def _rect_poly(x0: float, y0: float, x1: float, y1: float):
    return [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}]


def _mini_4layer_snap(
    *,
    components=None,
    tracks=None,
    vias=None,
    filled_copper=None,
    pour_boundaries=None,
    slots=None,
    include_stackup=True,
    drc_errors=0,
    unrouted_nets=0,
    extra=None,
    board_w=54.0,
    board_h=28.0,
    copper_layers=4,
):
    comps = components or []
    nets = {}
    for c in comps:
        for p in c.get("pads") or []:
            if p.get("net"):
                nets.setdefault(p["net"], []).append(f"{c['designator']}.{p['pad']}")

    if include_stackup:
        if copper_layers == 4:
            stackup = {
                "copperLayerCount": 4,
                "totalThicknessMm": 1.6,
                "layers": [
                    {"id": "L1", "name": "L1", "type": "copper", "thicknessMm": 0.035, "copperOz": 1.0},
                    {"id": "diel_12", "name": "PP1", "type": "dielectric", "thicknessMm": 0.2},
                    {"id": "L2", "name": "L2", "type": "copper", "thicknessMm": 0.0175, "copperOz": 0.5},
                    {"id": "diel_23", "name": "CORE", "type": "dielectric", "thicknessMm": 1.074},
                    {"id": "L3", "name": "L3", "type": "copper", "thicknessMm": 0.0175, "copperOz": 0.5},
                    {"id": "diel_34", "name": "PP2", "type": "dielectric", "thicknessMm": 0.2},
                    {"id": "L4", "name": "L4", "type": "copper", "thicknessMm": 0.035, "copperOz": 1.0},
                ],
            }
            extracted_layers = ["L1", "L2", "L3", "L4"]
        else:
            stackup = {
                "copperLayerCount": 2,
                "totalThicknessMm": 1.6,
                "layers": [
                    {"id": "top", "name": "Top", "type": "copper", "thicknessMm": 0.035, "copperOz": 1.0},
                    {"id": "core", "name": "CORE", "type": "dielectric", "thicknessMm": 1.53},
                    {"id": "bottom", "name": "Bottom", "type": "copper", "thicknessMm": 0.035, "copperOz": 1.0},
                ],
            }
            extracted_layers = ["top", "bottom"]
    else:
        stackup = None
        extracted_layers = ["top", "bottom"]

    default_ref_layer = "L2" if (include_stackup and copper_layers == 4) else "bottom"
    pours = (
        pour_boundaries
        if pour_boundaries is not None
        else [{"id": "P_GND", "net": "GND", "layer": default_ref_layer, "state": "rebuilt", "polygon": _rect_poly(0, 0, board_w, board_h)}]
    )
    filled = (
        filled_copper
        if filled_copper is not None
        else [{"id": "FC_GND", "net": "GND", "layer": default_ref_layer, "polygon": _rect_poly(0, 0, board_w, board_h)}]
    )

    snap = {
        "schemaVersion": "pcb-geometry-snapshot/1.0",
        "designId": "phase3_unit_board",
        "source": {"clientVersion": "4.1.128", "edition": "mainland"},
        "unit": "mm",
        "origin": {"x": 0.0, "y": 0.0},
        "boardOutline": {"polygon": _rect_poly(0, 0, board_w, board_h)},
        "slots": slots or [],
        "keepouts": [],
        "mechanicalLocks": [],
        "components": comps,
        "nets": nets,
        "tracks": tracks or [],
        "arcs": [],
        "vias": vias or [],
        "pourBoundaries": pours,
        "filledCopper": filled,
        "silkscreen": [],
        "drc": {
            "source": "PCB_Drc.checkDetailed",
            "errorCount": drc_errors,
            "warningCount": 0,
            "unroutedNetCount": unrouted_nets,
            "errors": [],
        },
        "extraction": {
            "extractedLayers": extracted_layers,
            "missingLayers": [],
            "missing": [] if include_stackup else ["stackup"],
        },
    }
    if stackup is not None:
        snap["stackup"] = stackup
    if extra:
        snap.update(extra)
    return snap


def _pad(num, x, y, net, *, layer="L1", pad_type="smd", pin_name=None, pin_role=None, w=0.8, h=0.8):
    d = {
        "pad": str(num),
        "net": net,
        "type": pad_type,
        "layer": layer,
        "x": float(x),
        "y": float(y),
        "width": float(w),
        "height": float(h),
    }
    if pin_name is not None:
        d["pinName"] = pin_name
    if pin_role is not None:
        d["pinRole"] = pin_role
    return d


def _comp(des, x, y, pads, *, layer="L1", value="", dnp=False, role=None, w=1.6, h=1.6):
    d = {
        "designator": des,
        "footprint": "FP_TEST",
        "layer": layer,
        "x": float(x),
        "y": float(y),
        "rotation": 0.0,
        "mountType": "smd",
        "value": value,
        "dnp": dnp,
        "bodyBBox": {"xmin": x - w / 2, "ymin": y - h / 2, "xmax": x + w / 2, "ymax": y + h / 2},
        "courtyardBBox": {"xmin": x - w / 2 - 0.1, "ymin": y - h / 2 - 0.1, "xmax": x + w / 2 + 0.1, "ymax": y + h / 2 + 0.1},
        "pads": pads,
    }
    if role:
        d["componentRole"] = role
    return d


def _track(tid, net, x1, y1, x2, y2, *, layer="L1", width=0.2):
    return {
        "id": tid,
        "net": net,
        "layer": layer,
        "width": float(width),
        "x1": float(x1),
        "y1": float(y1),
        "x2": float(x2),
        "y2": float(y2),
    }


def _via(vid, net, x, y, *, layers=("L1", "L4"), dia=0.6, drill=0.3):
    return {
        "id": vid,
        "net": net,
        "x": float(x),
        "y": float(y),
        "diameter": float(dia),
        "drill": float(drill),
        "layers": list(layers),
    }


class TestIssue25NetRoles(unittest.TestCase):
    """Issue #25: Unified net roles, BOOT0 vs bootstrap, unknown block, alias invariance, scoring union."""

    def test_555_repro_boot_can_spi_sync_and_unknown_nets(self):
        base = build_555_benchmark_snapshot()
        results = {}
        for net_name in ["BOOT", "CANH", "CAN_H", "SCK1", "SPI_SCK1", "SYNC", "P24", "S33", "M18"]:
            s = json.loads(json.dumps(base).replace('"TRIG1"', json.dumps(net_name)))
            strat = build_routing_strategy(s)
            plan_item = next(x for x in strat["routingPlan"] if x["net"] == net_name)
            sc = score_pcb(s)
            results[net_name] = (
                plan_item["group"],
                plan_item["autorouteAllowed"],
                sc["scoreSummary"]["conservativeScore"],
            )

        # BOOT without converter bootstrap topology must NOT be power_switching_loop
        self.assertNotEqual(results["BOOT"][0], "power_switching_loop")
        self.assertEqual(results["BOOT"][0], "unknown")
        self.assertFalse(results["BOOT"][1])

        # CANH and CAN_H yield identical group & conservative score
        self.assertEqual(results["CANH"][0], "clock_and_differential")
        self.assertEqual(results["CAN_H"][0], "clock_and_differential")
        self.assertEqual(results["CANH"][2], results["CAN_H"][2])

        # SCK1 and SPI_SCK1 yield identical group & conservative score
        self.assertEqual(results["SCK1"][0], "clock_and_differential")
        self.assertEqual(results["SPI_SCK1"][0], "clock_and_differential")
        self.assertEqual(results["SCK1"][2], results["SPI_SCK1"][2])

        # SYNC recognized consistently as timing/clock_and_differential
        self.assertEqual(results["SYNC"][0], "clock_and_differential")

        # Ambiguous opaque short names (P24, S33, M18) -> unknown and blocked from default autoroute
        for opaque in ("P24", "S33", "M18"):
            self.assertEqual(results[opaque][0], "unknown")
            self.assertFalse(results[opaque][1])

    def test_boot0_pulldown_vs_dcdc_bootstrap_cap(self):
        # Negative example: MCU BOOT0 pin with pull-down resistor to GND -> general_low_speed (not switching!)
        snap_boot0 = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [_pad("45", 10, 10, "BOOT", pin_name="PB8-BOOT0"), _pad("1", 10, 12, "GND", pin_name="GND")]),
                _comp("R5", 14, 10, [_pad("1", 14, 10, "BOOT"), _pad("2", 16, 10, "GND")], value="10k"),
            ],
            tracks=[_track("T1", "BOOT", 10, 10, 14, 10)],
        )
        rt_boot0 = classify_pcb_nets(snap_boot0)
        entry_boot0 = rt_boot0["nets"]["BOOT"]
        self.assertNotEqual(entry_boot0["group"], "power_switching_loop")
        self.assertEqual(entry_boot0["group"], "general_low_speed")
        self.assertIn(entry_boot0["primarySource"], ("pin_role", "topology"))

        # Positive example: DC-DC converter BST pin connected via bootstrap cap to SW -> power_switching_loop
        snap_bst = _mini_4layer_snap(
            components=[
                _comp(
                    "U7",
                    10,
                    10,
                    [
                        _pad("1", 10, 10, "BST_N", pin_name="BST"),
                        _pad("2", 10, 12, "SW_N", pin_name="SW"),
                        _pad("3", 10, 14, "GND", pin_name="GND"),
                    ],
                    value="TPS54331",
                ),
                _comp("C10", 14, 11, [_pad("1", 14, 10, "BST_N"), _pad("2", 14, 12, "SW_N")], value="100nF"),
                _comp("L1", 18, 12, [_pad("1", 18, 12, "SW_N"), _pad("2", 22, 12, "V3V3")], value="4.7uH"),
            ],
            tracks=[
                _track("T1", "BST_N", 10, 10, 14, 10),
                _track("T2", "SW_N", 10, 12, 14, 12),
                _track("T3", "SW_N", 14, 12, 18, 12),
            ],
        )
        rt_bst = classify_pcb_nets(snap_bst)
        self.assertEqual(rt_bst["nets"]["BST_N"]["group"], "power_switching_loop")
        self.assertEqual(rt_bst["nets"]["SW_N"]["group"], "power_switching_loop")

    def test_declared_role_alias_invariance_class_lock_score_order(self):
        def _build_with_names(n_can, n_spi, n_sync, n_pwr):
            return _mini_4layer_snap(
                components=[
                    _comp(
                        "U1",
                        10,
                        12,
                        [
                            _pad("1", 10, 8, n_can),
                            _pad("2", 10, 10, n_spi),
                            _pad("3", 10, 12, n_sync),
                            _pad("4", 10, 14, n_pwr),
                            _pad("5", 10, 16, "GND", pad_type="tht"),
                        ],
                        w=2.0,
                        h=9.0,
                    ),
                    _comp(
                        "U2",
                        26,
                        12,
                        [
                            _pad("1", 26, 8, n_can),
                            _pad("2", 26, 10, n_spi),
                            _pad("3", 26, 12, n_sync),
                            _pad("4", 26, 14, n_pwr),
                            _pad("5", 26, 16, "GND", pad_type="tht"),
                        ],
                        w=2.0,
                        h=9.0,
                    ),
                ],
                tracks=[
                    _track("T_CAN", n_can, 10, 8, 26, 8),
                    _track("T_SPI", n_spi, 10, 10, 26, 10),
                    _track("T_SYNC", n_sync, 10, 12, 26, 12),
                    _track("T_PWR", n_pwr, 10, 14, 26, 14, width=0.5),
                ],
                extra={
                    "netRoles": {
                        n_can: {"role": "can", "protocol": "CAN_FD"},
                        n_spi: {"role": "spi"},
                        n_sync: {"role": "sync"},
                        n_pwr: {"role": "power_rail"},
                    }
                },
            )

        s_orig = _build_with_names("CANH", "SCK1", "SYNC", "P24")
        s_alias = _build_with_names("ZZ_NET_9", "AA_NET_1", "MM_NET_5", "QQ_NET_2")

        strat_orig = build_routing_strategy(s_orig)
        strat_alias = build_routing_strategy(s_alias)
        sc_orig = score_pcb(s_orig)
        sc_alias = score_pcb(s_alias)

        alias_to_orig = {"ZZ_NET_9": "CANH", "AA_NET_1": "SCK1", "MM_NET_5": "SYNC", "QQ_NET_2": "P24", "GND": "GND"}
        order_orig = [x["net"] for x in strat_orig["routingPlan"]]
        order_alias_mapped = [alias_to_orig[x["net"]] for x in strat_alias["routingPlan"]]
        self.assertEqual(order_orig, order_alias_mapped)

        for orig_name, alias_name in [("CANH", "ZZ_NET_9"), ("SCK1", "AA_NET_1"), ("SYNC", "MM_NET_5"), ("P24", "QQ_NET_2")]:
            po = next(x for x in strat_orig["routingPlan"] if x["net"] == orig_name)
            pa = next(x for x in strat_alias["routingPlan"] if x["net"] == alias_name)
            self.assertEqual(po["group"], pa["group"])
            self.assertEqual(po["lockAfterManualRoute"], pa["lockAfterManualRoute"])
            self.assertEqual(po["autorouteAllowed"], pa["autorouteAllowed"])

        self.assertEqual(sc_orig["scoreSummary"]["conservativeScore"], sc_alias["scoreSummary"]["conservativeScore"])

    def test_adding_one_explicit_constraint_preserves_other_critical_nets(self):
        snap = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 12, [_pad("1", 10, 8, "SPI_SCK1"), _pad("2", 10, 12, "CAN_H"), _pad("3", 10, 16, "GND", pad_type="tht")], w=2.0, h=9.0),
                _comp("U2", 30, 12, [_pad("1", 30, 8, "SPI_SCK1"), _pad("2", 30, 12, "CAN_H"), _pad("3", 30, 16, "GND", pad_type="tht")], w=2.0, h=9.0),
            ],
            tracks=[
                _track("T1", "SPI_SCK1", 10, 8, 30, 8),
                # Give CAN_H a large detour so it appears in critical_paths locations if retained!
                _track("T2A", "CAN_H", 10, 12, 20, 22),
                _track("T2B", "CAN_H", 20, 22, 30, 12),
            ],
        )
        constraints = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [
                {
                    "id": "C_SPI_LEN",
                    "target": {"kind": "net", "ref": "SPI_SCK1"},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "mm",
                    "measurementMethod": "routed_copper_path",
                    "bounds": {"max": 40.0},
                    "category": "datasheet_requirement",
                    "severity": "advisory",
                    "source": {"origin": "datasheet", "title": "SPI max length"},
                    "confirmationStatus": "confirmed",
                }
            ],
        }
        res = score_pcb(snap, constraints_or_path=constraints)
        self.assertIn("SPI_SCK1", res["netRolesSummary"]["criticalSignalNets"])
        self.assertIn("CAN_H", res["netRolesSummary"]["criticalSignalNets"])
        crit_metric = next(m for m in res["softMetrics"] if m["id"] == "critical_paths.routed_quality")
        self.assertEqual(crit_metric["effectiveSampleCount"], 2)
        self.assertTrue(any(loc.get("net") == "CAN_H" for loc in crit_metric["locations"]))


class TestIssue26SignalChains(unittest.TestCase):
    """Issue #26: Logical signal chains across series resistors while preserving physical net boundaries."""

    def test_sck2_series_resistor_chain_dnp_and_shunt_blocking(self):
        def _build_chain_snap(*, r7_dnp=False, r7_shunt=False):
            r7_pads = [_pad("1", 4.0, 5.0, "CK2A"), _pad("2", 5.5, 5.0, "GND" if r7_shunt else "SCK2")]
            tracks = [_track("T1", "CK2A", 2.0, 5.0, 4.0, 5.0)]
            if not r7_shunt:
                tracks.append(_track("T2", "SCK2", 5.5, 5.0, 13.5, 5.0))
            return _mini_4layer_snap(
                components=[
                    _comp("U1", 2.0, 5.0, [_pad("27", 2.0, 5.0, "CK2A", pin_name="SPI2_SCK")], w=1.0, h=1.0),
                    _comp("R7", 4.75, 5.0, r7_pads, value="33R", dnp=r7_dnp, w=1.5, h=0.8),
                    _comp("U3", 13.5, 5.0, [_pad("13", 13.5, 5.0, "SCK2", pin_name="SCLK")], w=1.0, h=1.0),
                ],
                tracks=tracks,
                extra={
                    "seriesComponents": [
                        {"designator": "R7", "role": "series_termination", "direction": ["CK2A", "SCK2"], "sourceEndpoint": "U1.27"}
                    ]
                },
            )

        # Normal populated series resistor
        snap_ok = _build_chain_snap()
        ta = analyze_traces(snap_ok)
        # Physical nets stay separate!
        self.assertIn("CK2A", ta["nets"])
        self.assertIn("SCK2", ta["nets"])
        self.assertAlmostEqual(ta["nets"]["CK2A"]["totalPlanarCopperMm"], 2.0, places=3)
        self.assertAlmostEqual(ta["nets"]["SCK2"]["totalPlanarCopperMm"], 8.0, places=3)

        chains = ta["signalChains"]["chains"]
        self.assertEqual(len(chains), 1)
        ch = chains[0]
        self.assertEqual(ch["status"], "ok")
        self.assertEqual(ch["source"], "U1.27")
        self.assertEqual(ch["physicalNets"], ["CK2A", "SCK2"])
        self.assertEqual(ch["seriesDesignators"], ["R7"])
        # Total planar copper = 2 + 8 = 10.0 mm
        self.assertAlmostEqual(ch["totalUniquePlanarCopperMm"], 10.0, places=3)
        self.assertEqual(len(ch["paths"]), 1)
        rp = ch["paths"][0]
        self.assertEqual(rp["sink"], "U3.13")
        self.assertAlmostEqual(rp["planarCopperMm"], 10.0, places=3)
        self.assertAlmostEqual(rp["componentSpanMm"], 1.5, places=3)
        self.assertAlmostEqual(rp["segments"][0]["planarCopperMm"], 2.0, places=3)
        self.assertAlmostEqual(rp["segments"][1]["planarCopperMm"], 8.0, places=3)

        # Routing lock and scoring reference the whole chain without double-counting
        strat = build_routing_strategy(snap_ok)
        self.assertGreaterEqual(len(strat["signalChainLocks"]), 1)
        self.assertIn("CK2A", strat["signalChainLocks"][0]["physicalNets"])
        self.assertIn("SCK2", strat["signalChainLocks"][0]["physicalNets"])
        sc = score_pcb(snap_ok)
        crit = next(m for m in sc["softMetrics"] if m["id"] == "critical_paths.routed_quality")
        self.assertEqual(crit["status"], "verified")
        self.assertEqual(crit["effectiveSampleCount"], 1)

        # DNP series resistor breaks chain
        snap_dnp = _build_chain_snap(r7_dnp=True)
        ch_dnp = analyze_signal_chains(snap_dnp)["chains"]
        self.assertEqual(len(ch_dnp), 1)
        self.assertEqual(ch_dnp[0]["status"], "broken_dnp_series")

        # Shunt resistor to GND must NOT be traversed
        snap_shunt = _build_chain_snap(r7_shunt=True)
        res_shunt = analyze_signal_chains(snap_shunt)
        self.assertEqual(len(res_shunt["chains"]), 0)
        self.assertTrue(any(b["designator"] == "R7" for b in res_shunt["blockedTraversals"]))

    def test_sync_fanout_shared_trunk_counted_once_and_non_resistors_blocked(self):
        snap = _mini_4layer_snap(
            components=[
                _comp("U1", 2.0, 10.0, [_pad("1", 2.0, 10.0, "SYNC", pin_name="TIM_SYNC")], w=1.0, h=1.0),
                _comp("R10", 12.75, 8.0, [_pad("1", 12.0, 8.0, "SYNC"), _pad("2", 13.5, 8.0, "FS1")], value="33R", w=1.5, h=0.8),
                _comp("R11", 12.75, 12.0, [_pad("1", 12.0, 12.0, "SYNC"), _pad("2", 13.5, 12.0, "FS2")], value="33R", w=1.5, h=0.8),
                _comp("U2", 20.0, 8.0, [_pad("1", 20.0, 8.0, "FS1", pin_name="FSYNC")], w=1.0, h=1.0),
                _comp("U3", 20.0, 12.0, [_pad("1", 20.0, 12.0, "FS2", pin_name="FSYNC")], w=1.0, h=1.0),
                _comp("C99", 8.0, 16.0, [_pad("1", 8.0, 15.0, "SYNC"), _pad("2", 8.0, 17.0, "SIG_AFTER_CAP")], value="100nF", w=1.0, h=1.0),
                _comp("U9", 8.0, 20.0, [_pad("1", 8.0, 20.0, "SYNC"), _pad("2", 10.0, 20.0, "SIG_AFTER_IC")], w=1.0, h=1.0),
            ],
            tracks=[
                # Shared trunk from (2,10) to split node (10,10) = 8 mm
                _track("T_TRUNK", "SYNC", 2.0, 10.0, 10.0, 10.0),
                # Branch to R10: (10,10)->(10,8)->(12,8) = 4 mm
                _track("T_B1A", "SYNC", 10.0, 10.0, 10.0, 8.0),
                _track("T_B1B", "SYNC", 10.0, 8.0, 12.0, 8.0),
                # Branch to R11: (10,10)->(10,12)->(12,12) = 4 mm
                _track("T_B2A", "SYNC", 10.0, 10.0, 10.0, 12.0),
                _track("T_B2B", "SYNC", 10.0, 12.0, 12.0, 12.0),
                # FS1 (top, 0 vias): 6.5 mm
                _track("T_FS1", "FS1", 13.5, 8.0, 20.0, 8.0),
                # FS2 (goes down to L4 via 2 vias): 6.5 mm
                _track("T_FS2A", "FS2", 13.5, 12.0, 15.0, 12.0, layer="L1"),
                _track("T_FS2B", "FS2", 15.0, 12.0, 18.0, 12.0, layer="L4"),
                _track("T_FS2C", "FS2", 18.0, 12.0, 20.0, 12.0, layer="L1"),
            ],
            vias=[
                _via("V_FS2_1", "FS2", 15.0, 12.0, layers=("L1", "L4")),
                _via("V_FS2_2", "FS2", 18.0, 12.0, layers=("L1", "L4")),
            ],
            extra={
                "seriesComponents": [
                    {"designator": "R10", "role": "series_termination", "direction": ["SYNC", "FS1"], "sourceEndpoint": "U1.1"},
                    {"designator": "R11", "role": "series_termination", "direction": ["SYNC", "FS2"], "sourceEndpoint": "U1.1"},
                ]
            },
        )
        res = analyze_signal_chains(snap)
        self.assertEqual(len(res["chains"]), 1)
        ch = res["chains"][0]
        # Total planar copper across SYNC (8+4+4=16) + FS1 (6.5) + FS2 (6.5) = 29.0 mm (shared trunk counted ONCE!)
        self.assertAlmostEqual(ch["totalUniquePlanarCopperMm"], 29.0, places=3)
        by_sink = {rp["sink"]: rp for rp in ch["paths"]}
        # U2.1 and U3.1 reached across R10/R11; U9.1 sits directly on SYNC, while U9 does NOT traverse to SIG_AFTER_IC!
        self.assertIn("U2.1", by_sink)
        self.assertIn("U3.1", by_sink)
        self.assertNotIn("U9.2", by_sink)
        # Each individual receiver path = 8 (trunk) + 4 (branch) + 6.5 (after R) = 18.5 mm
        self.assertAlmostEqual(by_sink["U2.1"]["planarCopperMm"], 18.5, places=3)
        self.assertEqual(by_sink["U2.1"]["viaCount"], 0)
        self.assertAlmostEqual(by_sink["U3.1"]["planarCopperMm"], 18.5, places=3)
        self.assertEqual(by_sink["U3.1"]["viaCount"], 2)
        # C99 and U9 must NOT be traversed
        self.assertNotIn("SIG_AFTER_CAP", ch["physicalNets"])
        self.assertNotIn("SIG_AFTER_IC", ch["physicalNets"])


class TestIssue27DiffPairs(unittest.TestCase):
    """Issue #27: Differential-pair trunk vs termination/TVS/DNP stub separation & 4-pin CMC."""

    def _build_can_snap(self, *, r1_dnp=True, move_vias_to_trunk=False, include_stackup=True, with_budget=False):
        tracks = [_track("T_H", "CANH", 2.0, 10.0, 10.0, 10.0, layer="L1")]
        vias = []
        if not move_vias_to_trunk:
            tracks.extend(
                [
                    _track("T_L1", "CANL", 2.0, 11.0, 6.0, 11.0, layer="L1"),
                    _track("T_L2", "CANL", 6.0, 11.0, 10.0, 11.0, layer="L1"),
                    _track("T_STUB1", "CANL", 6.0, 11.0, 6.0, 12.0, layer="L1"),
                    _track("T_STUB2", "CANL", 6.0, 12.0, 6.0, 13.0, layer="L4"),
                    _track("T_STUB3", "CANL", 6.0, 13.0, 6.0, 14.0, layer="L1"),
                ]
            )
            vias.extend(
                [
                    _via("V_STUB1", "CANL", 6.0, 12.0, layers=("L1", "L4")),
                    _via("V_STUB2", "CANL", 6.0, 13.0, layers=("L1", "L4")),
                ]
            )
        else:
            tracks.extend(
                [
                    _track("T_L1", "CANL", 2.0, 11.0, 4.0, 11.0, layer="L1"),
                    _track("T_L2", "CANL", 4.0, 11.0, 6.0, 11.0, layer="L4"),
                    _track("T_L3", "CANL", 6.0, 11.0, 10.0, 11.0, layer="L1"),
                    _track("T_STUB", "CANL", 6.0, 11.0, 6.0, 14.0, layer="L1"),
                ]
            )
            vias.extend(
                [
                    _via("V_TRUNK1", "CANL", 4.0, 11.0, layers=("L1", "L4")),
                    _via("V_TRUNK2", "CANL", 6.0, 11.0, layers=("L1", "L4")),
                ]
            )

        diff_decl = {
            "id": "CAN_FD",
            "posNet": "CANH",
            "negNet": "CANL",
            "source": "J1",
            "sink": "U5",
            "protocol": "CAN_FD",
        }
        if with_budget:
            diff_decl["maxSkewMm"] = 0.5
            diff_decl["targetImpedanceOhm"] = 120.0

        return _mini_4layer_snap(
            components=[
                _comp("J1", 2.0, 10.5, [_pad("1", 2.0, 10.0, "CANH"), _pad("2", 2.0, 11.0, "CANL")], w=1.0, h=2.0),
                _comp("U5", 10.0, 10.5, [_pad("7", 10.0, 10.0, "CANH"), _pad("6", 10.0, 11.0, "CANL")], w=1.0, h=2.0),
                _comp("R1", 6.0, 14.5, [_pad("1", 6.0, 14.0, "CANL"), _pad("2", 6.0, 15.0, "CANH")], value="120R", dnp=r1_dnp, w=1.0, h=1.5),
            ],
            tracks=tracks,
            vias=vias,
            include_stackup=include_stackup,
            extra={"differentialPairs": [diff_decl]},
        )

    def test_can_trunk_vs_dnp_stub_and_moving_vias_to_trunk(self):
        # 1. R1 DNP with 2 vias in 3 mm stub
        snap_dnp = self._build_can_snap(r1_dnp=True, move_vias_to_trunk=False)
        res_dnp = analyze_differential_pairs(snap_dnp)
        p_dnp = res_dnp["pairs"][0]
        self.assertAlmostEqual(p_dnp["trunk"]["posLengthMm"], 8.0, places=3)
        self.assertAlmostEqual(p_dnp["trunk"]["negLengthMm"], 8.0, places=3)
        self.assertAlmostEqual(p_dnp["trunk"]["skewMm"], 0.0, places=3)
        self.assertEqual(p_dnp["trunk"]["posViaCount"], 0)
        self.assertEqual(p_dnp["trunk"]["negViaCount"], 0)
        self.assertAlmostEqual(p_dnp["totals"]["negTotalCopperMm"], 11.0, places=3)
        self.assertTrue(p_dnp["hasDnpCopperStub"])
        stub = next(s for s in p_dnp["stubs"] if s["net"] == "CANL")
        self.assertAlmostEqual(stub["lengthMm"], 3.0, places=3)
        self.assertEqual(stub["viaCount"], 2)
        self.assertEqual(stub["loadState"], "dnp")

        # 2. R1 populated: same physical copper stub length/vias, loadState becomes populated
        snap_pop = self._build_can_snap(r1_dnp=False, move_vias_to_trunk=False)
        stub_pop = next(s for s in analyze_differential_pairs(snap_pop)["pairs"][0]["stubs"] if s["net"] == "CANL")
        self.assertAlmostEqual(stub_pop["lengthMm"], 3.0, places=3)
        self.assertEqual(stub_pop["viaCount"], 2)
        self.assertEqual(stub_pop["loadState"], "populated")

        # 3. Moving same 2 vias onto main trunk MUST change trunk via count & asymmetric layer changes
        snap_trunk_via = self._build_can_snap(r1_dnp=True, move_vias_to_trunk=True)
        p_tv = analyze_differential_pairs(snap_trunk_via)["pairs"][0]
        self.assertEqual(p_tv["trunk"]["posViaCount"], 0)
        self.assertEqual(p_tv["trunk"]["negViaCount"], 2)
        self.assertGreater(len(p_tv["trunk"]["asymmetricLayerChanges"]), 0)
        stub_tv = next(s for s in p_tv["stubs"] if s["net"] == "CANL")
        self.assertEqual(stub_tv["viaCount"], 0)

        # 4. Missing protocol budget or stackup MUST forbid auto length-tune & impedance conclusions
        self.assertFalse(p_dnp["autoLengthTuneAllowed"])
        self.assertEqual(p_dnp["impedanceConclusion"], "unverified_missing_protocol_or_stackup")
        snap_no_stack = self._build_can_snap(include_stackup=False, with_budget=True)
        p_ns = analyze_differential_pairs(snap_no_stack)["pairs"][0]
        self.assertTrue(p_ns["autoLengthTuneAllowed"])
        self.assertEqual(p_ns["impedanceConclusion"], "unverified_missing_protocol_or_stackup")

    def test_4pin_cmc_and_tvs_topology(self):
        snap = _mini_4layer_snap(
            components=[
                _comp("J1", 2.0, 10.5, [_pad("1", 2.0, 10.0, "CANH_EXT"), _pad("2", 2.0, 11.0, "CANL_EXT")], w=1.0, h=2.0),
                _comp("D4", 4.0, 12.5, [_pad("1", 4.0, 12.0, "CANH_EXT"), _pad("2", 4.0, 13.0, "CANL_EXT"), _pad("3", 4.0, 14.0, "GND")], role="esd_tvs", w=1.0, h=2.5),
                _comp(
                    "L1",
                    6.0,
                    10.5,
                    [_pad("1", 5.5, 10.0, "CANH_EXT"), _pad("2", 6.5, 10.0, "CANH"), _pad("4", 5.5, 11.0, "CANL_EXT"), _pad("3", 6.5, 11.0, "CANL")],
                    role="common_mode_choke",
                    w=1.5,
                    h=2.0,
                ),
                _comp("U5", 12.0, 10.5, [_pad("7", 12.0, 10.0, "CANH"), _pad("6", 12.0, 11.0, "CANL")], w=1.0, h=2.0),
            ],
            tracks=[
                _track("T_H1", "CANH_EXT", 2.0, 10.0, 5.5, 10.0),
                _track("T_L1", "CANL_EXT", 2.0, 11.0, 5.5, 11.0),
                _track("T_TVSH", "CANH_EXT", 4.0, 10.0, 4.0, 12.0),
                _track("T_TVSL", "CANL_EXT", 4.0, 11.0, 4.0, 13.0),
                _track("T_H2", "CANH", 6.5, 10.0, 12.0, 10.0),
                _track("T_L2", "CANL", 6.5, 11.0, 12.0, 11.0),
            ],
            extra={
                "differentialPairs": [
                    {
                        "id": "CAN_CMC",
                        "posNet": "CANH_EXT",
                        "negNet": "CANL_EXT",
                        "source": "J1",
                        "sink": "U5",
                    }
                ]
            },
        )
        p = analyze_differential_pairs(snap)["pairs"][0]
        # Trunk across CMC: 3.5 + 5.5 = 9.0 mm each side
        self.assertAlmostEqual(p["trunk"]["posLengthMm"], 9.0, places=3)
        self.assertAlmostEqual(p["trunk"]["negLengthMm"], 9.0, places=3)
        self.assertIsNotNone(p["seriesCommonModeChoke"])
        self.assertEqual(p["seriesCommonModeChoke"]["designator"], "L1")
        self.assertTrue(any(s["stubKind"] == "tvs_esd" for s in p["stubs"]))


class TestIssue28FourLayerReturnPath(unittest.TestCase):
    """Issue #28: Unified 4L ref layer, remote L2 vs L3 solid/antipad/slot, BIAS via exit, shared eventId."""

    def _build_l4_snap(self, mode="remote_l2_only", split_segments=False):
        filled = [{"id": "FC_L2", "net": "GND", "layer": "L2", "polygon": _rect_poly(0, 0, 54, 28)}]
        pours = [{"id": "P_L2", "net": "GND", "layer": "L2", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)}]
        vias = []

        if mode == "l3_solid":
            filled.append({"id": "FC_L3", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 54, 28)})
            pours.append({"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)})
        elif mode == "l3_antipad":
            # L3 GND has a local antipad void (1.0 mm) around another net's via at (15, 10)
            filled.append({"id": "FC_L3A", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 14.5, 28)})
            filled.append({"id": "FC_L3B", "net": "GND", "layer": "L3", "polygon": _rect_poly(15.5, 0, 54, 28)})
            pours.append({"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)})
            vias.append(_via("V_SCL", "SCL", 15.0, 10.0, layers=("L1", "L4"), dia=0.6, drill=0.3))
        elif mode == "l3_slot":
            filled.append({"id": "FC_L3A", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 13.5, 28)})
            filled.append({"id": "FC_L3B", "net": "GND", "layer": "L3", "polygon": _rect_poly(16.5, 0, 54, 28)})
            pours.append({"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)})
        elif mode == "missing_copper":
            filled = []
            pours = []

        if not split_segments:
            tracks = [_track("T1", "SCK2", 10.0, 10.0, 20.0, 10.0, layer="L4")]
        else:
            tracks = [
                _track(f"T1_{i}", "SCK2", 10.0 + 2.0 * i, 10.0, 10.0 + 2.0 * (i + 1), 10.0, layer="L4")
                for i in range(5)
            ]

        return _mini_4layer_snap(
            components=[
                _comp("U1", 10.0, 10.0, [_pad("1", 10.0, 10.0, "SCK2", layer="L4"), _pad("2", 10.0, 14.0, "GND", layer="L4", pad_type="tht")], layer="L4"),
                _comp("U3", 20.0, 10.0, [_pad("1", 20.0, 10.0, "SCK2", layer="L4"), _pad("2", 20.0, 14.0, "GND", layer="L4", pad_type="tht")], layer="L4"),
            ],
            tracks=tracks,
            vias=vias,
            filled_copper=filled,
            pour_boundaries=pours,
        )

    def test_4layer_modes_unified_ref_and_shared_event_ids(self):
        # 1. L4 ("bottom") with only remote L2 ("in1") GND: cannot be confirmed adjacent!
        snap_remote = self._build_l4_snap("remote_l2_only")
        rp_rem = analyze_return_path(snap_remote)
        ta_rem = analyze_traces(snap_remote)
        sc_rem = score_pcb(snap_remote)
        ref_l4 = rp_rem["referenceLayerSelections"]["bottom"]
        self.assertEqual(ref_l4["referenceLayer"], "in1")
        self.assertEqual(ref_l4["adjacency"], "remote_only")
        self.assertFalse(ref_l4["confirmedAdjacentReference"])
        self.assertAlmostEqual(ref_l4["dielectricDistanceMm"], 1.274, places=3)
        self.assertTrue(any(e["eventKind"] == "remote_reference_only" for e in rp_rem["referenceInterruptions"]))
        # trace-audit, return-path-audit, and pcb-score MUST share identical eventIds
        rp_ids = {e["eventId"] for e in rp_rem["referenceInterruptions"]}
        ta_ids = {e["eventId"] for e in ta_rem["groundSplitCrossings"]}
        sc_metric = next(m for m in sc_rem["softMetrics"] if m["id"] == "return_path.reference_continuity")
        sc_ids = {loc["eventId"] for loc in sc_metric["locations"]}
        self.assertEqual(rp_ids, ta_ids)
        self.assertEqual(rp_ids, sc_ids)

        # 2. L3 ("in2") solid GND -> confirmed adjacent reference at 0.2 mm, 0 interruptions
        snap_solid = self._build_l4_snap("l3_solid")
        rp_solid = analyze_return_path(snap_solid)
        self.assertEqual(rp_solid["referenceLayerSelections"]["bottom"]["referenceLayer"], "in2")
        self.assertTrue(rp_solid["referenceLayerSelections"]["bottom"]["confirmedAdjacentReference"])
        self.assertAlmostEqual(rp_solid["referenceLayerSelections"]["bottom"]["dielectricDistanceMm"], 0.2, places=3)
        self.assertEqual(len(rp_solid["referenceInterruptions"]), 0)

        # 3. L3 antipad around SCL via -> adjacent_antipad
        snap_ap = self._build_l4_snap("l3_antipad")
        rp_ap = analyze_return_path(snap_ap)
        self.assertEqual(len(rp_ap["referenceInterruptions"]), 1)
        self.assertEqual(rp_ap["referenceInterruptions"][0]["eventKind"], "adjacent_antipad")

        # 4. L3 wide crossing slot -> slot_crossing & segmentation invariance
        snap_slot_1 = self._build_l4_snap("l3_slot", split_segments=False)
        snap_slot_5 = self._build_l4_snap("l3_slot", split_segments=True)
        rp_s1 = analyze_return_path(snap_slot_1)
        rp_s5 = analyze_return_path(snap_slot_5)
        self.assertEqual(len(rp_s1["referenceInterruptions"]), 1)
        self.assertEqual(rp_s1["referenceInterruptions"][0]["eventKind"], "slot_crossing")
        self.assertEqual(len(rp_s5["referenceInterruptions"]), 1)
        self.assertEqual(rp_s1["referenceInterruptions"][0]["eventId"], rp_s5["referenceInterruptions"][0]["eventId"])

        # 5. Missing filled copper -> verified=False
        snap_miss = self._build_l4_snap("missing_copper")
        rp_miss = analyze_return_path(snap_miss)
        self.assertFalse(rp_miss["verified"])

    def test_bias_same_net_via_exit_and_layer_change_reference_shift(self):
        snap = _mini_4layer_snap(
            components=[
                _comp("U1", 10.0, 10.0, [_pad("1", 10.0, 10.0, "BIAS", layer="L1"), _pad("2", 10.0, 14.0, "GND", layer="L1", pad_type="tht")]),
                _comp("U2", 20.0, 10.0, [_pad("1", 20.0, 10.0, "BIAS", layer="L4"), _pad("2", 20.0, 14.0, "GND", layer="L4", pad_type="tht")], layer="L4"),
            ],
            tracks=[
                _track("T_L1", "BIAS", 10.0, 10.0, 14.0, 10.0, layer="L1"),
                _track("T_L4", "BIAS", 14.0, 10.0, 20.0, 10.0, layer="L4"),
            ],
            vias=[_via("V_BIAS", "BIAS", 14.0, 10.0, layers=("L1", "L4"), dia=0.6, drill=0.3)],
            filled_copper=[
                {"id": "FC_L2A", "net": "GND", "layer": "L2", "polygon": _rect_poly(0, 0, 13.97, 28)},
                {"id": "FC_L2B", "net": "GND", "layer": "L2", "polygon": _rect_poly(14.03, 0, 54, 28)},
                {"id": "FC_L3", "net": "3V3", "layer": "L3", "polygon": _rect_poly(0, 0, 54, 28)},
            ],
            pour_boundaries=[
                {"id": "P_L2", "net": "GND", "layer": "L2", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)},
                {"id": "P_L3", "net": "3V3", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)},
            ],
        )
        rp = analyze_return_path(snap)
        self.assertGreaterEqual(len(rp["sameNetViaExits"]), 1)
        self.assertEqual(rp["sameNetViaExits"][0]["eventKind"], "same_net_via_exit")
        self.assertFalse(any(e["eventKind"] == "slot_crossing" for e in rp["referenceInterruptions"]))
        self.assertGreaterEqual(len(rp["layerChangeAudits"]), 1)


class TestIssue29NonSaturatingScoring(unittest.TestCase):
    """Issue #29: Smooth rational decay preserving 35->10->3->0 resolution + legacy v1 replay."""

    def _build_n_gap_board(self, n_gaps: int, split_first_track: bool = False):
        comps = []
        tracks = []
        for i in range(40):
            y = 1.0 + i * 1.2
            net = f"SIG_NET_{i}"
            if i < n_gaps:
                x1, x2 = 2.0, 12.0
            else:
                x1, x2 = 10.0, 18.0
            comps.append(_comp(f"R{i*2+1}", x1, y, [_pad("1", x1, y, net, layer="top"), _pad("2", x1, y + 0.4, "GND", layer="top", pad_type="tht")], layer="top", w=0.5, h=0.8))
            comps.append(_comp(f"R{i*2+2}", x2, y, [_pad("1", x2, y, net, layer="top"), _pad("2", x2, y + 0.4, "GND", layer="top", pad_type="tht")], layer="top", w=0.5, h=0.8))
            if split_first_track and i == 0 and n_gaps > 0:
                for seg in range(5):
                    sx1 = x1 + (x2 - x1) * seg / 5.0
                    sx2 = x1 + (x2 - x1) * (seg + 1) / 5.0
                    tracks.append(_track(f"T_{i}_{seg}", net, sx1, y, sx2, y, layer="top"))
            else:
                tracks.append(_track(f"T_{i}", net, x1, y, x2, y, layer="top"))

        return _mini_4layer_snap(
            components=comps,
            tracks=tracks,
            board_w=30.0,
            board_h=52.0,
            copper_layers=2,
            pour_boundaries=[{"id": "P_BOT", "net": "GND", "layer": "bottom", "state": "rebuilt", "polygon": _rect_poly(0, 0, 30, 52)}],
            filled_copper=[
                {"id": "FC_BOT_A", "net": "GND", "layer": "bottom", "polygon": _rect_poly(0, 0, 6, 52)},
                {"id": "FC_BOT_B", "net": "GND", "layer": "bottom", "polygon": _rect_poly(8, 0, 30, 52)},
            ],
        )

    def test_35_10_3_0_monotonic_discrimination_and_legacy_v1_replay(self):
        scores_v2 = {}
        scores_v1 = {}
        for n in (35, 10, 3, 0):
            s = self._build_n_gap_board(n)
            r2 = score_pcb(s, rule_version="builtin-2.0")
            r1 = score_pcb(s, rule_version="builtin-1.0")
            m2 = next(m for m in r2["softMetrics"] if m["id"] == "return_path.reference_continuity")
            m1 = next(m for m in r1["softMetrics"] if m["id"] == "return_path.reference_continuity")
            scores_v2[n] = m2["earnedPoints"]
            scores_v1[n] = m1["earnedPoints"]
            self.assertEqual(r2["ruleVersion"], "builtin-2.0")
            self.assertEqual(r2["curveVersion"], "rational_decay_v2")
            self.assertEqual(m2["curve"]["type"], "rational_decay")
            self.assertIn("marginalDeductionPerUnit", m2)
            self.assertIn("saturated", m2)

        # v2 preserves strict monotonic discrimination: 35 < 10 < 3 < 0
        self.assertGreater(scores_v2[35], 0.0)
        self.assertLess(scores_v2[35], scores_v2[10])
        self.assertLess(scores_v2[10], scores_v2[3])
        self.assertLess(scores_v2[3], scores_v2[0])

        # Legacy v1 replays old saturating curve where 3, 10, 35 all collapse to 0
        self.assertEqual(scores_v1[35], 0.0)
        self.assertEqual(scores_v1[10], 0.0)
        self.assertEqual(scores_v1[3], 0.0)
        self.assertGreater(scores_v1[0], 0.0)

        # Splitting track segments MUST NOT gain score
        s10_raw = self._build_n_gap_board(10, split_first_track=False)
        s10_split = self._build_n_gap_board(10, split_first_track=True)
        r_raw = score_pcb(s10_raw)
        r_split = score_pcb(s10_split)
        self.assertEqual(r_raw["scoreSummary"]["conservativeScore"], r_split["scoreSummary"]["conservativeScore"])

        # Hard DRC fail still blocks selection despite high soft score
        s_bad = self._build_n_gap_board(0)
        s_bad["drc"]["errorCount"] = 1
        r_bad = score_pcb(s_bad)
        self.assertEqual(r_bad["verdict"], "HARD_FAIL")
        self.assertFalse(r_bad["autoSelectEligible"])


class TestIssue30EvidenceAndReleaseGating(unittest.TestCase):
    """Issue #30: Geometric comparability vs engineering release, 4-state applicability, 3 coverages, 4L warning."""

    def test_offline_geometric_vs_missing_required_vs_explicit_na_and_4l_warning(self):
        snap_555 = build_555_benchmark_snapshot()

        # 1. Offline geometric comparison mode (no constraints, no board_profile):
        #    Comparable for geometry, NOT eligible for engineering release!
        r_geom = score_pcb(snap_555)
        self.assertEqual(r_geom["geometricComparability"], "comparable")
        self.assertTrue(r_geom["autoSelectEligible"])
        self.assertFalse(r_geom["engineeringReleaseEligible"])
        self.assertEqual(r_geom["engineeringReleaseStatus"], "GEOMETRIC_ONLY_UNVERIFIED_FOR_RELEASE")
        hg_con = next(g for g in r_geom["hardGates"] if g["id"] == "hard.constraints_valid")
        self.assertEqual(hg_con["applicabilityState"], "undeclared")
        # 3 side-by-side coverage metrics present with denominators & uncovered items
        cb = r_geom["coverageBreakdown"]
        self.assertIn("denominator", cb["geometricCompleteness"])
        self.assertIn("missingSections", cb["geometricCompleteness"])
        self.assertIn("applicableWeight", cb["scoredWeightCoverage"])
        self.assertIn("uncoveredItems", cb["scoredWeightCoverage"])
        self.assertIn("denominatorCount", cb["engineeringRuleVerification"])
        self.assertIn("uncoveredItems", cb["engineeringRuleVerification"])

        # 2. Board profile declares required evidence, but evidence is missing -> blocks auto-release!
        r_req_miss = score_pcb(
            snap_555,
            board_profile="robot_sensor_4layer",
            required_evidence=[
                {"id": "ev_nonmag", "name": "C32 non-magnetic material proof", "required": True, "status": "missing", "source": "board_profile"},
                {"id": "ev_sync", "name": "FSYNC skew budget", "required": True, "status": "missing", "source": "board_profile"},
            ],
        )
        self.assertFalse(r_req_miss["autoSelectEligible"])
        self.assertFalse(r_req_miss["engineeringReleaseEligible"])
        self.assertEqual(r_req_miss["verdict"], "INCOMPLETE_HARD_EVIDENCE")
        hg_ev = next(g for g in r_req_miss["hardGates"] if g["id"] == "hard.required_engineering_evidence")
        self.assertEqual(hg_ev["applicabilityState"], "required_missing_evidence")

        # 3. Explicitly confirmed N/A evidence with provenance -> does NOT false-block
        r_explicit_na = score_pcb(
            snap_555,
            board_profile="simple_2layer_demo",
            required_evidence=[
                {
                    "id": "ev_rf",
                    "name": "RF impedance proof",
                    "required": False,
                    "status": "explicitly_not_applicable",
                    "reason": "No RF/antenna on board",
                    "source": "engineer_review",
                }
            ],
        )
        self.assertTrue(r_explicit_na["autoSelectEligible"])
        hg_ev_na = next(g for g in r_explicit_na["hardGates"] if g["id"] == "hard.required_engineering_evidence")
        self.assertEqual(hg_ev_na["applicabilityState"], "explicitly_not_applicable")

        # 4. 4-layer board under default_2layer_v1 -> explicit weight-profile notice
        snap_4l = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "SIG1"), _pad("2", 10, 14, "GND", pad_type="tht")]),
                _comp("U2", 20, 10, [_pad("1", 20, 10, "SIG1"), _pad("2", 20, 14, "GND", pad_type="tht")]),
            ],
            tracks=[_track("T1", "SIG1", 10, 10, 20, 10)],
        )
        r_4l = score_pcb(snap_4l)
        self.assertIsNotNone(r_4l["weightProfileNotice"])
        self.assertEqual(r_4l["weightProfileNotice"]["copperLayerCount"], 4)
        self.assertIn("default_2layer_v1", r_4l["weightProfileNotice"]["limitations"])

        # 5. Anti-gaming: switching boardProfile cannot make incompatible runs comparable
        r_a = score_pcb(snap_4l, candidate_id="cand_a", board_profile="profile_a", required_evidence=[{"id": "ev1", "required": True, "status": "missing", "source": "spec"}])
        r_b = score_pcb(snap_4l, candidate_id="cand_b", board_profile="profile_b")
        cmp_res = compare_pcb_candidates([r_a, r_b])
        self.assertFalse(cmp_res["comparable"])
        self.assertIsNone(cmp_res["autoWinner"])

    def test_cli_pcb_score_rule_version_and_board_profile(self):
        snap = build_555_benchmark_snapshot()
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "snap.json"
            sp.write_text(json.dumps(snap), encoding="utf-8")
            p = subprocess.run(
                [sys.executable, str(AUDIT_CLI), "pcb-score", "--snapshot", str(sp), "--rule-version", "builtin-2.0", "--board-profile", "offline_demo"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["ruleVersion"], "builtin-2.0")
            self.assertEqual(out["boardProfile"], "offline_demo")
            self.assertIn("coverageBreakdown", out)


class TestPhase3Round1RegressionsA(unittest.TestCase):
    """Explicit regressions for every Round 1 Auditor A blocking finding (B1-B11)."""

    def test_b1_declared_roles_override_regex_in_chains_traces_scoring_and_strategy(self):
        # Pull-up to declared power_rail alias S33 + T-branch on S33 + declared spi net named V1_CLK + buck VIN_HOT declared power_rail
        snap = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "V1_CLK"), _pad("2", 10, 12, "S33"), _pad("3", 10, 14, "GND", pad_type="tht")]),
                _comp("R_PU", 15, 10, [_pad("1", 15, 10, "V1_CLK"), _pad("2", 16.5, 10, "S33")], value="10k"),
                _comp("U2", 25, 10, [_pad("1", 25, 10, "V1_CLK"), _pad("2", 25, 12, "S33"), _pad("3", 25, 14, "GND", pad_type="tht")]),
                _comp("U3", 25, 18, [_pad("1", 25, 18, "S33"), _pad("2", 25, 20, "GND", pad_type="tht")]),
                _comp("U_BUCK", 40, 10, [_pad("1", 40, 10, "VIN_HOT", pin_name="VIN"), _pad("2", 40, 12, "SW_NODE", pin_name="SW"), _pad("3", 40, 14, "GND", pad_type="tht")], value="TPS5430"),
                _comp("L1", 44, 12, [_pad("1", 44, 12, "SW_NODE"), _pad("2", 46, 12, "S33")], value="10uH"),
                _comp("CIN", 38, 10, [_pad("1", 38, 10, "VIN_HOT"), _pad("2", 38, 12, "GND", pad_type="tht")], value="10uF"),
            ],
            tracks=[
                _track("T_CLK", "V1_CLK", 10, 10, 25, 10),
                _track("T_S33_1", "S33", 10, 12, 25, 12),
                _track("T_S33_2", "S33", 25, 12, 25, 18),
                _track("T_S33_3", "S33", 16.5, 10, 16.5, 12),
                _track("T_S33_4", "S33", 25, 12, 46, 12),
                _track("T_VIN", "VIN_HOT", 38, 10, 40, 10),
                _track("T_SW", "SW_NODE", 40, 12, 44, 12),
            ],
            extra={"netRoles": {"S33": "power_rail", "V1_CLK": "spi", "VIN_HOT": "power_rail"}},
        )
        # Signal chains MUST block R_PU -> S33 as shunt/pull-up rather than creating a chain into S33
        sc = analyze_signal_chains(snap)
        self.assertFalse(any("S33" in c["physicalNets"] for c in sc["chains"]))
        # Trace analysis MUST treat S33 as power/ground (branch-exempt) and V1_CLK as signal (NOT power)
        ta = analyze_traces(snap)
        self.assertTrue(ta["nets"]["S33"]["isPowerOrGround"])
        self.assertFalse(ta["nets"]["V1_CLK"]["isPowerOrGround"])
        # Routing strategy MUST NOT silently override manual_declaration on VIN_HOT to power_switching_loop
        rs = build_routing_strategy(snap)
        vin_entry = next(n for n in rs["routingPlan"] if n["net"] == "VIN_HOT")
        self.assertEqual(vin_entry["group"], "power_rail")
        # Scoring MUST treat V1_CLK as critical signal (not filtered out as power_or_gnd)
        sr = score_pcb(snap)
        self.assertIn("V1_CLK", sr["netRolesSummary"]["criticalSignalNets"])
        self.assertNotIn("S33", sr["netRolesSummary"]["criticalSignalNets"])

    def test_b2_dual_channel_buck_boot1_and_sw1_not_downgraded(self):
        snap = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [
                    _pad("1", 10, 10, "BOOT1", pin_name="BOOT1"),
                    _pad("2", 10, 12, "SW1", pin_name="SW1"),
                    _pad("3", 10, 14, "VIN", pin_name="VIN"),
                    _pad("4", 10, 16, "GND", pin_name="GND", pad_type="tht"),
                ], value="LM5143_BUCK"),
                _comp("C_BST1", 14, 11, [_pad("1", 14, 10, "BOOT1"), _pad("2", 14, 12, "SW1")], value="100nF"),
                _comp("L1", 18, 12, [_pad("1", 18, 12, "SW1"), _pad("2", 22, 12, "VOUT1")], value="4.7uH"),
                _comp("R_BLEED", 18, 15, [_pad("1", 18, 12, "SW1"), _pad("2", 18, 16, "GND", pad_type="tht")], value="100k"),
            ],
            tracks=[
                _track("T1", "BOOT1", 10, 10, 14, 10),
                _track("T2", "SW1", 10, 12, 18, 12),
            ],
        )
        tbl = classify_pcb_nets(snap)
        self.assertEqual(tbl["nets"]["BOOT1"]["role"], "power_switching_loop")
        self.assertEqual(tbl["nets"]["SW1"]["role"], "power_switching_loop")
        self.assertNotEqual(tbl["nets"]["SW1"]["role"], "general_low_speed")

    def test_b3_trace_optimizer_strictly_protects_unknown_nets_in_plan_and_apply(self):
        snap = _mini_4layer_snap(
            components=[
                _comp("U1", 5, 10, [_pad("1", 5, 10, "MYSTERY_NET"), _pad("2", 5, 14, "GND", pad_type="tht")]),
                _comp("U2", 25, 10, [_pad("1", 25, 10, "MYSTERY_NET"), _pad("2", 25, 14, "GND", pad_type="tht")]),
            ],
            tracks=[
                _track("T1", "MYSTERY_NET", 5, 10, 15, 22),
                _track("T2", "MYSTERY_NET", 15, 22, 25, 10),
            ],
        )
        plan_res = plan_trace_optimizations(snap)
        apply_res = apply_trace_optimizations(snap, authorized_copy=True)
        skipped_names = {s["net"] for s in plan_res["skippedProtectedNets"]}
        self.assertIn("MYSTERY_NET", skipped_names)
        self.assertEqual(plan_res["proposalCount"], 0)
        self.assertFalse(apply_res["applied"])
        self.assertFalse(apply_res["rolledBack"])

    def test_b4_parallel_diff_terminator_blocked_from_signal_chains(self):
        snap = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [_pad("6", 10, 10, "CANH", pin_name="CANH"), _pad("7", 10, 12, "CANL", pin_name="CANL"), _pad("2", 10, 14, "GND", pad_type="tht")]),
                _comp("R1", 22, 11, [_pad("1", 22, 10, "CANH"), _pad("2", 22, 12, "CANL")], value="120R"),
                _comp("J1", 28, 10, [_pad("1", 28, 10, "CANH"), _pad("2", 28, 12, "CANL")]),
            ],
            tracks=[
                _track("TH", "CANH", 10, 10, 28, 10),
                _track("TL", "CANL", 10, 12, 28, 12),
            ],
        )
        sc = analyze_signal_chains(snap)
        self.assertEqual(len(sc["chains"]), 0)
        self.assertTrue(any(b["code"] == "PARALLEL_OR_DIFF_TERMINATION_BLOCKED" and b["designator"] == "R1" for b in sc["blockedTraversals"]))
        sr = score_pcb(snap)
        self.assertFalse(any(g["id"] == "hard.signal_chain_integrity" and g["status"] == "fail" for g in sr["hardGates"]))

    def test_b5_b6_b7_diff_pair_cmc_ic_side_symmetric_neg_and_constraint_merge(self):
        # 4-pin CMC genuinely rotated 90 deg (pads arranged vertically along Y-windings at x=14/16, y=10/12),
        # declared by IC-side nets (positiveNet/negativeNet) while CMC exits to CANH_EXT/CANL_EXT,
        # plus neg-side uncoupled layer hop & multi-constraint merge (length_mismatch + differential_impedance)
        snap = _mini_4layer_snap(
            components=[
                _comp("U1", 5, 10, [_pad("6", 5, 10, "CANH", pin_name="CANH"), _pad("7", 5, 12, "CANL", pin_name="CANL"), _pad("2", 5, 14, "GND", pad_type="tht")]),
                {
                    **_comp("L1", 15, 11, [
                        _pad("1", 14, 9.5, "CANH"),
                        _pad("2", 14, 11.0, "CANH_EXT"),
                        _pad("4", 16, 9.5, "CANL"),
                        _pad("3", 16, 11.0, "CANL_EXT"),
                    ], value="ACT45B_CMC", role="common_mode_choke"),
                    "rotation": 90.0,
                },
                _comp("J1", 30, 11, [_pad("1", 30, 10, "CANH_EXT"), _pad("2", 30, 12, "CANL_EXT")]),
            ],
            tracks=[
                _track("T_H1", "CANH", 5, 10, 14, 9.5, layer="L1"),
                _track("T_L1", "CANL", 5, 12, 16, 9.5, layer="L1"),
                _track("T_H2", "CANH_EXT", 14, 11.0, 30, 10, layer="L1"),
                # Neg-side hops to L4 and detours away (uncoupled on neg side!)
                _track("T_L2A", "CANL_EXT", 16, 11.0, 20, 12, layer="L1"),
                _track("T_L2B", "CANL_EXT", 20, 12, 20, 22, layer="L4"),
                _track("T_L2C", "CANL_EXT", 20, 22, 30, 12, layer="L4"),
            ],
            vias=[_via("V_NEG", "CANL_EXT", 20, 12, layers=("L1", "L4")), _via("V_NEG2", "CANL_EXT", 30, 12, layers=("L1", "L4"))],
            extra={"differentialPairs": [{"id": "DP_CAN", "positiveNet": "CANH", "negativeNet": "CANL", "source": "U1", "sink": "J1"}]},
        )
        constraints = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [
                {
                    "id": "C_CAN_SKEW",
                    "target": {"kind": "net_pair", "ref": ["CANH", "CANL"]},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "mm",
                    "measurementMethod": "length_mismatch",
                    "bounds": {"max": 0.5},
                    "category": "datasheet_requirement",
                    "severity": "hard",
                    "source": {"origin": "datasheet", "title": "CAN skew"},
                    "confirmationStatus": "confirmed",
                },
                {
                    "id": "C_CAN_Z",
                    "target": {"kind": "net_pair", "ref": ["CANH", "CANL"]},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "ohm",
                    "measurementMethod": "differential_impedance",
                    "bounds": {"target": 120.0, "tolerance": 12.0},
                    "category": "datasheet_requirement",
                    "severity": "advisory",
                    "source": {"origin": "datasheet", "title": "CAN 120 ohm"},
                    "confirmationStatus": "confirmed",
                },
            ],
        }
        from pcb_eval import validate_constraints
        c_rep = validate_constraints(constraints, snapshot=snap)
        dp = analyze_differential_pairs(snap, constraints_rep=c_rep)
        self.assertEqual(len(dp["pairs"]), 1)  # CMC downstream deduplicated!
        p = dp["pairs"][0]
        self.assertEqual(p["pairId"], "DP_CAN")
        self.assertEqual(p["source"], "U1")
        self.assertEqual(p["sink"], "J1")
        self.assertTrue(p["trunk"]["connected"])
        self.assertEqual(p["budgets"]["maxSkewMm"], 0.5)
        self.assertEqual(p["budgets"]["targetImpedanceOhm"], 120.0)
        # Neg-side uncoupled & asymmetric layer change MUST be detected symmetrically!
        self.assertGreater(p["trunk"]["uncoupledLengthMm"], 5.0)
        self.assertGreaterEqual(len(p["trunk"]["asymmetricLayerChanges"]), 1)

    def test_b8_b9_b10_unknown_layer_tiny_middle_split_exterior_run_and_antipad_via_ring(self):
        # B8: Unknown layer never defaults gap=1
        from pcb_eval.return_path import resolve_signal_reference_layer
        snap_4l = _mini_4layer_snap(
            components=[_comp("U1", 10, 10, [_pad("1", 10, 10, "SCK2"), _pad("2", 10, 14, "GND", pad_type="tht")])],
        )
        from pcb_eval import load_pcb_snapshot
        sel_unk = resolve_signal_reference_layer("in99", load_pcb_snapshot(snap_4l), ["in1", "in2"])
        self.assertEqual(sel_unk["adjacency"], "unknown")
        self.assertFalse(sel_unk["confirmedAdjacentReference"])
        self.assertIsNone(sel_unk["layerGap"])

        # B9a: Tiny middle-segment split across 3 mm slot MUST still emit slot_crossing!
        snap_tiny = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "SCK2", layer="L4"), _pad("2", 10, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                _comp("U2", 20, 10, [_pad("1", 20, 10, "SCK2", layer="L4"), _pad("2", 20, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
            ],
            tracks=[
                _track("TA", "SCK2", 10.0, 10.0, 14.0, 10.0, layer="L4"),
                _track("TB", "SCK2", 14.0, 10.0, 14.05, 10.0, layer="L4"),
                _track("TC", "SCK2", 14.05, 10.0, 20.0, 10.0, layer="L4"),
            ],
            filled_copper=[
                {"id": "FC_L3A", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 13.5, 28)},
                {"id": "FC_L3B", "net": "GND", "layer": "L3", "polygon": _rect_poly(16.5, 0, 54, 28)},
            ],
            pour_boundaries=[{"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)}],
        )
        rp_tiny = analyze_return_path(snap_tiny)
        self.assertEqual(len(rp_tiny["referenceInterruptions"]), 1)
        self.assertEqual(rp_tiny["referenceInterruptions"][0]["eventKind"], "slot_crossing")

        # B9b: Long exterior unreferenced run (> 5 mm & >= 50%) emits copper_break
        snap_ext = _mini_4layer_snap(
            components=[
                _comp("U1", 4, 10, [_pad("1", 4, 10, "SCK2", layer="L4"), _pad("2", 4, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                _comp("U2", 24, 10, [_pad("1", 24, 10, "SCK2", layer="L4"), _pad("2", 24, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
            ],
            tracks=[_track("TE", "SCK2", 4.0, 10.0, 24.0, 10.0, layer="L4")],
            filled_copper=[{"id": "FC_L3_SMALL", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 8.0, 28)}],
            pour_boundaries=[{"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 8.0, 28)}],
        )
        rp_ext = analyze_return_path(snap_ext)
        self.assertTrue(any(e["eventKind"] == "copper_break" for e in rp_ext["referenceInterruptions"]))

        # B10: Layer-change via whose center sits in a cut-out anti-pad hole resolves surrounding plane net via concentric rings
        snap_ring = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "SCK2", layer="L1"), _pad("2", 10, 14, "GND", layer="L1", pad_type="tht"), _pad("3", 10, 18, "3V3", layer="L1", pad_type="tht")]),
                _comp("U2", 20, 10, [_pad("1", 20, 10, "SCK2", layer="L4"), _pad("2", 20, 14, "GND", layer="L4", pad_type="tht"), _pad("3", 20, 18, "3V3", layer="L4", pad_type="tht")], layer="L4"),
            ],
            tracks=[
                _track("T1", "SCK2", 10, 10, 15, 10, layer="L1"),
                _track("T2", "SCK2", 15, 10, 20, 10, layer="L4"),
            ],
            vias=[_via("V_LC", "SCK2", 15.0, 10.0, layers=("L1", "L4"), dia=0.6, drill=0.3)],
            filled_copper=[
                {"id": "FC_L2", "net": "GND", "layer": "L2", "polygon": _rect_poly(0, 0, 54, 28), "holes": [_rect_poly(14.5, 9.5, 15.5, 10.5)]},
                {"id": "FC_L3", "net": "3V3", "layer": "L3", "polygon": _rect_poly(0, 0, 54, 28), "holes": [_rect_poly(14.5, 9.5, 15.5, 10.5)]},
            ],
            pour_boundaries=[
                {"id": "P_L2", "net": "GND", "layer": "L2", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)},
                {"id": "P_L3", "net": "3V3", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)},
            ],
        )
        rp_ring = analyze_return_path(snap_ring)
        self.assertEqual(len(rp_ring["layerChangeAudits"]), 1)
        lca = rp_ring["layerChangeAudits"][0]
        self.assertEqual(lca["code"], "DIFFERENT_REFERENCE_NETS_AT_LAYER_CHANGE")
        self.assertEqual({lca["fromReference"]["net"], lca["toReference"]["net"]}, {"GND", "3V3"})

    def test_b11_waived_constraints_mocap_profile_and_anti_gaming_evidence_schema(self):
        snap_555 = build_555_benchmark_snapshot()
        # Waived constraint requires non-empty reason
        r_waived_ok = score_pcb(
            snap_555,
            board_profile="demo_2l",
            required_evidence=[
                {"id": "datasheet_constraints", "name": "Datasheet bounds", "required": True, "status": "waived", "reason": "No datasheet bounds for 555 demo board", "source": "review"},
                {"id": "ev_demo", "name": "Demo check", "required": True, "status": "verified", "source": "review"},
            ],
        )
        self.assertTrue(r_waived_ok["engineeringReleaseEligible"])
        hg_c = next(g for g in r_waived_ok["hardGates"] if g["id"] == "hard.constraints_valid")
        self.assertEqual(hg_c["applicabilityState"], "waived")

        r_waived_no_reason = score_pcb(
            snap_555,
            board_profile="demo_2l",
            required_evidence=[
                {"id": "datasheet_constraints", "name": "Datasheet bounds", "required": True, "status": "waived", "reason": "", "source": "review"},
            ],
        )
        self.assertFalse(r_waived_no_reason["engineeringReleaseEligible"])

        # Built-in mocap_imu_4layer profile enforces required evidence automatically when omitted
        r_mocap = score_pcb(snap_555, board_profile="mocap_imu_4layer")
        self.assertEqual(r_mocap["verdict"], "INCOMPLETE_HARD_EVIDENCE")
        self.assertFalse(r_mocap["autoSelectEligible"])

        # Anti-gaming: cheater marking required evidence as explicitly_not_applicable vs honest candidate with verified evidence
        r_honest = score_pcb(
            snap_555,
            candidate_id="honest",
            board_profile="demo_profile",
            required_evidence=[{"id": "ev1", "required": True, "status": "verified", "source": "lab"}],
        )
        r_cheater = score_pcb(
            snap_555,
            candidate_id="cheater",
            board_profile="demo_profile",
            required_evidence=[{"id": "ev1", "required": False, "status": "explicitly_not_applicable", "reason": "skipped", "source": "cheater"}],
        )
        cmp_res = compare_pcb_candidates([r_honest, r_cheater])
        self.assertFalse(cmp_res["comparable"])
        self.assertIsNone(cmp_res["autoWinner"])

    def test_r2_n1_n2_n3_n4_n5_holes_bent_split_antigaming_series_alias_and_l4_lock(self):
        # N1: filledCopper[].holes MUST be excluded from _gnd_island_at, stitching vias, and copper bridges!
        snap_hole = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "SCK2", layer="L4"), _pad("2", 10, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                _comp("U2", 25, 10, [_pad("1", 25, 10, "SCK2", layer="L4"), _pad("2", 25, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
            ],
            tracks=[_track("T_HOLE", "SCK2", 10, 10, 25, 10, layer="L4")],
            vias=[_via("V_GND_IN_HOLE", "GND", 17.0, 10.0, layers=("L1", "L4"))],
            filled_copper=[
                {"id": "FC_L3_HOLE", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 54, 28), "holes": [_rect_poly(14, 5, 20, 15)]},
            ],
            pour_boundaries=[{"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)}],
        )
        rp_hole = analyze_return_path(snap_hole)
        self.assertEqual(len(rp_hole["referenceInterruptions"]), 1)
        self.assertEqual(rp_hole["referenceInterruptions"][0]["eventKind"], "slot_crossing")
        self.assertTrue(any(v["viaId"] == "V_GND_IN_HOLE" for v in rp_hole["unconnectedStitchingVias"]))

        # N2a: Bent trace crossing 3 mm slot MUST NOT vanish!
        snap_bent = _mini_4layer_snap(
            components=[
                _comp("U1", 10, 10, [_pad("1", 10, 10, "SCK2", layer="L4"), _pad("2", 10, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                _comp("U2", 25, 10, [_pad("1", 25, 10, "SCK2", layer="L4"), _pad("2", 25, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
            ],
            tracks=[
                _track("TA", "SCK2", 10.0, 10.0, 14.0, 10.0, layer="L4"),
                _track("TB1", "SCK2", 14.0, 10.0, 15.0, 12.0, layer="L4"),
                _track("TB2", "SCK2", 15.0, 12.0, 14.5, 10.0, layer="L4"),
                _track("TC", "SCK2", 14.5, 10.0, 25.0, 10.0, layer="L4"),
            ],
            filled_copper=[
                {"id": "FC_L3A", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 13.5, 28)},
                {"id": "FC_L3B", "net": "GND", "layer": "L3", "polygon": _rect_poly(16.5, 0, 54, 28)},
            ],
            pour_boundaries=[{"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)}],
        )
        rp_bent = analyze_return_path(snap_bent)
        self.assertEqual(len(rp_bent["referenceInterruptions"]), 1)
        self.assertEqual(rp_bent["referenceInterruptions"][0]["eventKind"], "slot_crossing")

        # N2b: Split >5 mm slot MUST NOT double-count (1 event, identical to unsplit!)
        def _big_slot(split: bool):
            trks = (
                [_track("TA", "SCK2", 10.0, 10.0, 18.5, 10.0, layer="L4"), _track("TB", "SCK2", 18.5, 10.0, 25.0, 10.0, layer="L4")]
                if split
                else [_track("T1", "SCK2", 10.0, 10.0, 25.0, 10.0, layer="L4")]
            )
            return _mini_4layer_snap(
                components=[
                    _comp("U1", 10, 10, [_pad("1", 10, 10, "SCK2", layer="L4"), _pad("2", 10, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                    _comp("U2", 25, 10, [_pad("1", 25, 10, "SCK2", layer="L4"), _pad("2", 25, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                ],
                tracks=trks,
                filled_copper=[
                    {"id": "FC_L3A", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 12.0, 28)},
                    {"id": "FC_L3B", "net": "GND", "layer": "L3", "polygon": _rect_poly(19.0, 0, 54, 28)},
                ],
                pour_boundaries=[{"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)}],
            )

        rp_bs1 = analyze_return_path(_big_slot(False))
        rp_bs2 = analyze_return_path(_big_slot(True))
        self.assertEqual(len(rp_bs1["referenceInterruptions"]), 1)
        self.assertEqual(len(rp_bs2["referenceInterruptions"]), 1)
        self.assertEqual(rp_bs1["referenceInterruptions"][0]["eventId"], rp_bs2["referenceInterruptions"][0]["eventId"])

        # N2c: Split 6 mm exterior unreferenced run MUST keep identical copper_break & eventId (zero anti-gaming bypass!)
        def _ext_6mm(split: bool):
            trks = (
                [_track("TA", "SCK2", 10.0, 10.0, 14.0, 10.0, layer="L4"), _track("TB", "SCK2", 14.0, 10.0, 18.0, 10.0, layer="L4")]
                if split
                else [_track("T1", "SCK2", 10.0, 10.0, 18.0, 10.0, layer="L4")]
            )
            return _mini_4layer_snap(
                components=[
                    _comp("U1", 10, 10, [_pad("1", 10, 10, "SCK2", layer="L4"), _pad("2", 10, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                    _comp("U2", 18, 10, [_pad("1", 18, 10, "SCK2", layer="L4"), _pad("2", 18, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                ],
                tracks=trks,
                filled_copper=[{"id": "FC_L3_LEFT", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 12.0, 28)}],
                pour_boundaries=[{"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 12.0, 28)}],
            )

        rp_ex1 = analyze_return_path(_ext_6mm(False))
        rp_ex2 = analyze_return_path(_ext_6mm(True))
        self.assertEqual(len(rp_ex1["referenceInterruptions"]), 1)
        self.assertEqual(len(rp_ex2["referenceInterruptions"]), 1)
        self.assertEqual(rp_ex1["referenceInterruptions"][0]["eventKind"], "copper_break")
        self.assertEqual(rp_ex2["referenceInterruptions"][0]["eventKind"], "copper_break")
        self.assertEqual(rp_ex1["referenceInterruptions"][0]["eventId"], rp_ex2["referenceInterruptions"][0]["eventId"])

        # N3: Declared signal net matching POWER_NET_RX (`V1_CLK` declared `spi`) MUST still propagate through series R7 -> OPAQUE_SCK2!
        snap_prop = _mini_4layer_snap(
            components=[
                _comp("U1", 5, 10, [_pad("1", 5, 10, "V1_CLK"), _pad("2", 5, 14, "GND", pad_type="tht")]),
                _comp("R7", 10, 10, [_pad("1", 9, 10, "V1_CLK"), _pad("2", 11, 10, "OPAQUE_SCK2")], value="33R"),
                _comp("U2", 20, 10, [_pad("1", 20, 10, "OPAQUE_SCK2"), _pad("2", 20, 14, "GND", pad_type="tht")]),
            ],
            tracks=[_track("T1", "V1_CLK", 5, 10, 9, 10), _track("T2", "OPAQUE_SCK2", 11, 10, 20, 10)],
            extra={"netRoles": {"V1_CLK": "spi"}},
        )
        tbl_prop = classify_pcb_nets(snap_prop)
        self.assertEqual(tbl_prop["nets"]["OPAQUE_SCK2"]["role"], "clock_and_differential")
        self.assertIn("OPAQUE_SCK2", tbl_prop["criticalSignalNets"])

        # N5: 4-layer locked_position constraint with layer="L4" MUST match bottom-layer component U1 cleanly!
        snap_l4_lock = _mini_4layer_snap(
            components=[_comp("U1", 10, 10, [_pad("1", 10, 10, "SIG1", layer="L4"), _pad("2", 10, 14, "GND", layer="L4", pad_type="tht")], layer="L4")],
        )
        c_l4 = {
            "schemaVersion": "pcb-constraints/1.0",
            "constraints": [
                {
                    "id": "C_LOCK_U1",
                    "target": {"kind": "component", "ref": "U1"},
                    "applicability": {"active": True, "when": "always"},
                    "unit": "mm",
                    "measurementMethod": "locked_position",
                    "bounds": {"xMm": 10.0, "yMm": 10.0, "layer": "L4", "tolMm": 0.1},
                    "category": "user_mechanical_lock",
                    "severity": "hard",
                    "source": {"origin": "user_spec", "title": "Bottom IMU lock"},
                    "confirmationStatus": "confirmed",
                }
            ],
        }
        sc_l4 = score_pcb(snap_l4_lock, constraints_or_path=c_l4, stage="CP3")
        hg_lk = next(g for g in sc_l4["hardGates"] if g["id"] == "hard.locked_parts_intact")
        self.assertEqual(hg_lk["status"], "pass")

        # R3-3: 4-layer snapshot with stackup.copperLayerCount=4 and empty layers=[] STILL normalizes lock L4 -> bottom!
        snap_l4_empty_ly = _mini_4layer_snap(
            components=[_comp("U1", 10, 10, [_pad("1", 10, 10, "SIG1", layer="L4"), _pad("2", 10, 14, "GND", layer="L4", pad_type="tht")], layer="L4")],
        )
        snap_l4_empty_ly["stackup"] = {"copperLayerCount": 4, "totalThicknessMm": 1.6, "layers": []}
        sc_l4_empty = score_pcb(snap_l4_empty_ly, constraints_or_path=c_l4, stage="CP3")
        hg_lk2 = next(g for g in sc_l4_empty["hardGates"] if g["id"] == "hard.locked_parts_intact")
        self.assertEqual(hg_lk2["status"], "pass")

        # R3-1: Pad inside a filledCopper cutout hole MUST be detected as openNet by trace_graph & score_pcb hard gate!
        snap_pad_in_hole = _mini_4layer_snap(
            components=[
                _comp("U1", 5, 14, [_pad("1", 5, 10, "VDD"), _pad("2", 5, 14, "GND", pad_type="tht")]),
                _comp("C1", 15, 14, [_pad("1", 15, 10, "VDD"), _pad("2", 15, 14, "GND", pad_type="tht")], value="100nF"),
            ],
            tracks=[_track("T_VDD", "VDD", 5, 10, 15, 10, layer="L1")],
            filled_copper=[
                {"id": "FC_L3_HOLE", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 54, 28), "holes": [_rect_poly(12, 11, 18, 17)]},
            ],
            pour_boundaries=[{"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)}],
        )
        ta_pih = analyze_traces(snap_pad_in_hole)
        self.assertTrue(ta_pih["nets"]["GND"]["openNet"])
        sc_pih = score_pcb(snap_pad_in_hole, stage="CP4")
        hg_unr = next(g for g in sc_pih["hardGates"] if g["id"] == "hard.no_unrouted_nets")
        self.assertEqual(hg_unr["status"], "fail")

        # R3-2: Floating copper island strictly inside a cutout hole MUST NOT merge with outer plane!
        snap_float_in_hole = _mini_4layer_snap(
            components=[
                _comp("U1", 5, 10, [_pad("1", 5, 10, "SCK2", layer="L4"), _pad("2", 5, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
                _comp("U2", 30, 10, [_pad("1", 30, 10, "SCK2", layer="L4"), _pad("2", 30, 14, "GND", layer="L4", pad_type="tht")], layer="L4"),
            ],
            tracks=[_track("T_FIH", "SCK2", 5, 10, 30, 10, layer="L4")],
            filled_copper=[
                {"id": "FC_MAIN", "net": "GND", "layer": "L3", "polygon": _rect_poly(0, 0, 54, 28), "holes": [_rect_poly(12, 4, 24, 24)]},
                {"id": "FC_FLOATING_INSIDE_HOLE", "net": "GND", "layer": "L3", "polygon": _rect_poly(15, 7, 21, 21)},
            ],
            pour_boundaries=[{"id": "P_L3", "net": "GND", "layer": "L3", "state": "rebuilt", "polygon": _rect_poly(0, 0, 54, 28)}],
        )
        rp_fih = analyze_return_path(snap_float_in_hole)
        self.assertTrue(any(fi["fillId"] == "FC_FLOATING_INSIDE_HOLE" for fi in rp_fih["floatingIslands"]))
        self.assertEqual(len(rp_fih["referenceInterruptions"]), 1)
        self.assertAlmostEqual(rp_fih["referenceInterruptions"][0]["gapLengthMm"], 12.0, delta=0.1)

        # R3-2a & R3-2b: Hole-aware _fills_overlap edge cases (cross overlap, bridge across neck, nested frame, symmetric 4 edges & gap)
        from pcb_eval.trace_graph import _fills_overlap, _point_in_fill
        def _mm_rect(x0, y0, x1, y1):
            return [{"xMm": float(x0), "yMm": float(y0)}, {"xMm": float(x1), "yMm": float(y0)}, {"xMm": float(x1), "yMm": float(y1)}, {"xMm": float(x0), "yMm": float(y1)}]
        outer = _mm_rect(0, 0, 40, 40)
        hole = _mm_rect(10, 10, 30, 30)
        # 1) Cross-shaped overlap with a hole (must NOT crash on 4-tuple segment intersection!)
        self.assertTrue(_fills_overlap(_mm_rect(0, 8, 30, 12), [_mm_rect(2, 9, 4, 11)], _mm_rect(14, 0, 16, 20), []))
        # 2) Bridge strip spanning across a copper neck between two holes
        self.assertTrue(_fills_overlap(_mm_rect(0, 0, 40, 20), [_mm_rect(2, 2, 18, 18), _mm_rect(22, 2, 38, 18)], _mm_rect(10, 8, 30, 12), []))
        # 3) Concentric nested frame strictly inside hole (with 2 mm clearance) -> False
        self.assertFalse(_fills_overlap(outer, [hole], _mm_rect(12, 12, 28, 28), [_mm_rect(15, 15, 25, 25)]))
        # 4) Symmetric touching on ALL 4 edges of the hole -> True, while 0.2 mm inside -> False!
        for pt_edge in ((10.0, 20.0), (30.0, 20.0), (20.0, 10.0), (20.0, 30.0)):
            self.assertTrue(_point_in_fill(pt_edge, outer, [hole], tol=0.05), f"edge {pt_edge} must be True")
        for box_touch in (
            _mm_rect(10, 15, 20, 25),  # left edge
            _mm_rect(20, 15, 30, 25),  # right edge
            _mm_rect(15, 10, 25, 20),  # bottom edge
            _mm_rect(15, 20, 25, 30),  # top edge
        ):
            self.assertTrue(_fills_overlap(outer, [hole], box_touch, [], tol=0.05))
        self.assertFalse(_fills_overlap(outer, [hole], _mm_rect(10.2, 15, 20, 25), [], tol=0.05))


if __name__ == "__main__":
    unittest.main()
