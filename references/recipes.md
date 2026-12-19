# Discovery-First End-to-End Playbooks (`Recipes R1–R8`)

> **4-Step Discipline for Every Recipe**:
> 1. Confirm live method signatures on the installed client (`doc api --class-name <C> --method-name <m>`).
> 2. Enforce units, wait barriers, and command groups.
> 3. Execute via `scripts/eda-run.{sh,ps1} invoke --file <tmp/script.js>` (always check `ok` inside JS and throw on failure).
> 4. Verify output on disk (`validate` / `audit_artifacts.py` / visual inspection) and close CLI sessions with `--destroy`.

*(All code skeletons below are illustrative — always confirm option field names against the installed client's `doc api` output before running.)*

---

## R1. Read-Only Existing Project Audit (存量工程体检)
1. **Verify APIs**: `DMT_Project.getCurrentProjectInfo`, `SCH_Drc.check`, `PCB_Drc.checkDetailed`, `SCH_ManufactureData.getNetlistFile`, `PCB_ManufactureData.getBomFile`, `SYS_FileSystem.saveFileToFileSystem`.
2. **Pre-flight**: Run `eda-run.sh validate "<project-dir>"` (Gate 1 — zero edits made).
3. **Run Read-Only Dump**: Open `--path "<project.eprj3>"` (respect existing user sessions — do not close `origin:user`), ensure `<project-dir>/tmp/audit/` exists, run ERC/DRC + export netlist/BOM via `saveFileToFileSystem`, return compact JSON counts only.
4. **Offline Audit**:
   ```bash
   python3 "<skill-dir>/scripts/audit_artifacts.py" netlist "<project-dir>/tmp/audit/netlist.json" --text
   ```
   Summarize `Blocker` / `Major` / `Minor` findings and close your CLI session (`--destroy`).

---

## R2. LCSC Basic-First Batch Part Selection (立创基础库批量选型)
1. **Verify APIs**: `LIB_Device.batchSearchDevices`, `LIB_Device.getByLcscIds`, `ELIB_DeviceJlcLibraryCategory`.
2. **Pre-flight**: Check `doctor.runMode !== "OFFLINE"`. Confirm required electrical specs (package, voltage/current derating) with user.
3. **Batch Query Skeleton** (one `invoke` round-trip instead of N serial calls):
   ```javascript
   // Confirm exact options/fields with: doc api --class-name ILIB_DeviceBatchSearchOptions
   const res = await eda.lib_Device.batchSearchDevices(__CLI__.args);
   return res.map((g) => ({
     query: g.query,
     top: (g.items || []).slice(0, 5).map((x) => ({
       lcsc: x.lcscId || x.supplierId, name: x.name, footprint: x.footprintName,
       category: x.jlcLibraryCategory, stock: x.stock
     }))
   }));
   ```
4. **Verify**: Prioritize `STANDARD` (Basic) in-stock SMT parts; present Basic vs Extended counts at **CP1** for user approval.

---

## R3. Source API Schematic Capture + Overlap Check + ERC 0
1. **Verify APIs**: `DMT_Schematic.getAllSchematicsInfo`, `SCH_SourcePrimitiveComponent.add`, `SCH_SourcePin.getGeometry`, `SCH_SourcePrimitiveWire.add`, `SCH_SourcePrimitiveAttribute.addNetLabel`, `SCH_SourceDocument.waitForPersistReady`, `SCH_Document.waitForAllDocsConsistent`, `SCH_Document.checkComponentOverlaps`, `SCH_Drc.check`.
2. **Invariants**: All coordinates in **`10 mil`** units snapped to `10` (`100 mil` grid); strip reserved keys from `properties`; never guess pin coords.
3. **Workflow**:
   - Place functional blocks in zoned coordinates → immediately call `SCH_SourcePin.getGeometry` on every IC/polarized part to verify pin numbers & post-rotation coordinates.
   - Generate orthogonal outward stubs from exact pin coordinates → attach `addNetLabel` / `addNetFlag` / `setNoConnect`.
   - Await `waitForPersistReady({ projectId })` → activate schematic → await `waitForAllDocsConsistent({ timeoutMs: 60000 })`.
4. **Verify (Gate 1 + 2)**: Run `checkComponentOverlaps()` + `SCH_Drc.check()` (`0` errors) + export netlist + `audit_artifacts.py netlist` (`0` FAILs) + `eda-run validate`. Pause at **CP2**.

---

## R4. ECO Schematic→PCB + 4-Layer JLC Stackup & `PCB_Drc` Setup
1. **Verify APIs**: `PCB_Document.importChanges`, `PCB_Document.beginCommandGroup`, `PCB_Layer.setTheNumberOfCopperLayers`, `PCB_Layer.getStackup`, `PCB_Drc.getCurrentRuleConfiguration`, `PCB_Drc.overwriteCurrentRuleConfiguration`, `PCB_Drc.createNetClass`, `PCB_Drc.createDifferentialPair`.
2. **Invariants**: Convert `mm` → `mil` (`mm / 0.0254`); set canvas origin cleanly; lock mechanicals & edge connectors first; note 0.5 oz inner copper default on JLC economic 4L stackups.
3. **Workflow**: Snapshot existing project → activate PCB & await `waitForDocumentReady` → `importChanges` → wrap outline/mounting holes/stackup/net-class/DRC setup in `beginCommandGroup` / `commitCommandGroup` (rollback on error).
4. **Verify**: Confirm imported component count == schematic count, layer stackup matches spec, and locked mechanical positions match user constraints (**CP3**).

---

## R5. Hybrid Routing (Critical Manual + Async Autoroute) + Pour Rebuild + DRC 0
1. **Verify APIs**: `PCB_Document.getRatlines`, `PCB_Document.startAutoRouting`, `PCB_Document.getAutoJobStatus`, `PCB_Document.getAutoJobLog`, `PCB_Document.cancelAutoJob`, `PCB_Document.importAutoRouteSesFile`, `PCB_ManufactureData.getDsnFile`, `PCB_Drc.checkDetailed`.
2. **Workflow**:
   - Place critical subsystems (power loop, decoupling `<= 2 mm`, crystal `<= 5 mm`, inline ESD, antenna keepout); route & lock critical power/clock/diff-pair nets first.
   - Announce long job to user → start `startAutoRouting(...)` (or export DSN → `easyeda-pcb-router` → `importAutoRouteSesFile`) → poll `getAutoJobStatus(jobId)` with backoff (never use blocking `autoRouting()` on dense boards).
   - Add GND/power copper pours with thermal relief & dead-copper removal → **rebuild all pours**.
3. **Verify (Gate 3)**: Run `PCB_Drc.checkDetailed` (`0` errors) + `getRatlines()` (`0` unrouted). Cap automated fix loops at **3 iterations**, then pause at **CP4**.

---

## R6. Multimodal Visual QA Loop (多模态视觉自检)
1. **Verify APIs**: `SCH_Document.renderRegion`, `SCH_ManufactureData.getPngFile`, `SYS_FileSystem.saveFileToFileSystem` (and check `doc api --search screenshot` / `Png` for PCB capture on the installed build).
2. **Invariants**: Save PNG files directly into `<project-dir>/tmp/qa/` via `saveFileToFileSystem` (avoid Base64-in-JSON); check inner `res.ok` for `renderRegion`.
3. **Inspect**: Open the saved PNGs with your vision tool to inspect dense IC pin labels, silkscreen collisions, pin-1/polarity markers, connector overhangs, and copper-keepout zones. Fix defects and re-render before sign-off.

---

## R7. Manufacturing Release Bundle + 3-Way Cross-Audit (一键交付包)
1. **Verify APIs**: `PCB_ManufactureData.getGerberFile`, `getBomFile`, `getPickAndPlaceFile`, `get3DFile`, `getPdfFile`, `getInteractiveBomFile`, `SYS_FileSystem.saveFileToFileSystem`. **NEVER call `place*Order` or `get*OrderUrl`!**
2. **Pre-flight**: Confirm Gate 1–3 are all `0` errors and pours are freshly rebuilt; create `<project-dir>/releases/<ver>/` first (`saveFileToFileSystem` does not auto-mkdir).
3. **Export**: Save Gerber ZIP, BOM, CPL, STEP 3D, PDF schematic/assembly, and iBOM into `<project-dir>/releases/<ver>/` using `saveFileToFileSystem`.
4. **Offline Gate-4 Audit**:
   ```bash
   python3 "<skill-dir>/scripts/audit_artifacts.py" gerber "<rel>/Gerber.zip" --layers 4 --smt --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" bom-cpl --bom "<rel>/BOM.csv" --cpl "<rel>/CPL.csv" --gerber "<rel>/Gerber.zip" --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" manifest "<rel>" --out "<rel>/release_manifest.json"
   ```
   Report all absolute paths, SHA256 manifest, and SMT 3D-preview rotation watchlist at **CP5**.

---

## R8. Hardware→Firmware Pinout Header Export (`board_pins.h` + `pinmap.json`)
1. **Verify APIs**: `SCH_ManufactureData.getNetlistFile` (or dump canonical `{ components, nets }` with symbolic pin names via `SCH_SourcePin.getGeometry` + netlist mapping, since Protel2 `.net` carries pin numbers only).
2. **Export & Generate**:
   ```bash
   python3 "<skill-dir>/scripts/audit_artifacts.py" pinmap "<netlist.json>" --mcu U1 --format c --out "<out>/board_pins.h"
   python3 "<skill-dir>/scripts/audit_artifacts.py" pinmap "<netlist.json>" --mcu U1 --format json --out "<out>/pinmap.json"
   python3 "<skill-dir>/scripts/audit_artifacts.py" pinmap "<netlist.json>" --mcu U1 --format md --out "<out>/pinmap.md"
   ```
3. **Verify**: Review generated C macro names and cross-check critical bus assignments (`SWD`, `UART`, `I2C`, `SPI`, `USB`, `BOOT0`) with the firmware engineer.
