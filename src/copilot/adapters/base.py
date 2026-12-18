"""Base for adapters to the company systems: timeouts, retries with jitter, circuit breaker.

Every failure ends in one of three places: a successful retry, an explicit
AdapterUnavailable the caller routes on (fallback or human queue), or an AdapterError for
a request the system refused. Nothing fails silently.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)


class AdapterUnavailable(Exception):
    """The system could not be reached or kept failing. Route to a fallback or a person."""

    def __init__(self, system: str, reason: str) -> None:
        super().__init__(f"{system} unavailable: {reason}")
        self.system = system
        self.reason = reason


class AdapterError(Exception):
    """The system answered but refused the request (a 4xx other than 404)."""

    def __init__(self, system: str, status: int, detail: Any) -> None:
        super().__init__(f"{system} refused request ({status}): {detail}")
        self.system = system
        self.status = status
        self.detail = detail


class CircuitBreaker:
    """Opens after `threshold` consecutive failures; lets one trial call through after
    `reset_seconds`. Stops hammering a broken system and gives the human the real cause."""

    def __init__(self, threshold: int, reset_seconds: float, clock=time.monotonic) -> None:
        self.threshold = threshold
        self.reset_seconds = reset_seconds
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if self._clock() - self._opened_at >= self.reset_seconds:
            return False  # half-open: allow a trial call
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.threshold:
            self._opened_at = self._clock()


class _Retryable(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class HttpAdapter:
    system: str = "unknown"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout: float,
        max_attempts: int,
        breaker: CircuitBreaker,
        backoff_multiplier: float = 0.2,
        backoff_max: float = 2.0,
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._max_attempts = max_attempts
        self.breaker = breaker
        self._backoff_multiplier = backoff_multiplier
        self._backoff_max = backoff_max

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response | None:
        """Returns the response, or None for 404. Raises AdapterUnavailable or AdapterError."""
        if self.breaker.is_open:
            raise AdapterUnavailable(self.system, "circuit open after repeated failures")
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_attempts),
            wait=wait_random_exponential(multiplier=self._backoff_multiplier,
                                         max=self._backoff_max),
            retry=retry_if_exception(lambda e: isinstance(e, _Retryable)),
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    response = await self._send(method, path, **kwargs)
        except _Retryable as exc:
            self.breaker.record_failure()
            raise AdapterUnavailable(self.system, exc.reason) from exc
        self.breaker.record_success()
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = response.text
            raise AdapterError(self.system, response.status_code, detail)
        return response

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(method, path, timeout=self._timeout, **kwargs)
        except httpx.TimeoutException as exc:
            raise _Retryable(f"timeout after {self._timeout}s") from exc
        except httpx.TransportError as exc:
            raise _Retryable(f"connection error: {exc.__class__.__name__}") from exc
        if response.status_code >= 500:
            raise _Retryable(f"HTTP {response.status_code}")
        return response
