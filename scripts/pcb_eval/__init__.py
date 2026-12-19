"""
pcb_eval — Python 3.8+ stdlib-only PCB geometry, constraint, trace-graph,
shared net-role, logical signal-chain, differential-pair, unified 4-layer
return-path, scoring, layout/orientation/assembly/sensor/via-in-pad/decoupling
optimization, PDN auditing, project persistence guard, Excellon drill dedup,
review reporting, template validation, and SPICE analysis package.

Zero third-party dependencies. Strictly read-only / dry-run by default.
"""

from .snapshot import load_pcb_snapshot, validate_snapshot
from .constraints import load_constraints, validate_constraints
from .net_roles import classify_pcb_nets, normalize_role_name
from .signal_chains import analyze_signal_chains
from .diff_pairs import analyze_differential_pairs
from .trace_graph import analyze_traces
from .decoupling import analyze_decoupling_pairing
from .scoring import score_pcb, compare_pcb_candidates, format_score_text, format_compare_text
from .routing_strategy import build_routing_strategy, verify_routing_protection
from .return_path import analyze_return_path, resolve_signal_reference_layer
from .power_pdn import analyze_power_pdn
from .trace_optimizer import plan_trace_optimizations, apply_trace_optimizations
from .layout_partition import analyze_layout_partitions, render_partition_svg
from .orientation_opt import optimize_orientations
from .via_in_pad import audit_via_in_pad
from .sensor_layout import audit_sensor_layout, compare_sensor_revisions
from .mechanical_assembly import audit_mechanical_assembly
from .layout_candidates import (
    analyze_cp4_blockage_feedback,
    co_optimize_from_cp4_feedback,
    explore_layout_candidates,
)
from .review_report import generate_pcb_review, compare_pcb_revisions, render_review_svg, render_review_markdown
from .templates import load_template, validate_template, instantiate_template
from .spice_sim import analyze_spice_simulation
from .project_persistence import (
    audit_project_persistence,
    validate_open_project_path,
    verify_reopen_consistency,
)
from .excellon_audit import audit_excellon_files, parse_excellon_file

__all__ = [
    "load_pcb_snapshot",
    "validate_snapshot",
    "load_constraints",
    "validate_constraints",
    "classify_pcb_nets",
    "normalize_role_name",
    "analyze_signal_chains",
    "analyze_differential_pairs",
    "analyze_traces",
    "analyze_decoupling_pairing",
    "score_pcb",
    "compare_pcb_candidates",
    "format_score_text",
    "format_compare_text",
    "build_routing_strategy",
    "verify_routing_protection",
    "analyze_return_path",
    "resolve_signal_reference_layer",
    "analyze_power_pdn",
    "plan_trace_optimizations",
    "apply_trace_optimizations",
    "analyze_layout_partitions",
    "render_partition_svg",
    "optimize_orientations",
    "audit_via_in_pad",
    "audit_sensor_layout",
    "compare_sensor_revisions",
    "audit_mechanical_assembly",
    "analyze_cp4_blockage_feedback",
    "co_optimize_from_cp4_feedback",
    "explore_layout_candidates",
    "generate_pcb_review",
    "compare_pcb_revisions",
    "render_review_svg",
    "render_review_markdown",
    "load_template",
    "validate_template",
    "instantiate_template",
    "analyze_spice_simulation",
    "validate_open_project_path",
    "audit_project_persistence",
    "verify_reopen_consistency",
    "parse_excellon_file",
    "audit_excellon_files",
]
