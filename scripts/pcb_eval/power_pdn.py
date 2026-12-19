"""
Issue #16: Power delivery DC resistance, voltage-drop, copper-necking, pad-exit,
and via-bottleneck analyzer with shared-trunk downstream current aggregation.

Hard guarantees:
- Exact piecewise formula: R = rho(T) * L / (w * t), where
  rho(T) = rho_20C * (1 + alpha * (T - 20)), default copper rho_20C = 1.68e-5 ohm*mm
  and alpha = 0.00393 / C (all parameters & temperature assumptions reported explicitly).
- Never assumes a default copper thickness, uniform track width, or via wall plating
  thickness when absent — explicitly records `unknownItems` and marks unverified.
- Aggregates downstream load currents on shared power trunks WITHOUT double-counting
  branches (tree traversal from source pad to sink loads).
- Distinguishes steady-state DC drop/loss from short-duration peak drop; flags
  ambiguous parallel loops or copper planes as `bounded_or_unverified`.
- Explicitly states DC estimates do NOT prove thermal rise, pulse withstand, or safety.
"""

from __future__ import annotations

import heapq
import math
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .snapshot import load_pcb_snapshot
from .trace_graph import (
    _build_net_graph,
    _build_pad_catalog,
    _dist,
    _point_in_polygon,
    _polygon_from_region,
    _via_vertical_length_mm,
)

POWER_PDN_SCHEMA_VERSION = "pcb-power-pdn/1.0"
COPPER_RHO_20C_OHM_MM = 1.68e-5  # 1.68e-8 ohm*m = 1.68e-5 ohm*mm
COPPER_TEMP_COEFF = 0.00393      # / degC
OZ_TO_MM = 0.035                 # 1 oz copper ~= 0.035 mm (35 um)


def _r6(v: float) -> float:
    rv = round(float(v), 6)
    return 0.0 if rv == 0.0 else rv


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _req_finite(val: Any, label: str) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    return f


def _req_pos_finite(val: Any, label: str) -> float:
    f = _req_finite(val, label)
    if f <= 0:
        raise ValueError(f"{label} must be finite and > 0 (got {val!r})")
    return f


def _req_nonneg_finite(val: Any, label: str) -> float:
    f = _req_finite(val, label)
    if f < 0:
        raise ValueError(f"{label} must be finite and >= 0 (got {val!r})")
    return f


def _layer_copper_thickness_mm(
    snap: Dict[str, Any],
    layer: str,
    override_copper_mm: Optional[Dict[str, float]],
    default_copper_oz: Optional[float],
) -> Tuple[Optional[float], str]:
    """Resolve copper thickness in mm without inventing silent defaults!"""
    if override_copper_mm and layer in override_copper_mm and override_copper_mm[layer] is not None:
        return _req_pos_finite(override_copper_mm[layer], f"copperThicknessByLayerMm[{layer}]"), "budget_override_mm"
    stackup = snap.get("stackup")
    if isinstance(stackup, dict):
        for ly in stackup.get("layers") or []:
            if ly.get("type") == "copper" and ly.get("id") == layer:
                if ly.get("thicknessMm") is not None:
                    return _req_pos_finite(ly["thicknessMm"], f"stackup[{layer}].thicknessMm"), "stackup.thicknessMm"
                if ly.get("copperOz") is not None:
                    return _req_pos_finite(ly["copperOz"], f"stackup[{layer}].copperOz") * OZ_TO_MM, "stackup.copperOz"
    if default_copper_oz is not None:
        return _req_pos_finite(default_copper_oz, "copperOz") * OZ_TO_MM, "budget_default_copperOz"
    return None, "missing_copper_thickness"


def _via_barrel_resistance_ohm(
    via: Dict[str, Any],
    stackup: Optional[Dict[str, Any]],
    vertical_supported: bool,
    via_plating_mm: Optional[float],
    rho_ohm_mm: float,
) -> Tuple[Optional[float], Optional[str]]:
    """
    Cylindrical plated barrel resistance R_via = rho * h / (pi * t_p * (d - t_p)).
    Uses `_via_vertical_length_mm` so per-layer stackup thicknesses and blind/buried vias work accurately.
    Returns (None, reason) whenever drill, stackup thickness, or plating thickness is missing!
    """
    if via_plating_mm is None or via_plating_mm <= 0:
        return None, "MISSING_VIA_PLATING_THICKNESS"
    drill = via.get("drillMm")
    if drill is None or drill <= 0:
        return None, "MISSING_VIA_DRILL_MM"
    h = _via_vertical_length_mm(via, stackup, vertical_supported)
    if h is None or h <= 0:
        return None, "MISSING_STACKUP_HEIGHT_MM"
    tp = min(float(via_plating_mm), float(drill) * 0.49)
    area_mm2 = math.pi * tp * (float(drill) - tp)
    if area_mm2 <= 1e-12:
        return None, "INVALID_VIA_BARREL_AREA"
    return _r6(rho_ohm_mm * h / area_mm2), None


def analyze_power_pdn(
    snapshot_or_path: Any,
    power_budgets: Sequence[Dict[str, Any]],
    *,
    temp_c: float = 25.0,
    rho_20c_ohm_mm: float = COPPER_RHO_20C_OHM_MM,
    temp_coeff: float = COPPER_TEMP_COEFF,
    neck_ratio_threshold: float = 0.75,
    tol_mm: float = 0.02,
) -> Dict[str, Any]:
    """
    Analyze DC resistance, steady-state & short-peak voltage drop, power loss,
    copper necking, pad-exit constraints, and via bottlenecks for specified
    power nets and load budgets.

    Each budget entry in `power_budgets`:
      {
        "net": "VBUS",
        "sourcePad": "J1.A4",
        "loads": [{"pad": "U1.8", "continuousAmp": 0.5, "peakAmp": 1.2, "peakDurationMs": 10.0}, ...],
        "dropBudgetV": 0.05,          # optional voltage drop limit
        "minWidthMm": 0.4,            # optional expected nominal width for neck detection
        "copperThicknessByLayerMm": {"top": 0.035, "bottom": 0.035}, # optional override
        "copperOz": 1.0,              # optional explicit fallback copper weight
        "viaPlatingMm": 0.020         # optional plated wall thickness (20 um); if omitted -> via R unverified!
      }
    """
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    temp_c = _req_finite(temp_c, "temp_c")
    rho_20c_ohm_mm = _req_pos_finite(rho_20c_ohm_mm, "rho_20c_ohm_mm")
    temp_coeff = _req_finite(temp_coeff, "temp_coeff")
    neck_ratio_threshold = _req_pos_finite(neck_ratio_threshold, "neck_ratio_threshold")
    if neck_ratio_threshold > 1.0:
        raise ValueError(f"neck_ratio_threshold must be <= 1.0 (got {neck_ratio_threshold!r})")
    tol_mm = _req_pos_finite(tol_mm, "tol_mm")

    rho_eff = rho_20c_ohm_mm * (1.0 + temp_coeff * (temp_c - 20.0))
    if not math.isfinite(rho_eff) or rho_eff <= 0:
        raise ValueError(f"Effective resistivity <= 0 or non-finite at temp_c={temp_c}")

    if power_budgets is not None and not isinstance(power_budgets, (list, tuple)):
        raise ValueError("power_budgets must be a list of budget objects")

    pads_by_net, pads_by_ref = _build_pad_catalog(snap)
    tracks = snap.get("tracks") or []
    arcs = snap.get("arcs") or []
    vias = snap.get("vias") or []
    filled = snap.get("filledCopper") or []
    vertical_supported = bool(snap["completeness"]["supportsAnalysis"].get("verticalViaLength"))

    if not power_budgets:
        return {
            "ok": False,
            "verified": False,
            "schemaVersion": POWER_PDN_SCHEMA_VERSION,
            "reason": "NO_POWER_BUDGETS_SUPPLIED",
            "assumptions": {"tempC": temp_c, "rho20COhmMm": rho_20c_ohm_mm, "rhoEffectiveOhmMm": _r6(rho_eff)},
            "nets": [],
            "unknownItems": [{"code": "NO_POWER_BUDGETS", "message": "Provide per-net current budgets; never assume uniform widths across power nets"}],
            "thermalAndSafetyProof": "unverified_dc_estimate_only",
        }

    net_reports: List[Dict[str, Any]] = []
    all_unknowns: List[Dict[str, Any]] = []
    any_fail = False
    any_verified = False

    for bidx, b in enumerate(power_budgets):
        if not isinstance(b, dict):
            raise ValueError(f"power_budgets[{bidx}] must be an object")
        net = str(b.get("net") or "").strip()
        src_ref = str(b.get("sourcePad") or "").strip()
        loads = b.get("loads")
        if loads is None:
            loads = []
        if not isinstance(loads, list):
            raise ValueError(f"power_budgets[{bidx}].loads must be a list")
        drop_budget_v = _req_pos_finite(b["dropBudgetV"], f"power_budgets[{bidx}].dropBudgetV") if b.get("dropBudgetV") is not None else None
        min_width_mm = _req_pos_finite(b["minWidthMm"], f"power_budgets[{bidx}].minWidthMm") if b.get("minWidthMm") is not None else None
        raw_cu_by_ly = b.get("copperThicknessByLayerMm")
        if raw_cu_by_ly is not None and not isinstance(raw_cu_by_ly, dict):
            raise ValueError(f"power_budgets[{bidx}].copperThicknessByLayerMm must be an object")
        cu_by_ly: Optional[Dict[str, float]] = None
        if isinstance(raw_cu_by_ly, dict):
            cu_by_ly = {str(k): _req_pos_finite(v, f"power_budgets[{bidx}].copperThicknessByLayerMm[{k}]") for k, v in raw_cu_by_ly.items() if v is not None}
        cu_oz = _req_pos_finite(b["copperOz"], f"power_budgets[{bidx}].copperOz") if b.get("copperOz") is not None else None
        via_plating = _req_pos_finite(b["viaPlatingMm"], f"power_budgets[{bidx}].viaPlatingMm") if b.get("viaPlatingMm") is not None else None

        unknowns: List[Dict[str, Any]] = []
        bottlenecks: List[Dict[str, Any]] = []
        if not net or not src_ref or not loads:
            unknowns.append({"code": "INCOMPLETE_BUDGET_SPEC", "net": net, "message": f"Net '{net}' missing sourcePad or loads list"})
            all_unknowns.extend(unknowns)
            net_reports.append({"net": net, "status": "unverified", "verified": False, "unknownItems": unknowns})
            continue

        net_pads = pads_by_net.get(net, [])
        net_tracks = [t for t in tracks if t.get("net") == net]
        net_arcs = [a for a in arcs if a.get("net") == net]
        net_vias = [v for v in vias if v.get("net") == net]
        net_fills = [fc for fc in filled if fc.get("net") == net]

        # Build track width lookup by primitive id
        prim_width: Dict[str, Optional[float]] = {}
        for t in net_tracks:
            prim_width[t["id"]] = t.get("widthMm")
        for a in net_arcs:
            prim_width[a["id"]] = a.get("widthMm")

        g, pad_node_map, _ = _build_net_graph(net, net_pads, net_tracks, net_arcs, net_vias, snap.get("stackup"), vertical_supported, tol_mm)

        # Resolve ALL candidate source pad nodes (multi-pad same-number safe!)
        src_cands = [p for p in (pads_by_ref.get(src_ref) or []) if p["net"] == net]
        src_nodes = [nid for sp in src_cands for nid in pad_node_map.get(sp["uid"], [])]
        if not src_nodes:
            unknowns.append({"code": "SOURCE_PAD_NOT_FOUND", "net": net, "sourcePad": src_ref})
            all_unknowns.extend(unknowns)
            net_reports.append({"net": net, "status": "unverified", "verified": False, "unknownItems": unknowns})
            continue

        # Detect whether net contains genuine parallel cycles or copper planes (ambiguous current sharing!).
        # Contract internal layer-bridge cliques (single via / pad_barrel / pad_touch) into super-nodes first so
        # a single 4-layer via or THT pad is NEVER misclassified as a parallel loop!
        has_plane = len(net_fills) > 0
        comp_map = g.connected_component_map()
        src_comps = {comp_map[sn] for sn in src_nodes}
        nodes_in_src_comp = {nid for nid, cid in comp_map.items() if cid in src_comps}
        edges_in_src_comp = [e for e in g.copper_edges if e["u"] in nodes_in_src_comp and e["v"] in nodes_in_src_comp]

        uf_parent = {nid: nid for nid in nodes_in_src_comp}

        def _uf_find(x: int) -> int:
            while uf_parent[x] != x:
                uf_parent[x] = uf_parent[uf_parent[x]]
                x = uf_parent[x]
            return x

        for u in nodes_in_src_comp:
            for e in g.adj.get(u, []):
                if e["kind"] in ("via", "pad_barrel", "pad_touch") and e["to"] in nodes_in_src_comp:
                    ru, rv = _uf_find(u), _uf_find(e["to"])
                    if ru != rv:
                        uf_parent[ru] = rv

        # Check each connected super-component for E > V - 1 (genuine parallel copper loops or parallel distinct vias)
        super_nodes_by_comp: Dict[int, Set[int]] = {}
        for nid in nodes_in_src_comp:
            super_nodes_by_comp.setdefault(comp_map[nid], set()).add(_uf_find(nid))
        copper_edges_by_comp: Dict[int, int] = {cid: 0 for cid in src_comps}
        for e in edges_in_src_comp:
            ru, rv = _uf_find(e["u"]), _uf_find(e["v"])
            if ru != rv:
                copper_edges_by_comp[comp_map[e["u"]]] += 1
        has_parallel_loop = any(
            copper_edges_by_comp.get(cid, 0) > max(0, len(snodes) - 1)
            for cid, snodes in super_nodes_by_comp.items()
        )

        # Compute edge-level currents by aggregating downstream loads along shortest paths from sourcePad to each load pad!
        edge_cont_amp: Dict[int, float] = {}
        edge_peak_amp: Dict[int, float] = {}
        via_cont_amp: Dict[str, float] = {}
        via_peak_amp: Dict[str, float] = {}
        load_paths: List[Dict[str, Any]] = []

        via_by_id = {v["id"]: v for v in net_vias}

        def _trace_shortest_nodes(goal_nodes: Sequence[int]) -> Optional[List[Tuple[int, int, Dict[str, Any]]]]:
            goals = set(goal_nodes)
            pq = [(0.0, 0, sn) for sn in src_nodes]
            best = {sn: (0.0, 0) for sn in src_nodes}
            parent: Dict[int, Tuple[int, Dict[str, Any]]] = {}
            hit = None
            while pq:
                d, vc, u = heapq.heappop(pq)
                if (d, vc) > best.get(u, (float("inf"), 10**9)):
                    continue
                if u in goals:
                    hit = u
                    break
                for e in g.adj.get(u, []):
                    v = e["to"]
                    nd = round(d + e["lengthMm"], 9)
                    nvc = vc + (1 if e["kind"] == "via" else 0)
                    if (nd, nvc) < best.get(v, (float("inf"), 10**9)):
                        best[v] = (nd, nvc)
                        parent[v] = (u, e)
                        heapq.heappush(pq, (nd, nvc, v))
            if hit is None:
                return None
            out = []
            cur = hit
            while cur in parent:
                p, e = parent[cur]
                out.append((p, cur, e))
                cur = p
            return list(reversed(out))

        for lidx, ld in enumerate(loads):
            if not isinstance(ld, dict):
                raise ValueError(f"power_budgets[{bidx}].loads[{lidx}] must be an object")
            lpad_ref = str(ld.get("pad") or "").strip()
            c_amp = _req_nonneg_finite(ld.get("continuousAmp", 0.0), f"{net}:{lpad_ref}.continuousAmp")
            p_amp = _req_nonneg_finite(ld.get("peakAmp", c_amp), f"{net}:{lpad_ref}.peakAmp")
            p_dur = _req_nonneg_finite(ld["peakDurationMs"], f"{net}:{lpad_ref}.peakDurationMs") if ld.get("peakDurationMs") is not None else None
            cands = [p for p in (pads_by_ref.get(lpad_ref) or []) if p["net"] == net]
            goal_nodes = [nid for cp_i in cands for nid in pad_node_map.get(cp_i["uid"], [])]
            if not goal_nodes:
                unknowns.append({"code": "LOAD_PAD_NOT_FOUND", "net": net, "pad": lpad_ref})
                continue
            path_edges = _trace_shortest_nodes(goal_nodes)
            if path_edges is None:
                # Check if connected via plane fill -> bounded_or_unverified
                if has_plane:
                    unknowns.append(
                        {
                            "code": "PLANE_CURRENT_DISTRIBUTION_BOUNDED",
                            "net": net,
                            "pad": lpad_ref,
                            "message": f"Load '{lpad_ref}' on '{net}' relies on copper plane fill; exact 2D sheet current requires field solver",
                        }
                    )
                else:
                    unknowns.append({"code": "LOAD_PATH_OPEN", "net": net, "pad": lpad_ref})
                continue

            # Aggregate downstream current onto each traversed shared segment ONCE per load!
            traversed_copper_ids: List[int] = []
            traversed_via_ids: List[str] = []
            for u, v, e in path_edges:
                if e["kind"] in ("track", "arc") and e["edgeId"] >= 0:
                    eid = e["edgeId"]
                    edge_cont_amp[eid] = edge_cont_amp.get(eid, 0.0) + c_amp
                    edge_peak_amp[eid] = edge_peak_amp.get(eid, 0.0) + p_amp
                    traversed_copper_ids.append(eid)
                elif e["kind"] == "via":
                    # Find via matching BOTH (x, y) AND the exact layer span {nu.layer, nv.layer} (stacked blind/buried safe!)
                    nu, nv = g.nodes[u], g.nodes[v]
                    req_lys = {nu["layer"], nv["layer"]}
                    matched_v = next(
                        (
                            vi for vi in net_vias
                            if _dist((vi["xMm"], vi["yMm"]), (nu["xMm"], nu["yMm"])) <= max(tol_mm * 2, 0.05)
                            and req_lys.issubset(set(vi.get("layers") or [vi["startLayer"], vi["endLayer"]]))
                        ),
                        None,
                    )
                    if matched_v:
                        vid = matched_v["id"]
                        via_cont_amp[vid] = via_cont_amp.get(vid, 0.0) + c_amp
                        via_peak_amp[vid] = via_peak_amp.get(vid, 0.0) + p_amp
                        traversed_via_ids.append(vid)

            load_paths.append(
                {
                    "pad": lpad_ref,
                    "continuousAmp": c_amp,
                    "peakAmp": p_amp,
                    "peakDurationMs": p_dur,
                    "edgeIds": traversed_copper_ids,
                    "viaIds": traversed_via_ids,
                }
            )

        # Compute per-segment resistance, drop, power loss, and necking bottlenecks!
        segment_results: List[Dict[str, Any]] = []
        edge_r_map: Dict[int, Optional[float]] = {}
        edge_drop_cont: Dict[int, Optional[float]] = {}
        edge_drop_peak: Dict[int, Optional[float]] = {}
        widths_seen = [prim_width.get(ce["primId"]) for ce in g.copper_edges if ce["id"] in edge_cont_amp and prim_width.get(ce["primId"])]
        nominal_w = min_width_mm if min_width_mm is not None else (max(widths_seen) if widths_seen else None)

        for eid in sorted(edge_cont_amp.keys()):
            ce = g.copper_edges[eid]
            ly = ce["layer"]
            length_mm = float(ce["lengthMm"])
            w_mm = prim_width.get(ce["primId"])
            t_mm, t_src = _layer_copper_thickness_mm(snap, ly, cu_by_ly, cu_oz)
            i_cont = edge_cont_amp[eid]
            i_peak = edge_peak_amp[eid]
            nu, nv = g.nodes[ce["u"]], g.nodes[ce["v"]]
            mid_xy = {"xMm": _r4((nu["xMm"] + nv["xMm"]) * 0.5), "yMm": _r4((nu["yMm"] + nv["yMm"]) * 0.5)}

            if t_mm is None:
                unknowns.append({"code": "MISSING_COPPER_THICKNESS", "net": net, "layer": ly, "edgeId": eid, "primId": ce["primId"]})
                edge_r_map[eid] = None
                continue
            if w_mm is None or w_mm <= 0:
                unknowns.append({"code": "MISSING_TRACK_WIDTH", "net": net, "layer": ly, "edgeId": eid, "primId": ce["primId"]})
                edge_r_map[eid] = None
                continue

            r_ohm = rho_eff * length_mm / (w_mm * t_mm)
            dv_cont = i_cont * r_ohm
            dv_peak = i_peak * r_ohm
            p_loss_w = (i_cont ** 2) * r_ohm
            edge_r_map[eid] = r_ohm
            edge_drop_cont[eid] = dv_cont
            edge_drop_peak[eid] = dv_peak

            # Detect necking / narrow pad exit
            is_neck = False
            if nominal_w is not None and w_mm < nominal_w * (1.0 if min_width_mm is not None else neck_ratio_threshold) - 1e-6:
                is_neck = True
                # Check if incident to a pad on matching layer (within pad bounds + 0.15 mm margin!)
                def _end_touches_pad(pt: Tuple[float, float], p: Dict[str, Any]) -> bool:
                    if p.get("xMm") is None or p.get("yMm") is None:
                        return False
                    if ly not in (p.get("layers") or []):
                        return False
                    hw = float(p.get("widthMm") or 0.0) * 0.5 + 0.15
                    hh = float(p.get("heightMm") or 0.0) * 0.5 + 0.15
                    return abs(pt[0] - p["xMm"]) <= hw and abs(pt[1] - p["yMm"]) <= hh

                touches_pad = any(
                    _end_touches_pad((nu["xMm"], nu["yMm"]), p) or _end_touches_pad((nv["xMm"], nv["yMm"]), p)
                    for p in net_pads
                )
                bottlenecks.append(
                    {
                        "code": "PAD_EXIT_NECK" if touches_pad else "TRACE_NECKING",
                        "net": net,
                        "layer": ly,
                        "primId": ce["primId"],
                        "widthMm": _r4(w_mm),
                        "nominalWidthMm": _r4(nominal_w),
                        "neckLengthMm": _r4(length_mm),
                        "continuousAmp": _r4(i_cont),
                        "resistanceOhm": _r6(r_ohm),
                        "voltageDropV": _r6(dv_cont),
                        "coordsMm": mid_xy,
                        "message": (
                            f"{'Pad-exit' if touches_pad else 'Trace'} necking on '{net}' ({ce['primId']}, {ly}): "
                            f"width={w_mm} mm (< {nominal_w} mm) for {length_mm:.2f} mm carrying {i_cont:.2f} A (dV={dv_cont*1000:.2f} mV)"
                        ),
                    }
                )

            segment_results.append(
                {
                    "edgeId": eid,
                    "primId": ce["primId"],
                    "layer": ly,
                    "lengthMm": _r4(length_mm),
                    "widthMm": _r4(w_mm),
                    "copperThicknessMm": _r4(t_mm),
                    "copperThicknessSource": t_src,
                    "continuousAmp": _r4(i_cont),
                    "peakAmp": _r4(i_peak),
                    "resistanceOhm": _r6(r_ohm),
                    "steadyVoltageDropV": _r6(dv_cont),
                    "peakVoltageDropV": _r6(dv_peak),
                    "steadyPowerLossW": _r6(p_loss_w),
                    "isNeck": is_neck,
                    "coordsMm": mid_xy,
                }
            )

        # Evaluate traversed vias
        via_results: List[Dict[str, Any]] = []
        via_r_map: Dict[str, Optional[float]] = {}
        for vid in sorted(via_cont_amp.keys()):
            vi = via_by_id[vid]
            vr, v_reason = _via_barrel_resistance_ohm(vi, snap.get("stackup"), vertical_supported, via_plating, rho_eff)
            via_r_map[vid] = vr
            i_c, i_p = via_cont_amp[vid], via_peak_amp[vid]
            if vr is None:
                unknowns.append({"code": v_reason or "VIA_RESISTANCE_UNVERIFIED", "net": net, "viaId": vid, "coordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]}})
                via_results.append({"viaId": vid, "continuousAmp": _r4(i_c), "resistanceOhm": None, "status": "unverified", "reason": v_reason})
            else:
                dv_c, dv_p = i_c * vr, i_p * vr
                p_via_w = (i_c ** 2) * vr
                via_results.append(
                    {
                        "viaId": vid,
                        "drillMm": vi.get("drillMm"),
                        "viaPlatingMm": via_plating,
                        "continuousAmp": _r4(i_c),
                        "peakAmp": _r4(i_p),
                        "resistanceOhm": _r6(vr),
                        "steadyVoltageDropV": _r6(dv_c),
                        "peakVoltageDropV": _r6(dv_p),
                        "steadyPowerLossW": _r6(p_via_w),
                        "coordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]},
                        "status": "verified",
                    }
                )
                if i_c > 1.0:
                    bottlenecks.append(
                        {
                            "code": "HIGH_CURRENT_SINGLE_VIA",
                            "net": net,
                            "viaId": vid,
                            "continuousAmp": _r4(i_c),
                            "resistanceOhm": _r6(vr),
                            "coordsMm": {"xMm": vi["xMm"], "yMm": vi["yMm"]},
                            "message": f"Via '{vid}' on '{net}' carries {i_c:.2f} A; verify parallel via stitching and thermal rise",
                        }
                    )

        # Sum path drop from sourcePad to each load pad (accounting for shared trunk currents!)
        branch_summaries: List[Dict[str, Any]] = []
        max_drop_v: Optional[float] = None
        budget_exceeded = False
        for lp in load_paths:
            path_unver = any(edge_r_map.get(eid) is None for eid in lp["edgeIds"]) or any(via_r_map.get(vid) is None for vid in lp["viaIds"])
            if path_unver:
                branch_summaries.append({"pad": lp["pad"], "status": "unverified", "steadyVoltageDropV": None, "peakVoltageDropV": None})
                continue
            tot_r = sum(float(edge_r_map[eid]) for eid in lp["edgeIds"]) + sum(float(via_r_map[vid]) for vid in lp["viaIds"])
            tot_dv_c = sum(float(edge_drop_cont[eid]) for eid in lp["edgeIds"]) + sum(via_cont_amp[vid] * float(via_r_map[vid]) for vid in lp["viaIds"])
            tot_dv_p = sum(float(edge_drop_peak[eid]) for eid in lp["edgeIds"]) + sum(via_peak_amp[vid] * float(via_r_map[vid]) for vid in lp["viaIds"])
            if max_drop_v is None or tot_dv_c > max_drop_v:
                max_drop_v = tot_dv_c
            exceeds = drop_budget_v is not None and tot_dv_c > drop_budget_v + 1e-9
            if exceeds:
                budget_exceeded = True
            branch_summaries.append(
                {
                    "pad": lp["pad"],
                    "status": "bounded_or_unverified" if (has_parallel_loop or has_plane) else "verified",
                    "continuousAmp": lp["continuousAmp"],
                    "peakAmp": lp["peakAmp"],
                    "peakDurationMs": lp["peakDurationMs"],
                    "pathResistanceOhm": _r6(tot_r),
                    "steadyVoltageDropV": _r6(tot_dv_c),
                    "peakVoltageDropV": _r6(tot_dv_p),
                    "exceedsDropBudget": exceeds,
                    "currentSharingNote": "Parallel loop or copper plane present: 1D shortest-path drop is an upper bound; use 2D/3D solver for exact split" if (has_parallel_loop or has_plane) else None,
                }
            )

        if has_parallel_loop:
            unknowns.append(
                {
                    "code": "PARALLEL_LOOP_CURRENT_SHARING_BOUNDED",
                    "net": net,
                    "message": f"Net '{net}' contains parallel copper paths; reported 1D drop is an upper-bound estimate",
                }
            )

        total_steady_loss_w = _r6(
            sum(s["steadyPowerLossW"] for s in segment_results)
            + sum(v.get("steadyPowerLossW", 0.0) for v in via_results if v.get("status") == "verified")
        )
        net_verified = (
            len(branch_summaries) > 0
            and len(branch_summaries) == len(loads)
            and all(bs["status"] == "verified" for bs in branch_summaries)
            and len(unknowns) == 0
        )
        if net_verified:
            any_verified = True
        if budget_exceeded or any(u["code"] == "LOAD_PATH_OPEN" for u in unknowns):
            any_fail = True

        all_unknowns.extend(unknowns)
        net_reports.append(
            {
                "net": net,
                "sourcePad": src_ref,
                "status": "fail" if budget_exceeded else ("bounded_or_unverified" if (has_parallel_loop or has_plane) else ("verified" if net_verified else "unverified")),
                "verified": net_verified,
                "dropBudgetV": drop_budget_v,
                "maxSteadyVoltageDropV": _r6(max_drop_v) if max_drop_v is not None else None,
                "totalSteadyPowerLossW": total_steady_loss_w,
                "budgetExceeded": budget_exceeded,
                "branches": branch_summaries,
                "segments": segment_results,
                "vias": via_results,
                "bottlenecks": bottlenecks,
                "unknownItems": unknowns,
            }
        )

    all_nets_verified = len(net_reports) > 0 and all(nr["status"] == "verified" for nr in net_reports)
    return {
        "ok": (not any_fail) and all_nets_verified and len(all_unknowns) == 0,
        "verified": all_nets_verified and len(all_unknowns) == 0,
        "schemaVersion": POWER_PDN_SCHEMA_VERSION,
        "contentDigest": snap["contentDigest"],
        "assumptions": {
            "tempC": temp_c,
            "rho20COhmMm": rho_20c_ohm_mm,
            "tempCoeffPerC": temp_coeff,
            "rhoEffectiveOhmMm": _r6(rho_eff),
            "ozToMmFactor": OZ_TO_MM,
        },
        "nets": net_reports,
        "unknownItems": all_unknowns,
        "thermalAndSafetyProof": "unverified_dc_estimate_only",
        "disclaimer": "DC resistance/drop estimates do NOT prove temperature rise, transient pulse withstand, or electrical safety.",
    }
