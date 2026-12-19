# EasyEDA Pro CLI — API, Async Barriers, Runtime & Troubleshooting

> Confirm every command, option, class method, enum, and format field against the installed build via `--help`, `doc api`, or `doc format`. Never copy signatures blindly.

## 1. Progressive Documentation Discovery (`doc` Family)

Always narrow queries step-by-step (never run bare `doc api` / `doc format` into conversation context — each dumps ~65 KB):

```bash
"$CLI" doc api --search <english-keyword>               # Step 1: up to 50 matches (check `total`)
"$CLI" doc api --class-name <ClassName>                 # Step 2: method list + callPath (~1-2 KB)
"$CLI" doc api --class-name <ClassName> --method-name <m>  # Step 3: full params, remarks, returns, example
"$CLI" doc format --search <keyword>                    # Format types by keyword
"$CLI" doc format --class-name <TypeName>               # Required fields & enums for .esch2/.epcb2/.epan2
"$CLI" doc external --session <id> [--class-name <g>]   # Extension-injected `external.*` APIs (needs session)
```

- `--search` is mutually exclusive with `--class-name` / `--method-name`.
- If `total > 50`, narrow the keyword with a class prefix (`SCH_`, `PCB_`, `DMT_`, `LIB_`, `SYS_`, `EPCB_`, `ESCH_`).
- Map class name to runtime `callPath` from Step 2 (e.g. `DMT_Project` → `eda.dmt_Project`, `SCH_SourcePrimitiveWire` → `eda.sch_SourcePrimitiveWire`).
- **EPIPE Warning**: Never pipe CLI output directly into truncating commands (`| head`, `| grep -m1`). Electron/Node CLI binaries crash on unhandled `EPIPE`. Always use `scripts/eda-run.{sh,ps1}` or redirect to a temp file first.

## 2. Chinese → English `--search` Glossary (中英术语映射)

CLI `--search` and `doc api --search` require **English** keywords:

| 中文术语 | English Search Keyword(s) | Typical Class Family |
| :--- | :--- | :--- |
| 工程 / 板子 / 原理图页 | `Project`, `Board`, `Schematic`, `Page` | `DMT_Project`, `DMT_Board`, `DMT_Schematic` |
| 器件搜索 / 立创料号 / 基础库 | `Device`, `Lcsc`, `batchSearch`, `JlcLibrary` | `LIB_Device`, `ELIB_DeviceJlcLibraryCategory` |
| 元件 / 引脚 / 几何 / 非连接 | `Component`, `Pin`, `Geometry`, `NoConnect` | `SCH_SourcePrimitiveComponent`, `SCH_SourcePin` |
| 导线 / 网络标签 / 网络端口 | `Wire`, `NetLabel`, `NetFlag`, `NetPort` | `SCH_SourcePrimitiveWire`, `SCH_SourcePrimitiveAttribute` |
| 重叠检查 / 局部渲染截图 | `Overlap`, `renderRegion`, `Png`, `Svg` | `SCH_Document`, `SCH_ManufactureData` |
| 网表 / 网表对比 / 仿真网表 | `Netlist`, `netlistComparison`, `Simulation` | `SCH_ManufactureData`, `PCB_ManufactureData`, `SYS_Tool` |
| 原理图导入PCB (ECO) | `importChanges` | `PCB_Document`, `SCH_Document` |
| 层叠 / 铜层数 / 铺铜 | `Layer`, `Stackup`, `Copper`, `Pour`, `Region` | `PCB_Layer`, `PCB_PrimitivePour` |
| 设计规则 / 网络类 / 差分对 / 等长 | `Drc`, `Rule`, `NetClass`, `DifferentialPair`, `EqualLength` | `PCB_Drc`, `SCH_Drc` |
| 飞线 / 自动布局 / 自动布线 / 扇出 | `Ratline`, `autoLayout`, `autoRouting`, `fanout`, `SesFile` | `PCB_Document` |
| 事务组 / 撤销 / 回滚 | `CommandGroup`, `rollback`, `undo` | `PCB_Document` |
| 制造文件 / Gerber / BOM / 坐标 / 3D / iBOM | `Manufacture`, `Gerber`, `Bom`, `PickAndPlace`, `3D`, `InteractiveBom` | `PCB_ManufactureData`, `SCH_ManufactureData` |
| 文件保存 / 工程根目录 | `FileSystem`, `ProjectsPaths`, `saveFile` | `SYS_FileSystem`, `SYS_Environment` |

## 3. Response Envelopes & Multi-Layer `ok` Checks

1. **CLI JSON Envelope**: `{ "ok": true, "value": ..., "logs": [], "durationMs": N }` or `{ "ok": false, "error": { "code": "...", "message": "..." } }`.
2. **`invoke` Semantics**: Top-level `ok: true` ONLY means the JS snippet ran without throwing. Always validate business outcomes inside JS and `throw new Error(...)` on failure.
3. **Source & `renderRegion` Inner Envelope**: Methods on `SCH_Source*` and `SCH_Document.renderRegion` resolve to `{ ok: true, value }` or `{ ok: false, error: { code, message } }`. Always check `if (!res?.ok) throw new Error(...)`.
4. **`format validate` Nested Envelope**: Top-level `ok` can stay `true` while `value.ok` is `false` when ERRORs exist. Always check BOTH `ok` and `value.ok` (or use `scripts/eda-run.{sh,ps1} validate`).

## 4. Source APIs, Runtime Probing & Wait Barriers

### Schematic Source API (Fast Path)
Preferred for schematic reads/writes: operates by identity without needing the page open as the active tab.
- Always fetch identity dynamically (never hardcode names):
  - `projectId = (await eda.dmt_Project.getCurrentProjectInfo()).uuid`
  - `schematicName` / `pageName` from `eda.dmt_Schematic.getAllSchematicsInfo()`.
- Public families (verify via `doc api --class-name <C>`): `SCH_SourceDocument`, `SCH_SourcePrimitiveComponent`, `SCH_SourcePrimitiveWire`, `SCH_SourcePrimitiveAttribute` (net labels live here!), `SCH_SourcePin`, and geometry helpers (`Arc`/`Circle`/`Polygon`/`Rectangle`/`Text`).

### Alpha Source Classes & Runtime Feature Probing
`PCB_SourcePrimitiveComponent`, `DMT_SourceProject`, `DMT_SourceSchematic`, `DMT_SourcePcb`, `DMT_SourceBoard`, `SCH_SourceDrc`, and `SCH_SourceNetlist` may exist at runtime as `@alpha` (absent from `doc api` help).
- Treat detector `minVersionGates` as **advisory only**; probe at runtime before relying on version-gated or alpha methods:

```javascript
const hasPersist = typeof eda?.sch_SourceDocument?.waitForPersistReady === 'function';
const hasCmdGroup = typeof eda?.pcb_Document?.beginCommandGroup === 'function';
```

- Keep stable canvas `PCB_Primitive*` APIs as the default PCB write path until PCB Source APIs graduate from alpha.

### Wait Barriers (Pick the Exact Barrier Your Next Step Needs)
Source writes return once queued — **not** when flushed to disk or reflected in canvas/DRC/netlist. Never replace barriers with fixed `sleep()`.

| Next Step Requires | Barrier Call (verify via `doc api`) | Notes |
| :--- | :--- | :--- |
| Disk freshness (close session, Git op, external read of `.eprj3`) | `SCH_SourceDocument.waitForPersistReady({ projectId, timeoutMs? })` | Default `30000`, max `120000`. Cloud projects return `{ notApplicable: true }` (success). Quick probe: `getPersistState({ projectId })` (`pendingDocs` empty & `!pendingManifest`). |
| Read-model freshness (netlist, DRC, `renderRegion`, `getElementsInRegion`, ratlines) | `SCH_Document.waitForAllDocsConsistent({ timeoutMs? })` | Default `60000`. Requires **schematic editor active**; otherwise returns `ok:false, timeout:false` with 0 ms duration (not a timeout — activate the schematic tab first or read via Source `get`/`getGeometry`). |
| Project tree freshness (create/rename/delete/move) | `DMT_Project.waitForReady(projectUuid?, timeoutMs?)` | Pass target UUID on switches. Returns `false` on timeout or project mismatch. |
| Canvas tab hydrated (after `open` or tab switch) | `DMT_EditorControl.waitForDocumentReady(docUuidOrTabId, timeoutMs?)` | Mandatory after cold-start `open` before canvas `PCB_Primitive*` ops; lazy tabs do not load until activated. |

## 5. Native PCB Command Groups (Atomic Rollback, v4.1.93+)

For batch PCB edits, wrap mutations in a command group so partial failures roll back cleanly and human engineers get a single `Ctrl+Z` undo step. Verify all three method signatures via `doc api --class-name PCB_Document` (`beginCommandGroup` returns `{ groupId }`; both `commitCommandGroup(groupId)` and `rollbackCommandGroup(groupId)` require `groupId: string` and return `boolean`). Only one group may be open at a time:

```javascript
const canGroup =
  typeof eda?.pcb_Document?.beginCommandGroup === 'function' &&
  typeof eda?.pcb_Document?.commitCommandGroup === 'function' &&
  typeof eda?.pcb_Document?.rollbackCommandGroup === 'function';

let groupId = null;
let committed = false;
if (canGroup) {
  const started = await eda.pcb_Document.beginCommandGroup('ai-batch-update');
  groupId = typeof started?.groupId === 'string' ? started.groupId.trim() : '';
  if (!groupId) {
    throw new Error('beginCommandGroup failed: missing groupId; aborting before batch mutations');
  }
}

try {
  // ... batch PCB edits ...
  if (groupId) {
    const commitOk = await eda.pcb_Document.commitCommandGroup(groupId);
    if (commitOk !== true) {
      throw new Error(`commitCommandGroup(${groupId}) returned ${String(commitOk)}; do NOT save as success`);
    }
    committed = true;
  }
} catch (primaryErr) {
  if (groupId && !committed) {
    let rbWarn = null;
    try {
      const rolledBack = await eda.pcb_Document.rollbackCommandGroup(groupId);
      if (rolledBack !== true) {
        rbWarn = `rollbackCommandGroup(${groupId}) returned ${String(rolledBack)}; PCB state uncertain, do NOT save`;
      }
    } catch (rbErr) {
      rbWarn = `rollbackCommandGroup(${groupId}) threw: ${rbErr?.message || String(rbErr)}; PCB state uncertain, do NOT save`;
    }
    if (rbWarn) {
      if (typeof console !== 'undefined' && typeof console.error === 'function') console.error(rbWarn);
      if (primaryErr && typeof primaryErr === 'object' && Object.isExtensible(primaryErr)) {
        try { primaryErr.rollbackWarning = rbWarn; } catch (_) {}
      }
    }
  }
  throw primaryErr; // Never mask primaryErr (even frozen/primitive errors); do NOT proceed to save()
}
```

## 6. `invoke` Hygiene, Serialization & Binary Exports

- **Projection & Pagination**: Filter and project fields inside JS before `return` (e.g., `{ uuid, designator, value, bbox }` + `slice(offset, offset + limit)` + `total`). Never return raw `getAll()` dumps or editor proxy objects; never `console.log()` inside loops (bloats `logs[]`).
- **API-Agnostic Unit Math** (copy inline when needed):
  ```javascript
  const mmToMil = (mm) => mm / 0.0254;
  const mmToSch = (mm) => mm / 0.254; // 1 sch unit = 10 mil
  const snapGrid = (v, step = 10) => Math.round(v / step) * step;
  ```
- **Binary Exports (`saveFileToFileSystem` First)**: Prefer writing Gerber ZIP, STEP, PDF, BOM, CPL, and PNG blobs directly inside an allowed `SYS_FileSystem.getProjectsPaths()` directory via `eda.sys_FileSystem.saveFileToFileSystem(uri, blob, fileName)` and returning `{ saved, path, sizeBytes }` in JSON.
  - Trailing `/` on `uri` = directory mode (`fileName` names the file); no trailing `/` = full file path (`fileName` ignored).
  - **Does NOT auto-create missing parent directories** and has **no 4th `force` parameter** — verify the boolean return value and confirm the file on disk.
  - Fall back to `FileReader` Base64-in-JSON **only** for tiny blobs (<500 KB) or when disk write is unavailable.
- **Sessions & Cold Starts**:
  - Filter `session list` by `s.status !== 'closed'` (tolerant when `status` is absent on older builds).
  - If `doctor` returned `connected: false`, `open` cold-starts Electron (15–45 s); raise command timeout and await `waitForReady` / `waitForDocumentReady`.
  - Use `scripts/eda-run.{sh,ps1} cleanup-cli-sessions` when done.

## 7. Async Long Jobs (`startAutoRouting` / `startAutoLayout`)

`PCB_Document.autoRouting()` is blocking and has a fixed **900 s** cap that `--timeout` cannot override. Always prefer the non-blocking job API (verify signatures via `doc api --class-name PCB_Document`):
1. Start via `startAutoRouting(...)` (or `startAutoLayout(...)`) → receive job id.
2. Poll `getAutoJobStatus(jobId)` with backoff (e.g. 2 s → 5 s → 10 s); inspect `getAutoJobLog(jobId)` on failure; use `cancelAutoJob(jobId)` to abort cleanly.
3. Announce long jobs to the user before starting.

## 8. Error-Recovery Decision Matrix

| Symptom / Code | Root Cause | Deterministic Recovery |
| :--- | :--- | :--- |
| `REQUEST_TIMEOUT` on `invoke` | Budget exceeded — **code is NOT interrupted in editor!** | Inspect `error.cause.executionState`; query current project state to avoid duplicate side effects; split into smaller idempotent chunks and raise `--timeout` (max `86400000`). |
| `PERSIST_TIMEOUT` | `.eprj3` disk queue did not drain | Check `getPersistState`; retry `waitForPersistReady` with larger `timeoutMs` (max `120000`). |
| `PERSIST_FAILED` | Real disk/FS write failure | Do NOT blindly retry; inspect disk space, permissions, and allowed project roots; report to user. |
| `waitForAllDocsConsistent` returns `ok:false, timeout:false` (0 ms) | Active tab is not schematic editor | Activate target schematic tab or read via `SCH_Source*` `get`/`getGeometry`. |
| `PARAM_INVALID` on Source call | Reserved key in `properties` (`Symbol`, `Device`, `Footprint`, `Unique ID`, …) or wrong shape | Re-read `doc api --class-name <OptionsType>` remarks and strip reserved keys. |
| `saveFileToFileSystem` returns `false` | Path outside `APP_PROJECT_DIR`, missing parent folder, or existing file conflict | Query `SYS_FileSystem.getProjectsPaths()`, use forward slashes, ensure parent dir exists, remove target first if overwriting. |
| `ENAMETOOLONG` or PowerShell empty stdout | Oversized `--code` (~32 KB on Windows) or PS stdout quirk | Always run via `scripts/eda-run.{sh,ps1} invoke --file <script.js>` (`--code-file`). |
| `EPIPE` stack trace from CLI | Output piped to `head` / `grep -m1` | Use `scripts/eda-run.{sh,ps1}` or redirect to temp file before slicing. |
| `versionMatch: false` in `doctor` | Running editor bridge ≠ CLI binary version | Stop and ask user to restart (or upgrade) the desktop client. |
| `mode switch` rejected | `ONLINE` mode is immutable | Explain to user; only `offline` ↔ `half_offline` can switch (and requires user confirmation). |
| `batchSearchDevices` throws `"result.lists" is not an array` or partial shape error | Client/server/mode batch-search response anomaly | Keep already-resolved items; fall back only for failed queries via `LIB_Device.getByLcscIds` / `LIB_Device.search` (verify signatures first) and separate `queryFailed` from `outOfStock` (see `references/schematic-and-parts.md`). |
| `commitCommandGroup` returns `false` or `rollbackCommandGroup` fails | Command group commit/rollback failed or state uncertain | Preserve the first error, record rollback failure separately, do **not** save as success, and restore pre-edit snapshot before retrying. |
