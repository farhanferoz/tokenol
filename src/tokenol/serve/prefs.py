"""User preferences: tick cadence, reference cost, and metric thresholds."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from tokenol.metrics.thresholds import DEFAULTS

log = logging.getLogger(__name__)


def default_path() -> Path:
    """Return $XDG_CONFIG_HOME/tokenol/prefs.json (fallback ~/.config/...)."""
    xdg = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(xdg) / "tokenol" / "prefs.json"


# A day between refreshes; asyncio cannot sleep for an arbitrarily large number of seconds.
MAX_TICK_SECONDS = 86_400
# Upper bound on the hot_window_days preference (ten years).
MAX_HOT_WINDOW_DAYS = 3650


def is_limit(value: object) -> bool:
    """True for a value a threshold can hold: a finite number (JSON also allows NaN, text and null)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        return False


def _is_whole_number(value: object, maximum: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= maximum


# What each single-value preference can hold: the same rule for the saved file and for the API.
USABLE: dict[str, Callable[[object], bool]] = {
    "tick_seconds": lambda value: _is_whole_number(value, MAX_TICK_SECONDS),
    "reference_usd": lambda value: is_limit(value) and value > 0,
    "hot_window_days": lambda value: _is_whole_number(value, MAX_HOT_WINDOW_DAYS),
}


@dataclass
class Preferences:
    tick_seconds: int = 5
    reference_usd: float = 50.0
    hot_window_days: int = 90
    thresholds: dict = field(default_factory=lambda: dict(DEFAULTS))

    @classmethod
    def load(cls, path: Path) -> Preferences:
        """Return defaults if path is missing or contents are malformed."""
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text())
            prefs = cls()
            unusable = [key for key, usable in USABLE.items() if key in data and not usable(data[key])]
            for key in USABLE.keys() & data.keys() - set(unusable):
                setattr(prefs, key, data[key])
            if "thresholds" in data and isinstance(data["thresholds"], dict):
                saved = {k: v for k, v in data["thresholds"].items() if k in DEFAULTS}
                refused = [k for k, v in saved.items() if not is_limit(v)]
                prefs.thresholds.update((k, v) for k, v in saved.items() if k not in refused)
                unusable += refused
            if unusable:
                log.warning("Values in %s that cannot be used; using their defaults: %s", path, sorted(unusable))
            return prefs
        except Exception:
            log.warning("Malformed prefs at %s — using defaults", path)
            return cls()

    def save(self, path: Path) -> None:
        """Atomic write via tempfile + rename."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "tick_seconds": self.tick_seconds,
            "reference_usd": self.reference_usd,
            "hot_window_days": self.hot_window_days,
            "thresholds": self.thresholds,
        }
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f, indent=2)
            Path(tmp).replace(path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def to_dict(self) -> dict:
        return asdict(self)
