# MCP Server Mode, CLI vs MCP Selection & Official Ecosystem Routing

> Always verify current MCP flags with `"<executable>" --mcp --help`.

## 1. Running EasyEDA Pro as an MCP Server

### Local `stdio` Mode (Recommended for Local Agents)
Use the **absolute `executable`** returned by `detect-easyeda-cli.{sh,ps1}` (especially on macOS where aliases do not apply to non-interactive subprocesses):

**Claude Code / Cursor / Antigravity JSON (`mcpServers`)**:
```json
{
  "mcpServers": {
    "easyeda-pro": {
      "command": "/Applications/嘉立创EDA(专业版).app/Contents/MacOS/LCEDA-Pro",
      "args": ["--mcp", "stdio"]
    }
  }
}
```
*(Windows international example: `"C:/Program Files/easyeda-pro/easyeda-pro.exe"`; Linux example: `"/opt/lceda-pro/lceda-pro"`.)*

**Codex CLI (`~/.codex/config.toml`)**:
```toml
[mcp_servers.easyeda_pro]
command = "/Applications/嘉立创EDA(专业版).app/Contents/MacOS/LCEDA-Pro"
args = ["--mcp", "stdio"]
```

### Stateless `http` Mode (Remote / Browser Agents)
```bash
"<executable>" --mcp http --host 127.0.0.1 --port 3030 --token "<STRONG_RANDOM_TOKEN>"
```
- **Security Rules**:
  - Bind `--host 127.0.0.1` by default (never expose `0.0.0.0` to untrusted LAN/internet).
  - Always set a strong `--token` Bearer secret and restrict `--cors` to exact allowed origins when used from browsers.
  - Never commit or print `--token` values into logs, repos, or delivery reports.
  - Note: Over MCP, `--args` rejects arrays (`VALIDATION_ERROR`); always pass a JSON object `{...}`.

## 2. Shell CLI (`eda-run`) vs MCP Mode Decision Table

| Factor | Shell CLI (`eda-run.{sh,ps1}` + `--code-file`) | Built-in MCP Server (`--mcp stdio/http`) |
| :--- | :--- | :--- |
| Large batch JS (`invoke` > 2 KB, loops, 50+ parts) | **Best** — single round-trip via `--code-file`, low token cost, immune to cmdline length | Higher tool-call overhead for multi-step loops |
| Quick interactive exploration (`doctor`, `session list`, small `doc` lookups) | Fast and scriptable | **Very convenient** — typed tool schemas, zero shell-quoting friction |
| Offline artifact auditing (`audit_artifacts.py`, `format validate` batch) | **Required** (local filesystem & shell scripts) | Needs shell tool alongside MCP |
| Automated CI / scripted batch runs | **Best** — explicit timeouts, exit codes, EPIPE buffering | Interactive-oriented |

**Best practice**: Combine both — use MCP for quick inspection if configured, and Shell CLI (`eda-run.sh`/`eda-run.ps1`) for heavy `--code-file` batches, recursive `format validate`, and offline `audit_artifacts.py` gates.

## 3. Discovering Installed Editor Extensions (`functions` & `doc external`)

Third-party and official EasyEDA Pro extensions inject runtime commands under the `external` namespace. Discover them progressively inside an active session:

```bash
bash "<skill-dir>/scripts/eda-run.sh" exec functions --session "<id>"
bash "<skill-dir>/scripts/eda-run.sh" exec doc external --session "<id>"                         # list extension groups (small)
bash "<skill-dir>/scripts/eda-run.sh" exec doc external --session "<id>" --class-name "<group>"  # interfaces in one group
bash "<skill-dir>/scripts/eda-run.sh" exec doc external --session "<id>" --class-name "<group>" --method-name "<m>"
```
- Always check whether the target extension is installed before invoking it; if missing, degrade gracefully to native `eda.*` APIs or inform the user which extension to install.

## 4. Official EasyEDA Ecosystem Routing Table

Do not reinvent capabilities that already belong to sibling official skills or extensions — route cleanly:

| Domain / Need | Official Repo / Skill / Extension | When to Route vs Handle Here |
| :--- | :--- | :--- |
| In-editor JS extension dev & WebSocket bridge | `easyeda/easyeda-api-skill` / `easyeda-api-sdk` | Route when authoring `.eext` extensions or using WS bridge without desktop CLI |
| Offline `.eprj3` generation (no desktop client) | `easyeda/easyeda-eprj3-skill` | Route for pure offline scaffolding; validate & export here via CLI (`hybrid workflow`) |
| Low-level `.esch2` / `.epcb2` / `.epan2` V3 format generation | `easyeda/easyeda-format-skill` | Route for bulk synthetic record generation (e.g. 256-LED arrays), then run `eda-run validate` here |
| Deep electrical schematic review | `easyeda/easyeda-schematic-review-skill` | Pair with our Gate-2 netlist audit for multi-page/complex electrical reviews |
| Enhanced schematic automation helpers | `easyeda/easyeda-enhanced-schematic-skill` | Optional companion when using API/bridge workflows |
| Headless external PCB autorouting (Freerouting) | `easyeda/easyeda-pcb-router` / `eext-freerouting-intergration` | Export DSN via `PCB_ManufactureData.getDsnFile` → route → import via `PCB_Document.importAutoRouteSesFile` |
| Automatic equal-length trace tuning | `easyeda/eext-quick-equal-length` | Discover via `functions` / `doc external` for high-speed bus skew matching |
| SPICE circuit simulation (NGspice) | `easyeda/eext-simulation-with-ngspice` / `easyeda-simulation-engine` | CLI has no direct SPICE command; export via `SCH_ManufactureData.getSimulationNetlistFile` and run NGspice / extension |
| Power integrity, DC drop, thermal & PDN | `easyeda/eext-kipi-power-integrity` | Export board or invoke via extension when PI/thermal analysis is required |
| Interactive HTML BOM (hand soldering) | Native `PCB_ManufactureData.getInteractiveBomFile` or `eext-interactive-html-bom` | Try built-in `getInteractiveBomFile` first; fall back to extension |
| AI symbol/footprint/3D model from datasheet PDF | `easyeda/eext-ai-library-builder` / `eext-device-model-generator` | Route when a custom part is absent from LCSC and needs a verified 3D model |
| 3D PCB enclosure & Fusion 360 MCAD sync | `easyeda/eext-pcb-enclosure-generator` / `eext-mcad-integration-with-fusion360` | Export STEP via `PCB_ManufactureData.get3DFile` (aligned origin) or sync via extension |
