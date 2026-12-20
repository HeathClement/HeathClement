"""Configuration loading: packaged defaults merged with a user config file."""
from __future__ import annotations

import copy
import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PATH = Path(__file__).with_name("default_config.yaml")
USER_PATHS = [Path("config.yaml"), Path.home() / ".btcterm" / "config.yaml"]


def read_text(p: Path) -> str:
    """Read a text file as UTF-8, falling back to the system encoding (files edited by hand on Windows)."""
    data = Path(p).read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode(errors="replace")


def write_text(p: Path, text: str) -> None:
    Path(p).write_text(text, encoding="utf-8")


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Config:
    raw: dict[str, Any]
    source: list[str] = field(default_factory=list)

    @property
    def settings(self) -> dict[str, Any]:
        return self.raw.get("settings", {})

    @property
    def instruments(self) -> dict[str, dict[str, Any]]:
        return self.raw.get("instruments", {})

    @property
    def risk_free(self) -> float:
        return float(self.settings.get("risk_free_rate", 0.04))

    def inst(self, sym: str) -> dict[str, Any]:
        return self.instruments[sym]

    def by_kind(self, kind: str) -> list[str]:
        return [s for s, d in self.instruments.items() if d.get("kind") == kind]

    @property
    def options_underlyings(self) -> list[str]:
        return list(self.raw.get("options_underlyings", ["MSTR", "BTC"]))

    def stale_items(self, today: dt.date | None = None) -> list[tuple[str, str, int]]:
        """(symbol, as_of, age_days) for config entries older than the threshold."""
        today = today or dt.date.today()
        limit = int(self.settings.get("stale_after_days", 14))
        out = []
        for sym, d in self.instruments.items():
            asof = d.get("as_of")
            if not asof:
                continue
            try:
                age = (today - dt.date.fromisoformat(str(asof))).days
            except ValueError:
                continue
            if age > limit:
                out.append((sym, str(asof), age))
        return out


def load_config(path: str | Path | None = None) -> Config:
    raw = yaml.safe_load(read_text(DEFAULT_PATH))
    sources = [str(DEFAULT_PATH)]
    candidates = [Path(path)] if path else USER_PATHS
    for p in candidates:
        if p.exists():
            raw = _merge(raw, yaml.safe_load(read_text(p)) or {})
            sources.append(str(p))
            break
    else:
        if path:
            raise FileNotFoundError(path)
    return Config(raw=raw, source=sources)
