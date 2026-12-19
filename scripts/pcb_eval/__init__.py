"""
pcb_eval — Python 3.8+ stdlib-only PCB geometry, constraint, trace-graph,
and quality-scoring evaluation package for easyeda-cli-skill.

Zero third-party dependencies. Strictly read-only offline evaluation.
"""

from .snapshot import load_pcb_snapshot, validate_snapshot
from .constraints import load_constraints, validate_constraints
from .trace_graph import analyze_traces
from .scoring import score_pcb, compare_pcb_candidates, format_score_text, format_compare_text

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
]
