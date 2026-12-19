# Reusable Circuit Templates & Optional SPICE Analog Verification

> **Scope**: Issues `#22` (Circuit Templates) and `#23` (Optional SPICE Simulation). Both load strictly on demand so `SKILL.md` stays lean. Default offline PCB auditing requires **zero** external SPICE simulator installation.

---

## 1. Reusable Circuit Module Templates (`template-check`, `#22`)

Publicly redistributable reference blocks live in `templates/` (using generic role IDs — never project-specific designators like `U1`/`R3`):
- `templates/ne555_led_driver.json` — NE555 astable timing & NPN LED driver block (TI SLFS022I Rev I, p. 18).
- `templates/imu_decoupling_module.json` — 6-axis MEMS IMU & local decoupling block (TDK DS-000347 Rev 1.7, p. 23, REP-103 FLU axis convention).

### Non-Negotiable Template Guardrails
1. **Honest Evidence Ledger**: Every template separately records `datasheetReference`, `ruleCheck`, `simulation`, `hardwareBenchVerified`, and `unverifiedItems`. Marking `hardwareBenchVerified: true` without a physical `hardwareBenchRecord` (`boardRevision`, `testDate`, `labReport`) fails validation immediately.
2. **Mandatory Live Library Verification**: Templates never auto-approve part substitutions. Before schematic import, re-query `LIB_Device` live to confirm exact symbol/footprint pinout (`--live-library-verified`).
3. **Isolated Local Net Namespaces**: Instantiating a template twice (`ch1`, `ch2`) prefixes all internal local nets (`ch1_TRIG_THR`, `ch2_TRIG_THR`) so instances never short together.
4. **Automatic Review Triggers**: Swapping to a same-name device with a **different package/footprint**, substituting an unverified MPN, or rotating an **IMU axis convention** triggers explicit `reviewRequired: true` blockers.
5. **Fallback**: If no template matches the user's circuit, follow the standard live library search flow in `references/schematic-and-parts.md`.

### CLI Commands
```bash
# Validate template schema & evidence honesty
python3 "<skill-dir>/scripts/audit_artifacts.py" template-check "<skill-dir>/templates/ne555_led_driver.json" --text

# Instantiate with isolated local net namespace & check review triggers
python3 "<skill-dir>/scripts/audit_artifacts.py" template-check "<skill-dir>/templates/imu_decoupling_module.json" \
  --instantiate imu1 --ports "<tmp/imu_ports.json>" --package "LGA-16_3.0x4.5mm_P0.5mm" --imu-rot 90 --text
```

---

## 2. Optional SPICE Operating-Point, Transient & Parameter-Sweep Report (`spice-report`, `#23`)

Connects CP5's `Unverified` functional checks to optional analog simulation evidence (Phase 1 targets low-voltage 555 oscillators and LED drivers; does **not** assume trusted battery, charging, or thermal models).

### Non-Negotiable Simulation Honesty Rules
1. **Explicit Provenance**: Every simulation spec declares `nodeMap`, `modelPinOrder`, `supplyRangeV`, and `models[]` (`name`, `source`, `version`, `kind: "behavioral" | "transistor"`, `limitations`). Behavioral models verify only explicitly modeled behavior.
2. **Distinct Failure/Missing States**: Separately reports:
   - `SIMULATOR_MISSING` (e.g. `ngspice` unavailable & no waveform data supplied),
   - `MODEL_MISSING`,
   - `NODE_MAPPING_MISSING`,
   - `CONVERGENCE_FAILURE`,
   - `NO_OSCILLATION`,
   - `NOT_REACHED_STEADY_STATE`.
3. **Zero Analytical Substitution**: Never substitutes textbook closed-form equations (e.g. $1.44/((R_A+2R_B)C)$) into simulation results (`analyticalFormulaSubstituted: false`).
4. **Startup vs Steady-State & Physical Safety**: Separately reports startup time, steady-state period/frequency/duty cycle, and steady-state LED current range (`mA`) without asserting subjective LED brightness from current alone. Simulation **never replaces** human electrical-safety review or physical charging/thermal bench testing.

### CLI Command
```bash
python3 "<skill-dir>/scripts/audit_artifacts.py" spice-report "<tmp/sim_555_sweep.json>" --text
# Optional live execution if ngspice is installed on host:
python3 "<skill-dir>/scripts/audit_artifacts.py" spice-report "<tmp/sim_555_netlist.json>" --live-ngspice --text
```
