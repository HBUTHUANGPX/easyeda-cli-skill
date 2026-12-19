"""
Issue #22: Reusable circuit-module template schema validator, isolated-namespace
instantiator, and mandatory review trigger engine.

Hard guarantees:
- Templates use generic role identifiers (ZERO project-specific designators) and
  publicly redistributable datasheet metadata (document version & page).
- Strictly separates evidence levels (`datasheetReference`, `ruleCheck`,
  `simulation`, `hardwareBenchVerified`) and BLOCKS any unbuilt prototype from
  claiming `hardwareBenchVerified: true` without physical bench provenance.
- Instantiating the same template twice produces strictly isolated local net
  namespaces (zero local net shorts across instances).
- Triggers mandatory human review (`reviewRequired: true`) when:
  (a) live library pinout verification (`LIB_Device`) has not been run yet,
  (b) a device is swapped to a same-name part with a DIFFERENT package/footprint,
  (c) an IMU module's axis orientation differs from the template convention.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

TEMPLATE_SCHEMA_VERSION = "pcb-circuit-template/1.0"
PROJECT_REF_RX = re.compile(r"^(?:[RCLUQDJXYF]|LED|SW|JP|TP|FB|MH|IC)\d+[A-Z]?$", re.IGNORECASE)


def _req_finite(val: Any, label: str) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{label} must be a finite number (got {val!r})")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite (got {val!r})")
    return f


def load_template(path_or_data: Any) -> Dict[str, Any]:
    if isinstance(path_or_data, (str, Path)):
        raw = json.loads(Path(path_or_data).read_text(encoding="utf-8-sig"))
    elif isinstance(path_or_data, dict):
        raw = path_or_data
    else:
        raise ValueError("Template input must be a file path or JSON object")
    if not isinstance(raw, dict):
        raise ValueError("Template root must be a JSON object")
    return raw


def validate_template(path_or_data: Any) -> Dict[str, Any]:
    """Validate a reusable circuit template against Issue #22 schema & honesty rules."""
    tpl = load_template(path_or_data)
    fails: List[Dict[str, Any]] = []
    warns: List[Dict[str, Any]] = []

    if str(tpl.get("schemaVersion") or "").strip() != TEMPLATE_SCHEMA_VERSION:
        fails.append({"code": "INVALID_SCHEMA_VERSION", "expected": TEMPLATE_SCHEMA_VERSION, "got": tpl.get("schemaVersion")})
    if not str(tpl.get("templateId") or "").strip():
        fails.append({"code": "MISSING_TEMPLATE_ID"})

    # Check redistributability flag
    if tpl.get("redistributable") is not True:
        fails.append({"code": "NOT_MARKED_REDISTRIBUTABLE", "message": "Only publicly redistributable template metadata is allowed"})

    # Check required structural sections (including keepouts!)
    for req_k in (
        "ports", "applicableDevices", "supplyRangeV", "peripherals",
        "relativePlacementConstraints", "keepouts", "sensitiveNets",
        "mandatoryChecks", "datasheetRefs",
    ):
        val = tpl.get(req_k)
        if val is None or (isinstance(val, (list, dict)) and len(val) == 0):
            fails.append({"code": f"MISSING_{req_k.upper()}", "field": req_k})

    # Validate supplyRangeV numeric ordering (0 < min <= nominal <= max)
    sr = tpl.get("supplyRangeV")
    if isinstance(sr, dict) and sr:
        try:
            s_min = _req_finite(sr.get("min"), "supplyRangeV.min")
            s_nom = _req_finite(sr.get("nominal"), "supplyRangeV.nominal")
            s_max = _req_finite(sr.get("max"), "supplyRangeV.max")
            if not (0 < s_min <= s_nom <= s_max):
                fails.append({"code": "INVALID_SUPPLY_RANGE", "supplyRangeV": sr, "message": "Requires 0 < min <= nominal <= max"})
        except ValueError as exc:
            fails.append({"code": "INVALID_SUPPLY_RANGE", "supplyRangeV": sr, "message": str(exc)})

    # Verify datasheet refs carry document, version, AND valid positive page!
    for idx, dref in enumerate(tpl.get("datasheetRefs") or []):
        if not isinstance(dref, dict):
            fails.append({"code": "INCOMPLETE_DATASHEET_REF", "index": idx, "ref": dref})
            continue
        doc_ok = isinstance(dref.get("document"), str) and bool(dref["document"].strip())
        ver_ok = isinstance(dref.get("version"), str) and bool(dref["version"].strip())
        pg = dref.get("page")
        pg_ok = (isinstance(pg, int) and not isinstance(pg, bool) and pg > 0) or (isinstance(pg, str) and bool(pg.strip()))
        if not (doc_ok and ver_ok and pg_ok):
            fails.append({"code": "INCOMPLETE_DATASHEET_REF", "index": idx, "ref": dref})

    # Forbid hardcoded project-specific designators & duplicate roleIds!
    seen_roles: Set[str] = set()
    for idx_p, p in enumerate(tpl.get("peripherals") or []):
        role = str((p or {}).get("roleId") or "").strip()
        if not role:
            fails.append({"code": "MISSING_ROLE_ID", "index": idx_p})
            continue
        if role in seen_roles:
            fails.append({"code": "DUPLICATE_ROLE_ID", "roleId": role})
        seen_roles.add(role)
        if PROJECT_REF_RX.match(role):
            fails.append({"code": "HARDCODED_PROJECT_DESIGNATOR", "roleId": role, "message": "Template must use generic roleId (e.g. R_TIMING_A), not project designator"})

    # Strict evidence-level honesty: NEVER allow unbuilt prototype or non-bool/blank bench records!
    ev = tpl.get("evidence")
    if not isinstance(ev, dict):
        fails.append({"code": "MISSING_EVIDENCE_LEDGER"})
    else:
        for req_ev in ("datasheetReference", "ruleCheck", "simulation", "hardwareBenchVerified"):
            if req_ev not in ev:
                fails.append({"code": "MISSING_EVIDENCE_FIELD", "field": req_ev})
        hw = ev.get("hardwareBenchVerified")
        if not isinstance(hw, bool):
            fails.append({"code": "INVALID_HARDWARE_BENCH_FLAG", "got": hw, "message": "hardwareBenchVerified must be a JSON boolean"})
        elif hw is True:
            bench_proof = ev.get("hardwareBenchRecord")
            if (
                not isinstance(bench_proof, dict)
                or not isinstance(bench_proof.get("boardRevision"), str) or not bench_proof["boardRevision"].strip()
                or not isinstance(bench_proof.get("testDate"), str) or not bench_proof["testDate"].strip()
                or not isinstance(bench_proof.get("labReport"), str) or not bench_proof["labReport"].strip()
            ):
                fails.append(
                    {
                        "code": "UNSUBSTANTIATED_HARDWARE_VERIFICATION_CLAIM",
                        "message": "Cannot mark hardwareBenchVerified=true without non-empty physical boardRevision, testDate, and labReport",
                    }
                )
        if not isinstance(ev.get("unverifiedItems"), list) or len(ev["unverifiedItems"]) == 0:
            if hw is not True:
                warns.append({"code": "MISSING_UNVERIFIED_ITEMS_LIST", "message": "List explicit unverifiedItems when hardwareBenchVerified is false"})

    return {
        "ok": len(fails) == 0,
        "templateId": tpl.get("templateId"),
        "schemaVersion": tpl.get("schemaVersion"),
        "fails": fails,
        "warnings": warns,
    }


def instantiate_template(
    path_or_data: Any,
    instance_prefix: str,
    port_net_map: Dict[str, str],
    *,
    selected_device: Optional[str] = None,
    selected_package: Optional[str] = None,
    imu_axis_rotation_deg: Optional[float] = None,
    live_library_verified: bool = False,
) -> Dict[str, Any]:
    """
    Instantiate a validated circuit template with strict local-net namespace
    isolation and mandatory review triggers for library lookup, package changes,
    and IMU axis changes.
    """
    tpl = load_template(path_or_data)
    val = validate_template(tpl)
    if not val["ok"]:
        raise ValueError(f"Cannot instantiate invalid template '{tpl.get('templateId')}': {val['fails']}")

    prefix = str(instance_prefix or "").strip()
    if not prefix or not re.match(r"^[A-Za-z][A-Za-z0-9_]*$", prefix):
        raise ValueError(f"Invalid instance_prefix '{instance_prefix}' (must be alphanumeric/underscore starting with letter)")

    review_triggers: List[Dict[str, Any]] = []
    if not live_library_verified:
        review_triggers.append(
            {
                "code": "LIVE_LIBRARY_PINOUT_CHECK_REQUIRED",
                "message": "Must re-query LIB_Device live and verify actual symbol/footprint pinout before schematic import",
            }
        )

    # Check package/device substitution review trigger (strict per-device (mpn, package) pairing!)
    app_devs = tpl.get("applicableDevices") or []
    pkg_by_mpn: Dict[str, Set[str]] = {}
    verified_packages: Set[str] = set()
    verified_mpns: Set[str] = set()
    for d in app_devs:
        if not isinstance(d, dict):
            continue
        mpn_u = str(d.get("mpn") or "").strip().upper()
        pkg_u = str(d.get("package") or "").strip().upper()
        if mpn_u:
            verified_mpns.add(mpn_u)
        if pkg_u:
            verified_packages.add(pkg_u)
        if mpn_u and pkg_u:
            pkg_by_mpn.setdefault(mpn_u, set()).add(pkg_u)

    primary_periph = next((p for p in (tpl.get("peripherals") or []) if isinstance(p, dict) and p.get("isPrimaryDevice")), None)
    primary_pkg = str((primary_periph or {}).get("package") or "").strip().upper()

    if selected_device and verified_mpns and selected_device.strip().upper() not in verified_mpns:
        review_triggers.append(
            {
                "code": "DEVICE_SUBSTITUTION_REVIEW_REQUIRED",
                "selectedDevice": selected_device,
                "verifiedDevices": sorted(verified_mpns),
                "message": f"Selected device '{selected_device}' is not in verified list {sorted(verified_mpns)}; human sign-off required",
            }
        )

    if selected_package:
        sel_pkg_u = selected_package.strip().upper()
        pkg_mismatch = False
        expected_pkgs: List[str] = sorted(verified_packages)
        if selected_device and selected_device.strip().upper() in pkg_by_mpn:
            dev_pkgs = pkg_by_mpn[selected_device.strip().upper()]
            expected_pkgs = sorted(dev_pkgs)
            if sel_pkg_u not in dev_pkgs:
                pkg_mismatch = True
        elif primary_pkg:
            expected_pkgs = [primary_pkg]
            if sel_pkg_u != primary_pkg:
                pkg_mismatch = True
        elif sel_pkg_u not in verified_packages:
            pkg_mismatch = True

        if pkg_mismatch:
            review_triggers.append(
                {
                    "code": "PACKAGE_FOOTPRINT_CHANGED_REVIEW_REQUIRED",
                    "selectedDevice": selected_device,
                    "selectedPackage": selected_package,
                    "verifiedPackages": expected_pkgs,
                    "message": (
                        f"Selected package '{selected_package}' differs from verified package(s) "
                        f"{expected_pkgs} for {'device ' + selected_device if selected_device else 'primary template device'}; "
                        "verify pin numbering, thermal pad, and courtyard before import"
                    ),
                }
            )

    # Check IMU axis orientation change trigger (finite non-bool + shortest wrapped angle!)
    axis_spec = tpl.get("imuAxisConvention")
    if isinstance(axis_spec, dict) and imu_axis_rotation_deg is not None:
        req_rot = _req_finite(imu_axis_rotation_deg, "imu_axis_rotation_deg")
        default_rot = _req_finite(axis_spec.get("defaultRotationDeg", 0.0), "imuAxisConvention.defaultRotationDeg")
        raw_d = abs((req_rot - default_rot) % 360.0)
        ang_d = min(raw_d, 360.0 - raw_d)
        if ang_d > 1e-3:
            review_triggers.append(
                {
                    "code": "IMU_AXIS_ORIENTATION_CHANGED_REVIEW_REQUIRED",
                    "defaultRotationDeg": default_rot,
                    "requestedRotationDeg": req_rot,
                    "boardAxisConvention": axis_spec.get("boardAxisConvention"),
                    "message": (
                        f"IMU orientation changed from template default {default_rot} deg to {req_rot} deg; "
                        "confirm axis-sign mapping in firmware and silkscreen arrow"
                    ),
                }
            )

    # Namespace-isolate every internal local net, component role, relative placement constraint, and keepout!
    if not isinstance(port_net_map, dict):
        raise ValueError("port_net_map must be a JSON object mapping port name -> net name")
    declared_ports = {str(p["name"]).strip() for p in (tpl.get("ports") or []) if isinstance(p, dict) and p.get("name")}
    missing_ports = sorted(declared_ports - set(port_net_map.keys()))
    if missing_ports:
        raise ValueError(f"Missing required port net bindings for template '{tpl['templateId']}': {missing_ports}")
    for pk in sorted(declared_ports):
        pv = port_net_map.get(pk)
        if not isinstance(pv, str) or not pv.strip():
            raise ValueError(f"Port '{pk}' must bind to a non-empty net name string (got {pv!r})")

    def _resolve_net(raw_net: str) -> str:
        rn = str(raw_net).strip()
        if rn in port_net_map:
            return str(port_net_map[rn]).strip()
        return f"{prefix}_{rn}"

    local_nets = sorted({_resolve_net(n) for n in (tpl.get("localNets") or [])})
    sensitive_nets = sorted({_resolve_net(n) for n in (tpl.get("sensitiveNets") or [])})
    components_inst = []
    for p in tpl.get("peripherals") or []:
        role = str(p["roleId"]).strip()
        components_inst.append(
            {
                "instanceRef": f"{prefix}_{role}",
                "roleId": role,
                "valueSpec": p.get("valueSpec"),
                "package": selected_package if (p.get("isPrimaryDevice") and selected_package) else p.get("package"),
                "nets": {pin: _resolve_net(net) for pin, net in (p.get("pinNetRoles") or {}).items()},
            }
        )

    rel_constraints_inst = []
    for rc in tpl.get("relativePlacementConstraints") or []:
        if isinstance(rc, dict):
            item = dict(rc)
            if rc.get("fromRole"):
                item["fromRef"] = f"{prefix}_{str(rc['fromRole']).strip()}"
            if rc.get("toRole"):
                item["toRef"] = f"{prefix}_{str(rc['toRole']).strip()}"
            rel_constraints_inst.append(item)

    keepouts_inst = []
    for ko in tpl.get("keepouts") or []:
        if isinstance(ko, dict):
            item = dict(ko)
            if ko.get("zone"):
                item["instanceZone"] = f"{prefix}_{str(ko['zone']).strip()}"
            keepouts_inst.append(item)

    return {
        "ok": len(review_triggers) == 0,
        "reviewRequired": len(review_triggers) > 0,
        "templateId": tpl["templateId"],
        "instancePrefix": prefix,
        "portsBound": {k: str(port_net_map[k]).strip() for k in sorted(declared_ports)},
        "localNets": local_nets,
        "sensitiveNets": sensitive_nets,
        "components": components_inst,
        "relativePlacementConstraints": rel_constraints_inst,
        "keepouts": keepouts_inst,
        "mandatoryChecks": list(tpl.get("mandatoryChecks") or []),
        "evidence": tpl.get("evidence"),
        "reviewTriggers": review_triggers,
    }
