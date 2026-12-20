"""The policy decision point: Open Policy Agent over HTTP.

The worker sends OPA the proposal plus facts it fetched itself, never what the customer
claimed. OPA answers allow, needs_approval (with the role that must approve) or deny, always
with reasons. If OPA cannot be reached the answer is not "allow": the call raises
PolicyUnavailable, the job retries, and nothing runs until OPA answers.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_random_exponential

DECISION_PATH = "/v1/data/copilot/actions/decision"


class PolicyUnavailable(Exception):
    """OPA could not be reached or gave no decision. Fail closed: nothing is executed."""


class PolicyDecision(BaseModel):
    outcome: Literal["allow", "needs_approval", "deny"]
    required_role: str | None = None
    reasons: list[str]


def policy_version(policy_dir: Path) -> str:
    """A hash of the policy files and data (tests excluded), stored with every decision so
    any decision can be traced to the exact rules and limits that made it."""
    digest = hashlib.sha256()
    for path in sorted(Path(policy_dir).rglob("*")):
        if path.is_file() and not path.name.endswith("_test.rego") and path.suffix in (".rego", ".json"):
            digest.update(path.relative_to(policy_dir).as_posix().encode() + b"\0")
            digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()[:16]


class PolicyClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str, *, version: str,
                 timeout: float = 5.0, attempts: int = 3, backoff: float = 0.2) -> None:
        self._client, self._url = client, base_url.rstrip("/")
        self.version = version
        self._timeout, self._attempts, self._backoff = timeout, attempts, backoff

    async def decide(self, policy_input: dict[str, Any]) -> PolicyDecision:
        retrying = AsyncRetrying(stop=stop_after_attempt(self._attempts),
                                 wait=wait_random_exponential(multiplier=self._backoff, max=2),
                                 retry=retry_if_exception_type(PolicyUnavailable), reraise=True)
        async for attempt in retrying:
            with attempt:
                return await self._decide_once(policy_input)
        raise PolicyUnavailable("unreachable")  # pragma: no cover

    async def _decide_once(self, policy_input: dict[str, Any]) -> PolicyDecision:
        try:
            r = await self._client.post(f"{self._url}{DECISION_PATH}", json={"input": policy_input},
                                        timeout=self._timeout)
        except httpx.TransportError as exc:
            raise PolicyUnavailable(f"OPA: {exc.__class__.__name__}") from exc
        if r.status_code != 200:
            raise PolicyUnavailable(f"OPA: HTTP {r.status_code} {r.text[:200]}")
        result = r.json().get("result")
        if result is None:
            # The policy package is not loaded: never read that as permission.
            raise PolicyUnavailable("OPA returned no decision (policy not loaded?)")
        return PolicyDecision.model_validate(result)
