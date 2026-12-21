"""Blow-up verdict assignment for sessions."""

from __future__ import annotations

from collections.abc import Mapping

from tokenol.enums import BlowUpVerdict
from tokenol.metrics.context import tool_error_rate
from tokenol.metrics.rollups import SessionRollup
from tokenol.metrics.thresholds import DEFAULTS


def compute_verdict(sr: SessionRollup, thresholds: Mapping[str, float] = DEFAULTS) -> BlowUpVerdict:
    """Return the first matching blow-up verdict (evaluation order is fixed).

    Order: RUNAWAY_WINDOW → CONTEXT_CREEP → TOOL_ERROR_STORM → SIDECHAIN_HEAVY → OK.
    The limits are the ``verdict_*`` entries of *thresholds*.
    """
    if sr.peak_window_cost > thresholds["verdict_runaway_window_usd"]:
        return BlowUpVerdict.RUNAWAY_WINDOW

    if (
        sr.max_turn_input > thresholds["verdict_context_creep_input_tokens"]
        and sr.context_growth_rate_val > thresholds["verdict_context_creep_growth"]
    ):
        return BlowUpVerdict.CONTEXT_CREEP

    error_rate = tool_error_rate(sr.tool_error_count, sr.tool_use_count)
    if (
        sr.tool_use_count >= thresholds["verdict_tool_error_min_uses"]
        and error_rate is not None
        and error_rate > thresholds["verdict_tool_error_rate"]
    ):
        return BlowUpVerdict.TOOL_ERROR_STORM

    if sr.is_sidechain and sr.cost_usd > thresholds["verdict_sidechain_heavy_usd"]:
        return BlowUpVerdict.SIDECHAIN_HEAVY

    return BlowUpVerdict.OK
