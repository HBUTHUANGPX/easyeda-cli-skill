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
- **Resilient Batch-Search Fallback (`batchSearchDevices` Anomaly Recovery)**:
  - On some builds/modes (observed on v4.1.128 `HALF_OFFLINE`), `batchSearchDevices` can throw a shape error such as `unexpected batch-search response shape: "result.lists" is not an array`, or return partial/empty groups while single-item `search()` / `getByLcscIds()` succeeds.
  - **Mandatory fallback rules**:
    1. Strip extra keys (`exactLcsc`/`exactMpn`) before passing `{ queries: [{ wd, limit?, offset? }] }` to `batchSearchDevices`; wrap in `try/catch` and validate `Array.isArray(res)` + `Array.isArray(group?.devices)` (real v4.1.x field is `group.devices` keyed by `group.wd`; note omitted queries in a valid array mean 0 batch hits).
    2. **Preserve all successfully resolved items**; fall back with a **bounded cap (`maxFallback`, `maxRetries`)** **only for unresolved/failed queries** using `LIB_Device.getByLcscIds(id, undefined, true)` (exact `Cxxxxxx` lookup, filtering empty `{}` returns), `LIB_Device.searchByProperties(...)`, or `LIB_Device.search(...)` (note `search` is fuzzy and may throw `DOCUMENT_NOT_READY` right after cold start; confirm exact signatures via `doc api --class-name LIB_Device`).
    3. **Exact association only**: Read real fields (`attributes['Supplier Part']`, `otherProperty['Supplier Part']`, `property.supplierId`) and match by exact LCSC ID or exact MPN — **never blindly adopt the first fuzzy hit!**
    4. **Structured 5-bucket selection report**: Always report `resolved` (with explicit `libraryCategoryVerified` and `stockVerified` booleans), `ambiguous` (duplicate/multiple candidates needing confirmation), `outOfStock` (verified `stock <= 0`), `notFound` (no matching catalog record), and `queryFailed` (API/shape error — **never conflate query failure or catalog miss with verified out-of-stock**).
- **Offline / Half-Offline Degradation**:
  - `OFFLINE` mode has no cloud LCSC search. Check `doctor.runMode` first; inspect project/local libraries (`SYS_FileSystem.getLibrariesPaths()`) and ask the user if cloud library access is needed.
  - When a part is verified out of stock or non-SMT, present 2–3 pin-compatible/footprint-compatible alternatives with voltage/current margin and ask the user to confirm.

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

## 3. Source Component Mutation Integrity Check (Preventing Silent Association Loss)

> **Real-World v4.1.128 Observation**: Moving a library component via `removePinWires` + `SCH_SourcePrimitiveComponent.update` (without passing `properties`) can return `ok: true` with exact updated pin coordinates in `getGeometry()`, yet silently trigger `MISSDEVICE` / `MISSFOOTPRINT` in ERC and clear `Supplier Part` to `""`.

**Mandatory Pre/Post Guard for EVERY `SCH_SourcePrimitiveComponent.update` / move / `replace` operation**:
1. **Snapshot Before Mutation**: Save a project folder snapshot + capture each target component's pre-mutation state (`designator`, `Device`, `Symbol`, `Footprint`, `Supplier Part / LCSC`, and connected pin nets via `SCH_SourcePrimitiveComponent.get` / exported netlist).
2. **Never Write Reserved Keys Back**: Do **not** echo reserved keys (`Device`, `Symbol`, `Footprint`, `Unique ID`, …) into `update({ properties })` — they are rejected or unsafe.
3. **Re-Read & Audit After Mutation**: Await `waitForPersistReady` + `waitForAllDocsConsistent`, export/re-read post-mutation state, and run:
   ```bash
   python3 "<skill-dir>/scripts/audit_artifacts.py" component-integrity \
     --before "<tmp/before.json>" --after "<tmp/after.json>" \
     [--expected-swap "D1"] --text
   ```
4. **Hard ECO Block & Safe Recovery**:
   - Even if `update()` succeeded and pin geometry is exact, **any unexpected clearing/loss of `Device`, `Symbol`, `Footprint`, `Supplier Part`, or pin nets MUST block ECO**, preserve the pre-mutation snapshot + diff report, and **never auto-delete user components**.
   - Recover via snapshot restore or user-approved library re-placement (keeping wires intact), then re-verify ERC = `0` and full netlist parity.

## 4. Schematic Coordinate System, Grid & Clean Wiring

- **Unit Iron Law**: Schematic documents (`SCH_PAGE`, `SYMBOL`) use **`10 mil`** (`0.01 inch = 0.254 mm`) per internal unit. Standard 100 mil grid = **`10` internal units**.
- **Source writes are literal**: `SCH_SourcePrimitiveWire.add` does NOT snap to pins, merge segments, or avoid obstacles.
  - Wire endpoints MUST match the exact pin coordinate returned by `SCH_SourcePin.getGeometry()`.
  - A wire passing *over* a pin does **not** connect it; crossings do **not** connect unless terminated/junctioned; segments MUST be strictly horizontal or vertical (orthogonal).
- **Recommended Clean Wiring Pattern (Stub + Net Label)**:
  1. Derive each pin's outward stub vector directly from `getGeometry()` (`side`/`direction`, extending 20–30 internal units = 200–300 mil outside `bodyBBox`, snapped to grid).
  2. Attach named nets using `SCH_SourcePrimitiveAttribute.addNetLabel(...)` (net labels belong to `SCH_SourcePrimitiveAttribute`, **not** text primitives!) and power rails via `SCH_SourcePrimitiveComponent.addNetFlag(...)`.
  3. Explicitly mark every intentionally unconnected IC pin with `SCH_SourcePin.setNoConnect(...)` so ERC stays clean.
  4. Reserve direct point-to-point wires for tight local pairs (e.g. crystal + load caps, voltage divider, LED + series resistor, decoupling cap across adjacent VDD/GND pins) and verify orthogonal path clears every other component's `bodyBBox`.

## 5. Schematic Hygiene, Layout Aesthetics & Multi-Sheet Rules

- **Functional Zoning**: Lay out pages left-to-right by signal/power flow (Power Input → Regulators → MCU/Core → Clock/Reset/Debug → Peripherals/Sensors → Connectors). Draw light dashed/solid grouping rectangles (`SCH_SourcePrimitiveRectangle`) with section titles (`SCH_SourcePrimitiveText`) and keep generous margins to prevent label collisions.
- **Power Symbol Orientation**: Higher-voltage supply flags (`VBUS`, `5V`, `3V3`) point **up**; `GND` / `AGND` flags point **down**.
- **Multi-Sheet & Hierarchical Projects**: When a design exceeds ~40 components or separates power/motor stages from digital control, split into functional sheets (`DMT_Schematic`), connect cross-sheet signals with explicit **NetPorts** (verify symbol/API via `doc api`), and partition designator ranges by page (e.g., `U1xx` power, `U2xx` MCU).
- **Designator Annotation**: Annotate clean left-to-right on brand-new schematics; on **existing projects (ECO)**, **never re-annotate existing designators** without explicit user approval (append higher unused numbers instead so silkscreens, firmware pin maps, and assembly docs stay valid).
- **IC Mandatory Pin Checklist**: Before ERC, verify every IC has: all `VDD`/`VDDA`/`VBAT`/`VREF+` rails connected, all `VSS`/`VSSA`/`EPAD` grounds connected, local 100 nF decoupling per supply pin + bulk cap, deterministic `BOOT`/`NRST` pull-up/down, accessible debug header (`SWD`/`UART`), and `NoConnect` on unused pins.

## 6. Closed-Loop Schematic Verification (Gate 1 + Gate 2)

After finishing schematic edits, run the full verification sequence:
1. **Wait barriers**: `waitForPersistReady` (disk) and activate schematic + `waitForAllDocsConsistent` (read model).
2. **Spatial overlap check**: Run `eda.sch_Document.checkComponentOverlaps()` (verify via `doc api --class-name SCH_Document`) to catch colliding component bodies automatically.
3. **Schematic ERC**: Run `eda.sch_Drc.check(...)` (verify args/return via `doc api --class-name SCH_Drc`); resolve all errors to **0**.
4. **Export & Semantic Netlist Audit**:
   - Export netlist via `SCH_ManufactureData.getNetlistFile(...)` (note: `SCH_Netlist.getNetlist` is deprecated in v4.1.128+; both native `pinInfoMap` and `pins` JSON schemas as well as Protel2 `.net` are supported by `audit_artifacts.py`).
   - Run offline semantic audit (checks parsed pin counts, blocks silent PASS on partial parse or 0 valid nets unless `--allow-mechanical-only`, catches named single-pin nets and typo twins):
     ```bash
     python3 "<skill-dir>/scripts/audit_artifacts.py" netlist "<exported-netlist>" --text
     ```
   - For revision/ECO comparison inside the editor, probe `eda.sys_Tool.netlistComparison(net1, net2)` and `eda.sys_Tool.schematicComparison(...)`.
5. **Zoomed Visual Inspection (CP2 Readability)**: Render dense IC blocks with `SCH_Document.renderRegion(...)` (remember: returns `{ ok, value }` envelope!) or full-page PNG via `SCH_ManufactureData.getPngFile(...)`, save to project `tmp/` via `saveFileToFileSystem`, and inspect visually for local wiring clarity, functional zoning, key calculated parameters, overlapping labels, or reversed polarity symbols.
6. **Deep Schematic Review Routing**: For comprehensive electrical review of complex boards, combine with `easyeda-schematic-review-skill` (see `references/mcp-and-ecosystem.md`).
