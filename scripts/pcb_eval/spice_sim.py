"""
Issue #23: Optional SPICE operating-point, transient, and parameter-sweep
verification report for low-voltage analog circuits (Phase 1: 555 oscillator
and LED driver).

Hard guarantees:
- Zero required external software for offline auditing (`ngspice` is strictly
  optional and auto-detected only when live execution is requested).
- Explicitly tracks `nodeMap`, `modelPinOrder`, `supplyRangeV`, and `modelProvenance`
  (source, version, kind='behavioral'|'transistor', and modeling limitations).
- Separately classifies `SIMULATOR_MISSING`, `MODEL_MISSING`,
  `NODE_MAPPING_MISSING`, and `CONVERGENCE_FAILURE`.
- STRICTLY FORBIDS substituting analytical textbook formulas into simulation
  results (`analyticalFormulaSubstituted: false`).
- Separates startup transient from steady-state oscillation, detects
  `NO_OSCILLATION` and `NOT_REACHED_STEADY_STATE`, reports raw waveform &
  LED current range (`mA`) without ever asserting subjective brightness, and
  explicitly flags human electrical safety & physical thermal/bench sign-off.
"""

from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SPICE_SCHEMA_VERSION = "pcb-spice-report/1.0"
VALID_MODEL_KINDS = {"behavioral", "transistor", "macro"}


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _req_finite(val: Any, label: str, *, positive: bool = False) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    if positive and f <= 0:
        raise ValueError(f"{label} must be > 0 (got {val!r})")
    return f


def _analyze_transient_waveform(
    time_s: Sequence[float],
    v_out: Sequence[float],
    i_led_ma: Optional[Sequence[float]],
    v_supply: float,
    steady_period_tol_pct: float = 5.0,
    steady_amp_tol_pct: float = 10.0,
) -> Dict[str, Any]:
    """
    Analyze a raw transient simulation waveform `(time_s, v_out, i_led_ma)` to:
      - Strictly validate finite non-bool arrays, equal lengths, and strictly increasing `time_s`,
      - Separate startup transient from steady-state oscillation,
      - Detect `NO_OSCILLATION` (including damped collapse) and `NOT_REACHED_STEADY_STATE`,
      - Extract startup time, steady-state period/frequency, duty cycle, and exact steady-state LED current range.
    """
    if not isinstance(time_s, (list, tuple)) or not isinstance(v_out, (list, tuple)):
        raise ValueError("waveform.timeS and waveform.vOutV must be arrays")
    if len(time_s) != len(v_out):
        raise ValueError(f"waveform.timeS length ({len(time_s)}) != waveform.vOutV length ({len(v_out)})")
    if i_led_ma is not None:
        if not isinstance(i_led_ma, (list, tuple)):
            raise ValueError("waveform.iLedMa must be an array when supplied")
        if len(i_led_ma) != len(time_s):
            raise ValueError(f"waveform.iLedMa length ({len(i_led_ma)}) != waveform.timeS length ({len(time_s)})")

    n = len(time_s)
    if n < 10:
        return {
            "status": "NO_OSCILLATION",
            "oscillating": False,
            "steadyStateReached": False,
            "reason": "Waveform contains fewer than 10 time samples",
            "rawWaveformSummary": {"sampleCount": n},
        }

    ts = [_req_finite(time_s[i], f"timeS[{i}]") for i in range(n)]
    vs = [_req_finite(v_out[i], f"vOutV[{i}]") for i in range(n)]
    for k in range(n - 1):
        if ts[k + 1] <= ts[k]:
            raise ValueError(f"waveform.timeS must be strictly increasing (timeS[{k}]={ts[k]} >= timeS[{k+1}]={ts[k+1]})")

    led_vals = [_req_finite(i_led_ma[i], f"iLedMa[{i}]") for i in range(n)] if i_led_ma is not None else None
    vmin, vmax = min(vs), max(vs)
    vpp = vmax - vmin
    mid = 0.5 * (vmin + vmax)

    led_summary = None
    if led_vals:
        led_summary = {
            "minMa": _r4(min(led_vals)),
            "maxMa": _r4(max(led_vals)),
            "avgMa": _r4(sum(led_vals) / len(led_vals)),
            "subjectiveBrightnessAssertion": "forbidden_current_is_not_perceived_brightness",
        }

    # Oscillation requires meaningful swing (>= 20% of supply or >= 0.5 V)
    min_swing = max(0.5, 0.2 * max(v_supply, 1.0))
    if vpp < min_swing:
        return {
            "status": "NO_OSCILLATION",
            "oscillating": False,
            "steadyStateReached": False,
            "reason": f"Output swing {vpp:.3f} V is below oscillation threshold {min_swing:.3f} V",
            "ledCurrent": led_summary,
            "rawWaveformSummary": {"sampleCount": n, "tStartMs": _r4(ts[0] * 1e3), "tEndMs": _r4(ts[-1] * 1e3), "vMinV": _r4(vmin), "vMaxV": _r4(vmax)},
        }

    # Find rising & falling midpoint crossings with linear interpolation
    rising: List[float] = []
    falling: List[float] = []
    for k in range(n - 1):
        va, vb = vs[k], vs[k + 1]
        ta, tb = ts[k], ts[k + 1]
        if va < mid <= vb and vb > va:
            frac = (mid - va) / (vb - va)
            rising.append(ta + frac * (tb - ta))
        elif va >= mid > vb and va > vb:
            frac = (va - mid) / (va - vb)
            falling.append(ta + frac * (tb - ta))

    if len(rising) < 2:
        return {
            "status": "NO_OSCILLATION",
            "oscillating": False,
            "steadyStateReached": False,
            "reason": f"Detected only {len(rising)} rising edge(s); circuit did not sustain oscillation",
            "ledCurrent": led_summary,
            "rawWaveformSummary": {"sampleCount": n, "tStartMs": _r4(ts[0] * 1e3), "tEndMs": _r4(ts[-1] * 1e3), "vMinV": _r4(vmin), "vMaxV": _r4(vmax)},
        }

    periods = [rising[k + 1] - rising[k] for k in range(len(rising) - 1)]
    startup_time_ms = _r4(rising[0] * 1e3)

    # Confirm oscillation did NOT stall/die out after 1+, 2+, or 3+ startup cycles!
    p_last_obs = periods[-1]
    if p_last_obs <= 1e-12:
        raise ValueError("Invalid non-positive oscillation period derived from waveform")
    tail_s = ts[-1] - rising[-1]
    if tail_s > 1.5 * p_last_obs:
        return {
            "status": "NO_OSCILLATION",
            "oscillating": False,
            "steadyStateReached": False,
            "startupTimeMs": startup_time_ms,
            "lastRisingEdgeMs": _r4(rising[-1] * 1e3),
            "reason": (
                f"Oscillation stalled before end of simulation window "
                f"(last rising edge at {rising[-1]*1e3:.2f} ms vs tEnd {ts[-1]*1e3:.2f} ms, > 1.5x period {p_last_obs*1e3:.2f} ms)"
            ),
            "ledCurrent": led_summary,
            "rawWaveformSummary": {"sampleCount": n, "tStartMs": _r4(ts[0] * 1e3), "tEndMs": _r4(ts[-1] * 1e3), "vMinV": _r4(vmin), "vMaxV": _r4(vmax)},
        }

    # Require at least 3 completed cycles and last 2 consecutive periods within steady_period_tol_pct!
    if len(periods) < 3:
        return {
            "status": "NOT_REACHED_STEADY_STATE",
            "oscillating": True,
            "steadyStateReached": False,
            "startupTimeMs": startup_time_ms,
            "observedCycles": len(periods),
            "observedPeriodsMs": [_r4(p * 1e3) for p in periods],
            "reason": f"Only {len(periods)} full cycle(s) observed (< 3 required to confirm steady state)",
            "ledCurrent": led_summary,
            "rawWaveformSummary": {"sampleCount": n, "tStartMs": _r4(ts[0] * 1e3), "tEndMs": _r4(ts[-1] * 1e3), "vMinV": _r4(vmin), "vMaxV": _r4(vmax)},
        }

    p_prev, p_last = periods[-2], periods[-1]
    rel_diff_pct = abs(p_last - p_prev) / p_last * 100.0
    if rel_diff_pct > steady_period_tol_pct:
        return {
            "status": "NOT_REACHED_STEADY_STATE",
            "oscillating": True,
            "steadyStateReached": False,
            "startupTimeMs": startup_time_ms,
            "observedCycles": len(periods),
            "observedPeriodsMs": [_r4(p * 1e3) for p in periods[-4:]],
            "periodDriftPct": _r4(rel_diff_pct),
            "reason": f"Last two periods differ by {rel_diff_pct:.2f}% (> {steady_period_tol_pct}% steady-state limit)",
            "ledCurrent": led_summary,
            "rawWaveformSummary": {"sampleCount": n, "tStartMs": _r4(ts[0] * 1e3), "tEndMs": _r4(ts[-1] * 1e3), "vMinV": _r4(vmin), "vMaxV": _r4(vmax)},
        }

    # Verify steady-state AMPLITUDE in the last 2 completed cycles (prevents damped collapse passing on initial spike!)
    ss_prev_start = rising[-3]
    ss_start_t = rising[-2]
    ss_end_t = rising[-1]
    vs_prev = [vs[k] for k in range(n) if ss_prev_start <= ts[k] <= ss_start_t]
    vs_last = [vs[k] for k in range(n) if ss_start_t <= ts[k] <= ss_end_t]
    ss_vpp = (max(vs_last) - min(vs_last)) if len(vs_last) >= 2 else 0.0
    prev_vpp = (max(vs_prev) - min(vs_prev)) if len(vs_prev) >= 2 else 0.0

    if ss_vpp < min_swing:
        return {
            "status": "NO_OSCILLATION",
            "oscillating": False,
            "steadyStateReached": False,
            "startupTimeMs": startup_time_ms,
            "steadyStateVppV": _r4(ss_vpp),
            "reason": f"Oscillation damped out: final-cycle swing {ss_vpp:.3f} V < threshold {min_swing:.3f} V",
            "ledCurrent": led_summary,
            "rawWaveformSummary": {"sampleCount": n, "tStartMs": _r4(ts[0] * 1e3), "tEndMs": _r4(ts[-1] * 1e3), "vMinV": _r4(vmin), "vMaxV": _r4(vmax)},
        }

    amp_drift_pct = abs(ss_vpp - prev_vpp) / max(ss_vpp, 1e-12) * 100.0
    if amp_drift_pct > steady_amp_tol_pct:
        return {
            "status": "NOT_REACHED_STEADY_STATE",
            "oscillating": True,
            "steadyStateReached": False,
            "startupTimeMs": startup_time_ms,
            "observedCycles": len(periods),
            "amplitudeDriftPct": _r4(amp_drift_pct),
            "reason": f"Last two cycles amplitude drifted by {amp_drift_pct:.2f}% (> {steady_amp_tol_pct}% steady-state limit)",
            "ledCurrent": led_summary,
            "rawWaveformSummary": {"sampleCount": n, "tStartMs": _r4(ts[0] * 1e3), "tEndMs": _r4(ts[-1] * 1e3), "vMinV": _r4(vmin), "vMaxV": _r4(vmax)},
        }

    ss_period_s = p_last
    fall_in = [tf for tf in falling if ss_start_t < tf < ss_end_t]
    duty_pct = _r4((fall_in[0] - ss_start_t) / ss_period_s * 100.0) if fall_in else None

    ss_led = led_summary
    if led_vals:
        # Strictly average over the completed steady-state cycle [ss_start_t, ss_end_t]!
        ss_i = [led_vals[k] for k in range(n) if ss_start_t <= ts[k] <= ss_end_t]
        if ss_i:
            ss_led = {
                "steadyStateMinMa": _r4(min(ss_i)),
                "steadyStateMaxMa": _r4(max(ss_i)),
                "steadyStateAvgMa": _r4(sum(ss_i) / len(ss_i)),
                "overallMinMa": _r4(min(led_vals)),
                "overallMaxMa": _r4(max(led_vals)),
                "subjectiveBrightnessAssertion": "forbidden_current_is_not_perceived_brightness",
            }

    return {
        "status": "OK",
        "oscillating": True,
        "steadyStateReached": True,
        "startupTimeMs": startup_time_ms,
        "firstCyclePeriodMs": _r4(periods[0] * 1e3),
        "steadyStatePeriodMs": _r4(ss_period_s * 1e3),
        "steadyStateFreqHz": _r4(1.0 / ss_period_s),
        "steadyStateVppV": _r4(ss_vpp),
        "dutyCyclePct": duty_pct,
        "periodDriftPct": _r4(rel_diff_pct),
        "amplitudeDriftPct": _r4(amp_drift_pct),
        "ledCurrent": ss_led,
        "rawWaveformSummary": {
            "sampleCount": n,
            "tStartMs": _r4(ts[0] * 1e3),
            "tEndMs": _r4(ts[-1] * 1e3),
            "vMinV": _r4(vmin),
            "vMaxV": _r4(vmax),
            "steadyWindowStartMs": _r4(ss_start_t * 1e3),
            "steadyWindowEndMs": _r4(ss_end_t * 1e3),
        },
    }


def analyze_spice_simulation(
    sim_spec: Dict[str, Any],
    *,
    try_live_ngspice: bool = False,
) -> Dict[str, Any]:
    """
    Validate simulation provenance/mappings and produce an honest operating-point,
    transient, and parameter-sweep report.

    Explicitly separates:
      - `MODEL_MISSING`
      - `NODE_MAPPING_MISSING`
      - `SIMULATOR_MISSING`
      - `CONVERGENCE_FAILURE`
      - `NO_OSCILLATION`
      - `NOT_REACHED_STEADY_STATE`
    NEVER substitutes analytical textbook formulas into simulation results.
    """
    if not isinstance(sim_spec, dict):
        raise ValueError("sim_spec must be a JSON object")

    circuit_name = str(sim_spec.get("circuitName") or "analog_subcircuit").strip()
    supply_range = sim_spec.get("supplyRangeV") if isinstance(sim_spec.get("supplyRangeV"), dict) else None
    node_map = sim_spec.get("nodeMap") if isinstance(sim_spec.get("nodeMap"), dict) else None
    model_pin_order = sim_spec.get("modelPinOrder") if isinstance(sim_spec.get("modelPinOrder"), dict) else None
    models = sim_spec.get("models") if isinstance(sim_spec.get("models"), list) else None

    missing_items: List[Dict[str, Any]] = []
    # 0) Validate explicit supplyRangeV (NEVER fabricate nominal voltage!)
    sr_min: Optional[float] = None
    sr_nom: Optional[float] = None
    sr_max: Optional[float] = None
    if not supply_range:
        missing_items.append(
            {
                "code": "SUPPLY_RANGE_MISSING",
                "message": "Explicit supplyRangeV {min, nominal, max} is required; refusing to assume 5.0 V default",
            }
        )
    else:
        try:
            sr_min = _req_finite(supply_range.get("min"), "supplyRangeV.min", positive=True)
            sr_nom = _req_finite(supply_range.get("nominal"), "supplyRangeV.nominal", positive=True)
            sr_max = _req_finite(supply_range.get("max"), "supplyRangeV.max", positive=True)
            if not (sr_min <= sr_nom <= sr_max):
                missing_items.append({"code": "SUPPLY_RANGE_INVALID", "message": f"supplyRangeV requires 0 < min <= nominal <= max (got {supply_range})"})
        except ValueError as exc:
            missing_items.append({"code": "SUPPLY_RANGE_INVALID", "message": str(exc)})

    # 1) Check node mapping & pin order
    if not node_map or not model_pin_order:
        missing_items.append(
            {
                "code": "NODE_MAPPING_MISSING",
                "message": "Explicit nodeMap and modelPinOrder are required to map schematic nets to SPICE subcircuit pins",
            }
        )
    # 2) Check device model provenance (including non-empty `limitations`, valid `kind`, and pin order entry!)
    if not models:
        missing_items.append(
            {
                "code": "MODEL_MISSING",
                "message": "No SPICE device models declared (name, source, version, kind, limitations required)",
            }
        )
    else:
        for idx, m in enumerate(models):
            if not isinstance(m, dict):
                missing_items.append({"code": "MODEL_MISSING", "index": idx, "message": f"Model entry [{idx}] must be an object"})
                continue
            mname = str(m.get("name") or "").strip()
            msrc = str(m.get("source") or "").strip()
            mver = str(m.get("version") or "").strip()
            mkind = str(m.get("kind") or "").strip().lower()
            mlim = str(m.get("limitations") or "").strip()
            if not (mname and msrc and mver and mkind in VALID_MODEL_KINDS and mlim):
                missing_items.append(
                    {
                        "code": "MODEL_MISSING",
                        "index": idx,
                        "message": f"Model entry [{idx}] incomplete or invalid kind (requires name, source, version, kind in {sorted(VALID_MODEL_KINDS)}, non-empty limitations)",
                    }
                )
            elif model_pin_order is not None and (mname not in model_pin_order or not isinstance(model_pin_order.get(mname), list) or len(model_pin_order[mname]) == 0):
                missing_items.append(
                    {
                        "code": "NODE_MAPPING_MISSING",
                        "model": mname,
                        "message": f"Model '{mname}' missing non-empty pin-order entry in modelPinOrder",
                    }
                )

    sweeps_raw = sim_spec.get("sweepRuns") if isinstance(sim_spec.get("sweepRuns"), list) else []
    op_raw = sim_spec.get("operatingPoint") if isinstance(sim_spec.get("operatingPoint"), dict) else None
    netlist_text = sim_spec.get("spiceNetlist") if isinstance(sim_spec.get("spiceNetlist"), str) and sim_spec.get("spiceNetlist").strip() else None

    # 3) Check simulator availability ONLY if no precomputed simulation runs were supplied
    simulator_info: Dict[str, Any] = {
        "name": str(sim_spec.get("simulator") or "ngspice"),
        "available": False,
        "liveExecuted": False,
    }
    live_unparsed = False
    if sweeps_raw or op_raw:
        simulator_info["available"] = True
    elif try_live_ngspice:
        ng = shutil.which("ngspice")
        if not ng:
            missing_items.append(
                {
                    "code": "SIMULATOR_MISSING",
                    "message": "ngspice executable not found on host and no simulation waveforms supplied; refusing to fill analytical formulas",
                }
            )
        elif not netlist_text:
            simulator_info["available"] = True
            simulator_info["executable"] = ng
            missing_items.append(
                {
                    "code": "NETLIST_MISSING",
                    "message": "ngspice is installed, but no spiceNetlist or precomputed sweepRuns/operatingPoint were supplied",
                }
            )
        else:
            simulator_info["available"] = True
            simulator_info["executable"] = ng
            with tempfile.TemporaryDirectory() as td:
                cir = Path(td) / "sim.cir"
                cir.write_text(netlist_text, encoding="utf-8")
                try:
                    proc = subprocess.run([ng, "-b", str(cir)], capture_output=True, text=True, timeout=15)
                    simulator_info["liveExecuted"] = True
                    simulator_info["exitCode"] = proc.returncode
                    if proc.returncode != 0 or "doAnalyses: Timestep too small" in (proc.stdout + proc.stderr):
                        missing_items.append({"code": "CONVERGENCE_FAILURE", "message": (proc.stderr or proc.stdout)[:400]})
                    else:
                        live_unparsed = True
                        simulator_info["stdoutPreview"] = proc.stdout[:500]
                except subprocess.TimeoutExpired:
                    simulator_info["liveExecuted"] = True
                    missing_items.append({"code": "CONVERGENCE_FAILURE", "message": "ngspice batch execution timed out after 15 s"})
    else:
        missing_items.append(
            {
                "code": "SIMULATOR_MISSING",
                "message": "No simulation run data supplied and live simulator not invoked; refusing to substitute analytical formulas",
            }
        )

    blocking_missing = [
        mi for mi in missing_items
        if mi["code"] in ("MODEL_MISSING", "NODE_MAPPING_MISSING", "SIMULATOR_MISSING", "NETLIST_MISSING", "SUPPLY_RANGE_MISSING", "SUPPLY_RANGE_INVALID")
    ]
    if blocking_missing:
        return {
            "ok": False,
            "verified": False,
            "schemaVersion": SPICE_SCHEMA_VERSION,
            "circuitName": circuit_name,
            "status": blocking_missing[0]["code"],
            "analyticalFormulaSubstituted": False,
            "simulator": simulator_info,
            "supplyRangeV": supply_range,
            "models": models or [],
            "missingItems": missing_items,
            "operatingPoint": None,
            "sweepResults": [],
            "safetyAndThermalSignoff": "requires_human_and_bench_test",
            "note": "Offline PCB auditing requires zero external SPICE installation; missing simulation evidence stays explicitly unverified.",
        }

    # Evaluate operating point (check convergence!)
    op_out = None
    has_convergence_fail = any(mi["code"] == "CONVERGENCE_FAILURE" for mi in missing_items)
    if op_raw:
        if op_raw.get("converged") is False:
            has_convergence_fail = True
            op_out = {"status": "CONVERGENCE_FAILURE", "converged": False, "error": op_raw.get("error", "DC operating point failed to converge")}
        else:
            op_out = {"status": "OK", "converged": True, "nodeVoltagesV": op_raw.get("nodeVoltagesV") or {}, "branchCurrentsMa": op_raw.get("branchCurrentsMa") or {}}

    # Evaluate each parameter-sweep transient run (e.g. Vdd / R tol / C effective derating)
    sweep_results: List[Dict[str, Any]] = []
    sweep_warnings: List[str] = []
    for idx, run in enumerate(sweeps_raw):
        if not isinstance(run, dict):
            raise ValueError(f"sweepRuns[{idx}] must be an object")
        cid = str(run.get("caseId") or f"sweep_{idx+1}")
        params = run.get("parameters") if isinstance(run.get("parameters"), dict) else {}
        if run.get("converged") is False:
            has_convergence_fail = True
            sweep_results.append(
                {
                    "caseId": cid,
                    "parameters": params,
                    "status": "CONVERGENCE_FAILURE",
                    "oscillating": False,
                    "steadyStateReached": False,
                    "reason": str(run.get("error") or "Transient solver failed to converge"),
                }
            )
            continue

        wf = run.get("waveform") if isinstance(run.get("waveform"), dict) else {}
        t_s = wf.get("timeS") if wf.get("timeS") is not None else []
        v_o = wf.get("vOutV") if wf.get("vOutV") is not None else []
        i_l = wf.get("iLedMa")
        v_sup = _req_finite(params["vddV"], f"sweepRuns[{idx}].parameters.vddV", positive=True) if "vddV" in params and params["vddV"] is not None else sr_nom
        assert v_sup is not None
        out_of_range = sr_min is not None and sr_max is not None and not (sr_min - 1e-6 <= v_sup <= sr_max + 1e-6)
        if out_of_range:
            sweep_warnings.append(f"Sweep '{cid}' vddV={v_sup} V lies outside declared supplyRangeV [{sr_min}, {sr_max}] V")
        ana = _analyze_transient_waveform(t_s, v_o, i_l, v_supply=v_sup)
        sweep_results.append({"caseId": cid, "parameters": params, "vddOutOfSupplyRange": out_of_range, **ana})

    ok_cases = [r for r in sweep_results if r["status"] == "OK"]
    overall_status = "OK"
    if has_convergence_fail:
        overall_status = "CONVERGENCE_FAILURE"
    elif live_unparsed and not sweep_results and op_out is None:
        overall_status = "LIVE_OUTPUT_UNPARSED"
    elif sweep_results and any(r["status"] == "NO_OSCILLATION" for r in sweep_results):
        overall_status = "NO_OSCILLATION"
    elif sweep_results and any(r["status"] == "NOT_REACHED_STEADY_STATE" for r in sweep_results):
        overall_status = "NOT_REACHED_STEADY_STATE"

    # Aggregate parameter-sweep envelopes across steady-state passing cases
    sweep_envelope: Optional[Dict[str, Any]] = None
    if ok_cases:
        freqs = [r["steadyStateFreqHz"] for r in ok_cases if r.get("steadyStateFreqHz") is not None]
        duties = [r["dutyCyclePct"] for r in ok_cases if r.get("dutyCyclePct") is not None]
        i_maxs = [r["ledCurrent"]["steadyStateMaxMa"] for r in ok_cases if isinstance(r.get("ledCurrent"), dict) and r["ledCurrent"].get("steadyStateMaxMa") is not None]
        sweep_envelope = {
            "steadyCaseCount": len(ok_cases),
            "totalCaseCount": len(sweep_results),
            "freqHzRange": [_r4(min(freqs)), _r4(max(freqs))] if freqs else None,
            "dutyCyclePctRange": [_r4(min(duties)), _r4(max(duties))] if duties else None,
            "ledPeakCurrentMaRange": [_r4(min(i_maxs)), _r4(max(i_maxs))] if i_maxs else None,
        }

    behavioral_models = [m["name"] for m in (models or []) if str(m.get("kind", "")).lower() == "behavioral"]
    has_verified_results = (len(sweep_results) > 0) or (op_out is not None and op_out.get("converged") is True)
    analysis_scope = (
        "operating_point_and_transient_sweep"
        if (op_out is not None and len(sweep_results) > 0)
        else ("transient_sweep" if len(sweep_results) > 0 else ("operating_point_only" if op_out is not None else "unparsed"))
    )

    return {
        "ok": overall_status == "OK" and has_verified_results,
        "verified": overall_status == "OK" and has_verified_results,
        "analysisScope": analysis_scope,
        "schemaVersion": SPICE_SCHEMA_VERSION,
        "circuitName": circuit_name,
        "status": overall_status,
        "analyticalFormulaSubstituted": False,
        "simulator": simulator_info,
        "supplyRangeV": supply_range,
        "nodeMap": node_map,
        "modelPinOrder": model_pin_order,
        "models": models,
        "warnings": sweep_warnings,
        "behavioralScopeWarning": (
            f"Behavioral model(s) {behavioral_models} verify only explicitly modeled behaviors — not unmodeled parasitics, shoot-through, charging, or thermal limits"
            if behavioral_models
            else None
        ),
        "operatingPoint": op_out,
        "sweepEnvelope": sweep_envelope,
        "sweepResults": sweep_results,
        "safetyAndThermalSignoff": "requires_human_and_bench_test",
    }
