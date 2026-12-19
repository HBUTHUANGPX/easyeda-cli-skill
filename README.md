# EasyEDA / JLCEDA Pro CLI Skill (`easyeda-cli`)

**English** | [中文](#中文)

An engineering-grade AI Agent Skill for driving **EasyEDA Pro (`easyeda-pro`)** and **JLCEDA Pro / 嘉立创EDA专业版 (`lceda-pro`)** desktop clients via their built-in CLI and MCP server.

Built on top of [`easyeda/easyeda-cli-skill`](https://github.com/easyeda/easyeda-cli-skill) with progressive-disclosure architecture, hardened cross-platform scripts, discovery-first hardware workflows, and offline manufacturing/netlist verification.

### Key Capabilities
- **Thin Always-Loaded Kernel (`SKILL.md` ~100 lines)**: Slashes baseline context overhead by ~81% while loading domain guides on demand from `references/`.
- **Two-Tier Dependency Contract**:
  - **Tier 0 (Zero Dependencies — Pure Bash or Native Windows PowerShell 5.1+)**: `detect-easyeda-cli.{sh,ps1,cmd}` and `eda-run.{sh,ps1}` (EPIPE-safe execution with canonical open-path & traversal guard, UTF-8 Win32-safe `--code-file` invoke, recursive `format validate`, safe CLI-session cleanup).
  - **Tier 1 (Optional Python 3.8+ Stdlib Only — Zero `pip` Installs)**: `scripts/audit_artifacts.py` (+ `scripts/pcb_eval/`, 28 subcommands) for offline `netlist` (native `pinInfoMap` + `pins` + Protel2), strict `bom-cpl` (UTF-16LE TSV & UTF-8 CSV + optional `--pcb-ref`), `pcb-audit`, `component-integrity`, `gerber` (with Excellon physical-hole dedup), `via-in-pad` (DRC-independent SMT VIP), `project-audit` (`.eprj3` post-save tree & cross-session reopen check), `.eprj3` semantic `diff`, MCU `pinmap`, SHA256 `manifest`, objective PCB evaluation (`snapshot-check`, `constraints-check`, `trace-audit`, `pcb-score`, `pcb-compare`), smart layout & routing optimization (`layout-partition`, `orientation-opt`, `assembly-audit`, `sensor-audit`, `decoupling-audit`, `layout-explore`, `routing-strategy`, `return-path-audit`, `power-pdn-audit`, `trace-optimize`), and review/templates/SPICE (`pcb-review`, `template-check`, `spice-report`).
- **Discovery-First Hardware Guardrails**: Strictly queries the installed client's `--help` and `doc api` / `doc format`, enforces Source API barriers & PCB command groups, prevents fabricated LCSC parts, blocks silent order-upload APIs (`place*Order` / `get*OrderUrl`), and enforces 4-Gate manufacturing sign-off.

---

## English

### Requirements

| Component | Requirement |
| :--- | :--- |
| Desktop client | EasyEDA Pro (`easyeda.com`) or JLCEDA Pro (`lceda.cn`) **v4.1.70+** (`v4.1.118+` recommended for full Source APIs & wait barriers). Browser edition has no CLI. |
| Core scripts (Tier 0) | Bash (macOS/Linux/Git Bash/WSL) **or** Windows PowerShell 5.1+ |
| Offline auditor (Tier 1, optional) | Python 3.8+ (standard library only; no packages needed) |

### Installation (Multi-Agent Compatible)

Place this folder directly as `easyeda-cli` (ensuring `SKILL.md` sits directly inside `easyeda-cli/SKILL.md`, NOT nested under an extra folder):

| Tool | Recommended Path |
| :--- | :--- |
| Universal / Antigravity / Codex / OpenCode | `~/.agents/skills/easyeda-cli` |
| Claude Code (macOS / Linux) | `~/.claude/skills/easyeda-cli` (or symlink `-> ../../.agents/skills/easyeda-cli`) |
| Claude Code (Windows) | `%USERPROFILE%\.claude\skills\easyeda-cli` |
| Project-local repo skill | `<repo>/.agents/skills/easyeda-cli` |

### Verify Installation

```bash
# macOS / Linux / Git Bash / WSL
bash ~/.agents/skills/easyeda-cli/scripts/detect-easyeda-cli.sh --text --doctor
```

```powershell
# Native Windows PowerShell
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.claude\skills\easyeda-cli\scripts\detect-easyeda-cli.ps1" -Text -Doctor
```

### Repository Layout

| Path | Role |
| :--- | :--- |
| `SKILL.md` | Thin always-loaded routing kernel & hard redlines |
| `scripts/detect-easyeda-cli.{sh,ps1,cmd}` | Hardened zero-dep cross-platform client & health detector |
| `scripts/eda-run.{sh,ps1}` | Zero-dep EPIPE-safe CLI wrapper (`exec`, `invoke`, `validate`, `cleanup-cli-sessions`) |
| `scripts/audit_artifacts.py` | Optional stdlib-only Python offline auditor, PCB evaluator, layout/routing optimizer, review & template/SPICE CLI (28 subcommands) |
| `scripts/pcb_eval/` | Stdlib-only PCB evaluation & optimization package (`snapshot`, `constraints`, `net_roles`, `signal_chains`, `diff_pairs`, `trace_graph`, `scoring`, `routing_strategy`, `return_path`, `power_pdn`, `trace_optimizer`, `layout_partition`, `orientation_opt`, `decoupling`, `sensor_layout`, `via_in_pad`, `mechanical_assembly`, `layout_candidates`, `review_report`, `project_persistence`, `excellon_audit`, `templates`, `spice_sim`) |
| `templates/` | Publicly redistributable reusable circuit module templates (`ne555_led_driver.json`, `imu_decoupling_module.json`) |
| `references/api-and-runtime.md` | Source APIs, wait barriers, PCB command groups, error recovery, ZH→EN glossary |
| `references/schematic-and-parts.md` | LCSC Basic/Extended live search, `10 mil` grid, `getGeometry()`, overlap/ERC/netlist loop |
| `references/pcb-and-manufacturing.md` | Units, JLC 2/4/6L stackups, Buck/Boost hot loops, `PCB_Drc`, routing/pour, 4-Gate sign-off, Visual QA, SMT/DFM safety |
| `references/pcb-evaluation-and-scoring.md` | `pcb-geometry-snapshot/1.0`, `pcb-constraints/1.0`, copper trace-graph detour audit, CP3/CP4 scoring & benchmark regression |
| `references/layout-and-routing-optimization.md` | Functional partitioning, orientation opt, assembly/robot-board audit, candidate explorer, routing strategy, return path, PDN, guarded trace opt & PCB review/diff |
| `references/design-templates-and-simulation.md` | Reusable circuit templates (`#22`) & optional SPICE transient/sweep reporting (`#23`) |
| `references/project-git-and-workflow.md` | `.eprj3` two-way sync, Git/LFS, snapshots, CP1–CP5 human gates, legacy audit, delivery report |
| `references/mcp-and-ecosystem.md` | MCP `stdio`/`http` config templates, CLI vs MCP guide, EasyEDA sibling skills & extensions |
| `references/recipes.md` | 10 discovery-first end-to-end engineering playbooks (R1–R10) |
| `tests/` | Offline unit & benchmark tests (`test_detect.sh`, `test_detect.ps1`, `test_audit_artifacts.py`, `test_runtime_patterns.py`, `test_pcb_*.py`, `test_trace_graph.py`, `test_wave_*.py`, `test_phase3_*.py`, `fixtures/`, `check_skill_integrity.py`) |

---

## 中文

### 简介

面向 Claude Code、Antigravity、Codex、Cursor、OpenCode、QwenCode 等支持 `SKILL.md` 的 AI Agent 的**嘉立创EDA专业版（`lceda-pro`）/ EasyEDA Pro（`easyeda-pro`）桌面客户端 CLI 增强技能包**。

- **双层依赖契约**：
  - **Tier 0 零依赖核心**（纯 Bash / Windows PowerShell 5.1+）：跨平台客户端探测、健康检查、`EPIPE` 防护与工程路径规范化防穿越执行器、`--code-file` 安全调用、递归 `format validate` 与孤儿 CLI 会话清理。
  - **Tier 1 可选离线审计器**（仅 Python 3.8+ 标准库，零 `pip` 依赖）：`scripts/audit_artifacts.py` 与 `scripts/pcb_eval/`（共 28 个子命令）提供网表语义审查、严格 BOM/CPL 双语交叉校验、`pcb-audit`、`component-integrity`、Gerber/Excellon 物理钻孔去重预检（`gerber`）、独立于 DRC 的 SMT 盘中孔检查（`via-in-pad`）、`.eprj3` 落盘树与跨会话重开一致性审计（`project-audit`）、`.eprj3` 语义 Diff、MCU 引脚导出、SHA256 发布清单，面向 CP3/CP4 的板级几何快照核验（`snapshot-check`）、可追溯约束检查（`constraints-check`）、统一网络角色/串阻逻辑链路/差分主干与支线/4 层参考面一致性与真实铜路径分析（`trace-audit`）、防饱和与门控区分式评分对比（`pcb-score` / `pcb-compare`），以及智能布局布线、多电源脚去耦配对、IMU/磁力计传感器布局与工程评审套件（`layout-partition`、`orientation-opt`、`assembly-audit`、`sensor-audit`、`decoupling-audit`、`layout-explore`、`routing-strategy`、`return-path-audit`、`power-pdn-audit`、`trace-optimize`、`pcb-review`、`template-check`、`spice-report`）。
- **渐进式加载与硬件安全护栏**：`SKILL.md` 瘦身至 ~100 行核心路由，按任务按需读取 `references/`；严格遵循“以本机 `--help`/`doc` 为准”，禁止编造立创料号、禁止未经确认调用 `place*Order` / `get*OrderUrl` 下单接口，强制 AC 市电 / `>48V` / 锂电池人工安规停机与四级放行门禁。

### 快速验证

```bash
bash ~/.agents/skills/easyeda-cli/scripts/detect-easyeda-cli.sh --text --doctor
```

### 运行离线自测

```bash
bash ~/.agents/skills/easyeda-cli/tests/test_detect.sh
python3 -m unittest discover -s ~/.agents/skills/easyeda-cli/tests -p "test_*.py" -v
python3 ~/.agents/skills/easyeda-cli/tests/check_skill_integrity.py
```

### License

[Apache-2.0](LICENSE)
