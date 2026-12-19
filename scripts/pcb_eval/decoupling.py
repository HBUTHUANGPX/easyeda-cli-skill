"""
Issue #32: Verifiable decoupling-capacitor pairing for multi-supply-pin ICs,
ambiguity & shared-capacitor auditing, CP3 geometry screening vs CP4 real copper
supply/GND return verification, and integration with placement scoring.

Hard guarantees:
- Generates reviewable candidate pairings from power domain, pin role, capacitor
  value, and topology while recording provenance and conflicts.
- NEVER silently maps one capacitor to multiple supply pins: shared capacitors
  require explicit authorization or evidence (`allowShared` / `allow_shared_caps`).
- Distinguishes local high-frequency decoupling caps from bulk storage caps
  (>= 4.7 uF or tagged `bulkCap`) so bulk electrolytics/MLCCs never mask missing
  local bypass caps.
- Reports `requiredPowerPinCount`, `confirmedPairCount`, `unpairedPins`, and
  `ambiguousItems`. Without confirmed pairings, reports geometry-only results and
  NEVER claims decoupling passed or awards full decoupling placement credit.
- At CP3 performs geometric screening only; at CP4 verifies actual supply copper
  path (catching near-pad-long-detour counterexamples) and capacitor GND return
  continuity (catching floating/open capacitor GND counterexamples).
- Unconfirmed heuristic distance guidelines remain strictly advisory and NEVER
  become hard component constraints.
"""

from __future__ import annotations

import heapq
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .snapshot import load_pcb_snapshot
from .trace_graph import (
    DEFAULT_CONNECT_TOL_MM,
    GND_NET_RX,
    POWER_NET_RX,
    _build_net_graph,
    _build_pad_catalog,
    _dist,
    _point_in_fill,
    _point_in_polygon,
    _polygon_from_region,
)

DECOUPLING_SCHEMA_VERSION = "pcb-decoupling/1.0"

CAP_REF_RX = re.compile(r"^C(?:\d+[A-Z]?|_[A-Z0-9_]+|IN\d*|OUT\d*|BST\d*|BOOT\d*)$", re.IGNORECASE)
IC_REF_RX = re.compile(r"^(?:U|IC)\d*[A-Z0-9_]*$", re.IGNORECASE)
POWER_PIN_NAME_RX = re.compile(
    r"(?:^|[^A-Z0-9])(?:VDD[A-Z0-9]*|VCC[A-Z0-9]*|AVDD|DVDD|PVDD|VDDIO|VDDA|VCCA|VBAT|VSYS|VIN|VREG|PWR)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
NON_SUPPLY_TIE_PIN_RX = re.compile(
    r"(?:^|[^A-Z0-9])(?:RST|NRST|RESET|EN|SHDN|BOOT\d*|ADDR\d*|A\d+|CS|NSS|WP|HOLD|MODE|CFG|STRAP|NC)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
CAP_VALUE_RX = re.compile(r"(?:^|[^A-Z0-9.])(\d+(?:\.\d+)?)\s*(p|n|u|µ|μ|m)\s*f?(?:$|[^A-Z0-9])", re.IGNORECASE)
CAP_VALUE_EURO_RX = re.compile(r"(?:^|[^A-Z0-9.])(\d+)(p|n|u|µ|μ|m)(\d+)(?:f)?(?:$|[^A-Z0-9])", re.IGNORECASE)
BULK_FP_HINT_RX = re.compile(r"(?:ELEC|TANT|1210|1206|2220|RADIAL|CASE_[ABCD]|SMD_D\d)", re.IGNORECASE)

ADVISORY_DECOUPLING_DIST_MM = 3.0


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _parse_capacitance_uf(raw_val: str) -> Optional[float]:
    s = str(raw_val or "").strip()
    if not s:
        return None
    m_euro = CAP_VALUE_EURO_RX.search(s)
    if m_euro:
        num = float(f"{m_euro.group(1)}.{m_euro.group(3)}")
        unit = m_euro.group(2).lower()
    else:
        m = CAP_VALUE_RX.search(s)
        if not m:
            return None
        num = float(m.group(1))
        unit = (m.group(2) or "").lower()
    if unit == "p":
        return num * 1e-6
    if unit == "n":
        return num * 1e-3
    if unit in ("u", "µ", "μ"):
        return num
    if unit == "m":
        return num * 1e3
    return None


def _pad_edge_dist(pa: Dict[str, Any], pb: Dict[str, Any]) -> Optional[float]:
    if None in (pa.get("xMm"), pa.get("yMm"), pb.get("xMm"), pb.get("yMm"), pa.get("widthMm"), pa.get("heightMm"), pb.get("widthMm"), pb.get("heightMm")):
        return None
    dx = max(0.0, abs(float(pa["xMm"]) - float(pb["xMm"])) - 0.5 * (float(pa["widthMm"]) + float(pb["widthMm"])))
    dy = max(0.0, abs(float(pa["yMm"]) - float(pb["yMm"])) - 0.5 * (float(pa["heightMm"]) + float(pb["heightMm"])))
    return _r4(math.hypot(dx, dy))


def _is_power_net(net: str, declared_roles: Optional[Dict[str, Any]] = None) -> bool:
    if not net:
        return False
    if declared_roles and net in declared_roles:
        entry = declared_roles[net]
        r = str((entry if isinstance(entry, str) else entry.get("role")) or "").strip().lower()
        return r in ("power_rail", "power", "pwr", "local_decoupling", "decoupling")
    return bool(POWER_NET_RX.match(net)) and not bool(GND_NET_RX.match(net))


def _is_gnd_net(net: str, declared_roles: Optional[Dict[str, Any]] = None) -> bool:
    if not net:
        return False
    if declared_roles and net in declared_roles:
        entry = declared_roles[net]
        r = str((entry if isinstance(entry, str) else entry.get("role")) or "").strip().lower()
        return r in ("ground", "gnd")
    return bool(GND_NET_RX.match(net))


def _extract_confirmed_pairs(
    snap: Dict[str, Any],
    constraints_rep: Optional[Dict[str, Any]],
    declared_pairs: Optional[Sequence[Dict[str, Any]]],
    allow_shared_caps: Optional[Sequence[str]],
) -> Tuple[List[Dict[str, Any]], Set[str]]:
    """Extract confirmed pin-to-cap decoupling pairings and authorized shared cap designators."""
    pairs: List[Dict[str, Any]] = []
    shared_caps: Set[str] = {str(c).strip() for c in (allow_shared_caps or []) if str(c).strip()}
    seen: Set[Tuple[str, str]] = set()

    def _add_pair(ic_pad: str, cap_des: str, cap_pwr_pad: str, cap_gnd_pad: str, source: str, allow_shared: bool = False) -> None:
        key = (ic_pad, cap_des)
        if not ic_pad or not cap_des or key in seen:
            return
        seen.add(key)
        if allow_shared:
            shared_caps.add(cap_des)
        pairs.append(
            {
                "icPowerPad": ic_pad,
                "capDesignator": cap_des,
                "capPowerPad": cap_pwr_pad,
                "capGndPad": cap_gnd_pad,
                "source": source,
                "allowShared": allow_shared,
            }
        )

    def _ingest_list(items: Any, source: str) -> None:
        if not isinstance(items, list):
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            ic_p = str(it.get("icPowerPad") or it.get("icPin") or it.get("powerPin") or "").strip()
            cap_p = str(it.get("capPowerPad") or "").strip()
            cap_d = str(it.get("capDesignator") or it.get("capacitor") or it.get("cap") or (cap_p.split(".", 1)[0] if "." in cap_p else "")).strip()
            cap_g = str(it.get("capGndPad") or "").strip()
            allow_sh = bool(it.get("allowShared") or it.get("sharedAllowed") or it.get("shared"))
            if ic_p and cap_d:
                _add_pair(ic_p, cap_d, cap_p, cap_g, str(it.get("source") or source), allow_sh)
            elif cap_d and allow_sh and isinstance(it.get("icPowerPads"), list):
                for ip in it["icPowerPads"]:
                    if isinstance(ip, str) and ip.strip():
                        _add_pair(ip.strip(), cap_d, cap_p, cap_g, str(it.get("source") or source), True)

    _ingest_list(snap.get("decouplingPairs"), "snapshot.decouplingPairs")
    _ingest_list(declared_pairs, "explicit_declared_pairs")
    dec_cfg = snap.get("decouplingConfig")
    if isinstance(dec_cfg, dict):
        for sc in dec_cfg.get("sharedCaps") or []:
            if isinstance(sc, str) and sc.strip():
                shared_caps.add(sc.strip())

    # Also extract confirmed decoupling pairs from active constraints (`pad_pair` between C* and U*/IC*)
    if isinstance(constraints_rep, dict):
        for c in constraints_rep.get("constraints") or []:
            app = c.get("applicability") or {}
            if not app.get("active") or str(c.get("confirmationStatus") or "").strip().lower() == "waived":
                continue
            t = c.get("target") or {}
            if str(t.get("kind") or "").lower() != "pad_pair":
                continue
            method = str(c.get("measurementMethod") or "").lower()
            if method not in ("pad_center_to_center", "pad_edge_to_edge", "routed_copper_path"):
                continue
            ref = t.get("ref")
            fa, fb = "", ""
            if isinstance(ref, dict):
                fa = str(ref.get("from") or "").strip()
                fb = str(ref.get("to") or "").strip()
            elif isinstance(ref, list) and len(ref) == 2:
                fa, fb = str(ref[0] or "").strip(), str(ref[1] or "").strip()
            if "." in fa and "." in fb:
                da, db = fa.split(".", 1)[0], fb.split(".", 1)[0]
                if CAP_REF_RX.match(da) and IC_REF_RX.match(db):
                    _add_pair(fb, da, fa, "", f"constraint:{c.get('id')}", bool(c.get("allowShared")))
                elif CAP_REF_RX.match(db) and IC_REF_RX.match(da):
                    _add_pair(fa, db, fb, "", f"constraint:{c.get('id')}", bool(c.get("allowShared")))
    return pairs, shared_caps


def analyze_decoupling_pairing(
    snapshot_or_path: Any,
    *,
    constraints_rep: Optional[Dict[str, Any]] = None,
    declared_pairs: Optional[Sequence[Dict[str, Any]]] = None,
    allow_shared_caps: Optional[Sequence[str]] = None,
    declared_roles: Optional[Dict[str, Any]] = None,
    stage: str = "CP4",
    advisory_distance_mm: float = ADVISORY_DECOUPLING_DIST_MM,
    tol_mm: float = DEFAULT_CONNECT_TOL_MM,
) -> Dict[str, Any]:
    """
    Analyze decoupling capacitor-to-supply-pin pairings, detect ambiguities,
    bulk-cap substitutions, near-pad-long-detour routes, and open capacitor GND.
    """
    st = str(stage or "CP4").strip().upper()
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    comps = [c for c in sorted(snap.get("components") or [], key=lambda x: x["designator"]) if not c.get("dnp")]
    comp_by_des = {c["designator"]: c for c in comps}
    pads_by_net, pads_by_ref = _build_pad_catalog(snap)
    supports = snap["completeness"]["supportsAnalysis"]
    vertical_supported = bool(supports.get("verticalViaLength"))

    confirmed_raw, shared_cap_set = _extract_confirmed_pairs(snap, constraints_rep, declared_pairs, allow_shared_caps)
    confirmed_ic_pads = {p["icPowerPad"] for p in confirmed_raw}

    # Honor snap["netRoles"] (dict or list) when standalone decoupling-audit is called without explicit declared_roles!
    eff_declared_roles: Optional[Dict[str, Any]] = None
    if isinstance(declared_roles, dict):
        eff_declared_roles = declared_roles
    elif isinstance(declared_roles, list):
        eff_declared_roles = {str(it["net"]).strip(): it for it in declared_roles if isinstance(it, dict) and it.get("net")}
    elif isinstance(snap.get("netRoles"), dict):
        eff_declared_roles = snap["netRoles"]
    elif isinstance(snap.get("netRoles"), list):
        eff_declared_roles = {str(it["net"]).strip(): it for it in snap["netRoles"] if isinstance(it, dict) and it.get("net")}

    # 1) Identify all IC supply pins requiring decoupling (NEVER silently drop unnamed second VDD pins!)
    non_supply_ties = {str(x).strip() for x in (snap.get("nonSupplyTiePins") or []) if str(x).strip()}
    supply_pins: List[Dict[str, Any]] = []
    for c in comps:
        des = c["designator"]
        if not IC_REF_RX.match(des):
            continue
        for p in c.get("pads") or []:
            net = p.get("net") or ""
            if not _is_power_net(net, eff_declared_roles):
                continue
            pname = str(p.get("pinName") or "")
            prole = str(p.get("pinRole") or "")
            ptext = f"{pname} {prole}".strip()
            pref = f"{des}.{p['pad']}"
            # Skip explicitly tagged non-supply logic ties (e.g., RESET/EN/BOOT tied to VCC) unless explicitly paired!
            if pref in non_supply_ties and pref not in confirmed_ic_pads:
                continue
            if ptext and NON_SUPPLY_TIE_PIN_RX.search(ptext) and not POWER_PIN_NAME_RX.search(ptext) and pref not in confirmed_ic_pads:
                continue
            supply_pins.append(
                {
                    "ref": pref,
                    "designator": des,
                    "pad": p["pad"],
                    "net": net,
                    "pinName": pname,
                    "pinRole": prole,
                    "explicitPowerPin": bool(ptext and POWER_PIN_NAME_RX.search(ptext)),
                    "layer": p["layer"],
                    "layers": list(p.get("layers") or [p["layer"]]),
                    "xMm": p.get("xMm"),
                    "yMm": p.get("yMm"),
                    "widthMm": p.get("widthMm"),
                    "heightMm": p.get("heightMm"),
                }
            )

    # 2) Identify bypass capacitors (2-pin C* bridging a power net <-> GND net) & classify local vs bulk!
    local_caps: List[Dict[str, Any]] = []
    bulk_caps: List[Dict[str, Any]] = []
    cap_by_des: Dict[str, Dict[str, Any]] = {}

    for c in comps:
        des = c["designator"]
        if not CAP_REF_RX.match(des):
            continue
        cpads = c.get("pads") or []
        if len(cpads) != 2:
            continue
        p1, p2 = cpads[0], cpads[1]
        n1, n2 = p1.get("net") or "", p2.get("net") or ""
        pwr_pad, gnd_pad = None, None
        if _is_power_net(n1, eff_declared_roles) and _is_gnd_net(n2, eff_declared_roles):
            pwr_pad, gnd_pad = p1, p2
        elif _is_power_net(n2, eff_declared_roles) and _is_gnd_net(n1, eff_declared_roles):
            pwr_pad, gnd_pad = p2, p1
        else:
            continue

        val_str = str(c.get("value") or "")
        cap_uf = _parse_capacitance_uf(val_str)
        is_bulk = bool(c.get("bulkCap") is True) or (cap_uf is not None and cap_uf >= 4.7) or (cap_uf is None and bool(BULK_FP_HINT_RX.search(c.get("footprint", ""))))
        crec = {
            "designator": des,
            "value": val_str,
            "capacitanceUf": _r4(cap_uf) if cap_uf is not None else None,
            "capClass": "bulk_storage" if is_bulk else "local_decoupling",
            "powerNet": pwr_pad["net"],
            "gndNet": gnd_pad["net"],
            "powerPadRef": f"{des}.{pwr_pad['pad']}",
            "gndPadRef": f"{des}.{gnd_pad['pad']}",
            "powerPad": pwr_pad,
            "gndPad": gnd_pad,
            "footprint": c.get("footprint", ""),
        }
        cap_by_des[des] = crec
        if is_bulk:
            bulk_caps.append(crec)
        else:
            local_caps.append(crec)

    if not supply_pins:
        return {
            "ok": True,
            "schemaVersion": DECOUPLING_SCHEMA_VERSION,
            "stage": st,
            "decouplingStatus": "not_applicable",
            "requiredPowerPinCount": 0,
            "confirmedPairCount": 0,
            "unpairedPins": [],
            "ambiguousItems": [],
            "conflicts": [],
            "bulkCapCandidates": [
                {"designator": b["designator"], "powerNet": b["powerNet"], "value": b["value"], "capacitanceUf": b["capacitanceUf"]}
                for b in bulk_caps
            ],
            "pairings": [],
            "candidatePairings": [],
            "advisories": [],
            "cp4Findings": [],
        }

    # Build CP4 copper graphs & connected GND fills on demand
    tracks_by_net: Dict[str, List[Dict[str, Any]]] = {}
    arcs_by_net: Dict[str, List[Dict[str, Any]]] = {}
    vias_by_net: Dict[str, List[Dict[str, Any]]] = {}
    if st == "CP4" and supports.get("traceAudit"):
        for tr in snap.get("tracks") or []:
            if tr.get("net"):
                tracks_by_net.setdefault(tr["net"], []).append(tr)
        for ar in snap.get("arcs") or []:
            if ar.get("net"):
                arcs_by_net.setdefault(ar["net"], []).append(ar)
        for vi in snap.get("vias") or []:
            if vi.get("net"):
                vias_by_net.setdefault(vi["net"], []).append(vi)

    graph_cache: Dict[str, Tuple[Any, Dict[str, List[int]]]] = {}

    def _get_graph(net: str) -> Tuple[Any, Dict[str, List[int]]]:
        if net not in graph_cache:
            g, pnm, _ = _build_net_graph(
                net,
                pads_by_net.get(net, []),
                tracks_by_net.get(net, []),
                arcs_by_net.get(net, []),
                vias_by_net.get(net, []),
                snap.get("stackup"),
                vertical_supported,
                tol_mm,
            )
            graph_cache[net] = (g, pnm)
        return graph_cache[net]

    # Only trust filledCopper plane connectivity when copper pours are rebuilt & verified (`copperFillAudit`)!
    filled = (
        [fc for fc in (snap.get("filledCopper") or []) if len(_polygon_from_region(fc)) >= 3]
        if supports.get("copperFillAudit")
        else []
    )
    fill_polys = {fc["id"]: _polygon_from_region(fc) for fc in filled}
    fill_holes = {fc["id"]: [h for h in (fc.get("holes") or []) if len(h) >= 3] for fc in filled if fc.get("holes")}

    def _measure_pair_cp3_cp4(pp: Dict[str, Any], crec: Dict[str, Any]) -> Dict[str, Any]:
        cp = crec["powerPad"]
        cg = crec["gndPad"]
        p_dist = (
            _r4(_dist((pp["xMm"], pp["yMm"]), (cp["xMm"], cp["yMm"])))
            if None not in (pp.get("xMm"), pp.get("yMm"), cp.get("xMm"), cp.get("yMm"))
            else None
        )
        e_dist = _pad_edge_dist(pp, cp)
        res: Dict[str, Any] = {
            "supplyPadCenterDistanceMm": p_dist,
            "supplyPadEdgeDistanceMm": e_dist,
            "supplyCopperPathMm": None,
            "supplyCopperDetourRatio": None,
            "supplyCopperStatus": "cp3_not_routed" if st == "CP3" else "unverified",
            "groundReturnMm": None,
            "groundReturnStatus": "cp3_not_routed" if st == "CP3" else "unverified",
            "issues": [],
        }

        if p_dist is not None and p_dist > advisory_distance_mm + 1e-6:
            res["issues"].append(
                {
                    "code": "DECOUPLING_ADVISORY_DISTANCE_EXCEEDED",
                    "severity": "advisory",
                    "isHardLimit": False,
                    "measuredMm": p_dist,
                    "advisoryMm": advisory_distance_mm,
                    "message": (
                        f"Advisory: decoupling cap '{crec['designator']}' is {p_dist:.2f} mm from supply pin '{pp['ref']}' "
                        f"(> {advisory_distance_mm} mm guideline; unconfirmed guideline is not a hard constraint)"
                    ),
                }
            )

        if st != "CP4" or not supports.get("traceAudit"):
            return res

        # CP4: actual supply copper path from cap power pad -> IC power pad
        pnet = pp["net"]
        gp, pnm_p = _get_graph(pnet)
        ic_cands = [x for x in (pads_by_ref.get(pp["ref"]) or []) if x["net"] == pnet]
        cap_cands = [x for x in (pads_by_ref.get(crec["powerPadRef"]) or []) if x["net"] == pnet]
        ic_nodes = [nid for x in ic_cands for nid in pnm_p.get(x["uid"], [])]
        cap_nodes = [nid for x in cap_cands for nid in pnm_p.get(x["uid"], [])]
        sp_pwr = gp.shortest_path(cap_nodes, ic_nodes, vertical_supported)
        if sp_pwr is not None:
            sc_mm = float(sp_pwr["shortestConnectedPathMm"])
            res["supplyCopperPathMm"] = _r4(sc_mm)
            res["supplyCopperStatus"] = "connected"
            if p_dist is not None and p_dist > 1e-4:
                ratio = _r4(sc_mm / p_dist)
                res["supplyCopperDetourRatio"] = ratio
                if sc_mm > max(5.0, p_dist * 2.5):
                    res["issues"].append(
                        {
                            "code": "NEAR_PAD_LONG_COPPER_DETOUR",
                            "severity": "warning",
                            "isHardLimit": False,
                            "padDistanceMm": p_dist,
                            "copperPathMm": _r4(sc_mm),
                            "detourRatio": ratio,
                            "message": (
                                f"Decoupling cap '{crec['designator']}' is geometrically near '{pp['ref']}' ({p_dist:.2f} mm) "
                                f"but routed supply copper detours to {sc_mm:.2f} mm ({ratio}x)"
                            ),
                        }
                    )
        else:
            # Check whether both pads connect through a shared power-net filledCopper plane (e.g. 4L inner power plane)
            pwr_fills = [fc for fc in filled if fc.get("net") == pnet]
            plane_connected_pwr = False
            if pwr_fills:
                def _reaches_pwr_fill(start_nids: Sequence[int], pad_obj: Dict[str, Any]) -> Set[str]:
                    hit_fids: Set[str] = set()
                    p_pt = (pad_obj.get("xMm"), pad_obj.get("yMm"))
                    p_lys = set(pad_obj.get("layers") or [pad_obj.get("layer") or "top"])
                    if None not in p_pt:
                        for fc in pwr_fills:
                            if fc["layer"] in p_lys and _point_in_fill(p_pt, fill_polys[fc["id"]], fill_holes.get(fc["id"]), tol=0.05):
                                hit_fids.add(fc["id"])
                    seen_n = set(start_nids)
                    q_n = list(start_nids)
                    while q_n:
                        u = q_n.pop(0)
                        nd = gp.nodes[u]
                        for fc in pwr_fills:
                            if fc["layer"] == nd["layer"] and _point_in_fill((nd["xMm"], nd["yMm"]), fill_polys[fc["id"]], fill_holes.get(fc["id"]), tol=0.05):
                                hit_fids.add(fc["id"])
                        for ed in gp.adj.get(u, []):
                            v = ed["to"]
                            if v not in seen_n:
                                seen_n.add(v)
                                q_n.append(v)
                    return hit_fids

                if _reaches_pwr_fill(cap_nodes, cp) & _reaches_pwr_fill(ic_nodes, pp):
                    plane_connected_pwr = True

            if plane_connected_pwr:
                res["supplyCopperStatus"] = "connected_via_power_plane"
            else:
                res["supplyCopperStatus"] = "open_or_unrouted"
                res["issues"].append(
                    {
                        "code": "CAP_SUPPLY_PATH_OPEN",
                        "severity": "error",
                        "isHardLimit": False,
                        "message": f"Decoupling cap '{crec['designator']}' has no routed copper or power-plane path to '{pp['ref']}' on '{pnet}'",
                    }
                )

        # CP4: actual capacitor GND pad return continuity (catches floating/open GND!)
        gnet = crec["gndNet"]
        cg_pt = (cg.get("xMm"), cg.get("yMm"))
        if None not in cg_pt and gnet:
            cg_layers = set(cg.get("layers") or [cg.get("layer") or "top"])
            direct_fill = any(
                fc.get("net") == gnet and fc["layer"] in cg_layers and _point_in_fill(cg_pt, fill_polys[fc["id"]], fill_holes.get(fc["id"]), tol=0.05)
                for fc in filled
            )
            if direct_fill:
                res["groundReturnMm"] = 0.0
                res["groundReturnStatus"] = "direct_gnd_plane"
            else:
                gg, pnm_g = _get_graph(gnet)
                cg_cands = [x for x in (pads_by_ref.get(crec["gndPadRef"]) or []) if x["net"] == gnet]
                start_g = [nid for x in cg_cands for nid in pnm_g.get(x["uid"], [])]
                # Reachable GND fill OR GND via connecting to a GND fill OR another IC GND pad
                goal_nodes: Set[int] = set()
                for nid, nd in enumerate(gg.nodes):
                    npt = (nd["xMm"], nd["yMm"])
                    nly = nd["layer"]
                    if any(fc.get("net") == gnet and fc["layer"] == nly and _point_in_fill(npt, fill_polys[fc["id"]], fill_holes.get(fc["id"]), tol=0.05) for fc in filled):
                        goal_nodes.add(nid)
                # Also allow reaching IC's own GND pad(s) directly via copper track
                ic_comp = comp_by_des.get(pp["designator"], {})
                for ip in ic_comp.get("pads") or []:
                    if ip.get("net") == gnet:
                        for xp in pads_by_ref.get(f"{pp['designator']}.{ip['pad']}") or []:
                            goal_nodes.update(pnm_g.get(xp["uid"], []))
                goal_nodes -= set(start_g)

                if start_g and goal_nodes:
                    pq = [(0.0, sn) for sn in start_g]
                    best_d = {sn: 0.0 for sn in start_g}
                    hit_d: Optional[float] = None
                    while pq:
                        d, u = heapq.heappop(pq)
                        if d > best_d.get(u, float("inf")):
                            continue
                        if u in goal_nodes:
                            hit_d = d
                            break
                        for ed in gg.adj.get(u, []):
                            v = ed["to"]
                            nd_v = round(d + float(ed["lengthMm"]), 9)
                            if nd_v < best_d.get(v, float("inf")):
                                best_d[v] = nd_v
                                heapq.heappush(pq, (nd_v, v))
                    if hit_d is not None:
                        res["groundReturnMm"] = _r4(hit_d)
                        res["groundReturnStatus"] = "routed_to_gnd_return"
                    else:
                        res["groundReturnStatus"] = "open_or_floating_gnd"
                        res["issues"].append(
                            {
                                "code": "CAP_GND_OPEN_OR_FLOATING",
                                "severity": "error",
                                "isHardLimit": False,
                                "capDesignator": crec["designator"],
                                "capGndPad": crec["gndPadRef"],
                                "message": f"Decoupling cap '{crec['designator']}' GND pad '{crec['gndPadRef']}' has NO routed return to GND plane or IC GND",
                            }
                        )
                else:
                    res["groundReturnStatus"] = "open_or_floating_gnd"
                    res["issues"].append(
                        {
                            "code": "CAP_GND_OPEN_OR_FLOATING",
                            "severity": "error",
                            "isHardLimit": False,
                            "capDesignator": crec["designator"],
                            "capGndPad": crec["gndPadRef"],
                            "message": f"Decoupling cap '{crec['designator']}' GND pad '{crec['gndPadRef']}' is floating/unrouted",
                        }
                    )
        return res

    # 3) Validate confirmed pairings & detect unauthorized cap reuse or bulk-cap misuse
    pin_by_ref = {pp["ref"]: pp for pp in supply_pins}
    confirmed_pairings: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    advisories: List[Dict[str, Any]] = []
    cp4_findings: List[Dict[str, Any]] = []
    cap_usage_confirmed: Dict[str, List[str]] = {}
    paired_pin_refs: Set[str] = set()

    for cp_spec in confirmed_raw:
        ic_ref = cp_spec["icPowerPad"]
        cap_des = cp_spec["capDesignator"]
        pp = pin_by_ref.get(ic_ref)
        crec = cap_by_des.get(cap_des)
        if pp is None or crec is None:
            conflicts.append(
                {
                    "code": "INVALID_DECOUPLING_PAIR_REFERENCE",
                    "icPowerPad": ic_ref,
                    "capDesignator": cap_des,
                    "message": f"Confirmed decoupling pair ({ic_ref} <-> {cap_des}) references missing supply pin or non-bypass capacitor",
                }
            )
            continue
        if pp["net"] != crec["powerNet"]:
            conflicts.append(
                {
                    "code": "DECOUPLING_POWER_DOMAIN_MISMATCH",
                    "icPowerPad": ic_ref,
                    "pinNet": pp["net"],
                    "capDesignator": cap_des,
                    "capNet": crec["powerNet"],
                    "message": f"Supply pin '{ic_ref}' ({pp['net']}) and cap '{cap_des}' ({crec['powerNet']}) are on different power domains",
                }
            )
            continue

        cap_usage_confirmed.setdefault(cap_des, []).append(ic_ref)
        paired_pin_refs.add(ic_ref)
        meas = _measure_pair_cp3_cp4(pp, crec)
        for iss in meas["issues"]:
            if iss["severity"] == "advisory":
                advisories.append(iss)
            else:
                cp4_findings.append({"icPowerPad": ic_ref, "capDesignator": cap_des, **iss})

        confirmed_pairings.append(
            {
                "icPowerPad": ic_ref,
                "powerNet": pp["net"],
                "capDesignator": cap_des,
                "capPowerPad": crec["powerPadRef"],
                "capGndPad": crec["gndPadRef"],
                "capClass": crec["capClass"],
                "capValue": crec["value"],
                "capacitanceUf": crec["capacitanceUf"],
                "confirmed": True,
                "sharedAuthorized": cap_des in shared_cap_set or bool(cp_spec.get("allowShared")),
                "source": cp_spec["source"],
                **meas,
            }
        )

    # Only flag bulk_storage as a substitution conflict when the supply pin has NO confirmed local_decoupling cap in parallel!
    pins_with_local_cap = {
        p["icPowerPad"]
        for p in confirmed_pairings
        if p["capClass"] == "local_decoupling"
    }
    for p in confirmed_pairings:
        if p["capClass"] == "bulk_storage" and p["icPowerPad"] not in pins_with_local_cap:
            conflicts.append(
                {
                    "code": "BULK_CAP_USED_AS_LOCAL_DECOUPLING",
                    "icPowerPad": p["icPowerPad"],
                    "capDesignator": p["capDesignator"],
                    "value": p["capValue"],
                    "capacitanceUf": p["capacitanceUf"],
                    "message": (
                        f"Bulk storage capacitor '{p['capDesignator']}' ({p['capValue']}) cannot substitute "
                        f"for local high-frequency decoupling on '{p['icPowerPad']}'"
                    ),
                }
            )

    for cap_des, used_pins in sorted(cap_usage_confirmed.items()):
        if len(used_pins) > 1 and cap_des not in shared_cap_set:
            conflicts.append(
                {
                    "code": "UNAUTHORIZED_SHARED_DECOUPLING_CAP",
                    "capDesignator": cap_des,
                    "icPowerPads": used_pins,
                    "message": (
                        f"Capacitor '{cap_des}' is assigned to multiple supply pins {used_pins} without "
                        "explicit shared-capacitor authorization (`allowShared`)"
                    ),
                }
            )

    # 4) For unpaired supply pins, generate reviewable candidate pairings (strictly 1-to-1 unless shared authorized)
    #    and surface ambiguity whenever pins compete for the same nearest local cap or lack a dedicated local cap!
    unpaired_pins = [pp for pp in supply_pins if pp["ref"] not in paired_pin_refs]
    candidate_pairings: List[Dict[str, Any]] = []
    ambiguous_items: List[Dict[str, Any]] = []

    used_caps_exclusive = {c for c, pins in cap_usage_confirmed.items() if c not in shared_cap_set}
    nearest_cap_claimants: Dict[str, List[Tuple[str, float]]] = {}

    for pp in unpaired_pins:
        rail_caps = [
            c for c in local_caps
            if c["powerNet"] == pp["net"] and c["designator"] not in used_caps_exclusive
        ]
        rail_bulk = [b for b in bulk_caps if b["powerNet"] == pp["net"]]

        ranked_cands: List[Tuple[float, Dict[str, Any]]] = []
        for c in rail_caps:
            if None not in (pp.get("xMm"), pp.get("yMm"), c["powerPad"].get("xMm"), c["powerPad"].get("yMm")):
                d = _dist((pp["xMm"], pp["yMm"]), (c["powerPad"]["xMm"], c["powerPad"]["yMm"]))
                ranked_cands.append((d, c))
        ranked_cands.sort(key=lambda x: (x[0], x[1]["designator"]))

        if not ranked_cands:
            reason = (
                f"No available local decoupling cap on rail '{pp['net']}' "
                f"(only bulk storage cap(s) {[b['designator'] for b in rail_bulk]} present)"
                if rail_bulk
                else f"No local decoupling capacitor found on power rail '{pp['net']}'"
            )
            ambiguous_items.append(
                {
                    "code": "NO_DEDICATED_LOCAL_DECOUPLING_CAP",
                    "icPowerPad": pp["ref"],
                    "powerNet": pp["net"],
                    "bulkCapsPresent": [b["designator"] for b in rail_bulk],
                    "reason": reason,
                }
            )
            continue

        best_d, best_c = ranked_cands[0]
        nearest_cap_claimants.setdefault(best_c["designator"], []).append((pp["ref"], _r4(best_d)))

        # Flag ambiguity if two candidate caps are nearly equidistant to this pin
        if len(ranked_cands) >= 2 and abs(ranked_cands[1][0] - best_d) <= 1.0:
            ambiguous_items.append(
                {
                    "code": "MULTIPLE_NEARBY_DECOUPLING_CANDIDATES",
                    "icPowerPad": pp["ref"],
                    "powerNet": pp["net"],
                    "candidates": [
                        {"capDesignator": c["designator"], "distanceMm": _r4(d), "value": c["value"]}
                        for d, c in ranked_cands[:3]
                    ],
                    "reason": f"Multiple local caps lie within 1.0 mm of each other near '{pp['ref']}'; confirm pairing explicitly",
                }
            )

        meas = _measure_pair_cp3_cp4(pp, best_c)
        for iss in meas["issues"]:
            if iss["severity"] == "advisory":
                advisories.append(iss)
            else:
                cp4_findings.append({"icPowerPad": pp["ref"], "capDesignator": best_c["designator"], "candidateOnly": True, **iss})

        candidate_pairings.append(
            {
                "icPowerPad": pp["ref"],
                "powerNet": pp["net"],
                "capDesignator": best_c["designator"],
                "capPowerPad": best_c["powerPadRef"],
                "capGndPad": best_c["gndPadRef"],
                "capClass": best_c["capClass"],
                "capValue": best_c["value"],
                "capacitanceUf": best_c["capacitanceUf"],
                "confirmed": False,
                "basis": ["power_domain_match", "local_cap_class", "nearest_pad_distance"],
                "alternatives": [
                    {"capDesignator": c["designator"], "distanceMm": _r4(d), "value": c["value"]}
                    for d, c in ranked_cands[1:3]
                ],
                **meas,
            }
        )

    # Detect multi-pin contention for the same nearest capacitor (cannot silently double-assign!)
    for cap_des, claimants in sorted(nearest_cap_claimants.items()):
        if len(claimants) > 1:
            if cap_des in shared_cap_set:
                advisories.append(
                    {
                        "code": "AUTHORIZED_SHARED_CAP_CANDIDATE",
                        "severity": "advisory",
                        "isHardLimit": False,
                        "capDesignator": cap_des,
                        "icPowerPads": [x[0] for x in claimants],
                        "message": f"Capacitor '{cap_des}' is explicitly authorized for sharing across {[x[0] for x in claimants]}",
                    }
                )
            else:
                ambiguous_items.append(
                    {
                        "code": "SHARED_CAP_CONTENTION_UNCONFIRMED",
                        "capDesignator": cap_des,
                        "claimants": [{"icPowerPad": r, "distanceMm": d} for r, d in claimants],
                        "reason": (
                            f"Multiple supply pins {[r for r, _ in claimants]} share nearest cap '{cap_des}' "
                            "without shared-cap authorization; confirm 1-to-1 pairing or authorize sharing"
                        ),
                    }
                )

    req_cnt = len(supply_pins)
    conf_cnt = len(confirmed_pairings)
    # Count DISTINCT covered supply pins so parallel local caps (e.g. 100nF + 1uF on one VDD pin) pass cleanly!
    if req_cnt > 0 and len(unpaired_pins) == 0 and not conflicts:
        dec_status = "verified_paired"
    elif ambiguous_items or conflicts:
        dec_status = "ambiguous_review_required"
    elif conf_cnt == 0:
        dec_status = "unpaired_geometry_only"
    else:
        dec_status = "partially_paired"

    # Cannot claim decoupling passed when pairings are unconfirmed, ambiguous, or have CP4 errors!
    decoupling_verified_pass = (
        dec_status == "verified_paired"
        and not any(f.get("severity") == "error" for f in cp4_findings)
        and not any(f.get("code") == "NEAR_PAD_LONG_COPPER_DETOUR" for f in cp4_findings)
    )

    return {
        "ok": decoupling_verified_pass and len(conflicts) == 0,
        "schemaVersion": DECOUPLING_SCHEMA_VERSION,
        "stage": st,
        "stageMode": "cp3_geometry_screening" if st == "CP3" else "cp4_copper_and_return_verified",
        "decouplingStatus": dec_status,
        "decouplingPassed": decoupling_verified_pass,
        "requiredPowerPinCount": req_cnt,
        "confirmedPairCount": conf_cnt,
        "unpairedPinCount": len(unpaired_pins),
        "unpairedPins": [{"ref": p["ref"], "powerNet": p["net"], "pinName": p["pinName"]} for p in unpaired_pins],
        "ambiguousItems": ambiguous_items,
        "conflicts": conflicts,
        "sharedCapAuthorizations": sorted(shared_cap_set),
        "bulkCapCandidates": [
            {"designator": b["designator"], "powerNet": b["powerNet"], "value": b["value"], "capacitanceUf": b["capacitanceUf"]}
            for b in bulk_caps
        ],
        "pairings": confirmed_pairings,
        "candidatePairings": candidate_pairings,
        "advisories": advisories,
        "cp4Findings": cp4_findings,
    }
