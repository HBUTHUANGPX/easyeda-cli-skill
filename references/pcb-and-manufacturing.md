# PCB Layout, JLCPCB Stackup/DFM, 4-Gate Sign-Off & Manufacturing Export

> Always confirm exact method signatures on the installed build via `doc api --class-name <Class> --method-name <method>`. Never invoke financial order APIs automatically.

## 1. Coordinate & Unit Conversion Discipline

| Domain | Native Unit | Conversion from mm |
| :--- | :--- | :--- |
| Schematic (`SCH_PAGE`, `SYMBOL`) | `10 mil` (`0.254 mm`) | `sch = mm / 0.254` |
| PCB (`PCB`, `FOOTPRINT`) | `mil` (`0.0254 mm`) | `mil = mm / 0.0254` |
| Mechanical / Spec / Gerber (`%MOMM*%`) | `mm` | `1 mm = 39.3700787 mil` |

Use `PCB_Document.getCanvasOrigin()` / `setCanvasOrigin()` / `convertCanvasOriginToDataOrigin()` (verify via `doc api`) so mechanical coordinates and exported STEP origin align cleanly with mechanical enclosures (conventionally bottom-left board corner or datum mounting hole).

## 2. Schematic-to-PCB ECO, Board Outline & Layer Stackup

1. **ECO Sync**: Activate the PCB document, await `DMT_EditorControl.waitForDocumentReady(tabId)`, and run `PCB_Document.importChanges(...)` (verify signature). Cross-check imported component count and net count against the schematic; resolve missing footprints or pin-count mismatches before placement.
2. **Board Outline & Mechanical Locks**:
   - Place board outline (`BoardOutline` layer), internal cutouts, mounting holes (`M2/M2.5/M3` with screw-head courtyard keepouts), and edge-critical connectors (USB-C overhang, buttons, LEDs, headers) first, then **lock** them before placing remaining parts.
   - Wrap batch PCB edits in `PCB_Document.beginCommandGroup` (capturing `groupId`) / `commitCommandGroup(groupId)` / `rollbackCommandGroup(groupId)` (v4.1.93+; see `references/api-and-runtime.md` §5).
3. **Layer Count & JLCPCB Indicative Stackups** (`PCB_Layer.setTheNumberOfCopperLayers`, `getStackup`, `getAllLayers`):
   - Standard 4-layer assignment: `L1 Signal (Top)` / `In1 GND` / `In2 Power` / `L4 Signal (Bottom)`.
   - Typical JLCPCB / 嘉立创 4-layer economic stackup IDs: `JLC04161H-7628` (1.6 mm) and `JLC04161H-3313` (1.6 mm).
   - **Critical copper-weight caveat**: JLCPCB 4-layer economic stackups default to **1 oz outer / 0.5 oz inner copper**. Size inner-layer power planes/traces accordingly for high current, and always verify exact controlled-impedance trace widths (USB 90 Ω, single-ended 50 Ω, CAN/Ethernet 100–120 Ω) in the live JLCPCB / 嘉立创 impedance calculator.

## 3. Design Rules (`PCB_Drc`), Net Classes & JLC Economic Thresholds

All PCB design rules live under **`PCB_Drc`** (there is no `PCB_DesignRule` class). Inspect `doc api --class-name PCB_Drc` for:
- Rule profiles: `getCurrentRuleConfiguration`, `overwriteCurrentRuleConfiguration`, `saveRuleConfiguration`
- Classification: `createNetClass`, `addNetToNetClass`, `createDifferentialPair`, `createEqualLengthNetGroup`
- Checks: `check`, `checkDetailed`, `getDrcResult`

**Typical JLCPCB / 嘉立创 Economic-Tier Indicative Thresholds** (*always confirm live rules & pricing on JLCPCB / 嘉立创下单助手*):
- Board outline: `<= 100 × 100 mm` for standard promotional prototyping tier.
- Trace width / spacing: `>= 5 mil / 5 mil` (4-layer+) or `>= 6 mil / 6 mil` (2-layer) to stay safely inside economic tier.
- Via size: `>= 0.3 mm` drill / `0.45 mm` pad diameter avoids fine-drill surcharges (`0.2 / 0.35 mm` or VIPPO/via-in-pad often adds cost or requires plugged vias).
- Copper-to-board-edge clearance: `>= 0.3 mm` (`~12 mil`); silkscreen line width `>= 5–6 mil`, text height `>= 35–40 mil`, no silkscreen on pads.
- Separate net classes before routing: power rails (wider trace per current budget), differential pairs (`USB_DP/DM`, `CAN_H/L`), and high-voltage isolation classes.

## 4. Placement, Hybrid Routing, Copper Pour & DFM Hygiene

- **Placement Order & Measurement Discipline**: Locked mechanicals/connectors → Core MCU centered and rotated to minimize ratline crossings (`PCB_Document.getRatlines()`) → Power stage isolated near input → Decoupling caps close to IC supply pins (guideline `~2 mm`, always prioritize IC datasheet requirements!) → Crystal close to MCU clock pins (guideline `~5 mm`) → Peripherals grouped near their connectors.
  - **Always specify how layout distances are measured** (pad-center-to-pad-center vs pad-edge-to-pad-edge vs routed copper trace + return loop length) and document constraint source & exception rationale at CP3/CP4; a fixed rule-of-thumb distance alone never proves or disproves electrical performance. For structured `pcb-constraints/1.0` files, `pcb-geometry-snapshot/1.0` exports, real copper detour analysis, and CP3/CP4 scoring, see `references/pcb-evaluation-and-scoring.md`.
- **Critical Subcircuit Layout Redlines**:
  - **Buck vs Boost DC-DC Hot Commutation Loops (Separate by Topology — ref. ADI AN-139)**:
    - **Buck (step-down)**: High-di/dt hot switching loop is **`Cin (+) → high-side switch → low-side switch / catch diode → Cin GND return`** (keep `Cin` right across switching devices with minimal loop area; inductor-to-`Cout` carries continuous triangular current). Keep the `SW` node compact to limit dV/dt radiation and do not route sensitive signals under the inductor.
    - **Boost (step-up)**: High-di/dt hot switching loop is **`low-side switch → rectifier diode / sync high-side switch → Cout (+) → switch GND return`** (keep `Cout` right across switch/rectifier with minimal loop area; `Cin`-to-inductor carries continuous triangular current). Always verify exact pinout and loop nodes against the specific converter IC datasheet.
  - **555 Timing / High-Z Analog**: Isolate high-impedance timing nodes (`TRIG`/`THR`/`DIS`/`CTRL`) away from high-dV/dt output (`OUT`) and LED switching return paths.
  - **Crystal**: Keep trace pair short and symmetric; keep ground plane clean underneath; avoid crossing digital/power traces.
  - **ESD Protection (USB/CAN/I/O)**: Place ESD diodes strictly inline between the connector and the protected IC (never on a long stub).
  - **RF / Wireless Antennas (Wi-Fi/BLE)**: Full all-layer copper & routing keepout under and around antenna clearance zone per module datasheet.
- **Hybrid Routing Strategy**:
  1. Hand-route (or script-route) power trunks, decoupling returns, crystal, ESD/USB differential pairs, and sensitive analog lines first, then lock them.
  2. Route remaining low-speed signals via non-blocking `PCB_Document.startAutoRouting(...)` + `getAutoJobStatus(...)` (avoid blocking `autoRouting()` 900 s cap), OR export DSN (`PCB_ManufactureData.getDsnFile`) → run `easyeda-pcb-router` / Freerouting → import via `PCB_Document.importAutoRouteSesFile(...)`.
- **Copper Pour & Thermal Relief**:
  - Add GND/power pours with **thermal relief** on THT/SMD pads (prevents cold solder joints), enable **remove dead copper (isolated islands)**, add stitching vias along board edges and next to signal layer-change vias, and **ALWAYS rebuild all copper pours after any track/via edit** before running final DRC.
- **Silkscreen, Paste & JLC Order Code**:
  - Keep silkscreen readable (`0°` / `90°`), off pads, with clear pin-1 marks, polarity `+`/`-`, board rev/date, and pin header labels (`5V GND TX RX`).
  - Place `JLCJLCJLCJLC` in an unobtrusive silkscreen area so JLCPCB prints its production order number there instead of over logos or dense labels.
  - For QFN thermal pads, use segmented paste-mask windows and plugged/tented vias to avoid solder wicking/voids; add fiducials + 5 mm tooling rails if panelizing for SMT.

## 5. High-Voltage, Battery & Financial Safety Redlines

- **Electrical / Physical Safety Halt**: Any board involving **AC mains, `>48 V` DC power buses, or Li-Ion/LiPo cells** MUST stop for human engineering sign-off on IEC creepage/clearance, isolation slots, overcurrent fusing, reverse-polarity protection, TVS clamping, and BMS/thermal safety.
- **FORBIDDEN Financial / Silent Cloud-Upload APIs**:
  - NEVER call `placePcbOrder`, `placeSmtComponentsOrder`, `placeComponentsOrder`, `place3DShellOrder`, **`getPcbOrderUrl`, `getSmtComponentsOrderUrl`, `getComponentsOrderUrl`, `getLayoutOrderUrl`, or `get3DShellOrderUrl`** without explicit user authorization!
  - Note: `get*OrderUrl` methods execute **silently without dialogs or DRC checks** and upload manufacturing/order data directly. Always export local files only.

## 6. 4-Gate Hardware Sign-Off Pipeline & Bounded DRC Loop

Never declare a PCB "done" until all 4 gates pass:
- **Gate 1 (Format Integrity)**: `scripts/eda-run.{sh,ps1} validate <project-dir>` → `0` ERRORs.
- **Gate 2 (Schematic ERC & Netlist)**: `SCH_Drc.check` = `0` errors + `audit_artifacts.py netlist` = `0` FAILs (and spec traceability verified against user requirements).
- **Gate 3 (PCB DRC & Ratlines)**: Rebuild pours → `PCB_Drc.checkDetailed(...)` = `0` errors + `PCB_Document.getRatlines()` = `0` unrouted connections.
  - *Bounded auto-fix loop*: Group violations by type (clearance, width, unrouted, silk-on-pad, edge clearance); iterate automated fixes for at most **3 rounds**; if violations remain, stop and report exact coordinates/nets to the user.
- **Gate 4 (Manufacturing Artifacts & Visual QA)**:
  1. Export locally via `PCB_ManufactureData` (`getGerberFile`, `getBomFile`, `getPickAndPlaceFile`, `get3DFile`, `getPdfFile`, optionally `getInteractiveBomFile` for hand-soldering iBOM) saved inside `allowedProjectRoots` via `saveFileToFileSystem`.
  2. Adapt BOM/CPL headers & ordering notes to the detected `edition` (`mainland` → 嘉立创下单助手 / 立创商城 vs `international` → JLCPCB / LCSC).
  3. **Export PCB Baseline & Run Deterministic Offline Audits (Format vs Orientation)**:
     - Format checks alone (`bom-cpl` without `--pcb-ref`) validate finite X/Y/rotation numbers and board bounds, **not** electrical polarity or rotation correctness (`180°` is syntactically valid even when reversed!).
     - Export an optional `pcb_baseline.json` from the PCB (confirm live getter signatures via `doc api --class-name PCB_PrimitiveComponent` / `PCB_PrimitivePad` / `PCB_Document.getCanvasOrigin`) using this validated schema:
       - `unit`: `"mm"` | `"mil"` | `"in"` | `"inch"` (strictly validated)
       - `origin`: `{ "x": 0, "y": 0 }` (also accepts `getCanvasOrigin()` `{ "offsetX", "offsetY" }`)
       - `centerMode`: `"component_origin"` | `"pad_bbox_center"` | `"body_bbox_center"` | `"mid"` (align with CPL center definition!)
       - `bottomMirrorConvention`: `"none"` | `"mirror_180"` | `"negate"`
       - `components[]`: `{ designator, footprint, layer, x, y, rotation, mountType ("smd"|"tht"|"mixed"|"mechanical"), dnp?, polaritySensitive?, symmetricModulo?, zeroAngleOffsetDeg?, pads: [{ pad, net, type ("smd"|"tht"|"npth"|"mech") }] }`
     - Run deterministic audits (including DRC-independent SMT Via-in-Pad `#34` and Gerber/Excellon physical-hole dedup `#36`):
     ```bash
     python3 "<skill-dir>/scripts/audit_artifacts.py" gerber "<gerber.zip>" --layers 4 --smt --text
     python3 "<skill-dir>/scripts/audit_artifacts.py" via-in-pad "<tmp/pcb_snapshot.json>" --text
     python3 "<skill-dir>/scripts/audit_artifacts.py" pcb-audit \
       --pcb-ref "<tmp/pcb_baseline.json>" --netlist "<tmp/netlist.json>" --cpl "<cpl.csv>" \
       --allow-symmetric-180 --text
     python3 "<skill-dir>/scripts/audit_artifacts.py" bom-cpl \
       --bom "<bom.csv>" --cpl "<cpl.csv>" --gerber "<gerber.zip>" \
       --pcb-ref "<tmp/pcb_baseline.json>" --allow-symmetric-180 --text
     python3 "<skill-dir>/scripts/audit_artifacts.py" manifest "<release-dir>" --out "<release-dir>/release_manifest.json"
     ```
     - **DRC-Independent SMT Via-in-Pad (`via-in-pad`, `#34`)**: Checks exact rotated rectangle/round/oval/polygon SMT pads on surface layers (`DRILL_IN_SMT_PAD` vs `VIA_RING_OVERLAPS_SMT_PAD`), catches newly added same-net pad vias even when external same-net vias exist, honors confirmed filled & capped VIP (IPC-4761 Type VII) or thermal-pad exemptions while flagging unknown fab process for review, and enforces `autoDeleteForbidden: true`.
     - **Excellon Physical-Hole Dedup (`gerber`, `#36`)**: Parses read-only Excellon units (`METRIC`/`INCH`), zero suppression (`LZ`/`TZ`/decimal/`FILE_FORMAT`), tool diameters, `PTH`/`NPTH`, layer spans, and `G85` slots. Separates total drill records from deduplicated unique physical holes, detects `Drill_PTH_Through_Via` subset containment inside `Drill_PTH_Through`, refuses to merge diameter/plating/layer-span conflicts, prompts CAM review on ambiguous formats, and enforces `autoDeleteForbidden: true`.
     - Pass `--offset-config <offsets.json>` (`{"byDesignator": {...}, "byFootprint": {...}}`) when known footprint-to-SMT vendor zero-angle offsets exist. Without `--pcb-ref`, report `orientationVerification: unverified_no_pcb_baseline` explicitly.
  4. **Multimodal Visual QA**: Export high-res Top/Bottom/Silkscreen 2D + 3D images (saved via `saveFileToFileSystem`) and inspect them visually for clipped silkscreen, reversed connectors, crowded pads, or mechanical collisions.
  5. **SMT Rotation Watchlist**: Automated PCB↔CPL matching proves export consistency, **NOT** SMT factory library zero-angle alignment. Always list polarized/multi-pin parts (`manualAssemblyCheckRequired`) for mandatory human confirmation in the JLCPCB / 嘉立创 **3D SMT assembly preview** before paying.
