# Discovery-First End-to-End Playbooks (`Recipes R1–R10`)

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

## R2. LCSC Basic-First Batch Part Selection with Per-Item Fallback (立创基础库批量选型与回退)
1. **Verify APIs**: `LIB_Device.batchSearchDevices` (returns `Array<{ wd, total, devices }>`), `LIB_Device.getByLcscIds(lcscIds, libraryUuid?, allowMultiMatch?)`, `LIB_Device.searchByProperties`, `LIB_Device.search`, `ELIB_DeviceJlcLibraryCategory`.
2. **Pre-flight**: Check `doctor.runMode !== "OFFLINE"`. Confirm required electrical specs (package, voltage/current derating) with user. Note: `LIB_Device.search` is fuzzy (may return community fake IDs or `DOCUMENT_NOT_READY` during cold start); prefer `getByLcscIds` / `searchByProperties` for exact part matching.
3. **Resilient Batch → Bounded Per-Item Fallback Skeleton** (handles real `group.devices` & `attributes`/`otherProperty`/`property` shapes, `"result.lists" is not an array`, empty `{}` returns, `stock === 0`, and bounded retry cap):
   ```javascript
   // Confirm exact options & return fields with: doc api --class-name LIB_Device
   const { queries, maxFallback = 25, maxRetries = 1 } = __CLI__.args; // [{ wd, exactLcsc?, exactMpn?, limit?, offset? }]
   const resolved = {}, ambiguous = {}, outOfStock = [], notFound = [], queryFailed = [];
   const unresolved = [];
   const isNonEmptyObj = (x) => Boolean(x && typeof x === 'object' && !Array.isArray(x) && Object.keys(x).length > 0);
   const summarize = (x) => {
     const a = (x && typeof x.attributes === 'object' && x.attributes) || {};
     const p = (x && typeof x.property === 'object' && x.property) || {};
     const op = (x && typeof x.otherProperty === 'object' && x.otherProperty) ||
                (p && typeof p.otherProperty === 'object' && p.otherProperty) || {};
     const lcscId = a['Supplier Part'] || op['Supplier Part'] || p.supplierId || x.supplierId || x.lcscId || null;
     const mpn = a['Manufacturer Part'] || op['Manufacturer Part'] || p.manufacturerId || x.manufacturerId || x.mpn || x.displayTitle || x.title || x.name || null;
     const footprint = x.footprint?.displayTitle || x.footprint?.name || x.footprintName || a.Footprint || p.footprintName || null;
     const libraryCategory = String(x.jlcLibraryCategory || a.jlcLibraryCategory || p.jlcLibraryCategory || '').trim() || null;
     const rawStock = x.stock ?? a.stock ?? p.stock;
     const stock = typeof rawStock === 'number' && Number.isFinite(rawStock) ? rawStock : null;
     return {
       uuid: x.uuid || null, lcscId, mpn, footprint,
       libraryCategory, libraryCategoryVerified: libraryCategory != null,
       stock, stockVerified: stock !== null,
     };
   };
   const pickMatches = (q, rawList) => {
     const items = rawList.filter(isNonEmptyObj).map(summarize);
     const hasExact = Boolean(q.exactLcsc || q.exactMpn);
     if (!hasExact) return { exact: [], fuzzy: items };
     const wantLcsc = q.exactLcsc ? String(q.exactLcsc).trim().toUpperCase() : null;
     const wantMpn = q.exactMpn ? String(q.exactMpn).trim().toUpperCase() : null;
     const exact = items.filter((s) =>
       (!wantLcsc || (s.lcscId && String(s.lcscId).trim().toUpperCase() === wantLcsc)) &&
       (!wantMpn || (s.mpn && String(s.mpn).trim().toUpperCase() === wantMpn))
     );
     return { exact, fuzzy: items };
   };
   const classifyHit = (q, exact, fuzzy, fromFallback) => {
     if (exact.length === 1) {
       const hit = exact[0];
       if (hit.stockVerified && hit.stock <= 0) outOfStock.push({ query: q.wd, part: hit, reason: 'verified_zero_stock' });
       else resolved[q.wd] = hit;
       return true;
     }
     if (exact.length > 1) { ambiguous[q.wd] = exact.slice(0, 5); return true; }
     if (fuzzy.length > 0 && (fromFallback || !(q.exactLcsc || q.exactMpn))) {
       ambiguous[q.wd] = fuzzy.slice(0, 5); // Never blindly pick first fuzzy hit!
       return true;
     }
     return false; // Retry via exact fallback when batch fuzzy hits missed exactLcsc/exactMpn or returned 0 items
   };
   try {
     const apiQueries = queries.map(({ wd, limit, offset }) => ({
       wd: String(wd).trim(), ...(limit != null ? { limit } : {}), ...(offset != null ? { offset } : {}),
     }));
     const groups = await eda.lib_Device.batchSearchDevices({ queries: apiQueries });
     if (!Array.isArray(groups)) throw new Error('batchSearchDevices returned non-array');
     const byWd = new Map(groups.map((g) => [
       String(g?.wd ?? g?.query ?? '').trim(),
       Array.isArray(g?.devices) ? g.devices : (Array.isArray(g?.items) ? g.items : null),
     ]));
     for (const q of queries) {
       const items = byWd.get(String(q.wd).trim());
       if (!Array.isArray(items)) { unresolved.push(q); continue; }
       const { exact, fuzzy } = pickMatches(q, items);
       if (!classifyHit(q, exact, fuzzy, false)) unresolved.push(q);
     }
   } catch (batchErr) {
     unresolved.push(...queries);
   }
   // Bounded per-item fallback ONLY for failed/unresolved queries
   let fallbackRan = 0;
   for (const q of unresolved) {
     if (fallbackRan >= maxFallback) {
       queryFailed.push({ query: q.wd, error: `exceeded maxFallback (${maxFallback})` });
       continue;
     }
     fallbackRan += 1;
     let done = false, lastErr = null;
     for (let attempt = 0; attempt <= maxRetries && !done; attempt++) {
       try {
         const hits = q.exactLcsc
           ? await eda.lib_Device.getByLcscIds(q.exactLcsc, undefined, true)
           : await eda.lib_Device.search(q.wd, undefined, undefined, undefined, q.limit || 10, 1);
         const list = Array.isArray(hits) ? hits.filter(isNonEmptyObj) : (isNonEmptyObj(hits) ? [hits] : []);
         if (list.length === 0) {
           notFound.push({ query: q.wd, reason: 'no_matching_records' });
         } else {
           const { exact, fuzzy } = pickMatches(q, list);
           classifyHit(q, exact, fuzzy, true);
         }
         done = true;
       } catch (itemErr) {
         lastErr = itemErr?.message || String(itemErr);
       }
     }
     if (!done) queryFailed.push({ query: q.wd, error: lastErr || 'fallback failed' });
   }
   return { resolved, ambiguous, outOfStock, notFound, queryFailed };
   ```
4. **Verify**: Prioritize `STANDARD` (Basic) in-stock SMT parts; explicitly distinguish `resolved`, `ambiguous`, `outOfStock` (verified `stock <= 0`), `notFound` (no matching catalog record), and `queryFailed` (API/shape error), plus `libraryCategoryVerified` / `stockVerified` at **CP1**.

---

## R3. Source API Schematic Capture + Overlap Check + ERC 0
1. **Verify APIs**: `DMT_Schematic.getAllSchematicsInfo`, `SCH_SourcePrimitiveComponent.add`, `SCH_SourcePin.getGeometry`, `SCH_SourcePrimitiveWire.add`, `SCH_SourcePrimitiveAttribute.addNetLabel`, `SCH_SourceDocument.waitForPersistReady`, `SCH_Document.waitForAllDocsConsistent`, `SCH_Document.checkComponentOverlaps`, `SCH_Drc.check`.
2. **Invariants**: All coordinates in **`10 mil`** units snapped to `10` (`100 mil` grid); strip reserved keys from `properties`; never guess pin coords.
3. **Workflow**:
   - Place functional blocks in zoned coordinates → immediately call `SCH_SourcePin.getGeometry` on every IC/polarized part to verify pin numbers & post-rotation coordinates.
   - Generate orthogonal outward stubs from exact pin coordinates → attach `addNetLabel` / `addNetFlag` / `setNoConnect`.
   - Before any `SCH_SourcePrimitiveComponent.update` / move, save a pre-mutation snapshot (`before.json`) and after updating run `audit_artifacts.py component-integrity --before before.json --after after.json` (blocks ECO if `Device`/`Symbol`/`Footprint`/`Supplier Part` or pin nets were silently cleared).
   - Await `waitForPersistReady({ projectId })` → activate schematic → await `waitForAllDocsConsistent({ timeoutMs: 60000 })`.
4. **Verify (Gate 1 + 2)**: Run `checkComponentOverlaps()` + `SCH_Drc.check()` (`0` errors) + export netlist + `audit_artifacts.py netlist` (`0` FAILs, check parsed pin counts) + `eda-run validate` + CP2 readability renders. Pause at **CP2**.

---

## R4. ECO Schematic→PCB + 4-Layer JLC Stackup & `PCB_Drc` Setup
1. **Verify APIs**: `PCB_Document.importChanges`, `PCB_Document.beginCommandGroup`, `PCB_Layer.setTheNumberOfCopperLayers`, `PCB_Layer.getStackup`, `PCB_Drc.getCurrentRuleConfiguration`, `PCB_Drc.overwriteCurrentRuleConfiguration`, `PCB_Drc.createNetClass`, `PCB_Drc.createDifferentialPair`.
2. **Invariants**: Convert `mm` → `mil` (`mm / 0.0254`); set canvas origin cleanly; lock mechanicals & edge connectors first; note 0.5 oz inner copper default on JLC economic 4L stackups.
3. **Workflow**: Snapshot existing project → activate PCB & await `waitForDocumentReady` → `importChanges` → wrap outline/mounting holes/stackup/net-class/DRC setup in `beginCommandGroup` (capturing `groupId`) / `commitCommandGroup(groupId)` / `rollbackCommandGroup(groupId)` (per `references/api-and-runtime.md` §5).
4. **Verify**: Confirm imported component count == schematic count, layer stackup matches spec, and locked mechanical positions match user constraints (**CP3**).

---

## R5. Hybrid Routing (Critical Manual + Async Autoroute) + Pour Rebuild + DRC 0
1. **Verify APIs**: `PCB_Document.getRatlines`, `PCB_Document.startAutoRouting`, `PCB_Document.getAutoJobStatus`, `PCB_Document.getAutoJobLog`, `PCB_Document.cancelAutoJob`, `PCB_Document.importAutoRouteSesFile`, `PCB_ManufactureData.getDsnFile`, `PCB_Drc.checkDetailed`.
2. **Workflow**:
   - Place critical subsystems (power loop, decoupling near supply pins per IC datasheet / ~2 mm guideline with explicit measurement definition, crystal near clock pins, inline ESD, antenna keepout); route & lock critical power/clock/diff-pair nets first.
   - Announce long job to user → start `startAutoRouting(...)` (or export DSN → `easyeda-pcb-router` → `importAutoRouteSesFile`) → poll `getAutoJobStatus(jobId)` with backoff (never use blocking `autoRouting()` on dense boards).
   - Add GND/power copper pours with thermal relief & dead-copper removal → **rebuild all pours**.
3. **Verify (Gate 3)**: Run `PCB_Drc.checkDetailed` (`0` errors) + `getRatlines()` (`0` unrouted). Cap automated fix loops at **3 iterations**, record measurement definitions/exceptions & evidence status (`Calculated` vs `Unverified`), then pause at **CP4**.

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
4. **Offline Gate-4 Audit (with PCB Baseline Parity)**:
   - Export `tmp/pcb_baseline.json` (designator, footprint, layer, x, y, rotation, unit/origin, pads+nets) so orientation & pad-net parity are verified in addition to numeric CSV syntax.
   ```bash
   python3 "<skill-dir>/scripts/audit_artifacts.py" gerber "<rel>/Gerber.zip" --layers 4 --smt --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" pcb-audit \
     --pcb-ref "<tmp/pcb_baseline.json>" --netlist "<tmp/netlist.json>" --cpl "<rel>/CPL.csv" \
     --allow-symmetric-180 --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" bom-cpl \
     --bom "<rel>/BOM.csv" --cpl "<rel>/CPL.csv" --gerber "<rel>/Gerber.zip" \
     --pcb-ref "<tmp/pcb_baseline.json>" --allow-symmetric-180 --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" manifest "<rel>" --out "<rel>/release_manifest.json"
   ```
   Report all absolute paths, SHA256 manifest, SMT 3D-preview watchlist, and CP5 evidence table (explicitly listing unverified functional/bench tests) at **CP5**.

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

---

## R9. Objective PCB Snapshot, Trace Audit & CP3/CP4 Quality Scoring (离线客观评估闭环)
1. **Verify APIs**: `PCB_Document.getCanvasOrigin`, `PCB_Layer.getStackup`, `PCB_PrimitiveComponent`, `PCB_PrimitivePad`, `PCB_PrimitiveLine` (tracks), `PCB_PrimitiveArc`, `PCB_PrimitiveVia`, `PCB_PrimitivePour`, `PCB_PrimitiveRegion`, `PCB_Drc.checkDetailed`.
2. **Pre-flight**: Record `pcb-constraints/1.0` before CP3 (human-confirmed datasheet & mechanical locks; never promote unverified auto-extracted rules to `hard`) and paginate live PCB geometry into `pcb-geometry-snapshot/1.0` with `extraction.expectedCounts` (see `references/pcb-evaluation-and-scoring.md`).
3. **Evaluate & Compare Offline**:
   ```bash
   python3 "<skill-dir>/scripts/audit_artifacts.py" snapshot-check "<tmp/pcb_snapshot.json>" --strict --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" constraints-check "<constraints.json>" --snapshot "<tmp/pcb_snapshot.json>" --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" trace-audit "<tmp/pcb_snapshot.json>" --constraints "<constraints.json>" --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" pcb-score --snapshot "<tmp/pcb_snapshot.json>" --constraints "<constraints.json>" --stage CP4 --candidate-id revA --out "<tmp/score_a.json>" --text
   python3 "<skill-dir>/scripts/audit_artifacts.py" pcb-compare "<tmp/score_a.json>" "<tmp/score_b.json>" --text
   ```
4. **Gate**: Never auto-select a candidate with `hardFailCount > 0`, `hardUnknownCount > 0`, or `evidenceComparable: false`.

---

## R10. Closed-Loop Layout/Routing Optimization & Revision Review (智能优化与改版评审闭环)
1. **Partition & Screen (Read-Only)**: Run `layout-partition`, `orientation-opt`, `assembly-audit`, and `layout-explore` (CP3) before any placement edits; keep locked interfaces intact.
2. **Protect Critical Nets & Optimize Safely**: Generate `routing-strategy` (`#15`), audit `return-path-audit` (`#14`) & `power-pdn-audit` (`#16`), then preview low-speed trace cleanup with `trace-optimize` (dry-run first, `--apply-copy` only on an authorized copy with verified rollback).
3. **Unified Review & Revision Diff**:
   ```bash
   python3 "<skill-dir>/scripts/audit_artifacts.py" pcb-review "<tmp/snap_revB.json>" --constraints "<c.json>" \
     --revision revB --out-md "<tmp/revB.md>" --out-svg "<tmp/revB.svg>" --compare "<tmp/revA.json>" --text
   ```
4. **Gate**: Confirm `evidenceLostCount == 0`, zero hard failures, and human sign-off on all `manual_review` items (including 3D height, SMT rotation preview, and bench tests).
