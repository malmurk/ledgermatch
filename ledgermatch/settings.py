"""Settings a firm can change in ledgermatch.toml. Without the file the defaults apply."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from decimal import Decimal
from pathlib import Path
from typing import Any

from ledgermatch.domain.errors import InvalidRequest
from ledgermatch.domain.records import FeeSchedule, MatchSettings


@dataclass(frozen=True, slots=True)
class Settings:
    matching: MatchSettings = field(default_factory=MatchSettings)
    max_file_bytes: int = 20_000_000
    max_read_seconds: int = 60  # one file, in a process of its own
    max_read_memory_mb: int = 1_000
    max_rows: int = 50_000


def load_settings(path: Path) -> Settings:
    """Read the settings file. Amounts may be written as text ("0.50") or as numbers."""
    if not path.exists():
        return Settings()
    raw = tomllib.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    matching = raw.pop("matching", {})
    schedules = tuple(
        FeeSchedule(str(s["company"]), Decimal(s["percent"]), Decimal(s["fixed"]))
        for s in matching.pop("fee_schedules", [])
    )
    match_settings = MatchSettings(**_typed(MatchSettings, matching), fee_schedules=schedules)
    return Settings(matching=match_settings, **_typed(Settings, raw))


def _typed(kind: type[Any], values: dict[str, Any]) -> dict[str, Any]:
    """Check the names, and give every value the type of its default."""
    defaults: dict[str, Any] = {f.name: f.default for f in fields(kind)}
    unknown = set(values) - set(defaults)
    if unknown:
        raise InvalidRequest(f"Unknown settings: {', '.join(sorted(unknown))}")
    return {name: type(defaults[name])(value) for name, value in values.items()}
