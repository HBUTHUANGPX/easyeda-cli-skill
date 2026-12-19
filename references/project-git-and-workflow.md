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

Strictly separate **Design Rule Checks (ERC/DRC)**, **Analytical/Simulated Functional Checks**, and **Physical Bench Verification** — and record **Human Risk Acceptance** separately from **"Test Passed"**.

Use the 5-state evidence vocabulary on every check row:
- `Calculated` — derived analytically from nominal component values/formulas (not yet bench-tested)
- `Simulated` — verified via SPICE/PI/thermal simulation with explicit model provenance
- `Bench-Tested` — physically measured on assembled hardware
- `Unverified` — not simulated or measured (missing model or requires physical board bring-up)
- `N/A` — not applicable to this board (state applicability condition)

### Report Structure
- **Environment & Execution**: Edition (`lceda-pro`/`easyeda-pro`), version, `doctor` (`endpoint`, `connected`, `versionMatch`, `runMode`), Source vs Canvas path, barriers awaited, PCB `groupId` command groups used.
- **Evidence Matrix**:

| Gate / CP | Item | Applicability | Basis / Constraint | Method | Evidence Status | Result | Artifact Evidence | Risk Acceptance |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| CP2 / G1-2 | Format + ERC + Netlist | All boards | V3 schema, ERC 0, 0 orphan nets | `eda-run validate`, `SCH_Drc`, `audit_artifacts.py netlist` | `Calculated` (Static) | PASS | `tmp/netlist_audit.json`, `tmp/sch.png` | None needed |
| CP4 / G3 | PCB DRC + Ratlines | All boards | JLC 2/4L rules, 0 unrouted | `PCB_Drc.checkDetailed`, `getRatlines` | `Calculated` (Static) | PASS | `tmp/drc.json`, `tmp/pcb_top.png` | None needed |
| CP4 | Decoupling proximity | IC supply pins | Datasheet + ~2 mm guideline (center-to-center) | Pad center distance + trace length check | `Calculated` | 2.12 mm center-to-center (exception noted) | `tmp/pcb_baseline.json` | Human review required |
| CP5 / G4 | Gerber / BOM / CPL / PCB Baseline | SMT release | Layer set, finite coords, PCB↔CPL parity | `audit_artifacts.py gerber`, `pcb-audit`, `bom-cpl --pcb-ref` | `Calculated` (Export) | PASS (factory 3D preview pending) | `releases/v1/release_manifest.json` | Factory 3D SMT check pending |
| CP5 | Functional & Thermal | Circuit-specific | Target timing, brightness, UVLO, charge cutoff, temp rise | Optional SPICE (if models exist) + bench bring-up | `Unverified` | Pending physical board | `N/A` (missing SPICE models) | **Not tested** — bench test mandatory |

### Sanitized Worked Example (555 Breathing-LED Prototype)
Even when ERC = `0`, DRC = `0`, `0` ratlines, and all Gate-4 file checks pass, report remaining unverified items transparently:
- **Breathing period (~4.57 s)**: `Calculated` from nominal RC time constant (`R`, `C` tolerances and capacitor voltage/temperature drift not yet measured; SPICE omitted due to missing vendor subcircuit model → `Unverified` in simulation).
- **Decoupling (`U2` VDD to `C3` power pad)**: Measured **2.12 mm pad-center-to-pad-center** (pad edge-to-edge ~1.1 mm, routed copper length ~2.4 mm); ~2 mm guideline is advisory for a low-frequency CMOS 555 — exception documented for human acceptance at CP4, not an electrical failure.
- **Unverified Physical Bench Items (Mandatory Before Sign-Off)**: Perceived LED brightness curve, low-voltage startup boundary, battery protection / charge termination cutoff & connector polarity check, and steady-state thermal rise under worst-case supply.
- **Session Hygiene**: Confirm CLI sessions closed with `--destroy` (`origin:user` untouched) + list `manualAssemblyCheckRequired` parts for JLCPCB/嘉立创 3D SMT preview.
