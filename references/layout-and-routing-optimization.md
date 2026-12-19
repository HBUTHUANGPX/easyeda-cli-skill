# Smart Layout, Critical Routing Strategy, Copper Return-Path, PDN, Trace Optimization & PCB Review

> **Scope**: Issues `#12`–`#20` and `#31`–`#33`. All tools run **strictly read-only / dry-run by default** using Python 3.8+ stdlib only (zero third-party packages). Never overwrite confirmed user designs or call order APIs automatically.

---

## 1. Functional Partitioning & Mechanical Priority (`layout-partition`, `#12`)
- Builds a weighted signal connectivity graph from netlist topology while **excluding/down-weighting high-fanout power/GND nets** so independent subcircuits sharing `VCC`/`GND` are never merged.
- Attaches local decoupling capacitors to their target IC, locks mounting holes/edge connectors/switches/enclosure LEDs first, checks legal connector overhang vs plug-inward orientation errors and locked-part collisions, and outputs an editable `manualAssignments` manifest + offline SVG partition map.
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" layout-partition "<snap.json>" --svg-out "<tmp/partition.svg>" --text
```

## 2. Pad-Accurate Orientation Optimization (`orientation-opt`, `#13`)
- Enumerates allowed legal rotations (default `0/90/180/270°`, no layer flip, never swaps/renumbers pins) around each movable component's **actual package origin `(xMm, yMm)`** (handling eccentric origins accurately).
- Skips mechanically locked parts, fixed-orientation IMUs, connectors, switches, and headers; filters collisions/outline/key-pair violations; counts exact flyline crossings (excluding shared endpoints & same-net branches) and pre-routing escape-corridor widths; flags wirelength-vs-escape trade-offs and keeps current orientation on ties.
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" orientation-opt "<snap.json>" --text
```

## 3. Mechanical, Silkscreen & Robot-Board Assembly Audit (`assembly-audit`, `#19`)
- Supports profiles: `standard`, `hand_solder`, `smt_production`, `robot_board`.
- Distinguishes body footprint, mating sweep, cable bend space, jumper pull-out clearance, mounting tool space, and 3D height (**explicitly marks `3dInterferenceExcluded: unverified_missing_height_data` when height/ceiling data is absent**).
- Audits silkscreen pad-opening clipping, board-edge clipping, text collisions, and post-assembly obscured Pin-1/polarity/battery/LED/debug labels, emitting advisory relocation suggestions + before/after SVG without ever moving locked parts or renaming designators.
- In `robot_board` profile, enforces IMU body-frame axis conventions (`imuAxisSpecs`) and flags mandatory axis-arrow silkscreen confirmation.
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" assembly-audit "<snap.json>" --profile robot_board --specs "<mech.json>" --svg-out "<tmp/silk_fix.svg>" --text
```

## 4. Multi-Candidate Legal Placement Exploration (`layout-explore`, `#18`)
- Preserves original `baseline` verbatim under fixed `(seed, maxCandidates, timeBudgetSec)` without shrinking confirmed board outlines or moving locked objects; evaluates `baseline`, `critical_path_first`, and `congestion_first` strategies.
- Screens candidates with CP3 hard gates, then passes shortlisted legal candidates to an optional isolated-copy equal-budget trial router (`CP4`), keeping CP3 estimates strictly separate from CP4 measurements (stops honestly at CP3 when no trial router is configured).
- Ranks solely via anti-gaming `compare_pcb_candidates`; surfaces Pareto trade-offs and retains `baseline` if no legal improvement beats it.
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" layout-explore "<snap.json>" --constraints "<c.json>" --seed 42 --svg-dir "<tmp/cands>" --text
```

## 5. Topology-Aware Critical-Net Routing Strategy (`routing-strategy`, `#15`)
- Groups nets into 7 tiers (`input_protection`, `local_decoupling`, `power_switching_loop`, `high_impedance_analog`, `clock_and_differential`, `power_rail`, `general_low_speed`), locks critical nets, and emits the permitted `autorouteAllowedNets` subset.
- Separates **Buck** (Cin ↔ HS/LS switches ↔ Cin GND) vs **Boost** (switch ↔ rectifier ↔ Cout ↔ switch GND) hot commutation loops per ADI AN-139, checks 555 timing isolation and ESD stub length, and **refuses to fabricate impedance/skew targets** when protocol parameters are missing.
- `verify_routing_protection(before, after, strategy)` checks per-net canonical geometry digests after autorouting or timeout so locked manual nets are never overwritten.
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" routing-strategy "<snap.json>" --constraints "<c.json>" --topology buck --text
```

## 6. Reference-Plane Return Path & Copper Fill Audit (`return-path-audit`, `#14`)
- Requires rebuilt `filledCopper` (`pourBoundaries[].state == "rebuilt"`); returns `verified: false` when filled geometry is missing or stale.
- Detects floating copper islands, narrow copper bridges, anti-pad void slots, unconnected/floating stitching vias, exact signal return-path interruption start/end/span, and layer-change reference net parity (**never auto-shorts distinct reference nets; never rewards raw via count**).
- Reports decoupling supply pad distance, supply copper path, and GND pad-to-plane return separately (marking loop inductance & EMI as `unverified_requires_em_sim_or_measurement`).
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" return-path-audit "<snap.json>" --min-bridge-mm 1.0 --stitch-radius-mm 3.0 --text
```

## 7. Power PDN Resistance, IR Drop & Bottleneck Audit (`power-pdn-audit`, `#16`)
- Computes piecewise DC resistance $R = \rho(T) \cdot L / (w \cdot t)$, steady-state vs short-peak voltage drop, power dissipation, shared-trunk downstream current aggregation (no double-counting branches), pad-exit/trace necking, and via barrel bottlenecks.
- Never invents missing copper thickness, track width, or via plating thickness; flags parallel loops/copper planes as `bounded_or_unverified`; explicitly marks `thermalAndSafetyProof: unverified_dc_estimate_only`.
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" power-pdn-audit "<snap.json>" --budgets "<pdn_budgets.json>" --temp-c 25 --text
```

## 8. Guarded Local Trace Optimization (`trace-optimize`, `#17`)
- **Strict dry-run by default**; applies only to an explicit distinct copy path (`--apply-copy <copy.json>`) with deterministic `groupId`, pre-edit snapshot, post-edit verification (connectivity, protected nets, return-path non-regression), and automatic verified rollback on any failure or exception.
- Operates ONLY on unprotected general low-speed nets; preserves T-nodes, test points (`TP*`), locked/diff/length-matched/RF/power/analog nets, and return/thermal/stitching/ambiguous vias; rejects any shortcut crossing a GND split, slot, keepout, or other-net clearance; idempotent on re-run.
```bash
# Dry-run diff proposals only
python3 "<skill-dir>/scripts/audit_artifacts.py" trace-optimize "<snap.json>" --constraints "<c.json>" --text
# Apply safely to a separate authorized copy with verified rollback
python3 "<skill-dir>/scripts/audit_artifacts.py" trace-optimize "<snap.json>" --constraints "<c.json>" --apply-copy "<tmp/snap_opt.json>" --text
```

## 9. Unified PCB Review Report & Revision Comparison (`pcb-review`, `#20`)
- Read-only review merging snapshot, constraints, trace-graph, return-path, PDN, assembly, sensor layout, via-in-pad, scoring, and optional production audit into JSON, Markdown, and offline annotated SVG; separates `actual_error`, `heuristic_risk`, `manual_review`, and `coverageGaps` (never equating unverified modules to 0 issues).
- `--compare <revA_review.json>` checks origin/unit/stage/ruleVersion parity and classifies findings into `added`, `resolved`, `unchanged`, and `evidence_lost` (**never marks a finding `resolved` if the new revision omitted a copper layer or lost module coverage**), plus surfaces IMU movement (`FIRMWARE_CALIBRATION_RECHECK_REQUIRED`) and magnetometer BOM/material swap (`SENSOR_MATERIAL_CHANGE_REVIEW_REQUIRED`) alerts (`#33`).
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" pcb-review "<snap_b.json>" --constraints "<c.json>" \
  --revision revB --out-json "<tmp/revB.json>" --out-md "<tmp/revB.md>" --out-svg "<tmp/revB.svg>" \
  --compare "<tmp/revA.json>" --compare-svg "<tmp/diff_AB.svg>" --text
```

## 10. CP4 Blockage-Feedback Local Co-Optimization (`layout-explore --cp4-feedback`, `#31`)
- Feeds CP4 trial-routing congestion/detour findings back into local passive refinement: automatically identifies movable series/decoupling passives (`R*`, coupled `C*`), bounds a local reroute window, and protects unrelated areas via per-net geometry digests.
- Evaluates 4 controlled variants (`baseline`, `move_resistors_only`, `move_resistors_and_caps`, `reroute_only`) under a fixed seed with multi-domain non-regression tracking (target signals, I²C, decoupling, return path) and explicit `regressions` reporting. Falls back to advisory-only (`mode: "advisory_only_no_router"`) when no isolated-copy trial router is configured.

## 11. Multi-Supply-Pin Decoupling Pairing (`decoupling-audit`, `#32`)
- Models every active IC supply pin (`VDD`, `VDDIO`, `AVDD`, `VDDA`, etc.) explicitly: reports `requiredPowerPinCount`, `confirmedPairCount`, `unpairedPins`, `ambiguousItems`, and `conflicts`.
- Separates bulk capacitors (`>= 4.7 µF` / shared rail bulk) from local IC decoupling caps, requires explicit authorization before sharing one cap across two supply pins, flags CP4 `NEAR_PAD_LONG_COPPER_DETOUR` and `CAP_GND_OPEN_OR_FLOATING`, and blocks full 20/20 placement score when supply pins remain unpaired. Heuristic distances remain strictly advisory.
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" decoupling-audit "<snap.json>" --constraints "<c.json>" --text
```

## 12. Dual-IMU Lever Arm & Magnetometer Non-Magnetic Layout Audit (`sensor-audit`, `#33`)
- Computes dual-IMU baseline vector, `effectiveSensingCenterMm` (`package_center_estimate` vs datasheet offset), relative rotation matrix, exact 3D centripetal acceleration difference $\omega \times (\omega \times r)$, and tangential acceleration $\alpha \times r$ separately (gracefully skipping kinematics when motion envelope is omitted).
- Audits magnetometer (e.g., BMM350) CRST cap / non-magnetic material / pulse current capability, fastener material/distance, and nearby high-current paths — marking missing BOM/material fields as `unverified` (never assuming non-magnetic). Explicitly disclaims that static geometry never certifies magnetic accuracy, vibration rating, or temperature drift.
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" sensor-audit "<snap.json>" --specs "<sensor_specs.json>" --text
```
