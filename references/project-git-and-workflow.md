# `.eprj3` Project Hygiene, Git Workflows, Checkpoints & Reporting

> `.eprj3` is EasyEDA Pro's unpacked folder-based project format designed for Git and programmatic editing. Never modify SQLite `.eprj` / `.eprj2` files directly on disk.

## 1. `.eprj3` Two-Way Sync Safety Protocol

When an `.eprj3` folder is open in EasyEDA Pro, **two-way live sync** is active: editor saves write to disk immediately, and external disk changes reload into the editor.

- **Before ANY Git branch switch, rebase, merge, stash, or external disk edit**:
  1. Call `SCH_SourceDocument.waitForPersistReady({ projectId })` (or `save()` for canvas edits).
  2. Close your CLI session with `session close --session <id> --destroy` (and confirm the user does not have the same project open in an `origin: "user"` window).
  3. Perform the Git / disk operation, then re-open the project via CLI.
- **Pre-Write Snapshots & Rollback**:
  - Before destructive batch edits or migrations on an existing user project, copy the project folder to `<project-root>/tmp/snapshots/<YYYYMMDD-HHMMSS>/` (or ensure a clean Git commit) so you can roll back losslessly.
  - For PCB canvas batch edits, combine snapshots with `PCB_Document.beginCommandGroup` / `rollbackCommandGroup`.
- **Log Compaction & Legacy Migration**:
  - `.esch2` / `.epcb2` / `.epan2` are V3 append-only logs (deletions append tombstones such as `|||`, `||""`, or `DELETE_DOC`). Heavy iterative edits inflate logs; clone/re-save through the client to compact deleted history, then re-run `validate` and netlist comparison.
  - To migrate legacy `.eprj` / `.eprj2` / `.epro2` projects, open them via the desktop CLI and save/export as `.eprj3` rather than touching SQLite directly.

## 2. Recommended `.gitignore` & `.gitattributes` (Git LFS) for `.eprj3`

```gitignore
# EasyEDA Pro temporary / scratch artifacts
tmp/
*.bak
*.log
.DS_Store
```

```gitattributes
# Track repo-coupled binary release artifacts via Git LFS; keep .eprj3/.esch2/.epcb2/.epan2 as Git text
*.step filter=lfs diff=lfs merge=lfs -text
*.stp  filter=lfs diff=lfs merge=lfs -text
*.pdf  filter=lfs diff=lfs merge=lfs -text
*.zip  filter=lfs diff=lfs merge=lfs -text
*.png  filter=lfs diff=lfs merge=lfs -text
*.epro2 filter=lfs diff=lfs merge=lfs -text
```

## 3. Format Validation & Semantic Hardware Diff

- **Batch `format validate`**: Never pass a `.eprj3` manifest JSON directly to `format validate` (it returns `UNSUPPORTED_FORMAT`). Pass the project folder to `eda-run`:
  ```bash
  bash "<skill-dir>/scripts/eda-run.sh" validate "<project-dir>"
  ```
  This recursively validates `*.esch2`, `*.epcb2`, `*.epan2`, `*.ecfg`, `*.evar`, inspects **nested `value.ok`**, and exits non-zero if any ERROR remains. Use `--lenient` only for legacy editor exports.
- **Semantic Diff (De-Noised ECO Review)**: Raw `git diff` on V3 logs is noisy with UUIDs and `ticket` numbers. Use either in-editor `SYS_Tool.schematicComparison` / `pcbComparison` / `netlistComparison` or offline:
  ```bash
  python3 "<skill-dir>/scripts/audit_artifacts.py" diff "<old-dir-or-netlist>" "<new-dir-or-netlist>" --text
  ```
  (Compacts multi-`DOCHEAD` logs by `(doc_uuid, type, id)`, strips `|||` / `||""` / `DELETE_DOC` tombstones, and joins `ATTR` onto `COMPONENT`.)

## 4. Human-in-the-Loop Checkpoints (CP1–CP5) & Resumable Design State

For non-trivial from-scratch boards, **never blind-run one prompt straight to Gerber**. Pause briefly for user confirmation at 5 natural milestones:
- **CP1 (Spec & BOM)**: Confirm power tree, core ICs, mechanical outline, layer count, and live-verified LCSC BOM (Basic vs Extended count).
- **CP2 (Schematic Sign-Off)**: Present ERC = `0`, netlist semantic audit = `PASS`, pinout checks, and rendered schematic PNGs.
- **CP3 (Board Outline & Mechanical Locks)**: Confirm outline dimensions, mounting holes, stackup, and locked edge-connector coordinates.
- **CP4 (PCB Layout & Routing Sign-Off)**: Present DRC = `0`, `0` ratlines, rebuilt copper pours, and 2D/3D visual screenshots.
- **CP5 (Manufacturing Bundle)**: Present Gate-4 Gerber/BOM/CPL audit results, SMT rotation watchlist, and absolute file paths (never auto-order!).

**Lightweight Resumable Checklist**: For multi-turn or multi-session designs, keep a single `tmp/design_state.md` (or `.json`) inside the project root recording: current checkpoint (`CP1..CP5`), confirmed spec & LCSC parts, latest snapshot path, and remaining DRC/ERC items — enabling clean resumption after `/compact` or a new session.

**Single-Writer Multi-Agent Discipline**: If delegating subagents on complex boards, keep **one** writer owning the EasyEDA CLI session (avoiding two-way sync races) while read-only subagents audit datasheets, review exported netlists/screenshots independently (adversarial read-only review), or generate firmware pin headers.

## 5. Legacy / Existing Project Audit Mode

When the user hands over an existing `.eprj3` / `.epro2` project ("review this board / explain power tree / replace out-of-stock parts"):
1. Stay **strictly read-only** until the user approves changes (and snapshot before editing).
2. Run `eda-run validate` → open session → export BOM, netlist, ERC/DRC reports, and screenshots to `tmp/audit/`.
3. Run `audit_artifacts.py netlist` + `bom-cpl` (if CPL exists) and cross-check parts via `LIB_Device.getByLcscIds` for stock/Basic status.
4. Deliver a severity-ranked report (`Blocker` / `Major` / `Minor`) covering power rails, level shifting, pull-ups, UART TX/RX crossover, USB polarity, crystal caps, decoupling, and DFM risks.

## 6. Standardized Hardware Delivery Report Template

Include these concrete items when closing a task:
- **Environment**: Edition (`lceda-pro`/`easyeda-pro`), version, `doctor` (`endpoint`, `connected`, `versionMatch`, `runMode`).
- **Execution Path**: Source API vs Canvas API, barriers awaited (`waitForPersistReady` / `waitForAllDocsConsistent`), PCB command groups used.
- **4-Gate Verification Summary**:
  - Gate 1 (`format validate`): `PASS / FAIL` (files checked, errors/warnings)
  - Gate 2 (Schematic ERC + Netlist Audit): `0 errors`, single-pin/typo check status
  - Gate 3 (PCB DRC + Ratlines + Pour Rebuild): `0 errors`, `0 ratlines`
  - Gate 4 (Gerber + BOM/CPL + Visual QA): layer check, board dims, Basic/Extended counts, visual check notes
- **Artifacts**: Absolute paths of exported Gerber ZIP, BOM, CPL, STEP, PDF, iBOM, `board_pins.h`, and `release_manifest.json` (SHA256).
- **Session Hygiene & Manual Action Items**: Confirm CLI sessions closed with `--destroy` (`origin:user` untouched) + list high-risk SMT rotation parts to inspect in JLCPCB 3D preview before ordering.
