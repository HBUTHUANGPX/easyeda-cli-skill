# EasyEDA / JLCEDA Pro CLI Skill (`easyeda-cli`)

**English** | [中文](#中文)

An engineering-grade AI Agent Skill for driving **EasyEDA Pro (`easyeda-pro`)** and **JLCEDA Pro / 嘉立创EDA专业版 (`lceda-pro`)** desktop clients via their built-in CLI and MCP server.

Built on top of [`easyeda/easyeda-cli-skill`](https://github.com/easyeda/easyeda-cli-skill) with progressive-disclosure architecture, hardened cross-platform scripts, discovery-first hardware workflows, and offline manufacturing/netlist verification.

### Key Capabilities
- **Thin Always-Loaded Kernel (`SKILL.md` ~100 lines)**: Slashes baseline context overhead by ~81% while loading domain guides on demand from `references/`.
- **Two-Tier Dependency Contract**:
  - **Tier 0 (Zero Dependencies — Pure Bash or Native Windows PowerShell 5.1+)**: `detect-easyeda-cli.{sh,ps1,cmd}` and `eda-run.{sh,ps1}` (EPIPE-safe execution, UTF-8 Win32-safe `--code-file` invoke, recursive `format validate`, safe CLI-session cleanup).
  - **Tier 1 (Optional Python 3.8+ Stdlib Only — Zero `pip` Installs)**: `scripts/audit_artifacts.py` for offline `netlist` (native `pinInfoMap` + `pins` + Protel2), strict `bom-cpl` (UTF-16LE TSV & UTF-8 CSV + optional `--pcb-ref`), `pcb-audit` (pad-net & orientation baseline parity), `component-integrity` (Source update association guard), `gerber` (MM/INCH auto-parse), `.eprj3` semantic `diff`, MCU `pinmap` (`board_pins.h`), and SHA256 `manifest` generation.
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
| `scripts/audit_artifacts.py` | Optional stdlib-only Python offline auditor (`netlist`, `bom-cpl`, `pcb-audit`, `component-integrity`, `gerber`, `diff`, `pinmap`, `manifest`) |
| `references/api-and-runtime.md` | Source APIs, wait barriers, PCB command groups, error recovery, ZH→EN glossary |
| `references/schematic-and-parts.md` | LCSC Basic/Extended live search, `10 mil` grid, `getGeometry()`, overlap/ERC/netlist loop |
| `references/pcb-and-manufacturing.md` | Units, JLC 2/4/6L stackups, `PCB_Drc`, routing/pour, 4-Gate sign-off, Visual QA, SMT/DFM safety |
| `references/project-git-and-workflow.md` | `.eprj3` two-way sync, Git/LFS, snapshots, CP1–CP5 human gates, legacy audit, delivery report |
| `references/mcp-and-ecosystem.md` | MCP `stdio`/`http` config templates, CLI vs MCP guide, EasyEDA sibling skills & extensions |
| `references/recipes.md` | 8 discovery-first end-to-end engineering playbooks (R1–R8) |
| `tests/` | Offline unit tests (`test_detect.sh`, `test_detect.ps1`, `test_audit_artifacts.py`, `test_runtime_patterns.py`, `check_skill_integrity.py`) |

---

## 中文

### 简介

面向 Claude Code、Antigravity、Codex、Cursor、OpenCode、QwenCode 等支持 `SKILL.md` 的 AI Agent 的**嘉立创EDA专业版（`lceda-pro`）/ EasyEDA Pro（`easyeda-pro`）桌面客户端 CLI 增强技能包**。

- **双层依赖契约**：
  - **Tier 0 零依赖核心**（纯 Bash / Windows PowerShell 5.1+）：跨平台客户端探测、健康检查、`EPIPE` 防护执行器、`--code-file` 安全调用、递归 `format validate` 与孤儿 CLI 会话清理。
  - **Tier 1 可选离线审计器**（仅 Python 3.8+ 标准库，零 `pip` 依赖）：`scripts/audit_artifacts.py` 提供网表语义审查（原生兼容 `pinInfoMap`/`pins`/Protel2）、严格 BOM/CPL 双语交叉校验（原生兼容 UTF-16LE TAB 导出 + 可选 `--pcb-ref` 方向校验）、`pcb-audit`（原理图↔PCB 焊盘网络与贴装基准核对）、`component-integrity`（Source 器件更新关联完整性防丢）、Gerber 层与尺寸预检、`.eprj3` 语义 Diff、MCU 固件引脚头文件（`board_pins.h`）导出与 SHA256 发布清单生成。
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
