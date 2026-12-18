"""Fault injection: make a simulated system slow or failing on demand.

The brief asks for retries and fallbacks to be demonstrated, which needs things that break
on request. Faults are kept in memory per process and set through the /_faults endpoints.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import asdict, dataclass

from fastapi import HTTPException
from pydantic import BaseModel, Field

SYSTEMS = ("crm", "billing", "subs", "entitlements")


class FaultConfig(BaseModel):
    latency_ms: int = Field(default=0, ge=0, le=60_000)
    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    error_status: int = Field(default=503, ge=500, le=599)
    # Fail a write *after* it committed, the way a timeout hides a payment that went
    # through. Only an idempotent retry is safe against this.
    error_after_write_rate: float = Field(default=0.0, ge=0.0, le=1.0)


@dataclass
class _Fault:
    latency_ms: int = 0
    error_rate: float = 0.0
    error_status: int = 503
    error_after_write_rate: float = 0.0


class FaultInjector:
    def __init__(self, seed: int | None = None) -> None:
        self._faults: dict[str, _Fault] = {}
        self._rng = random.Random(seed)

    def set(self, system: str, config: FaultConfig) -> None:
        self._check(system)
        self._faults[system] = _Fault(**config.model_dump())

    def clear(self, system: str | None = None) -> None:
        if system is None:
            self._faults.clear()
        else:
            self._check(system)
            self._faults.pop(system, None)

    def snapshot(self) -> dict[str, dict]:
        return {name: asdict(f) for name, f in self._faults.items()}

    async def apply(self, system: str) -> None:
        fault = self._faults.get(system)
        if fault is None:
            return
        if fault.latency_ms:
            await asyncio.sleep(fault.latency_ms / 1000)
        if fault.error_rate and self._rng.random() < fault.error_rate:
            raise HTTPException(fault.error_status, f"injected fault in {system}")

    def after_write(self, system: str) -> None:
        fault = self._faults.get(system)
        if fault and fault.error_after_write_rate and self._rng.random() < fault.error_after_write_rate:
            raise HTTPException(fault.error_status, f"injected fault in {system} after write")

    @staticmethod
    def _check(system: str) -> None:
        if system not in SYSTEMS:
            raise HTTPException(404, f"unknown system {system!r}; expected one of {SYSTEMS}")
