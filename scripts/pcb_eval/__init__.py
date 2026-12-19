"""
pcb_eval — Python 3.8+ stdlib-only PCB geometry, constraint, trace-graph,
scoring, layout/orientation/assembly optimization, return-path/PDN auditing,
review reporting, template validation, and SPICE analysis package.

Zero third-party dependencies. Strictly read-only / dry-run by default.
"""

from .snapshot import load_pcb_snapshot, validate_snapshot
from .constraints import load_constraints, validate_constraints
from .trace_graph import analyze_traces
from .scoring import score_pcb, compare_pcb_candidates, format_score_text, format_compare_text
from .routing_strategy import build_routing_strategy, verify_routing_protection
from .return_path import analyze_return_path
from .power_pdn import analyze_power_pdn
from .trace_optimizer import plan_trace_optimizations, apply_trace_optimizations
from .layout_partition import analyze_layout_partitions, render_partition_svg
from .orientation_opt import optimize_orientations
from .mechanical_assembly import audit_mechanical_assembly
from .layout_candidates import explore_layout_candidates
from .review_report import generate_pcb_review, compare_pcb_revisions, render_review_svg, render_review_markdown
from .templates import load_template, validate_template, instantiate_template
from .spice_sim import analyze_spice_simulation

__all__ = [
    "load_pcb_snapshot",
    "validate_snapshot",
    "load_constraints",
    "validate_constraints",
    "analyze_traces",
    "score_pcb",
    "compare_pcb_candidates",
    "format_score_text",
    "format_compare_text",
    "build_routing_strategy",
    "verify_routing_protection",
    "analyze_return_path",
    "analyze_power_pdn",
    "plan_trace_optimizations",
    "apply_trace_optimizations",
    "analyze_layout_partitions",
    "render_partition_svg",
    "optimize_orientations",
    "audit_mechanical_assembly",
    "explore_layout_candidates",
    "generate_pcb_review",
    "compare_pcb_revisions",
    "render_review_svg",
    "render_review_markdown",
    "load_template",
    "validate_template",
    "instantiate_template",
    "analyze_spice_simulation",
]
