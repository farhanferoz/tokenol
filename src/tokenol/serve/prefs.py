"""User preferences: tick cadence, reference cost, and metric thresholds."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from tokenol.metrics.thresholds import DEFAULTS

log = logging.getLogger(__name__)


def default_path() -> Path:
    """Return $XDG_CONFIG_HOME/tokenol/prefs.json (fallback ~/.config/...)."""
    xdg = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(xdg) / "tokenol" / "prefs.json"


def is_limit(value: object) -> bool:
    """True for a value a threshold can hold: a finite number (JSON also allows NaN, text and null)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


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
            if "tick_seconds" in data:
                prefs.tick_seconds = int(data["tick_seconds"])
            if "reference_usd" in data:
                prefs.reference_usd = float(data["reference_usd"])
            if "hot_window_days" in data:
                prefs.hot_window_days = int(data["hot_window_days"])
            if "thresholds" in data and isinstance(data["thresholds"], dict):
                saved = {k: v for k, v in data["thresholds"].items() if k in DEFAULTS}
                unusable = sorted(k for k, v in saved.items() if not is_limit(v))
                if unusable:
                    log.warning("Thresholds in %s that are not numbers; using their defaults: %s", path, unusable)
                prefs.thresholds.update((k, v) for k, v in saved.items() if k not in unusable)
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
