---
name: easyeda-cli
description: >-
  Drive EasyEDA Pro (overseas: easyeda-pro) and JLCEDA Pro / 嘉立创EDA专业版
  (mainland: lceda-pro) desktop clients via their built-in CLI and MCP server:
  cross-platform client detection, safe session management, async Source API
  schematic/PCB workflows, LCSC/JLCPCB part selection and DFM checks,
  .eprj3 validation, manufacturing export, and offline artifact auditing.
  Trigger on: "easyeda", "easyeda-pro", "lceda", "lceda-pro", "嘉立创EDA",
  "EasyEDA CLI", ".eprj3", ".epro2", ".esch2", ".epcb2", ".epan2",
  "立创商城", "LCSC", "JLCPCB", "Gerber", "画原理图", "画PCB", "命令行驱动EDA".
  Do NOT trigger on generic software CLI tools, non-EDA Source APIs, KiCad,
  Altium, Cadence, or unrelated hardware firmware tasks.
  Always confirm commands, API signatures, and format schemas from the
  installed client's --help and progressive doc queries; never dump a full
  doc namespace into context.
metadata:
  skillVersion: "2.4.0"
  verifiedClientRange: "4.1.70-4.1.128"
---

# EasyEDA Pro / JLCEDA Pro CLI Skill

Drive the **EasyEDA Pro (`easyeda-pro`)** or **JLCEDA Pro / 嘉立创EDA专业版 (`lceda-pro`)** desktop client (`v4.1.70+`, recommended `v4.1.118+`) via its built-in CLI. The browser edition has no CLI; desktop `ONLINE`, `HALF_OFFLINE`, and `OFFLINE` modes all support it.

> **Authoritative Source Rule**: This skill is a workflow and engineering-guardrail guide — **never** a frozen API contract. If anything here differs from the installed client's `--help`, `doc api`, or `doc format`, **the installed client wins**.

## 1. Mandatory Session Start (Run First, Every Session)

Never hardcode install paths or assume `PATH`. Resolve `<skill-dir>` relative to this `SKILL.md` and run the zero-dependency read-only detector:

```bash
# macOS / Linux / Windows Git Bash / WSL
bash "<skill-dir>/scripts/detect-easyeda-cli.sh" --doctor
```
```powershell
# Native Windows PowerShell 5.1+
powershell -NoProfile -ExecutionPolicy Bypass -File "<skill-dir>\scripts\detect-easyeda-cli.ps1" -Doctor
```

Apply detector output before doing anything else:
1. `ok: false` → stop; report `warnings` / `installations` and ask the user to install or repair desktop client `v4.1.70+` (`easyeda.com` or `lceda.cn`). Never download/install it yourself.
2. `ambiguous: true` → both `easyeda-pro` and `lceda-pro` exist. Ask which edition to drive (or re-run with `--edition mainland|international`); never mix editions in one task.
3. `skillLayoutOk: false` → warn the user about nested/misplaced skill folders (e.g. `easyeda-cli/easyeda-cli-skill-main/SKILL.md`).
4. Check `doctor`:
   - `connected: false` → no editor running (ask user to open it, or call `open` if authorized).
   - `versionMatch: false` → ask user to restart/upgrade the editor before acting.
   - Record `distribution`, `executable` (quote it when `onPath: false`), `version`, `minVersionGates`, `doctor.runMode`, and `allowedProjectRoots`.
5. Report detection concisely in one sentence (edition, version, mode, bridge status).

## 2. Non-Negotiable Redlines

1. **Discover Progressively — Never Dump Namespaces or Pipe to Truncators**:
   - Use `<exe> --help`, `<exe> <cmd> --help`, `<exe> --search <en-keyword>`, then `doc api --search <kw>` → `--class-name <Class>` → `--class-name <Class> --method-name <method>` (same for `doc format` and `doc external`).
   - **Never** run bare `doc api` / `doc format` into conversation context (~65k chars each).
   - **Never** pipe CLI stdout directly to early-closing tools (`| head`, `| grep -m1`) — Node/Electron crashes with `EPIPE`. Use `scripts/eda-run.{sh,ps1}` or redirect to a file first.
2. **Validate Every Layer of `ok` + Wait Barriers**:
   - Check top-level `ok`; for `invoke`, validate business logic inside JS and `throw` on failure; for Source methods (`SCH_Source*`) and `SCH_Document.renderRegion`, check the inner `res.ok`; for `format validate`, check **nested `value.ok`**.
   - Source writes are asynchronous: await `waitForPersistReady` before disk reads/closing/Git ops, and `waitForAllDocsConsistent` before netlist/DRC/region queries. Wrap batch PCB edits in `PCB_Document.beginCommandGroup` (capturing `groupId`) / `commitCommandGroup(groupId)` / `rollbackCommandGroup(groupId)` (probe `typeof` at runtime).
3. **Strict Session, Filesystem & Financial Safety**:
   - Never close or abort `origin: "user"` sessions. Always filter `session list` by `status !== "closed"` (tolerant if absent on older builds). Always close CLI-opened sessions with `--destroy` (`eda-run cleanup-cli-sessions`).
   - Never run `stop`, `session abort`, or `mode switch` (persists globally to `config.json`) without explicit user approval.
   - Write files **only** inside `allowedProjectRoots` (`SYS_FileSystem.getProjectsPaths()`). Use canonical forward-slash (`/`) paths — **never** pass `..`, repeated root prefixes, or symlinks escaping allowed roots to `open` (`eda-run.{sh,ps1}` blocks them; run `audit_artifacts.py project-audit` after save to catch duplicate UUIDs, empty shells, or reopen drift). Use `--code-file` for non-trivial `invoke` scripts (Windows ~32 KB cmdline limit). Prefer `saveFileToFileSystem` over Base64-in-JSON for binary exports.
   - **FORBIDDEN without explicit user authorization**: NEVER call any order-placing or silent order-upload API (`placePcbOrder`, `placeSmtComponentsOrder`, `placeComponentsOrder`, `place3DShellOrder`, `getPcbOrderUrl`, `getSmtComponentsOrderUrl`, `getComponentsOrderUrl`, `getLayoutOrderUrl`, `get3DShellOrderUrl` — note `get*OrderUrl` silently bypasses DRC and uploads order data!).
4. **Hardware Engineering & Physical Safety Guardrails**:
   - **Never hallucinate LCSC part numbers (`Cxxxxxx`)** or footprints — always query `LIB_Device` live and verify pinout/polarity via `SCH_SourcePin.getGeometry()` after placement.
   - **Unit Iron Law**: Schematic (`SCH_PAGE`/`SYMBOL`) = **`10 mil`** (`0.254 mm`); PCB (`PCB`/`FOOTPRINT`) = **`mil`** (`0.0254 mm`); Mechanical specs = **`mm`** (`1 mm = 39.3701 mil = 3.93701 sch-units`).
   - **High-Risk Electrical Safety Halt**: Any design involving **AC mains, `>48 V` DC power buses, or Li-Ion/LiPo batteries** MUST pause for explicit human electrical-safety sign-off (creepage/clearance, isolation/slotting, fusing, BMS/thermal protection) — never auto-approve.
   - Confirm user-owned decisions (project name, target directory, BOM/stackup/board outline, export scope) before executing; follow CP1–CP5 checkpoints for scratch designs.

## 3. Task Routing Matrix (Load Only 1–2 References Per Task)

| User Task | Load Reference(s) | Helper Script(s) |
| :--- | :--- | :--- |
| CLI/API debugging, Source barriers, PCB alpha, async jobs, Chinese→English search terms | `references/api-and-runtime.md` | `scripts/eda-run.{sh,ps1}` |
| Part search (LCSC Basic/Extended), schematic capture, wiring, overlap check, ERC/netlist | `references/schematic-and-parts.md` | `scripts/eda-run.{sh,ps1}`, `scripts/audit_artifacts.py` (`netlist`, `component-integrity`) |
| ECO to PCB, JLC stackup/DRC, placement, routing, pour, 4-Gate sign-off, Visual QA, Gerber/Excellon/VIP/BOM/CPL | `references/pcb-and-manufacturing.md` | `scripts/eda-run.{sh,ps1}`, `scripts/audit_artifacts.py` (`bom-cpl`, `pcb-audit`, `gerber`, `via-in-pad`, `manifest`) |
| PCB geometry snapshot, traceable constraints, unified net roles, logical chains, diff pairs, 4L return path, CP3/CP4 scoring & comparison | `references/pcb-evaluation-and-scoring.md` | `scripts/audit_artifacts.py` (`snapshot-check`, `constraints-check`, `trace-audit`, `pcb-score`, `pcb-compare`) |
| Smart layout partitioning, orientation opt, CP4 co-opt, decoupling/sensor/assembly audit, routing strategy, return path, PDN, trace opt & review/diff | `references/layout-and-routing-optimization.md` | `scripts/audit_artifacts.py` (`layout-partition`, `orientation-opt`, `assembly-audit`, `sensor-audit`, `decoupling-audit`, `layout-explore`, `routing-strategy`, `return-path-audit`, `power-pdn-audit`, `trace-optimize`, `pcb-review`) |
| Reusable circuit module templates (555/IMU) & optional SPICE analog transient/sweep verification | `references/design-templates-and-simulation.md` | `scripts/audit_artifacts.py` (`template-check`, `spice-report`), `templates/*.json` |
| `.eprj3` Git/LFS, two-way sync, persistence/reopen audit, `format validate`, snapshots, legacy audit, ECO diff, MCU pinmap | `references/project-git-and-workflow.md` | `scripts/eda-run.{sh,ps1} validate`, `scripts/audit_artifacts.py` (`project-audit`, `diff`, `pinmap`) |
| MCP server setup (`stdio`/`http`), CLI vs MCP choice, extensions (`doc external`), sibling EasyEDA skills | `references/mcp-and-ecosystem.md` | `scripts/detect-easyeda-cli.{sh,ps1}` |
| Step-by-step end-to-end playbooks (R1–R10) | `references/recipes.md` | All scripts above as needed |

## 4. Tooling Overview (Two-Tier Dependency Contract)

- **Tier 0 (Zero Dependencies — Pure Bash / PowerShell 5.1+)**:
  - `scripts/detect-easyeda-cli.{sh,ps1,cmd}` — cross-platform client detection, `--doctor` bridge/mode/roots/layout health check, advisory `minVersionGates`.
  - `scripts/eda-run.{sh,ps1}` — EPIPE-safe `exec` (with canonical open-path & traversal guard), `--code-file` `invoke` (UTF-8 & Win32-quoted on Windows), recursive `.eprj3` `validate` (checks nested `value.ok`), safe `cleanup-cli-sessions`.
- **Tier 1 (Optional Python 3.8+ Stdlib Only — Zero `pip` Packages)**:
  - `scripts/audit_artifacts.py` (+ `scripts/pcb_eval/`, 28 subcommands) — offline deterministic auditing (`netlist`, `bom-cpl`, `pcb-audit`, `component-integrity`, `gerber` w/ Excellon physical-hole dedup, `via-in-pad`, `project-audit`, `diff`, `pinmap`, `manifest`), PCB evaluation (`snapshot-check`, `constraints-check`, `trace-audit`, `pcb-score`, `pcb-compare`), layout/routing/PDN/sensor/decoupling/assembly optimization & review (`layout-partition`, `orientation-opt`, `assembly-audit`, `sensor-audit`, `decoupling-audit`, `layout-explore`, `routing-strategy`, `return-path-audit`, `power-pdn-audit`, `trace-optimize`, `pcb-review`), plus `template-check` & `spice-report`. If Python 3 is unavailable, use the native in-editor fallbacks noted in the references.

## 5. Required Completion Report

Before finishing any task, report concisely (detailed template in `references/project-git-and-workflow.md`):
- Detected edition, executable, client version, `doctor` (`endpoint`, `connected`, `versionMatch`, `runMode`);
- Which API path (Source vs Canvas) and wait barriers / command groups were used;
- Gate verification results (`format validate`, ERC/netlist audit, DRC/ratlines, visual QA, artifact audits);
- Produced files with absolute paths (and SHA256 manifest if manufacturing bundle);
- Session cleanup status (`origin:cli` closed with `--destroy`; `origin:user` untouched) and any residual warnings or manual review items (e.g. SMT rotation preview).
