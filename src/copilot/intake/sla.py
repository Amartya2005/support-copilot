"""SLA deadlines from customer tier and ticket priority (config/sla.yaml)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import yaml

TIERS = ("free", "starter", "business", "enterprise", "unknown")
PRIORITIES = ("low", "normal", "high", "urgent")


class SlaPolicy:
    def __init__(self, minutes: dict[str, dict[str, int]]) -> None:
        for tier in TIERS:
            for priority in PRIORITIES:
                value = minutes.get(tier, {}).get(priority)
                if not isinstance(value, int) or value <= 0:
                    raise ValueError(f"SLA config needs a positive minute count for {tier}/{priority}")
        self._minutes = minutes

    @classmethod
    def from_file(cls, path: Path) -> SlaPolicy:
        return cls(yaml.safe_load(Path(path).read_text()))

    def window(self, tier: str, priority: str) -> timedelta:
        tier = tier if tier in TIERS else "unknown"
        return timedelta(minutes=self._minutes[tier][priority])

    def due_at(self, tier: str, priority: str, received_at: datetime) -> datetime:
        return received_at + self.window(tier, priority)
