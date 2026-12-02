from __future__ import annotations

from .baseline_diff import compare_traces
from .config import DEFAULT_RULES, load_rules
from .db_analyzer import analyze_smartperf_db
from .diagnosis import _attach_contract_fields, _build_batch_payload, _evaluate_diagnosis
from .memory_recall import recall_power_memory
from .power_insights import analyze_power_insights
from .render_html import render_batch_html, render_diff_html, render_single_html
from .render_md import render_batch_markdown, render_diff_markdown, render_single_markdown
from .sqlite_utils import (
    _classify_cpu_tiers,
    _convert_htrace_to_db,
    _detect_ts_unit_div,
    _find_trace_streamer,
    _is_text_file,
    _normalize_thread_name,
    _open_readonly_sqlite,
)
from .text_ftrace import analyze_text_ftrace

__all__ = [
    "DEFAULT_RULES",
    "load_rules",
    "analyze_smartperf_db",
    "analyze_text_ftrace",
    "compare_traces",
    "recall_power_memory",
    "analyze_power_insights",
    "render_single_markdown",
    "render_batch_markdown",
    "render_diff_markdown",
    "render_single_html",
    "render_batch_html",
    "render_diff_html",
    "_evaluate_diagnosis",
    "_attach_contract_fields",
    "_build_batch_payload",
    "_classify_cpu_tiers",
    "_convert_htrace_to_db",
    "_detect_ts_unit_div",
    "_find_trace_streamer",
    "_is_text_file",
    "_normalize_thread_name",
    "_open_readonly_sqlite",
]
