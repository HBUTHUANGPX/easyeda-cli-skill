# Schematic Capture, LCSC Part Selection & ERC Verification

> Confirm exact method signatures with `doc api --class-name <Class> --method-name <method>` on the installed build before invoking.

## 1. LCSC / 立创商城 Part Selection Rules

### Never Fabricate Part Numbers
- **Hard Rule**: Never guess `Cxxxxxx` LCSC IDs, footprint UUIDs, or pin numbers from memory.
- Query parts live via `LIB_Device` (check methods with `doc api --class-name LIB_Device`):
  - Known LCSC IDs → `getByLcscIds(lcscIds, libraryUuid?, allowMultiMatch?)`
  - Multiple parts in one round-trip → `batchSearchDevices(options)` (far faster and lower token cost than serial `search()` calls!)
  - Filtered property search → `searchByProperties(...)` / `search(...)`
- **JLCPCB Basic Parts (`STANDARD`) First**: Check `doc api --class-name ELIB_DeviceJlcLibraryCategory` (`STANDARD` vs `EXTEND`). Prefer `STANDARD` (basic) parts for passives, jellybean diodes/MOSFETs/LDOs/LEDs to avoid extended-part feeder fees on JLCPCB SMT assembly; avoid `0201` or fine-pitch BGA unless density requires it. Report Basic vs Extended counts at CP1.
- **Offline / Half-Offline Degradation**:
  - `OFFLINE` mode has no cloud LCSC search. Check `doctor.runMode` first; inspect project/local libraries (`SYS_FileSystem.getLibrariesPaths()`) and ask the user if cloud library access is needed.
  - When a part is out of stock or non-SMT, present 2–3 pin-compatible/footprint-compatible alternatives with voltage/current margin and ask the user to confirm.

### Component Properties, Reserved Keys & DNP / Mechanical Items
- **Reserved keys**: `SCH_SourcePrimitiveComponent` rejects internal keys inside `properties` (such as `Symbol`, `Device`, `Footprint`, `Unique ID` — always confirm current list via `doc api --class-name ISCH_SourcePrimitiveComponentAddOptions`).
- **Clean BOM attributes**: Keep consistent `Manufacturer`, `Manufacturer Part`, `LCSC` / `Supplier Part`, `Value`, and rating notes.
- **DNP vs Mechanical vs PCB-Only Items**:
  - **DNP (Do Not Populate)**: Mark cleanly in assembly variant / BOM exclude attribute (`SCH_ManufactureData.getAssemblyVariantsConfigs`) so pads remain on PCB while SMT BOM skips assembly.
  - **Mechanical / Virtual items** (mounting holes `H*`/`MH*`, fiducials `FID*`, test points `TP*`, JLC order-code QR): track separately so BOM/CPL reconciliation doesn't miscount them.

## 2. Mandatory Post-Placement Pinout & Polarity Verification

Incorrect symbol pin numbers or reversed polarity (MOSFET G/D/S, LDO VIN/GND/VOUT, LED/diode anode/cathode, USB-C CC/D+/D-, tactile switch paired legs, SWD pin order) are the #1 failure mode in AI-generated schematics.

**Mandatory step immediately after placing critical parts (ICs, MOSFETs, diodes, LEDs, connectors, switches)**:
1. Call `SCH_SourcePin.getGeometry(...)` (confirm options via `doc api --class-name SCH_SourcePin`) to read back every pin's **actual post-rotation/post-mirror** endpoint coordinates, `side`, `length`, `direction`, `name`, `number`, and component `bodyBBox`.
2. Cross-check pin numbers and electrical names against the user's spec / datasheet before drawing a single wire.

## 3. Schematic Coordinate System, Grid & Clean Wiring

- **Unit Iron Law**: Schematic documents (`SCH_PAGE`, `SYMBOL`) use **`10 mil`** (`0.01 inch = 0.254 mm`) per internal unit. Standard 100 mil grid = **`10` internal units**.
- **Source writes are literal**: `SCH_SourcePrimitiveWire.add` does NOT snap to pins, merge segments, or avoid obstacles.
  - Wire endpoints MUST match the exact pin coordinate returned by `SCH_SourcePin.getGeometry()`.
  - A wire passing *over* a pin does **not** connect it; crossings do **not** connect unless terminated/junctioned; segments MUST be strictly horizontal or vertical (orthogonal).
- **Recommended Clean Wiring Pattern (Stub + Net Label)**:
  1. Derive each pin's outward stub vector directly from `getGeometry()` (`side`/`direction`, extending 20–30 internal units = 200–300 mil outside `bodyBBox`, snapped to grid).
  2. Attach named nets using `SCH_SourcePrimitiveAttribute.addNetLabel(...)` (net labels belong to `SCH_SourcePrimitiveAttribute`, **not** text primitives!) and power rails via `SCH_SourcePrimitiveComponent.addNetFlag(...)`.
  3. Explicitly mark every intentionally unconnected IC pin with `SCH_SourcePin.setNoConnect(...)` so ERC stays clean.
  4. Reserve direct point-to-point wires for tight local pairs (e.g. crystal + load caps, voltage divider, LED + series resistor, decoupling cap across adjacent VDD/GND pins) and verify orthogonal path clears every other component's `bodyBBox`.

## 4. Schematic Hygiene, Layout Aesthetics & Multi-Sheet Rules

- **Functional Zoning**: Lay out pages left-to-right by signal/power flow (Power Input → Regulators → MCU/Core → Clock/Reset/Debug → Peripherals/Sensors → Connectors). Draw light dashed/solid grouping rectangles (`SCH_SourcePrimitiveRectangle`) with section titles (`SCH_SourcePrimitiveText`) and keep generous margins to prevent label collisions.
- **Power Symbol Orientation**: Higher-voltage supply flags (`VBUS`, `5V`, `3V3`) point **up**; `GND` / `AGND` flags point **down**.
- **Multi-Sheet & Hierarchical Projects**: When a design exceeds ~40 components or separates power/motor stages from digital control, split into functional sheets (`DMT_Schematic`), connect cross-sheet signals with explicit **NetPorts** (verify symbol/API via `doc api`), and partition designator ranges by page (e.g., `U1xx` power, `U2xx` MCU).
- **Designator Annotation**: Annotate clean left-to-right on brand-new schematics; on **existing projects (ECO)**, **never re-annotate existing designators** without explicit user approval (append higher unused numbers instead so silkscreens, firmware pin maps, and assembly docs stay valid).
- **IC Mandatory Pin Checklist**: Before ERC, verify every IC has: all `VDD`/`VDDA`/`VBAT`/`VREF+` rails connected, all `VSS`/`VSSA`/`EPAD` grounds connected, local 100 nF decoupling per supply pin + bulk cap, deterministic `BOOT`/`NRST` pull-up/down, accessible debug header (`SWD`/`UART`), and `NoConnect` on unused pins.

## 5. Closed-Loop Schematic Verification (Gate 1 + Gate 2)

After finishing schematic edits, run the full verification sequence:
1. **Wait barriers**: `waitForPersistReady` (disk) and activate schematic + `waitForAllDocsConsistent` (read model).
2. **Spatial overlap check**: Run `eda.sch_Document.checkComponentOverlaps()` (verify via `doc api --class-name SCH_Document`) to catch colliding component bodies automatically.
3. **Schematic ERC**: Run `eda.sch_Drc.check(...)` (verify args/return via `doc api --class-name SCH_Drc`); resolve all errors to **0**.
4. **Export & Semantic Netlist Audit**:
   - Export netlist via `SCH_ManufactureData.getNetlistFile(...)` (note: `SCH_Netlist.getNetlist` is deprecated in v4.1.128+; prefer `SCH_ManufactureData.getNetlistFile` and save via `saveFileToFileSystem`).
   - Run offline semantic audit (detects named single-pin nets, typo twins like `I2C_SDA`/`IIC_SDA`, power/ground shorts while excluding indexed buses `GPIO0/GPIO1` and diff pairs `_DP/_DM`):
     ```bash
     python3 "<skill-dir>/scripts/audit_artifacts.py" netlist "<exported-netlist>" --text
     ```
   - For revision/ECO comparison inside the editor, probe `eda.sys_Tool.netlistComparison(net1, net2)` and `eda.sys_Tool.schematicComparison(...)`.
5. **Zoomed Visual Inspection**: Render dense IC blocks with `SCH_Document.renderRegion(...)` (remember: returns `{ ok, value }` envelope!) or full-page PNG via `SCH_ManufactureData.getPngFile(...)`, save to project `tmp/` via `saveFileToFileSystem`, and inspect visually for overlapping text, clipped labels, or reversed polarity symbols.
6. **Deep Schematic Review Routing**: For comprehensive electrical review of complex boards, combine with `easyeda-schematic-review-skill` (see `references/mcp-and-ecosystem.md`).
