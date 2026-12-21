"""Unit tests for serve/prefs.py."""

from __future__ import annotations

from pathlib import Path

from tokenol.metrics.thresholds import DEFAULTS
from tokenol.serve.prefs import Preferences


def test_roundtrip(tmp_path: Path) -> None:
    """Load → mutate → save → reload gives same values."""
    p = tmp_path / "prefs.json"
    prefs = Preferences(tick_seconds=10, reference_usd=25.0)
    prefs.thresholds["hit_rate_good_pct"] = 99
    prefs.save(p)

    loaded = Preferences.load(p)
    assert loaded.tick_seconds == 10
    assert loaded.reference_usd == 25.0
    assert loaded.thresholds["hit_rate_good_pct"] == 99


def test_defaults_on_missing_file(tmp_path: Path) -> None:
    """Missing file → default Preferences, no exception."""
    prefs = Preferences.load(tmp_path / "nonexistent.json")
    assert prefs.tick_seconds == 5
    assert prefs.reference_usd == 50.0
    assert prefs.thresholds == dict(DEFAULTS)


def test_defaults_on_malformed_json(tmp_path: Path) -> None:
    """Malformed JSON → default Preferences, no exception."""
    p = tmp_path / "prefs.json"
    p.write_text("not json {{{")
    prefs = Preferences.load(p)
    assert prefs.tick_seconds == 5
    assert prefs.thresholds == dict(DEFAULTS)


def test_to_dict_shape() -> None:
    """to_dict includes all four top-level keys."""
    d = Preferences().to_dict()
    assert set(d.keys()) == {"tick_seconds", "reference_usd", "hot_window_days", "thresholds"}


def test_load_merges_new_defaults(tmp_path: Path) -> None:
    """Unknown threshold keys in saved file are ignored; missing defaults are filled in."""
    p = tmp_path / "prefs.json"
    huge = "1" + "0" * 400  # an integer no float can hold
    p.write_text('{"tick_seconds": ' + huge + ', "reference_usd": NaN, "hot_window_days": NaN, '
                 '"thresholds": {"hit_rate_good_pct": 99, "future_key": 123, "cost_per_kw_good": ' + huge + ', '
                 '"verdict_runaway_window_usd": "50", "cost_per_kw_red": null, "ctx_ratio_red": NaN}}')
    prefs = Preferences.load(p)
    assert prefs.thresholds["hit_rate_good_pct"] == 99
    assert "future_key" not in prefs.thresholds
    # Not usable as numbers: each falls back alone, and the values beside them are kept.
    for key in ("verdict_runaway_window_usd", "cost_per_kw_red", "ctx_ratio_red", "cost_per_kw_good"):
        assert prefs.thresholds[key] == DEFAULTS[key]
    assert (prefs.tick_seconds, prefs.reference_usd, prefs.hot_window_days) == (5, 50.0, 90)
    # All DEFAULTS keys are present.
    for key in DEFAULTS:
        assert key in prefs.thresholds


def test_save_creates_parent_dir(tmp_path: Path) -> None:
    """save() creates parent directories if they don't exist."""
    p = tmp_path / "a" / "b" / "prefs.json"
    Preferences().save(p)
    assert p.exists()


def test_hot_window_days_default(tmp_path: Path) -> None:
    p = tmp_path / "prefs.json"
    prefs = Preferences.load(p)
    assert prefs.hot_window_days == 90


def test_hot_window_days_round_trip(tmp_path: Path) -> None:
    p = tmp_path / "prefs.json"
    prefs = Preferences()
    prefs.hot_window_days = 30
    prefs.save(p)
    loaded = Preferences.load(p)
    assert loaded.hot_window_days == 30


def test_hot_window_days_to_dict(tmp_path: Path) -> None:
    prefs = Preferences()
    prefs.hot_window_days = 45
    assert prefs.to_dict()["hot_window_days"] == 45
