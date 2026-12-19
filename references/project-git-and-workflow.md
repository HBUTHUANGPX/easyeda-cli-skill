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
- **Canonical Open-Path Guard & Post-Save / Reopen Persistence Audit (`#35`)**:
  - Always pass canonical normalized project paths to `open` (never `..` traversal segments, repeated root prefixes, or symlinks escaping `EASYEDA_ALLOWED_ROOTS`). `scripts/eda-run.{sh,ps1}` rejects unsafe `open` paths before invoking the client.
  - Never treat an API `save()` returning `true` or single-file `format validate` as proof that all PCB edits persisted to the intended project tree. Run `project-audit` after save (and after closing & reopening in a fresh read-only CLI session) to detect duplicate PCB UUIDs, empty-shell target `.epcb2` files (`<= 512 B`), nested absolute-path directory artifacts, or cross-session layer-count / stackup / component / copper drift (blocks export and surfaces recovery info without silently overwriting files):
  ```bash
  python3 "<skill-dir>/scripts/audit_artifacts.py" project-audit "<project-dir>" \
    --open-path "<project-dir>/<name>.eprj3" --allowed-root "<projects-root>" \
    --expected-state "<tmp/before_save.json>" --reopened-state "<tmp/after_reopen.json>" --text
  ```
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
- **CP1 (Spec & BOM)**: Confirm power tree, core ICs, mechanical outline, layer count, and live-verified LCSC BOM (Basic vs Extended counts, `libraryCategoryVerified`, `stockVerified`, `queryFailed` vs `outOfStock`).
- **CP2 (Schematic Readability & Electrical Readiness)**: Present ERC = `0`, netlist semantic audit = `PASS` (with parsed pin counts), pinout checks, **and schematic readability review** (local wiring clarity, functional zoning, key calculated component parameters, label collision check, rendered PNGs + explicit manual review list).
- **CP3 (Board Outline, Stackup & Mechanical Locks)**: Confirm outline dimensions, mounting holes, stackup, locked edge-connector coordinates, and key placement constraint sources.
- **CP4 (PCB Layout & Routing Sign-Off)**: Present DRC = `0`, `0` ratlines, rebuilt copper pours, 2D/3D visual screenshots, and explicit **measurement definitions** (pad center-to-center vs edge-to-edge vs copper trace length) + exception rationale for decoupling/power-loop guidelines (never treat fixed guideline distances alone as pass/fail electrical proof).
- **CP5 (Manufacturing Bundle, Safety Boundaries & Bench Test Plan)**: Present Gate-4 Gerber/BOM/CPL/`pcb-audit` results, SMT rotation watchlist, **battery/protection boundaries, connector polarity, charging limits, missing SPICE/thermal models (marked `Unverified`), and required physical bench bring-up tests** (never auto-order!).

**Lightweight Resumable Checklist**: For multi-turn or multi-session designs, keep a single `tmp/design_state.md` (or `.json`) inside the project root recording: current checkpoint (`CP1..CP5`), confirmed spec & LCSC parts, latest snapshot path, and remaining DRC/ERC items — enabling clean resumption after `/compact` or a new session.

**Single-Writer Multi-Agent Discipline**: If delegating subagents on complex boards, keep **one** writer owning the EasyEDA CLI session (avoiding two-way sync races) while read-only subagents audit datasheets, review exported netlists/screenshots independently (adversarial read-only review), or generate firmware pin headers.

## 5. Legacy / Existing Project Audit Mode

When the user hands over an existing `.eprj3` / `.epro2` project ("review this board / explain power tree / replace out-of-stock parts"):
1. Stay **strictly read-only** until the user approves changes (and snapshot before editing).
2. Run `eda-run validate` → open session → export BOM, netlist, ERC/DRC reports, and screenshots to `tmp/audit/`.
3. Run `audit_artifacts.py netlist` + `bom-cpl` (if CPL exists) and cross-check parts via `LIB_Device.getByLcscIds` for stock/Basic status.
4. Deliver a severity-ranked report (`Blocker` / `Major` / `Minor`) covering power rails, level shifting, pull-ups, UART TX/RX crossover, USB polarity, crystal caps, decoupling, and DFM risks.

## 6. Standardized CP2–CP5 Evidence-Tracked Acceptance Report Template

Strictly separate **Design Rule Checks**, **Functional Analysis / Simulation**, and **Physical Bench Tests** — and always record **Human Risk Acceptance** separately from **"Test Passed"**.

Use a strict, consistent status vocabulary on every check row:
- **Design Rule / Static Export Checks**: `Static Check` (ERC, DRC, format, netlist/BOM/CPL/Gerber static checks — never implies physical electrical function works!)
- **Functional & Physical Evidence States (5-state vocabulary)**:
  - `Calculated` — derived analytically from nominal component values/formulas (not yet bench-tested)
  - `Simulated` — verified via SPICE/PI/thermal simulation with explicit model provenance
  - `Bench-Tested` — physically measured on assembled hardware
  - `Unverified` — not simulated or measured (missing model or requires physical board bring-up)
  - `N/A` — not applicable to this board (explicitly state why in `Applicability`)

### Lightweight Report Template
- **Environment & Execution**: Edition (`lceda-pro`/`easyeda-pro`), version, `doctor` (`endpoint`, `connected`, `versionMatch`, `runMode`), Source vs Canvas path, barriers awaited, PCB `groupId` command groups used, session cleanup status (`origin:user` untouched).
- **Evidence Matrix**:

| CP / Gate | Class | Item | Applicability | Basis / Constraint | Method | Status | Result | Artifact Evidence | Risk Acceptance |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| CP2 / G1-2 | Design Rule | Format + ERC + Netlist | All boards | V3 schema, ERC 0, 0 orphan nets | `eda-run validate`, `SCH_Drc`, `audit_artifacts.py netlist` | `Static Check` | PASS / FAIL | `tmp/netlist_audit.json` | None / Explain |
| CP2 | Design Rule | Schematic Readability | All boards | Local wiring, functional zoning, key calc params, 0 label collisions | `renderRegion` / `getPngFile` + visual inspection | `Static Check` | PASS + manual checklist | `tmp/sch_overview.png` | Manual review list |
| CP3 / CP4 | Design Rule | Outline, Stackup & Power Loop | All boards | Mechanical drawing, JLC stackup, datasheet loop guidance | Define metric (center-to-center / edge-to-edge / routed trace) + DRC | `Calculated` | Metric + exception note | `tmp/pcb_baseline.json` | Human accept if exception |
| CP4 / G3 | Design Rule | PCB DRC, Ratlines & Decoupling | All boards | JLC rules, 0 ratlines, IC datasheet (guideline ~2 mm advisory only) | `PCB_Drc.checkDetailed`, `getRatlines`, explicit distance metric | `Static Check` | PASS + measured metric | `tmp/drc.json`, `tmp/pcb_2d.png` | Record exception rationale |
| CP5 / G4 | Design Rule | Gerber / BOM / CPL / PCB Baseline | SMT release | Layer set, finite coords, PCB↔CPL parity | `audit_artifacts.py gerber`, `pcb-audit`, `bom-cpl --pcb-ref`, `manifest` | `Static Check` | PASS (factory 3D pending) | `releases/<v>/release_manifest.json` | Factory 3D SMT preview required |
| CP5 | Functional Analysis | Optional SPICE / Timing / Thermal | Circuit-specific | Target spec & component models | Optional NGspice (`getSimulationNetlistFile`) or hand calculation | `Calculated` / `Simulated` / `Unverified` | Value or missing-model note | Sim log or `N/A` | Distinguish calc vs test |
| CP5 | Physical Bench | Power-Up, Battery/Protection, Polarity, Charge Cutoff, Thermal | Powered / battery boards | Battery protection boundaries, connector polarity, charge limits, temp rise | Physical bench bring-up (current-limited supply, scope, thermal) | `Unverified` → `Bench-Tested` | Pending hardware | Lab log (post-bringup) | **Not tested** — mandatory before release |

### Sanitized Worked Example (555 Breathing-LED Prototype — ERC/DRC Clean, Bench Tests Unverified)

| CP / Gate | Class | Item | Applicability | Basis / Constraint | Method | Status | Result | Artifact Evidence | Risk Acceptance |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| CP2 / G1-2 | Design Rule | Format + ERC + Netlist | Applicable | V3 valid, ERC 0, 20 parts / 14 nets | `eda-run validate`, `SCH_Drc`, `audit_artifacts.py netlist` | `Static Check` | PASS (0 errors) | `tmp/netlist_audit.json` | None needed |
| CP2 | Design Rule | Schematic Readability | Applicable | Zoned power/555/LED blocks, R/C values visible, no overlapping labels | `SCH_ManufactureData.getPngFile` + manual check | `Static Check` | PASS (verify LED polarity & header pinout) | `tmp/sch_page1.png` | Manual review recorded |
| CP3 / CP4 | Design Rule | Board Outline, Power Loop & Decoupling | Applicable | 42×28 mm 2L board; CMOS 555 datasheet + ~2 mm advisory guideline | Pad center-to-center (`U2` VDD to `C3` = 2.12 mm; pad edge-to-edge ~1.1 mm; routed trace ~2.4 mm) | `Calculated` | 2.12 mm center-to-center (exceeds 2.0 mm advisory by 0.12 mm; acceptable for low-freq CMOS 555) | `tmp/pcb_baseline.json`, `tmp/pcb_top.png` | **Accepted by human** (not an electrical failure) |
| CP4 / G3 | Design Rule | PCB DRC & Ratlines | Applicable | JLC 2L economic rules, 0 ratlines, pours rebuilt | `PCB_Drc.checkDetailed`, `getRatlines` | `Static Check` | PASS (0 errors, 0 ratlines) | `tmp/drc.json` | None needed |
| CP5 / G4 | Design Rule | Gerber + BOM/CPL + PCB Baseline | Applicable | 2L + SMT, finite coords, PCB↔CPL pad-net & orientation match | `gerber`, `pcb-audit`, `bom-cpl --pcb-ref`, `manifest` | `Static Check` | PASS (D1/U1/Q1 on factory 3D preview watchlist) | `releases/v1/release_manifest.json` | Factory 3D preview pending |
| CP5 | Functional Analysis | Breathing Cycle (~4.57 s) | Applicable | Target ~4–5 s breathing period | Nominal RC formula (`R`/`C` tolerance & DC bias not simulated; vendor SPICE model unavailable) | `Calculated` | ~4.57 s nominal; SPICE `Unverified` (missing model) | `tmp/calc_notes.md` | **Accepted for prototype** (not simulated/measured) |
| CP5 | Physical Bench | Perceived LED Brightness & Low-Voltage Startup | Applicable | Visual curve & minimum supply voltage | Assembled board + adjustable PSU | `Unverified` | Not measured yet | None | **Unverified — bench test required** |
| CP5 | Physical Bench | Battery Protection, Charge Cutoff, Polarity & Temp Rise | Applicable (Li-ion powered) | Cell UVLO/OVP boundary, JST/USB polarity, charge termination current, steady-state thermal rise | Current-limited bring-up + DMM + thermal camera | `Unverified` | Not measured yet | None | **Unverified — human safety sign-off & bench test mandatory** |
| CP5 | Functional Analysis | High-Speed Impedance (90 Ω USB / RF) | `N/A` (USB power-only, no data/RF) | No differential data or RF traces | Applicability check | `N/A` | Not applicable | `tmp/netlist_audit.json` | None needed |
