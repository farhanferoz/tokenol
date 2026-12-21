"""Efficiency threshold defaults for Phase 5 metrics.

`DEFAULTS` holds the factory values. A future settings UI will supply overrides
at runtime; call-sites receive a `thresholds: dict` argument populated from
prefs (falling back to DEFAULTS) rather than importing constants directly.
"""

from __future__ import annotations

DEFAULTS: dict[str, float] = {
    # Hit% — cache_read / (cache_read + cache_creation + input), as percentage
    "hit_rate_good_pct": 95.0,
    "hit_rate_red_pct": 85.0,
    # $/kW — cost per 1,000 output tokens
    "cost_per_kw_good": 0.20,
    "cost_per_kw_red": 0.40,
    # Ctx N:1 — cache_read / output; high = blowing up
    "ctx_ratio_red": 400.0,
    # Cache reuse N:1 — cache_read / cache_creation; low = thrashing
    "cache_reuse_good": 50.0,
    "cache_reuse_red": 20.0,
    # Pattern detectors
    "idle_expiry_gap_seconds": 3600,  # 1 hour
    "idle_expiry_creation_ratio": 0.8,  # cache_creation / input tokens
    "compaction_drop_ratio": 0.8,  # visible-token drop vs prev peak
    "compaction_reinflate_ratio": 0.8,  # return to 80% of prev peak
    "compaction_red_cycles": 3,
    "context_plateau_fraction": 0.9,  # ≥90% of context window
    "context_plateau_min_turns": 20,
    "sidechain_explosion_cost_share": 0.4,
    "tool_error_storm_window": 10,
    "tool_error_storm_rate": 0.2,
    # Session verdicts (metrics/verdicts.py): each limit must be exceeded, except the tool-use minimum
    "verdict_runaway_window_usd": 50.0,  # cost of the dearest 5-hour window
    "verdict_context_creep_input_tokens": 500_000,  # largest single-turn input ...
    "verdict_context_creep_growth": 2_000.0,  # ... and tokens of growth per turn
    "verdict_tool_error_min_uses": 10,  # tool uses before an error rate counts
    "verdict_tool_error_rate": 0.3,
    "verdict_sidechain_heavy_usd": 5.0,
}


# ---------------------------------------------------------------------------
# Legacy constants — still consumed by rollups.py flagging logic (Phase 4).
# These will be removed when T3 rewires the payload to Phase 5 shape.
# ---------------------------------------------------------------------------

CONTEXT_GROWTH_AMBER = 2_000.0
CONTEXT_GROWTH_RED = 5_000.0

CACHE_HIT_RATE_AMBER = 0.50
CACHE_HIT_RATE_RED = 0.25

CACHE_CREATION_DOMINANCE_AMBER = 1.0
CACHE_CREATION_DOMINANCE_RED = 2.0

TOOL_ERROR_RATE_AMBER = 0.10
TOOL_ERROR_RATE_RED = 0.25
