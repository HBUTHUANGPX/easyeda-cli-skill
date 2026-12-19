"""
Issue #33: Dual-IMU lever-arm kinematics, sensing-center offset provenance,
centripetal/tangential acceleration differential, magnetometer (e.g., Bosch
BMM350) CRST capacitor / non-magnetic material / fastener / nearby current-path
auditing, and revision-diff recalibration & BOM-change triggers.

Hard guarantees:
- Exports board coordinates, sensing-center offset & provenance (explicitly
  marking `package_center_estimate` when datasheet sensing-center offset is
  absent), relative position vector, and relative orientation transform.
- Computes exact 3D centripetal acceleration differential `w x (w x r)` for any
  given angular-velocity vector `w` (parallel to baseline -> 0.0 m/s^2;
  1000 deg/s perpendicular to 7.6 mm baseline -> ~2.315 m/s^2), lists angular
  acceleration `alpha x r` separately, and NEVER fails when motion envelope is
  missing (`motionEnvelopeStatus = "unverified_missing_motion_envelope"`).
- Links magnetometer CRST node capacitor (e.g. BMM350 Datasheet p.24), BOM
  material evidence, fastener material, and nearby current paths — marking
  missing material, current, or structural data explicitly `unverified`.
- Produces a deterministic `revisionFingerprint` so moving an IMU (even 1 mm
  with fixed rotation) triggers `FIRMWARE_CALIBRATION_RECHECK_REQUIRED` and
  swapping a same-footprint/same-value CRST capacitor or fastener to unknown
  material triggers `SENSOR_MATERIAL_CHANGE_REVIEW_REQUIRED`.
- Static geometry NEVER claims magnetic accuracy, vibration rating, or
  temperature drift compliance (`unverifiedPhysicalClaims`).
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .snapshot import load_pcb_snapshot
from .trace_graph import GND_NET_RX, POWER_NET_RX, _dist, _point_to_segment

SENSOR_LAYOUT_SCHEMA_VERSION = "pcb-sensor-layout/1.0"

IMU_SENSOR_RX = re.compile(r"(?:IMU|BMI\d*|ICM\d*|MPU\d*|LSM\d*|GYRO|ACCEL)", re.IGNORECASE)
MAG_SENSOR_RX = re.compile(r"(?:MAG|BMM\d*|HMC\d*|QMC\d*|MMC\d*|LIS3MDL|AK099\d*|COMPASS)", re.IGNORECASE)
CRST_NET_OR_PIN_RX = re.compile(r"(?:CRST|C_RST|RESET_CAP|MAG_CAP|BMM_CAP)", re.IGNORECASE)
FASTENER_REF_RX = re.compile(r"^(?:MH|H|MNT|MOUNT|SCREW|STANDOFF|BOLT)\d*[A-Z0-9_]*$", re.IGNORECASE)
CAP_REF_RX = re.compile(r"^C\d+[A-Z]?$", re.IGNORECASE)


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


def _cross3(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm3(v: Tuple[float, float, float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _parse_vec3(raw: Any, label: str) -> Optional[Tuple[float, float, float]]:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 3:
        return (_req_finite(raw[0], f"{label}[0]"), _req_finite(raw[1], f"{label}[1]"), _req_finite(raw[2], f"{label}[2]"))
    if isinstance(raw, dict):
        x = _req_finite(raw.get("x", raw.get("xMm", raw.get("dxMm", 0.0))), f"{label}.x")
        y = _req_finite(raw.get("y", raw.get("yMm", raw.get("dyMm", 0.0))), f"{label}.y")
        z = _req_finite(raw.get("z", raw.get("zMm", raw.get("dzMm", 0.0))), f"{label}.z")
        return (x, y, z)
    raise ValueError(f"{label} must be a 3-element vector or {{x,y,z}} object (got {raw!r})")


def _rotate_2d(dx: float, dy: float, angle_deg: float) -> Tuple[float, float]:
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return (dx * ca - dy * sa, dx * sa + dy * ca)


def _mat3_mul(a: List[List[float]], b: List[List[float]]) -> List[List[float]]:
    return [
        [round(sum(a[i][k] * b[k][j] for k in range(3)), 6) for j in range(3)]
        for i in range(3)
    ]


def _mat3_transpose(a: List[List[float]]) -> List[List[float]]:
    return [[a[j][i] for j in range(3)] for i in range(3)]


def _mat3_vec(m: List[List[float]], v: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


def _rot_z_matrix(angle_deg: float, layer_flip: bool = False) -> List[List[float]]:
    """Return sensor-to-board rotation matrix R_board_from_sensor = R_z(theta) @ F."""
    rad = math.radians(angle_deg)
    c, s = round(math.cos(rad), 6), round(math.sin(rad), 6)
    if not layer_flip:
        return [[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]]
    # Bottom-mounted sensor flipped 180 deg around local X axis: F = diag(1, -1, -1)
    return [[c, s, 0.0], [s, -c, 0.0], [0.0, 0.0, -1.0]]


_NONMAG_TOKENS = ("non_magnetic", "nonmagnetic", "non-magnetic", "brass", "titanium", "nylon", "peek", "plastic", "copper_barrier", "pd_ag", "aluminum", "aluminium", "polymer")
_FERRO_TOKENS = ("ferromagnetic", "steel", "iron", "nickel_barrier", "nickel", "cobalt", "ferrite", "stainless_4", "carbon_steel")


def _classify_magnetic_material(mat_str: str, nonmag_flag: Any) -> Tuple[bool, bool]:
    """Return (is_ferromagnetic, is_verified_non_magnetic) via token-aware screening."""
    low = str(mat_str or "").strip().lower()
    if any(tok in low for tok in _FERRO_TOKENS) or low == "magnetic":
        return True, False
    if nonmag_flag is True:
        return False, True
    if nonmag_flag is False:
        return False, False
    if any(tok in low for tok in _NONMAG_TOKENS):
        return False, True
    return False, False


def audit_sensor_layout(
    snapshot_or_path: Any,
    *,
    mechanical_specs: Optional[Dict[str, Any]] = None,
    motion_envelope: Optional[Dict[str, Any]] = None,
    magnetometer_specs: Optional[Sequence[Dict[str, Any]]] = None,
    fasteners: Optional[Sequence[Dict[str, Any]]] = None,
    current_path_radius_mm: float = 8.0,
) -> Dict[str, Any]:
    """
    Audit dual/multi-IMU lever arms & kinematics and magnetometer material /
    CRST capacitor / fastener / nearby current-path constraints.
    """
    snap = (
        snapshot_or_path
        if isinstance(snapshot_or_path, dict) and snapshot_or_path.get("contentDigest")
        else load_pcb_snapshot(snapshot_or_path)
    )
    specs = mechanical_specs if isinstance(mechanical_specs, dict) else {}
    comps = [c for c in sorted(snap.get("components") or [], key=lambda x: x["designator"]) if not c.get("dnp")]
    comp_by_des = {c["designator"]: c for c in comps}

    # ---- 1) Collect IMU sensors with sensing-center offsets & board coordinates ----
    imu_spec_map: Dict[str, Dict[str, Any]] = {}
    for src_list in (
        snap.get("imuSensors") or [],
        specs.get("imuSensors") or [],
        specs.get("imus") or [],
        specs.get("imuAxisSpecs") or [],
    ):
        if isinstance(src_list, list):
            for it in src_list:
                if isinstance(it, dict) and it.get("designator"):
                    des = str(it["designator"]).strip()
                    merged = dict(imu_spec_map.get(des) or {})
                    merged.update(it)
                    imu_spec_map[des] = merged

    # Auto-discover additional IMUs ONLY on IC-like designators or explicit componentRole=="imu"
    for c in comps:
        des = c["designator"]
        if des in imu_spec_map:
            continue
        c_role = str(c.get("componentRole") or "").strip().lower()
        is_ic_des = bool(re.match(r"^(?:U|IC|IMU)\d*", des, re.IGNORECASE))
        if c_role == "imu" or (is_ic_des and IMU_SENSOR_RX.search(f"{des} {c.get('footprint', '')} {c.get('value', '')} {c_role}")):
            imu_spec_map[des] = {"designator": des}

    imu_nodes: List[Dict[str, Any]] = []
    findings: List[Dict[str, Any]] = []
    manual_review_items: List[Dict[str, Any]] = []

    for des in sorted(imu_spec_map.keys()):
        c = comp_by_des.get(des)
        if c is None or c.get("xMm") is None or c.get("yMm") is None:
            continue
        ispec = imu_spec_map[des]
        rot_deg = float(c.get("effectiveRotationDeg") if c.get("effectiveRotationDeg") is not None else (c.get("rotationDeg") or 0.0))
        z_board = _req_finite(ispec.get("zMm", 0.0), f"imu[{des}].zMm")

        raw_off = ispec.get("sensingCenterOffsetMm") if ispec.get("sensingCenterOffsetMm") is not None else c.get("sensingCenterOffsetMm")
        if raw_off is not None:
            ox_l, oy_l, oz_l = _parse_vec3(raw_off, f"imu[{des}].sensingCenterOffsetMm") or (0.0, 0.0, 0.0)
            off_src = str(ispec.get("sensingCenterOffsetSource") or c.get("sensingCenterOffsetSource") or "datasheet_verified")
            is_est = "estimate" in off_src.lower()
        else:
            ox_l, oy_l, oz_l = (0.0, 0.0, 0.0)
            off_src = "package_center_estimate"
            is_est = True

        r_b_from_s = _rot_z_matrix(rot_deg, layer_flip=(c["layer"] == "bottom"))
        rx_off, ry_off, rz_off = _mat3_vec(r_b_from_s, (ox_l, oy_l, oz_l))
        sx = _r4(float(c["xMm"]) + rx_off)
        sy = _r4(float(c["yMm"]) + ry_off)
        sz = _r4(z_board + rz_off)

        imu_nodes.append(
            {
                "designator": des,
                "layer": c["layer"],
                "footprint": c.get("footprint", ""),
                "mpn": c.get("mpn") or ispec.get("mpn") or "",
                "packageCenterMm": {"xMm": _r4(float(c["xMm"])), "yMm": _r4(float(c["yMm"])), "zMm": _r4(z_board)},
                "sensingCenterOffsetLocalMm": {"xMm": _r4(ox_l), "yMm": _r4(oy_l), "zMm": _r4(oz_l)},
                "sensingCenterOffsetSource": off_src,
                "sensingCenterIsEstimate": is_est,
                "effectiveSensingCenterMm": {"xMm": sx, "yMm": sy, "zMm": sz},
                "rotationDeg": _r4(rot_deg),
                "sensorToBoardRotationMatrix": r_b_from_s,
                "boardToSensorRotationMatrix": _mat3_transpose(r_b_from_s),
            }
        )
        if is_est:
            manual_review_items.append(
                {
                    "code": "IMU_SENSING_CENTER_ESTIMATED_FROM_PACKAGE",
                    "designator": des,
                    "message": f"IMU '{des}' uses package center as sensing-center estimate; verify MEMS proof-mass offset from IC datasheet",
                }
            )

    # ---- 2) Dual/Multi-IMU pairwise lever arm & centripetal/tangential kinematics ----
    env = motion_envelope if isinstance(motion_envelope, dict) else (specs.get("motionEnvelope") if isinstance(specs.get("motionEnvelope"), dict) else None)
    omega_rad_s: Optional[Tuple[float, float, float]] = None
    alpha_rad_s2: Optional[Tuple[float, float, float]] = None
    if env is not None:
        w_rad_raw = env.get("angularVelocityRadS") if env.get("angularVelocityRadS") is not None else env.get("angularVelocityRadPerSec")
        w_deg_raw = env.get("angularVelocityDegS") if env.get("angularVelocityDegS") is not None else env.get("angularVelocityDegPerSec")
        a_rad_raw = env.get("angularAccelerationRadS2") if env.get("angularAccelerationRadS2") is not None else env.get("angularAccelRadPerSec2")
        a_deg_raw = env.get("angularAccelerationDegS2") if env.get("angularAccelerationDegS2") is not None else env.get("angularAccelDegPerSec2")
        if w_rad_raw is not None:
            omega_rad_s = _parse_vec3(w_rad_raw, "motionEnvelope.angularVelocityRadS")
        elif w_deg_raw is not None:
            w_deg = _parse_vec3(w_deg_raw, "motionEnvelope.angularVelocityDegS")
            if w_deg is not None:
                omega_rad_s = tuple(math.radians(v) for v in w_deg)  # type: ignore[assignment]
        if a_rad_raw is not None:
            alpha_rad_s2 = _parse_vec3(a_rad_raw, "motionEnvelope.angularAccelerationRadS2")
        elif a_deg_raw is not None:
            a_deg = _parse_vec3(a_deg_raw, "motionEnvelope.angularAccelerationDegS2")
            if a_deg is not None:
                alpha_rad_s2 = tuple(math.radians(v) for v in a_deg)  # type: ignore[assignment]

    motion_status = "evaluated" if (omega_rad_s is not None or alpha_rad_s2 is not None) else "unverified_missing_motion_envelope"
    imu_pairs: List[Dict[str, Any]] = []
    for i in range(len(imu_nodes)):
        for j in range(i + 1, len(imu_nodes)):
            ia, ib = imu_nodes[i], imu_nodes[j]
            ca, cb = ia["effectiveSensingCenterMm"], ib["effectiveSensingCenterMm"]
            rx_mm = _r4(cb["xMm"] - ca["xMm"])
            ry_mm = _r4(cb["yMm"] - ca["yMm"])
            rz_mm = _r4(cb["zMm"] - ca["zMm"])
            baseline_mm = _r4(_norm3((rx_mm, ry_mm, rz_mm)))
            r_m = (rx_mm * 1e-3, ry_mm * 1e-3, rz_mm * 1e-3)
            rel_rot_deg = _r4((ib["rotationDeg"] - ia["rotationDeg"]) % 360.0)
            same_layer = ia["layer"] == ib["layer"]

            cent_vec: Optional[Dict[str, float]] = None
            cent_mag: Optional[float] = None
            if omega_rad_s is not None:
                wx_r = _cross3(omega_rad_s, r_m)
                ac = _cross3(omega_rad_s, wx_r)
                cent_vec = {"xMs2": _r4(ac[0]), "yMs2": _r4(ac[1]), "zMs2": _r4(ac[2])}
                cent_mag = _r4(_norm3(ac))

            tang_vec: Optional[Dict[str, float]] = None
            tang_mag: Optional[float] = None
            if alpha_rad_s2 is not None:
                at = _cross3(alpha_rad_s2, r_m)
                tang_vec = {"xMs2": _r4(at[0]), "yMs2": _r4(at[1]), "zMs2": _r4(at[2])}
                tang_mag = _r4(_norm3(at))

            # Exact 3D relative rotation matrix R_a^T @ R_b (handles top/bottom flips accurately!)
            rel_rot_mat = _mat3_mul(ia["boardToSensorRotationMatrix"], ib["sensorToBoardRotationMatrix"])
            imu_pairs.append(
                {
                    "fromImu": ia["designator"],
                    "toImu": ib["designator"],
                    "relativeVectorMm": {"dxMm": rx_mm, "dyMm": ry_mm, "dzMm": rz_mm},
                    "baselineDistanceMm": baseline_mm,
                    "sensingCenterEstimated": ia["sensingCenterIsEstimate"] or ib["sensingCenterIsEstimate"],
                    "relativeRotationDeg": rel_rot_deg,
                    "sameSide": same_layer,
                    "relativeRotationMatrix": rel_rot_mat,
                    "motionEnvelopeStatus": motion_status,
                    "centripetalAccelDiffVecMs2": cent_vec,
                    "centripetalAccelDiffMagMs2": cent_mag,
                    "tangentialAccelDiffVecMs2": tang_vec,
                    "tangentialAccelDiffMagMs2": tang_mag,
                    "firmwareCalibrationDependent": True,
                }
            )

    # ---- 3) Magnetometer (e.g. BMM350) CRST capacitor, material evidence, fasteners, nearby current paths ----
    mag_spec_list: List[Dict[str, Any]] = []
    for msrc in (
        snap.get("magnetometerSpecs"),
        specs.get("magnetometerSpecs"),
        specs.get("magnetometers"),
        magnetometer_specs,
    ):
        if isinstance(msrc, list):
            for it in msrc:
                if isinstance(it, dict):
                    mag_spec_list.append(dict(it))

    mag_spec_by_des: Dict[str, Dict[str, Any]] = {}
    for m in mag_spec_list:
        if m.get("designator"):
            md = str(m["designator"]).strip()
            merged_m = dict(mag_spec_by_des.get(md) or {})
            merged_m.update(m)
            mag_spec_by_des[md] = merged_m
    for c in comps:
        des = c["designator"]
        if des in mag_spec_by_des:
            continue
        c_role = str(c.get("componentRole") or "").strip().lower()
        is_ic_des = bool(re.match(r"^(?:U|IC|MAG)\d*", des, re.IGNORECASE))
        if c_role == "magnetometer" or (is_ic_des and MAG_SENSOR_RX.search(f"{des} {c.get('footprint', '')} {c.get('value', '')} {c.get('mpn', '')} {c_role}")):
            mag_spec_by_des[des] = {"designator": des}

    # Collect fastener list (from args, specs, snapshot, or MH*/H* components)
    fastener_entries: List[Dict[str, Any]] = []
    seen_fasteners: Set[str] = set()
    for fsrc in (snap.get("fasteners"), specs.get("fasteners"), fasteners):
        if isinstance(fsrc, list):
            for it in fsrc:
                if isinstance(it, dict):
                    fid = str(it.get("id") or it.get("designator") or f"fastener_{len(fastener_entries)+1}").strip()
                    seen_fasteners.add(fid)
                    fastener_entries.append({"id": fid, **it})
    for c in comps:
        if FASTENER_REF_RX.match(c["designator"]) and c["designator"] not in seen_fasteners:
            fastener_entries.append(
                {
                    "id": c["designator"],
                    "xMm": c.get("xMm"),
                    "yMm": c.get("yMm"),
                    "material": c.get("material"),
                    "nonMagneticVerified": c.get("nonMagneticVerified"),
                }
            )

    tracks = snap.get("tracks") or []
    magnetometer_audits: List[Dict[str, Any]] = []
    bom_material_fingerprint: Dict[str, Dict[str, Any]] = {}

    for mdes in sorted(mag_spec_by_des.keys()):
        mspec = mag_spec_by_des[mdes]
        mc = comp_by_des.get(mdes)
        if mc is None:
            continue
        mx, my = mc.get("xMm"), mc.get("yMm")

        # Locate CRST node capacitor(s): explicitly listed OR connected via a CRST pad/net on the magnetometer!
        crst_des_list: List[str] = []
        for ck in ("crstDesignator", "crstCapDesignator"):
            if mspec.get(ck):
                crst_des_list.append(str(mspec[ck]).strip())
        for ck_list in ("crstDesignators", "crstCapDesignators"):
            for x in (mspec.get(ck_list) or []):
                if str(x).strip():
                    crst_des_list.append(str(x).strip())

        crst_nets: Set[str] = set()
        for p in mc.get("pads") or []:
            ptxt = f"{p.get('pinName') or ''} {p.get('pinRole') or ''} {p.get('net') or ''}"
            if CRST_NET_OR_PIN_RX.search(ptxt) and p.get("net"):
                crst_nets.add(p["net"])
        if crst_nets:
            for c in comps:
                if CAP_REF_RX.match(c["designator"]) and any(p.get("net") in crst_nets for p in (c.get("pads") or [])):
                    if c["designator"] not in crst_des_list:
                        crst_des_list.append(c["designator"])

        crst_audits: List[Dict[str, Any]] = []
        for cdes in sorted(set(crst_des_list)):
            cc = comp_by_des.get(cdes)
            if cc is None:
                continue
            mat = str(cc.get("material") or mspec.get("crstMaterial") or "unknown").strip().lower()
            nm_ver = cc.get("nonMagneticVerified") if cc.get("nonMagneticVerified") is not None else mspec.get("crstNonMagneticVerified")
            pulse_ver = cc.get("pulseCurrentCapable") if cc.get("pulseCurrentCapable") is not None else mspec.get("crstPulseCurrentCapable")
            is_ferro, is_nonmag_ok = _classify_magnetic_material(mat, nm_ver)
            status_c = "fail_ferromagnetic" if is_ferro else ("verified" if (is_nonmag_ok and pulse_ver is True) else "unverified")

            crst_rec = {
                "designator": cdes,
                "footprint": cc.get("footprint", ""),
                "value": cc.get("value", ""),
                "mpn": cc.get("mpn", ""),
                "lcsc": cc.get("lcsc", ""),
                "material": mat,
                "nonMagneticVerified": nm_ver,
                "pulseCurrentCapable": pulse_ver,
                "verificationStatus": status_c,
                "reference": "Bosch BMM350 Datasheet p.24 (CRST capacitor must be non-magnetic and rated for reset pulse current)",
            }
            crst_audits.append(crst_rec)
            bom_material_fingerprint[f"cap:{cdes}"] = {
                "designator": cdes,
                "footprint": cc.get("footprint", ""),
                "value": cc.get("value", ""),
                "mpn": cc.get("mpn", ""),
                "lcsc": cc.get("lcsc", ""),
                "material": mat,
                "nonMagneticVerified": nm_ver,
                "pulseCurrentCapable": pulse_ver,
            }
            if is_ferro:
                findings.append(
                    {
                        "code": "MAGNETOMETER_FERROMAGNETIC_CRST_CAP",
                        "severity": "error",
                        "designator": cdes,
                        "magnetometer": mdes,
                        "coordsMm": {"xMm": cc.get("xMm"), "yMm": cc.get("yMm")},
                        "message": f"Magnetometer '{mdes}' CRST capacitor '{cdes}' uses ferromagnetic material '{mat}'",
                    }
                )
            elif status_c == "unverified":
                findings.append(
                    {
                        "code": "MAGNETOMETER_CRST_MATERIAL_UNVERIFIED",
                        "severity": "warning",
                        "designator": cdes,
                        "magnetometer": mdes,
                        "coordsMm": {"xMm": cc.get("xMm"), "yMm": cc.get("yMm")},
                        "message": (
                            f"Magnetometer '{mdes}' CRST capacitor '{cdes}' ({cc.get('value', '')}, {cc.get('footprint', '')}, "
                            f"mpn='{cc.get('mpn', '')}') lacks confirmed non-magnetic and/or pulse-current evidence"
                        ),
                    }
                )

        # Fasteners audit
        fastener_audits: List[Dict[str, Any]] = []
        for fe in fastener_entries:
            fid = fe["id"]
            fmat = str(fe.get("material") or "unknown").strip().lower()
            fnm = fe.get("nonMagneticVerified")
            f_ferro, f_ok = _classify_magnetic_material(fmat, fnm)
            f_dist = (
                _r4(_dist((float(mx), float(my)), (float(fe["xMm"]), float(fe["yMm"]))))
                if None not in (mx, my, fe.get("xMm"), fe.get("yMm"))
                else None
            )
            f_st = "fail_ferromagnetic" if f_ferro else ("verified" if f_ok else "unverified")
            fastener_audits.append(
                {
                    "id": fid,
                    "material": fmat,
                    "nonMagneticVerified": fnm,
                    "distanceToMagMm": f_dist,
                    "verificationStatus": f_st,
                }
            )
            bom_material_fingerprint[f"fastener:{fid}"] = {
                "id": fid,
                "material": fmat,
                "nonMagneticVerified": fnm,
            }
            if f_ferro:
                findings.append(
                    {
                        "code": "MAGNETOMETER_FERROMAGNETIC_FASTENER",
                        "severity": "error",
                        "designator": fid,
                        "magnetometer": mdes,
                        "distanceMm": f_dist,
                        "message": f"Fastener '{fid}' near magnetometer '{mdes}' is ferromagnetic ('{fmat}')",
                    }
                )
            elif f_st == "unverified":
                findings.append(
                    {
                        "code": "MAGNETOMETER_FASTENER_MATERIAL_UNVERIFIED",
                        "severity": "warning",
                        "designator": fid,
                        "magnetometer": mdes,
                        "distanceMm": f_dist,
                        "message": f"Fastener '{fid}' near magnetometer '{mdes}' has unverified magnetic material ('{fmat}')",
                    }
                )

        # Nearby power / high-current copper paths within `current_path_radius_mm`
        nearby_current_paths: List[Dict[str, Any]] = []
        net_amps_map: Dict[str, float] = {}
        for src_amps in (
            specs.get("netCurrentAmps"),
            specs.get("nearbyCurrentAmps"),
            mspec.get("netCurrentAmps"),
            mspec.get("nearbyCurrentAmps"),
        ):
            if isinstance(src_amps, dict):
                for k, v in src_amps.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                        net_amps_map[str(k)] = float(v)
        current_data_supplied = bool(net_amps_map)
        if mx is not None and my is not None:
            seen_nearby_nets: Dict[str, Dict[str, Any]] = {}
            for tr in tracks:
                tnet = tr.get("net") or ""
                if not tnet:
                    continue
                is_explicit_cur = tnet in net_amps_map
                is_pwr_like = bool(POWER_NET_RX.match(tnet)) and not GND_NET_RX.match(tnet)
                if not (is_explicit_cur or is_pwr_like):
                    continue
                d_tr, _, cpt = _point_to_segment(float(mx), float(my), tr["x1Mm"], tr["y1Mm"], tr["x2Mm"], tr["y2Mm"])
                if d_tr <= current_path_radius_mm:
                    prev = seen_nearby_nets.get(tnet)
                    if prev is None or d_tr < prev["minDistanceMm"]:
                        amps = net_amps_map.get(tnet)
                        # Exact Biot-Savart screening for infinite straight wire:
                        # B = mu0 * |I| / (2 * pi * r) = (2e-7 * |I|) / (d_mm * 1e-3) T = 200 * |I| / d_mm uT!
                        est_b_ut = _r4((200.0 * abs(amps)) / max(d_tr, 0.1)) if amps is not None else None
                        seen_nearby_nets[tnet] = {
                            "net": tnet,
                            "layer": tr["layer"],
                            "minDistanceMm": _r4(d_tr),
                            "closestPointMm": {"xMm": _r4(cpt[0]), "yMm": _r4(cpt[1])},
                            "currentAmp": amps,
                            "screeningFieldUt": est_b_ut,
                            "verificationStatus": "screened" if amps is not None else "unverified_missing_current_data",
                        }
            nearby_current_paths = sorted(seen_nearby_nets.values(), key=lambda x: x["minDistanceMm"])

        mag_missing_data: List[str] = []
        if not crst_audits:
            mag_missing_data.append("crst_capacitor_not_identified")
        elif any(c["verificationStatus"] != "verified" for c in crst_audits):
            mag_missing_data.append("crst_material_or_pulse_evidence_unverified")
        if not fastener_audits:
            mag_missing_data.append("fastener_structural_data_missing")
        elif any(f["verificationStatus"] != "verified" for f in fastener_audits):
            mag_missing_data.append("fastener_material_unverified")
        if not current_data_supplied:
            mag_missing_data.append("nearby_current_magnitude_missing")

        magnetometer_audits.append(
            {
                "designator": mdes,
                "layer": mc["layer"],
                "coordsMm": {"xMm": mx, "yMm": my},
                "crstCapacitors": crst_audits,
                "fasteners": fastener_audits,
                "nearbyPowerOrCurrentPaths": nearby_current_paths,
                "missingVerificationData": mag_missing_data,
                "verificationStatus": "unverified" if mag_missing_data else "material_and_current_screened",
            }
        )

    # Revision fingerprint for detecting IMU displacement & same-footprint BOM/material changes in compare_pcb_revisions!
    revision_fingerprint = {
        "imus": {
            n["designator"]: {
                "layer": n["layer"],
                "packageCenterMm": n["packageCenterMm"],
                "effectiveSensingCenterMm": n["effectiveSensingCenterMm"],
                "rotationDeg": n["rotationDeg"],
            }
            for n in imu_nodes
        },
        "imuPairs": {
            f"{p['fromImu']}->{p['toImu']}": {
                "relativeVectorMm": p["relativeVectorMm"],
                "baselineDistanceMm": p["baselineDistanceMm"],
                "relativeRotationDeg": p["relativeRotationDeg"],
            }
            for p in imu_pairs
        },
        "magnetometerBomAndFasteners": bom_material_fingerprint,
    }

    err_cnt = sum(1 for f in findings if f["severity"] == "error")
    warn_cnt = sum(1 for f in findings if f["severity"] == "warning")
    return {
        "ok": err_cnt == 0,
        "readOnly": True,
        "schemaVersion": SENSOR_LAYOUT_SCHEMA_VERSION,
        "contentDigest": snap["contentDigest"],
        "imuNodes": imu_nodes,
        "imuPairs": imu_pairs,
        "motionEnvelopeStatus": motion_status,
        "magnetometerAudits": magnetometer_audits,
        "findings": findings,
        "manualReviewItems": manual_review_items,
        "revisionFingerprint": revision_fingerprint,
        "unverifiedPhysicalClaims": [
            "magnetic_accuracy",
            "vibration_rating",
            "temperature_drift",
        ],
        "physicalClaimsNotice": (
            "Static PCB geometry and BOM material screening CANNOT certify magnetic accuracy, "
            "mechanical vibration rating, or temperature drift — require bench/chamber validation."
        ),
        "summary": {
            "imuCount": len(imu_nodes),
            "imuPairCount": len(imu_pairs),
            "magnetometerCount": len(magnetometer_audits),
            "errorCount": err_cnt,
            "warningCount": warn_cnt,
        },
    }


def compare_sensor_revisions(fp_a: Optional[Dict[str, Any]], fp_b: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Compare two `audit_sensor_layout()["revisionFingerprint"]` dicts to detect:
      1) Dual-IMU lever-arm / relative-position / orientation shifts -> FIRMWARE_CALIBRATION_RECHECK_REQUIRED
      2) Magnetometer CRST capacitor or fastener same-footprint BOM/material changes -> SENSOR_MATERIAL_CHANGE_REVIEW_REQUIRED
    """
    if not isinstance(fp_a, dict) or not isinstance(fp_b, dict):
        return []
    alerts: List[Dict[str, Any]] = []

    imus_a = fp_a.get("imus") or {}
    imus_b = fp_b.get("imus") or {}
    for des in sorted(set(imus_a.keys()) ^ set(imus_b.keys())):
        alerts.append(
            {
                "code": "FIRMWARE_CALIBRATION_RECHECK_REQUIRED",
                "severity": "warning",
                "designator": des,
                "change": "removed" if des in imus_a else "added",
                "message": f"IMU '{des}' was {'removed' if des in imus_a else 'added'} between revisions; firmware sensor topology/extrinsics MUST be re-verified",
            }
        )
    for des in sorted(set(imus_a.keys()) & set(imus_b.keys())):
        pa = imus_a[des]["effectiveSensingCenterMm"]
        pb = imus_b[des]["effectiveSensingCenterMm"]
        delta = _norm3((pb["xMm"] - pa["xMm"], pb["yMm"] - pa["yMm"], pb["zMm"] - pa["zMm"]))
        drot = abs((imus_b[des]["rotationDeg"] - imus_a[des]["rotationDeg"]) % 360.0)
        drot = min(drot, 360.0 - drot)
        if delta > 0.01 or drot > 0.05 or imus_a[des]["layer"] != imus_b[des]["layer"]:
            alerts.append(
                {
                    "code": "FIRMWARE_CALIBRATION_RECHECK_REQUIRED",
                    "severity": "warning",
                    "designator": des,
                    "deltaPositionMm": _r4(delta),
                    "deltaRotationDeg": _r4(drot),
                    "beforeCoordsMm": pa,
                    "afterCoordsMm": pb,
                    "message": (
                        f"IMU '{des}' moved by {delta:.3f} mm (rot delta={drot:.2f} deg); "
                        "extrinsic lever-arm parameters in firmware/estimator MUST be re-verified"
                    ),
                }
            )

    pairs_a = fp_a.get("imuPairs") or {}
    pairs_b = fp_b.get("imuPairs") or {}
    for pk in sorted(set(pairs_a.keys()) & set(pairs_b.keys())):
        va = pairs_a[pk]["relativeVectorMm"]
        vb = pairs_b[pk]["relativeVectorMm"]
        dvec = _norm3((vb["dxMm"] - va["dxMm"], vb["dyMm"] - va["dyMm"], vb["dzMm"] - va["dzMm"]))
        if dvec > 0.01:
            alerts.append(
                {
                    "code": "DUAL_IMU_LEVER_ARM_CHANGED",
                    "severity": "warning",
                    "pair": pk,
                    "beforeBaselineMm": pairs_a[pk]["baselineDistanceMm"],
                    "afterBaselineMm": pairs_b[pk]["baselineDistanceMm"],
                    "deltaVectorMm": _r4(dvec),
                    "message": (
                        f"Dual-IMU lever-arm vector '{pk}' changed by {dvec:.3f} mm "
                        f"({pairs_a[pk]['baselineDistanceMm']} -> {pairs_b[pk]['baselineDistanceMm']} mm); recheck firmware lever-arm calibration"
                    ),
                }
            )

    bom_a = fp_a.get("magnetometerBomAndFasteners") or {}
    bom_b = fp_b.get("magnetometerBomAndFasteners") or {}
    for key in sorted(set(bom_a.keys()) | set(bom_b.keys())):
        if bom_a.get(key) != bom_b.get(key):
            alerts.append(
                {
                    "code": "SENSOR_MATERIAL_CHANGE_REVIEW_REQUIRED",
                    "severity": "warning",
                    "item": key,
                    "before": bom_a.get(key),
                    "after": bom_b.get(key),
                    "message": (
                        f"Magnetometer-adjacent BOM/material item '{key}' changed between revisions "
                        "(even if same footprint/value); re-verify non-magnetic and pulse-current compliance"
                    ),
                }
            )
    return alerts
