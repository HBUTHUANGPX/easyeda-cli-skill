"""
Issue #26: Directed logical signal-chain tracing across series resistors (e.g.
STM32 -> CK2A -> R7(33R) -> SCK2 -> U3, or SYNC -> R10/R11 -> FS1/FS2) while
strictly preserving physical net boundaries in the per-net copper graph.

Hard guarantees:
- NEVER merges distinct electrical nets in physical connectivity.
- Reports pure planar copper length (`planarCopperMm`) separately from series
  component body spans (`componentSpanMm`) and per-segment breakdown (`sourceToSeriesMm`, etc.).
- For 1-to-N fanout chains (e.g., SYNC -> R10/R11 -> FS1/FS2), independently
  computes per-receiver length, layer changes (`viaCount`), reference layers,
  and branch points; deduplicates shared trunk copper edges ONCE in
  `totalUniquePlanarCopperMm`.
- Marks DNP series resistors as breaking the chain (`status = "broken_dnp_series"`).
- NEVER auto-traverses shunt resistors (to GND/power), decoupling capacitors,
  or unknown active devices — logs them under `blockedTraversals`.
"""

from __future__ import annotations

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
)

SIGNAL_CHAINS_SCHEMA_VERSION = "pcb-signal-chains/1.0"

RESISTOR_REF_RX = re.compile(r"^(?:R|RN)(?:\d+[A-Z]?|_[A-Z0-9_]+)$", re.IGNORECASE)
CAP_REF_RX = re.compile(r"^C(?:\d+[A-Z]?|_[A-Z0-9_]+|IN\d*|OUT\d*|BST\d*|BOOT\d*)$", re.IGNORECASE)
ACTIVE_REF_RX = re.compile(r"^(?:U|IC|Q|M|D|LED|TVS|ESD)\d*[A-Z0-9_]*$", re.IGNORECASE)
CONN_REF_RX = re.compile(r"^(?:J|CN|P|JP|CON|HDR)\d*[A-Z0-9_]*$", re.IGNORECASE)
MCU_OR_SOURCE_HINT_RX = re.compile(r"(?:MCU|STM32|CPU|SOC|HOST|CLK|TX|OUT|MASTER|DRV|SRC)", re.IGNORECASE)


def _r4(v: float) -> float:
    rv = round(float(v), 4)
    return 0.0 if rv == 0.0 else rv


def _normalize_declared_roles_map(raw_roles: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw_roles, dict):
        return raw_roles
    if isinstance(raw_roles, list):
        out: Dict[str, Any] = {}
        for item in raw_roles:
            if isinstance(item, dict) and item.get("net"):
                out[str(item["net"]).strip()] = item
        return out
    return None


def _is_power_or_gnd_net(net: str, declared_roles: Optional[Dict[str, Any]] = None) -> bool:
    if not net:
        return True
    if declared_roles and net in declared_roles:
        entry = declared_roles[net]
        if isinstance(entry, dict) and "isPowerOrGround" in entry:
            return bool(entry["isPowerOrGround"])
        r = str((entry if isinstance(entry, str) else entry.get("role")) or "").strip().lower()
        return r in ("ground", "gnd", "power_rail", "power", "pwr", "local_decoupling", "decoupling")
    return bool(GND_NET_RX.match(net) or POWER_NET_RX.match(net))


def _shortest_path_with_edges(
    g: Any,
    start_nodes: Sequence[int],
    end_nodes: Sequence[int],
    vertical_supported: bool,
) -> Optional[Dict[str, Any]]:
    """Run shortest_path plus collect unique copper edge keys traversed along the path."""
    import heapq

    if not start_nodes or not end_nodes:
        return None
    end_set = set(end_nodes)
    pq: List[Tuple[float, int, int]] = []
    best: Dict[int, Tuple[float, int]] = {}
    parent: Dict[int, Tuple[int, Dict[str, Any]]] = {}
    for s in start_nodes:
        best[s] = (0.0, 0)
        heapq.heappush(pq, (0.0, 0, s))

    goal: Optional[int] = None
    while pq:
        dist, vias, u = heapq.heappop(pq)
        if (dist, vias) > best.get(u, (float("inf"), 10**9)):
            continue
        if u in end_set:
            goal = u
            break
        for edge in g.adj.get(u, []):
            v = edge["to"]
            nd = round(dist + float(edge["lengthMm"]), 9)
            nv = vias + (1 if edge["kind"] == "via" else 0)
            if (nd, nv) < best.get(v, (float("inf"), 10**9)):
                best[v] = (nd, nv)
                parent[v] = (u, edge)
                heapq.heappush(pq, (nd, nv, v))

    if goal is None:
        return None

    node_seq = [goal]
    edge_seq: List[Dict[str, Any]] = []
    cur = goal
    while cur in parent:
        prev, ed = parent[cur]
        node_seq.append(prev)
        edge_seq.append(ed)
        cur = prev
    node_seq.reverse()
    edge_seq.reverse()

    planar_len = 0.0
    copper_edge_ids: List[int] = []
    layers_set: Set[str] = set()
    via_coords: List[Dict[str, float]] = []
    branch_coords: List[Dict[str, float]] = []

    for idx_n, nid in enumerate(node_seq):
        nd = g.nodes[nid]
        layers_set.add(nd["layer"])
        if 0 < idx_n < len(node_seq) - 1 and g.copper_degree(nid) >= 3:
            branch_coords.append({"xMm": nd["xMm"], "yMm": nd["yMm"], "layer": nd["layer"]})

    for ed in edge_seq:
        if ed["kind"] in ("track", "arc"):
            planar_len += float(ed["lengthMm"])
            if ed.get("edgeId", -1) >= 0:
                copper_edge_ids.append(int(ed["edgeId"]))
        elif ed["kind"] == "via":
            nd_to = g.nodes[ed["to"]]
            via_coords.append({"xMm": nd_to["xMm"], "yMm": nd_to["yMm"]})

    sp = g.shortest_path(start_nodes, end_nodes, vertical_supported)
    return {
        "planarCopperMm": _r4(planar_len),
        "shortestConnectedPathMm": sp["shortestConnectedPathMm"] if sp else _r4(planar_len),
        "viaCount": sp["pathViaCount"] if sp else len(via_coords),
        "layers": sorted(layers_set),
        "copperEdgeIds": copper_edge_ids,
        "viaCoordsMm": via_coords,
        "branchPoints": branch_coords,
    }


def _collect_declared_series(
    snap: Dict[str, Any],
    series_components: Optional[Sequence[Any]],
) -> Tuple[Set[str], Dict[str, Dict[str, Any]]]:
    """Return (declared_designators, meta_by_designator)."""
    out_set: Set[str] = set()
    meta: Dict[str, Dict[str, Any]] = {}

    def _ingest(items: Any) -> None:
        if not items:
            return
        if isinstance(items, dict):
            for k, v in items.items():
                des = str(k).strip()
                if des:
                    out_set.add(des)
                    meta[des] = v if isinstance(v, dict) else {"role": str(v)}
            return
        for it in items:
            if isinstance(it, str) and it.strip():
                des = it.strip()
                out_set.add(des)
                meta.setdefault(des, {"role": "series_resistor"})
            elif isinstance(it, dict):
                des = str(it.get("designator") or "").strip()
                if des:
                    out_set.add(des)
                    meta[des] = dict(it)

    _ingest(snap.get("seriesComponents"))
    for c in snap.get("components") or []:
        if c.get("seriesRole"):
            des = c["designator"]
            out_set.add(des)
            meta.setdefault(des, {"role": str(c["seriesRole"])})
    _ingest(series_components)
    return out_set, meta


def _parse_series_passives(
    snap: Dict[str, Any],
    declared_series: Set[str],
    declared_roles: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Classify 2-pin components into traversable series resistors vs blocked devices
    (DNP series resistors, shunt resistors to GND/power, capacitors, active devices).
    """
    traversable: Dict[str, Dict[str, Any]] = {}
    blocked: List[Dict[str, Any]] = []

    for c in sorted(snap.get("components") or [], key=lambda x: x["designator"]):
        des = c["designator"]
        pads = [p for p in (c.get("pads") or []) if p.get("net")]
        is_declared = des in declared_series
        is_res = bool(RESISTOR_REF_RX.match(des))
        is_cap = bool(CAP_REF_RX.match(des))
        is_active = bool(ACTIVE_REF_RX.match(des))

        if is_cap:
            if is_declared:
                blocked.append(
                    {
                        "designator": des,
                        "code": "CAPACITOR_NOT_AUTO_TRAVERSED",
                        "reason": f"Capacitor '{des}' cannot be auto-traversed as a DC series signal resistor",
                    }
                )
            elif len(pads) == 2 and pads[0]["net"] != pads[1]["net"]:
                blocked.append(
                    {
                        "designator": des,
                        "code": "DECOUPLING_OR_SERIES_CAP_BLOCKED",
                        "nets": [pads[0]["net"], pads[1]["net"]],
                        "reason": f"Capacitor '{des}' is never auto-traversed as a series resistor",
                    }
                )
            continue

        if is_active and not is_res:
            if is_declared:
                blocked.append(
                    {
                        "designator": des,
                        "code": "UNKNOWN_ACTIVE_DEVICE_BLOCKED",
                        "reason": f"Active device '{des}' is never auto-traversed in passive signal chains",
                    }
                )
            continue

        if not is_res and not is_declared:
            continue

        if len(pads) != 2:
            if is_declared:
                blocked.append(
                    {
                        "designator": des,
                        "code": "NON_TWO_PIN_SERIES_BLOCKED",
                        "padCount": len(pads),
                        "reason": f"Component '{des}' has {len(pads)} netted pads (expected 2 for series resistor)",
                    }
                )
            continue

        p1, p2 = pads[0], pads[1]
        n1, n2 = p1["net"], p2["net"]
        if n1 == n2:
            continue

        # Shunt resistor to GND or power rail MUST NEVER be traversed!
        if _is_power_or_gnd_net(n1, declared_roles) or _is_power_or_gnd_net(n2, declared_roles):
            blocked.append(
                {
                    "designator": des,
                    "code": "SHUNT_RESISTOR_BLOCKED",
                    "nets": [n1, n2],
                    "reason": f"Resistor '{des}' connects to power/ground ({n1}/{n2}) — shunt/pull resistor, never traversed",
                }
            )
            continue

        # Parallel/differential termination resistor (bridging two pins of the SAME IC/connector or a diff pair)
        # MUST NEVER be auto-traversed unless explicitly declared as a series component!
        if not is_declared:
            non_pass_n1 = {
                cc["designator"]
                for cc in (snap.get("components") or [])
                if not cc.get("dnp")
                and cc["designator"] != des
                and not RESISTOR_REF_RX.match(cc["designator"])
                and not CAP_REF_RX.match(cc["designator"])
                and any(pp.get("net") == n1 for pp in (cc.get("pads") or []))
            }
            non_pass_n2 = {
                cc["designator"]
                for cc in (snap.get("components") or [])
                if not cc.get("dnp")
                and cc["designator"] != des
                and not RESISTOR_REF_RX.match(cc["designator"])
                and not CAP_REF_RX.match(cc["designator"])
                and any(pp.get("net") == n2 for pp in (cc.get("pads") or []))
            }
            shared_devs = sorted(non_pass_n1 & non_pass_n2)
            # Also check explicit differentialPairs declared on snapshot (supporting both posNet/negNet & positiveNet/negativeNet)
            is_diff_bridge = any(
                isinstance(dp, dict)
                and {
                    str(dp.get("posNet") or dp.get("positiveNet") or "").strip(),
                    str(dp.get("negNet") or dp.get("negativeNet") or "").strip(),
                }
                == {n1, n2}
                for dp in (snap.get("differentialPairs") or [])
            )
            if shared_devs or is_diff_bridge:
                blocked.append(
                    {
                        "designator": des,
                        "code": "PARALLEL_OR_DIFF_TERMINATION_BLOCKED",
                        "nets": [n1, n2],
                        "sharedDevices": shared_devs,
                        "reason": (
                            f"Resistor '{des}' bridges parallel/differential nets ({n1} <-> {n2}) "
                            f"sharing device(s) {shared_devs or ['differentialPairs']} — shunt/termination resistor, never auto-traversed"
                        ),
                    }
                )
                continue

        span_mm = (
            _r4(_dist((p1["xMm"], p1["yMm"]), (p2["xMm"], p2["yMm"])))
            if None not in (p1.get("xMm"), p1.get("yMm"), p2.get("xMm"), p2.get("yMm"))
            else None
        )
        traversable[des] = {
            "designator": des,
            "dnp": bool(c.get("dnp")),
            "declared": is_declared,
            "value": str(c.get("value") or ""),
            "pad1": p1,
            "pad2": p2,
            "net1": n1,
            "net2": n2,
            "spanMm": span_mm,
        }
    return traversable, blocked


def _score_source_endpoint(pad: Dict[str, Any], comp: Dict[str, Any], net_degree: int) -> Tuple[int, str]:
    """Heuristic priority for picking the driving source endpoint when not explicitly declared."""
    des = comp["designator"]
    ptext = f"{pad.get('pinName') or ''} {pad.get('pinRole') or ''} {comp.get('componentRole') or ''}"
    # Lower tuple score = higher source priority
    if re.search(r"(?:^|[^A-Z])(?:TX|OUT|MOSI|SCK_OUT|MCLK_OUT|SOURCE|DRIVER|MASTER|MCU|STM32)(?:$|[^A-Z])", ptext, re.IGNORECASE):
        return (0, pad["uid"])
    if re.match(r"^U1$", des, re.IGNORECASE) or MCU_OR_SOURCE_HINT_RX.search(ptext):
        return (1, pad["uid"])
    if len(comp.get("pads") or []) >= 16:
        return (2, pad["uid"])
    if CONN_REF_RX.match(des):
        return (3, pad["uid"])
    if ACTIVE_REF_RX.match(des):
        return (4, pad["uid"])
    return (5, pad["uid"])


def analyze_signal_chains(
    snapshot_or_path: Any,
    *,
    series_components: Optional[Sequence[Any]] = None,
    declared_chains: Optional[Sequence[Dict[str, Any]]] = None,
    declared_roles: Optional[Dict[str, Any]] = None,
    tol_mm: float = DEFAULT_CONNECT_TOL_MM,
    reference_layer_lookup: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Trace directed logical signal chains across 2-pin series resistors while
    keeping physical per-net graphs strictly separate.

    `reference_layer_lookup(layer, net)` if provided returns reference layer metadata.
    """
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    comp = snap["completeness"]
    supports = comp["supportsAnalysis"]
    if not supports.get("traceAudit"):
        return {
            "ok": False,
            "verified": False,
            "schemaVersion": SIGNAL_CHAINS_SCHEMA_VERSION,
            "contentDigest": snap["contentDigest"],
            "reason": "TRACE_AUDIT_UNVERIFIED",
            "chains": [],
            "blockedTraversals": [],
            "physicalNetToChainIds": {},
        }

    vertical_supported = bool(supports.get("verticalViaLength"))
    pads_by_net, pads_by_ref = _build_pad_catalog(snap)
    comp_by_des = {c["designator"]: c for c in snap.get("components") or []}

    declared_series_set, declared_series_meta = _collect_declared_series(snap, series_components)
    eff_declared_roles = _normalize_declared_roles_map(declared_roles)
    if eff_declared_roles is None and snap.get("netRoles") is not None:
        eff_declared_roles = _normalize_declared_roles_map(snap.get("netRoles"))
    series_map, blocked_traversals = _parse_series_passives(snap, declared_series_set, eff_declared_roles)

    # Index series resistors by connected net
    series_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for srec in series_map.values():
        series_by_net.setdefault(srec["net1"], []).append(srec)
        series_by_net.setdefault(srec["net2"], []).append(srec)

    # Build per-net physical copper graphs on demand (strictly separate per physical net!)
    tracks_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for tr in snap.get("tracks") or []:
        if tr.get("net"):
            tracks_by_net.setdefault(tr["net"], []).append(tr)
    arcs_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for ar in snap.get("arcs") or []:
        if ar.get("net"):
            arcs_by_net.setdefault(ar["net"], []).append(ar)
    vias_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for vi in snap.get("vias") or []:
        if vi.get("net"):
            vias_by_net.setdefault(vi["net"], []).append(vi)

    graph_cache: Dict[str, Tuple[Any, Dict[str, List[int]]]] = {}

    def _get_net_graph(net: str) -> Tuple[Any, Dict[str, List[int]]]:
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

    def _pad_uid_for(des: str, pad_num: str, net: str) -> Optional[str]:
        base = f"{des}.{pad_num}"
        cands = [p for p in (pads_by_ref.get(base) or []) if p["net"] == net]
        return cands[0]["uid"] if cands else None

    def _segment_measure(net: str, uid_a: str, uid_b: str) -> Optional[Dict[str, Any]]:
        g, pnm = _get_net_graph(net)
        na = pnm.get(uid_a, [])
        nb = pnm.get(uid_b, [])
        res = _shortest_path_with_edges(g, na, nb, vertical_supported)
        if res is None:
            return None
        ref_layers: List[Optional[str]] = []
        if reference_layer_lookup is not None:
            for ly in res["layers"]:
                r_info = reference_layer_lookup(ly, net)
                if isinstance(r_info, dict):
                    ref_layers.append(r_info.get("referenceLayer"))
                elif isinstance(r_info, str):
                    ref_layers.append(r_info)
        res["referenceLayers"] = sorted({x for x in ref_layers if x})
        return res

    # Discover connected clusters of physical nets linked through series_map
    chain_specs: List[Dict[str, Any]] = []
    explicit_specs = list(snap.get("signalChains") or []) + list(declared_chains or [])
    covered_series: Set[str] = set()

    # Build clusters automatically from all traversable series resistors (including DNP ones so broken chains are reported!)
    visited_nets: Set[str] = set()
    auto_clusters: List[Tuple[Set[str], List[Dict[str, Any]]]] = []
    for srec in sorted(series_map.values(), key=lambda x: x["designator"]):
        if srec["designator"] in covered_series:
            continue
        start_net = srec["net1"]
        if start_net in visited_nets:
            continue
        cluster_nets: Set[str] = {start_net}
        cluster_series: Dict[str, Dict[str, Any]] = {}
        queue = [start_net]
        while queue:
            cn = queue.pop(0)
            for sr in series_by_net.get(cn, []):
                cluster_series[sr["designator"]] = sr
                other = sr["net2"] if sr["net1"] == cn else sr["net1"]
                if other not in cluster_nets:
                    cluster_nets.add(other)
                    queue.append(other)
        visited_nets |= cluster_nets
        covered_series |= set(cluster_series.keys())
        auto_clusters.append((cluster_nets, sorted(cluster_series.values(), key=lambda x: x["designator"])))

    # Map explicit chain specs by source/nets if supplied
    explicit_by_nets: Dict[frozenset, Dict[str, Any]] = {}
    for esp in explicit_specs:
        if isinstance(esp, dict):
            enets = frozenset(str(x).strip() for x in (esp.get("nets") or []) if str(x).strip())
            if enets:
                explicit_by_nets[enets] = esp

    chains_out: List[Dict[str, Any]] = []
    net_to_chains: Dict[str, List[str]] = {}

    for c_idx, (c_nets, c_series_list) in enumerate(auto_clusters, start=1):
        esp = explicit_by_nets.get(frozenset(c_nets))
        series_des_set = {s["designator"] for s in c_series_list}

        # Collect terminal (non-series-resistor, non-DNP) endpoints across all physical nets in this cluster
        terminals: List[Dict[str, Any]] = []
        for n in sorted(c_nets):
            for p in pads_by_net.get(n, []):
                if p["designator"] in series_des_set:
                    continue
                if comp_by_des.get(p["designator"], {}).get("dnp"):
                    continue
                if CAP_REF_RX.match(p["designator"]) or RESISTOR_REF_RX.match(p["designator"]):
                    # Shunt/pull passive on the net is not a logical signal receiver/source
                    continue
                terminals.append(p)

        if not terminals:
            continue

        # Determine source terminal (explicit chain source, seriesComponents sourceEndpoint/direction, or heuristic)
        source_pad: Optional[Dict[str, Any]] = None
        if esp and esp.get("source"):
            sref = str(esp["source"]).strip()
            source_pad = next((t for t in terminals if t["uid"] == sref or t["ref"] == sref or t["designator"] == sref), None)
        if source_pad is None:
            for srec in c_series_list:
                smeta = declared_series_meta.get(srec["designator"])
                if isinstance(smeta, dict):
                    src_ep = str(smeta.get("sourceEndpoint") or smeta.get("source") or "").strip()
                    if src_ep:
                        source_pad = next((t for t in terminals if t["uid"] == src_ep or t["ref"] == src_ep or t["designator"] == src_ep), None)
                        if source_pad is not None:
                            break
                    dir_nets = smeta.get("direction")
                    if isinstance(dir_nets, list) and len(dir_nets) >= 2:
                        src_net_hint = str(dir_nets[0]).strip()
                        cands_on_src = [t for t in terminals if t["net"] == src_net_hint]
                        if cands_on_src:
                            source_pad = min(cands_on_src, key=lambda t: _score_source_endpoint(t, comp_by_des[t["designator"]], 1))
                            break
        if source_pad is None:
            # Prefer a terminal sitting on a net with the most series fanout (e.g., SYNC -> R10, R11)
            def _src_key(t: Dict[str, Any]) -> Tuple[int, int, str]:
                fanout = len(series_by_net.get(t["net"], []))
                p_score, uid = _score_source_endpoint(t, comp_by_des[t["designator"]], fanout)
                return (-fanout if fanout >= 2 else 0, p_score, uid)

            source_pad = min(terminals, key=_src_key)

        sinks = [t for t in terminals if t["uid"] != source_pad["uid"]]
        if not sinks:
            continue

        chain_id = str((esp or {}).get("id") or f"chain_{c_idx}_{source_pad['net']}")

        # DFS from source_pad's net across non-DNP series resistors to reach each sink & detect DNP breaks!
        paths_out: List[Dict[str, Any]] = []
        unique_copper_edges: Dict[Tuple[str, int], float] = {}  # (physical_net, edgeId) -> lengthMm
        dnp_broken_resistors: List[str] = []

        # Helper to find route from source_pad to a target sink_pad (possibly through 0, 1, or more series resistors)
        def _trace_to_sink(sink_pad: Dict[str, Any]) -> Dict[str, Any]:
            # BFS over physical nets tracking sequence of (net, entry_uid, via_series_resistor_or_None)
            # Each hop across series resistor R goes from (cur_net, r_in_uid) --[R]--> (next_net, r_out_uid)
            queue_p: List[Tuple[str, str, List[Dict[str, Any]], List[Dict[str, Any]], Set[str]]] = [
                (source_pad["net"], source_pad["uid"], [], [], {source_pad["net"]})
            ]
            dnp_block_hit: Optional[Dict[str, Any]] = None

            while queue_p:
                cur_net, cur_uid, seg_hops, comp_hops, seen_n = queue_p.pop(0)
                if cur_net == sink_pad["net"]:
                    # Final copper segment on cur_net from cur_uid -> sink_pad["uid"]
                    seg_m = _segment_measure(cur_net, cur_uid, sink_pad["uid"])
                    all_segs = list(seg_hops)
                    all_segs.append(
                        {
                            "net": cur_net,
                            "from": cur_uid,
                            "to": sink_pad["uid"],
                            "connected": seg_m is not None,
                            "planarCopperMm": seg_m["planarCopperMm"] if seg_m else None,
                            "viaCount": seg_m["viaCount"] if seg_m else None,
                            "layers": seg_m["layers"] if seg_m else [],
                            "referenceLayers": seg_m["referenceLayers"] if seg_m else [],
                            "branchPoints": seg_m["branchPoints"] if seg_m else [],
                            "_copperEdgeIds": seg_m["copperEdgeIds"] if seg_m else [],
                        }
                    )
                    # Aggregate metrics
                    all_conn = all(s["connected"] for s in all_segs)
                    planar_sum = _r4(sum(float(s["planarCopperMm"] or 0.0) for s in all_segs)) if all_conn else None
                    comp_span_sum = _r4(sum(float(ch["spanMm"] or 0.0) for ch in comp_hops))
                    total_vias = sum(int(s["viaCount"] or 0) for s in all_segs) if all_conn else None
                    all_layers = sorted({ly for s in all_segs for ly in s["layers"]})
                    all_refs = sorted({rl for s in all_segs for rl in s["referenceLayers"]})
                    all_branches = [bp for s in all_segs for bp in s["branchPoints"]]
                    straight_mm = (
                        _r4(_dist((source_pad["xMm"], source_pad["yMm"]), (sink_pad["xMm"], sink_pad["yMm"])))
                        if None not in (source_pad.get("xMm"), source_pad.get("yMm"), sink_pad.get("xMm"), sink_pad.get("yMm"))
                        else None
                    )
                    # Record unique physical copper edges for chain-level deduplication!
                    if all_conn:
                        for s in all_segs:
                            g_s, _ = _get_net_graph(s["net"])
                            for eid in s["_copperEdgeIds"]:
                                unique_copper_edges[(s["net"], eid)] = float(g_s.copper_edges[eid]["lengthMm"])

                    clean_segs = [{k: v for k, v in s.items() if not k.startswith("_")} for s in all_segs]
                    detour_ratio = (
                        _r4((planar_sum + comp_span_sum) / straight_mm)
                        if all_conn and planar_sum is not None and straight_mm is not None and straight_mm > 1e-6
                        else None
                    )
                    return {
                        "source": source_pad["uid"],
                        "sink": sink_pad["uid"],
                        "status": "ok" if all_conn else "open_segment",
                        "openChain": not all_conn,
                        "physicalNets": [s["net"] for s in clean_segs],
                        "seriesComponents": comp_hops,
                        "planarCopperMm": planar_sum,
                        "componentSpanMm": comp_span_sum,
                        "totalPathWithComponentsMm": _r4(planar_sum + comp_span_sum) if planar_sum is not None else None,
                        "straightLineMm": straight_mm,
                        "detourRatio": detour_ratio,
                        "viaCount": total_vias,
                        "layersUsed": all_layers,
                        "referenceLayers": all_refs,
                        "branchPoints": all_branches,
                        "segments": clean_segs,
                    }

                for sr in series_by_net.get(cur_net, []):
                    other_net = sr["net2"] if sr["net1"] == cur_net else sr["net1"]
                    if other_net in seen_n:
                        continue
                    in_pad = sr["pad1"] if sr["net1"] == cur_net else sr["pad2"]
                    out_pad = sr["pad2"] if sr["net1"] == cur_net else sr["pad1"]
                    in_uid = _pad_uid_for(sr["designator"], in_pad["pad"], cur_net)
                    out_uid = _pad_uid_for(sr["designator"], out_pad["pad"], other_net)
                    if not in_uid or not out_uid:
                        continue
                    if sr["dnp"]:
                        # Only blame this DNP resistor if `other_net` actually leads to `sink_pad["net"]`!
                        def _can_reach_sink(start_n: str, target_n: str, blocked_n: Set[str]) -> bool:
                            if start_n == target_n:
                                return True
                            q_r = [start_n]
                            v_r = set(blocked_n) | {start_n}
                            while q_r:
                                cn = q_r.pop(0)
                                for sr2 in series_by_net.get(cn, []):
                                    on2 = sr2["net2"] if sr2["net1"] == cn else sr2["net1"]
                                    if on2 == target_n:
                                        return True
                                    if on2 not in v_r:
                                        v_r.add(on2)
                                        q_r.append(on2)
                            return False

                        if _can_reach_sink(other_net, sink_pad["net"], seen_n):
                            seg_before = _segment_measure(cur_net, cur_uid, in_uid)
                            dnp_block_hit = {
                                "designator": sr["designator"],
                                "fromNet": cur_net,
                                "toNet": other_net,
                                "segmentBeforeDnp": {
                                    "net": cur_net,
                                    "from": cur_uid,
                                    "to": in_uid,
                                    "planarCopperMm": seg_before["planarCopperMm"] if seg_before else None,
                                },
                            }
                        continue
                    seg_m = _segment_measure(cur_net, cur_uid, in_uid)
                    nxt_segs = list(seg_hops)
                    nxt_segs.append(
                        {
                            "net": cur_net,
                            "from": cur_uid,
                            "to": in_uid,
                            "connected": seg_m is not None,
                            "planarCopperMm": seg_m["planarCopperMm"] if seg_m else None,
                            "viaCount": seg_m["viaCount"] if seg_m else None,
                            "layers": seg_m["layers"] if seg_m else [],
                            "referenceLayers": seg_m["referenceLayers"] if seg_m else [],
                            "branchPoints": seg_m["branchPoints"] if seg_m else [],
                            "_copperEdgeIds": seg_m["copperEdgeIds"] if seg_m else [],
                        }
                    )
                    nxt_comps = list(comp_hops)
                    nxt_comps.append(
                        {
                            "designator": sr["designator"],
                            "value": sr["value"],
                            "fromPad": in_uid,
                            "toPad": out_uid,
                            "spanMm": sr["spanMm"],
                            "dnp": False,
                        }
                    )
                    queue_p.append((other_net, out_uid, nxt_segs, nxt_comps, seen_n | {other_net}))

            if dnp_block_hit is not None:
                dnp_broken_resistors.append(dnp_block_hit["designator"])
                return {
                    "source": source_pad["uid"],
                    "sink": sink_pad["uid"],
                    "status": "broken_dnp_series",
                    "openChain": True,
                    "brokenAtDesignator": dnp_block_hit["designator"],
                    "physicalNets": sorted(c_nets),
                    "seriesComponents": [{"designator": dnp_block_hit["designator"], "dnp": True}],
                    "planarCopperMm": None,
                    "componentSpanMm": None,
                    "totalPathWithComponentsMm": None,
                    "straightLineMm": _r4(_dist((source_pad["xMm"], source_pad["yMm"]), (sink_pad["xMm"], sink_pad["yMm"])))
                    if None not in (source_pad.get("xMm"), source_pad.get("yMm"), sink_pad.get("xMm"), sink_pad.get("yMm"))
                    else None,
                    "detourRatio": None,
                    "viaCount": None,
                    "layersUsed": [],
                    "referenceLayers": [],
                    "branchPoints": [],
                    "segments": [dnp_block_hit["segmentBeforeDnp"]],
                    "reason": f"Series resistor '{dnp_block_hit['designator']}' is DNP; logical signal chain is interrupted",
                }
            return {
                "source": source_pad["uid"],
                "sink": sink_pad["uid"],
                "status": "unreachable",
                "openChain": True,
                "physicalNets": sorted(c_nets),
                "seriesComponents": [],
                "planarCopperMm": None,
                "componentSpanMm": None,
                "totalPathWithComponentsMm": None,
                "straightLineMm": None,
                "detourRatio": None,
                "viaCount": None,
                "layersUsed": [],
                "referenceLayers": [],
                "branchPoints": [],
                "segments": [],
            }

        for sk in sorted(sinks, key=lambda x: x["uid"]):
            paths_out.append(_trace_to_sink(sk))

        # Total physical copper across all nets in the chain (deduplicated once per physical edge!)
        # Also include full net graph copper sum across member physical nets for transparency vs path-only unique copper
        unique_path_copper_mm = _r4(sum(unique_copper_edges.values()))
        total_nets_copper_mm = _r4(sum(_get_net_graph(n)[0].total_planar_copper_mm() for n in sorted(c_nets)))

        chain_status = (
            "broken_dnp_series"
            if any(p["status"] == "broken_dnp_series" for p in paths_out)
            else ("open_segment" if any(p["openChain"] for p in paths_out) else "ok")
        )
        chain_rec = {
            "chainId": chain_id,
            "source": source_pad["uid"],
            "sinks": [p["sink"] for p in paths_out],
            "status": chain_status,
            "openChain": chain_status != "ok",
            "physicalNets": sorted(c_nets),
            "seriesDesignators": sorted(series_des_set),
            "dnpBrokenDesignators": sorted(set(dnp_broken_resistors)),
            "totalUniquePlanarCopperMm": unique_path_copper_mm,
            "totalPhysicalNetsCopperMm": total_nets_copper_mm,
            "paths": paths_out,
        }
        chains_out.append(chain_rec)
        for pn in sorted(c_nets):
            net_to_chains.setdefault(pn, []).append(chain_id)

    ok = not any(ch["openChain"] for ch in chains_out)
    return {
        "ok": ok,
        "verified": True,
        "schemaVersion": SIGNAL_CHAINS_SCHEMA_VERSION,
        "contentDigest": snap["contentDigest"],
        "chainCount": len(chains_out),
        "chains": chains_out,
        "blockedTraversals": blocked_traversals,
        "physicalNetToChainIds": net_to_chains,
    }
