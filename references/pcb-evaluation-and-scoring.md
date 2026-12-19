# PCB Geometry Snapshot, Traceable Constraints, Trace Analysis & Objective Scoring

> **Scope**: Read-only offline evaluation foundation (Milestone 1: Issues `#8`, `#9`, `#10`, `#11`, `#21`) for comparing CP3 candidate placements and CP4 routed boards deterministically before any autonomous layout/routing edits. Always confirm live client method signatures via `doc api --class-name <Class>` before extracting snapshots.

---

## 1. Board-Level PCB Geometry Snapshot (`pcb-geometry-snapshot/1.0`)

`scripts/pcb_eval/snapshot.py` extends legacy `pcb_baseline` into a replayable, unit-normalized (`mm`) snapshot shared across placement, routing, and scoring analyzers without breaking v2.1.0 `pcb-audit` or `bom-cpl --pcb-ref`.

### Live Paginated Extraction Discipline (Verify via `doc api`)
Probe live classes on the installed client first (`v4.1.128` verified classes — tracks are **`PCB_PrimitiveLine`**, not `PCB_PrimitiveTrack`):
- `PCB_Document`: `getCanvasOrigin()`, `getRatlines()`
- `PCB_Layer`: `getAllLayers()`, `getStackup()`
- `PCB_PrimitiveComponent`: `getAllPrimitiveId()`, `get(ids)`, `getAllPinsByPrimitiveId(id)`
- `PCB_PrimitivePad`: `getAllPrimitiveId()`, `get(ids)`
- `PCB_PrimitiveLine` (tracks), `PCB_PrimitiveArc` (arcs), `PCB_PrimitiveVia` (vias), `PCB_PrimitivePolyline` (outline/slots/keepouts)
- `PCB_PrimitivePour` (`getAllPrimitiveId()`, `get(ids)`, `rebuildAllCopperRegions()`), `PCB_PrimitiveRegion` (actual filled copper geometry)
- `PCB_Drc`: `checkDetailed(...)` / `getDrcResult()`

**Mandatory extraction rules**:
1. Record `source` (`clientVersion`, `edition`, `exportedAt`), `unit` (`mm` | `mil` | `in` | `inch`), `origin` (`{x, y}` or `{offsetX, offsetY}`), `rotationConvention` (`ccw_deg` | `cw_deg`), `bottomMirrorConvention` (`none` | `mirror_180` | `negate`), and `centerMode`.
2. Paginate IDs in chunks (`getAllPrimitiveId()` → chunked `get(slice)`) and record `extraction.expectedCounts` (plus `extractedLayers` / `missingLayers`).
3. **Never masquerade unextracted objects as `[]`**: omit unextracted sections or list them in `extraction.missing` (or `extraction.missingLayers`). `snapshot-check` flags pagination count mismatches and omitted copper layers as hard failures.
4. **Separate `pourBoundaries` from `filledCopper`**: `pourBoundaries[].state` (`rebuilt` | `stale` | `unfilled` | `unknown`) tracks pour validity; only `filledCopper` polygons with rebuilt pours authorize return-path and copper-fill audits.
5. **Deterministic `contentDigest`**: SHA-256 of canonical millimeter geometry sorted order-independently (including undirected segment endpoints and multi-pad same-number disambiguation), excluding volatile timestamps.

### CLI Validation Command
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" snapshot-check "<tmp/pcb_snapshot.json>" --text
python3 "<skill-dir>/scripts/audit_artifacts.py" snapshot-check "<tmp/pcb_snapshot.json>" --strict --emit-normalized "<tmp/pcb_snapshot_mm.json>"
```
Legacy `pcb_baseline` JSON files remain fully valid for `pcb-audit` and `bom-cpl --pcb-ref`; newly added geometry analyses (`traceAudit`, `keepoutAudit`, `copperFillAudit`, `verticalViaLength`) simply report `unverified` (`false` in `completeness.supportsAnalysis`).

---

## 2. Traceable Layout & Routing Constraints (`pcb-constraints/1.0`)

Before CP3 placement, separate mechanical locks, fab limits, IC datasheet rules, and engineering guidelines into a reviewable JSON file (`scripts/pcb_eval/constraints.py`).

### Precedence & Conflict Policy
1. `user_mechanical_lock` (highest) → 2. `manufacturing_limit` → 3. `datasheet_requirement` → 4. `engineering_guideline`.
- Every constraint requires: `id`, `target` (`component` | `net` | `net_pair` | `pad_pair` | `loop` | `board` | `region`), `applicability` (`active`, `when`, and `notApplicableReason` when inactive), `unit`, `measurementMethod`, `bounds`, `category`, `severity` (`hard` | `advisory`), `source` (`origin`, `title`, plus `url`/`document`/`page` for datasheets), `confirmationStatus` (`confirmed` | `unverified` | `pending_review` | `waived`), and `exceptionRationale` (mandatory when `waived`).
- **No silent override**: Conflicting bounds across sources are surfaced explicitly in `pendingConflicts` (`PENDING_HUMAN_DECISION`); disjoint bounds or contradictory `locked_position` specs fail validation.
- **Unverified auto-extract gate**: Any constraint with `source.origin == "auto_extracted"` and `confirmationStatus != "confirmed"` is **blocked** from `severity == "hard"`.
- **Separate decoupling measurement methods**: Model `pad_center_to_center`, `pad_edge_to_edge`, and `routed_copper_path` as distinct constraints rather than conflating them into one ambiguous number.
- **Configuration applicability**: See reference fixtures `tests/fixtures/constraints_usb_power_only.json` (marks USB D+/D− `active: false` with reason) vs `tests/fixtures/constraints_usb_data.json` (activates 90 Ω differential & length-matching constraints).

### CLI Validation Command
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" constraints-check "<constraints.json>" \
  --snapshot "<tmp/pcb_snapshot.json>" --netlist "<tmp/netlist.json>" --text
```

---

## 3. Layer-Aware Copper Graph & Detour Analysis (`trace-audit`)

`scripts/pcb_eval/trace_graph.py` builds a per-layer copper graph to separate net total copper length, endpoint-to-endpoint shortest routed path, and legitimately exempted detours:
- **Strict per-layer isolation**: Different-layer track crossings in XY projection **never** connect without a matching via (`layers` covering both layers) or multi-layer THT pad. Cross-layer crossings without a via are reported explicitly (`CROSS_LAYER_CROSSING_NO_VIA`).
- **Same-layer T-junction & arc splitting**: Splits track segments and arcs at same-layer/same-net intersections, T-junction endpoints, pads, and vias, and deduplicates overlapping sub-segments so **shared power trunks are counted exactly once** in `totalPlanarCopperMm`.
- **Stackup-gated vertical via length**: `verticalViaMm` is computed **only** when `completeness.supportsAnalysis.verticalViaLength` is `true` and is **never** mixed into planar copper measurements.
- **Explicit non-standard statuses**:
  - `ZERO_STRAIGHT_DISTANCE` — coincident endpoints (`straightLineMm == 0`); `detourRatio = null`.
  - `OPEN_NET` — disconnected pads (exact net, endpoints, layer, and coordinates reported).
  - `PLANE_CONNECTED_NO_EXACT_PATH` — pads connected through `filledCopper` polygons without a deterministic single-track path.
- **Detour screening exemptions**: Detour ratio is a screening metric, not an automatic fail; `shared_power_trunk` (e.g., 555 benchmark `JP1 → U2.4 RESET` sharing the `VCC` trunk), `slot_or_keepout_detour`, and `intentional_length_matching` are tagged explicitly so valid layouts are not false-flagged.
- **Return-path continuity**: Detects board cutout crossings (`TRACK_CROSSES_BOARD_SLOT`) and reference GND plane splits (`GROUND_SPLIT_CROSSING`) when rebuilt `filledCopper` is verified.

### CLI Command
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" trace-audit "<tmp/pcb_snapshot.json>" \
  --pairs JP1.1:U2.4 --constraints "<constraints.json>" --detour-threshold 1.8 --text
```

---

## 4. Explainable CP3/CP4 Quality Scoring & Anti-Gaming Comparison

`scripts/pcb_eval/scoring.py` evaluates candidate designs for **same-condition comparison only** (never a substitute for human electrical/mechanical sign-off).

### Hard Gates vs Soft Quality Score
- **Hard gates** (`pass` | `fail` | `unknown` | `not_applicable`):
  - CP3 evaluates `snapshot_integrity`, `constraints_valid`, `locked_parts_intact`, `keepout_and_outline_clear` (honoring legal `allowOverhangMm`), and applicable placement `datasheet_constraints`. CP4 routing gates (`no_drc_errors`, `no_unrouted_nets`) are marked `not_applicable` with explicit reason.
  - CP4 additionally enforces `no_drc_errors` (requires explicit DRC evidence; missing DRC = `unknown`) and `no_unrouted_nets` (0 open nets in copper graph and 0 DRC ratlines).
  - Hard failures **cannot** be offset by soft scores. Any required `unknown` gate sets `autoSelectEligible = false`.
- **Soft metrics & fixed applicable weight `W`**:
  - Default category weights (configurable via `--weights`): `placement: 20`, `critical_paths: 25`, `return_path: 20`, `general_routing: 15`, `mechanical_assembly: 15`, `silkscreen: 5` (`W = 100`). Single-penalty deduplication prevents double-counting one violation across categories.
  - Formulas:
    - `coveragePct = verifiedWeight / W * 100`
    - `conservativeScore = earnedPoints / W * 100` *(unverified items earn 0 and are NEVER auto-dropped)*
    - `verifiedScore = earnedPoints / verifiedWeight * 100`
    - Example: `W = 100`, `verifiedWeight = 80`, `earnedPoints = 72` → `coveragePct = 80%`, `conservativeScore = 72.0`, `verifiedScore = 90.0`.
    - If `W == 0` or `verifiedWeight == 0`: `publishable = false`, scores are `null`.
- **Anti-gaming comparison (`pcb-compare`)**:
  - Requires identical `(designId, stage, ruleVersion, weightProfile, weights, metricSchema, hardGateSchema)`.
  - Verifies `comparableEvidenceSet`: dropping a low-scoring metric, omitting a copper layer, or disconnecting a long detoured wire **can never improve rank** or win `autoWinner`. Exact ties set `isTie = true` and `autoWinner = null`.

### CLI Commands
```bash
# Score a CP4 routed board candidate
python3 "<skill-dir>/scripts/audit_artifacts.py" pcb-score \
  --snapshot "<tmp/pcb_snapshot_a.json>" --constraints "<constraints.json>" \
  --stage CP4 --candidate-id cand_a --out "<tmp/score_a.json>" --text

# Compare 2+ candidates under strict comparability gates
python3 "<skill-dir>/scripts/audit_artifacts.py" pcb-compare \
  "<tmp/score_a.json>" "<tmp/score_b.json>" --text
```

---

## 5. Offline Benchmark & Regression Suite (Issue `#21`)

Run the deterministic stdlib-only offline regression suite (includes the regenerable sanitized **555 breathing-LED** 20-component / 64-pad / 14-net benchmark, isolated geometry tests, 6 paired fault injections, and 4 legal counterexamples):

```bash
python3 -m unittest discover -s "<skill-dir>/tests" -p "test_*.py" -v
```

For optional live-client reopen verification (not required for offline CI):
1. Open a disposable scratch copy of a `.eprj3` project in a CLI session (never touch `origin: "user"` tabs).
2. Extract a fresh `pcb-geometry-snapshot/1.0` via paginated `PCB_Primitive*` queries.
3. Run `snapshot-check --strict`, `trace-audit`, and `pcb-score`, then close the CLI session with `--destroy` (`eda-run cleanup-cli-sessions`).
4. Keep synthetic benchmark fixtures clearly labeled `synthetic` and separate from physically validated reference hardware designs.
