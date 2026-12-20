"""The manager console's API: the live queue and its event stream, and the metrics.

The live queue updates over server-sent events. One LISTEN connection per API process hears
the database's 'console' notifications (a trigger on tickets and approvals) and fans them out
to every open stream; a stream carries only "this ticket or approval changed", and the console
re-reads what it shows through the normal, permission-checked endpoints.

The stream needs the same bearer token as the rest of the API, so the console reads it with
fetch() rather than EventSource (which cannot send headers).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from copilot import metrics
from copilot.auth import Staff

log = logging.getLogger(__name__)

METRICS_ROLES = {"manager", "support_lead"}
HEARTBEAT_SECONDS = 15.0
SUBSCRIBER_BUFFER = 256


class Broadcaster:
    """LISTENs on one channel and hands each notification to every subscriber. It reconnects
    after a lost connection, and tells subscribers to reload, since they may have missed
    something meanwhile."""

    def __init__(self, conninfo: str, channel: str = "console") -> None:
        self._conninfo = conninfo
        self._channel = channel
        self._subscribers: set[asyncio.Queue] = set()
        self._task: asyncio.Task | None = None

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(SUBSCRIBER_BUFFER)
        self._subscribers.add(queue)
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._listen())
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # A slow reader: drop its backlog and tell it to reload everything.
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"kind": "reload"})

    async def _listen(self) -> None:
        delay = 1.0
        while self._subscribers:
            try:
                async with await psycopg.AsyncConnection.connect(self._conninfo, autocommit=True) as conn:
                    await conn.execute(f"LISTEN {self._channel}")
                    delay = 1.0
                    async for note in conn.notifies():
                        try:
                            self.publish(json.loads(note.payload))
                        except ValueError:
                            continue
                        if not self._subscribers:
                            return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep listening
                log.warning("console listener lost its connection: %s", exc)
                self.publish({"kind": "reload"})
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task


def sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


async def event_stream(request: Request, queue: asyncio.Queue,
                       heartbeat: float = HEARTBEAT_SECONDS) -> AsyncIterator[str]:
    yield sse("ready", {"at": datetime.now(UTC).isoformat()})
    while True:
        try:
            event = await asyncio.wait_for(queue.get(), timeout=heartbeat)
        except TimeoutError:
            if await request.is_disconnected():
                return
            yield ": keep-alive\n\n"
            continue
        yield sse(event.get("kind", "change"), event)


def router(current_staff: Any) -> APIRouter:
    r = APIRouter()
    # Plain defaults, not Annotated aliases: this module uses postponed annotations, and a
    # local alias would not resolve.
    signed_in = Depends(current_staff)

    def metrics_reader(staff: Staff = signed_in) -> Staff:
        if not METRICS_ROLES & set(staff.roles):
            raise HTTPException(403, "the metrics are for managers and support leads")
        return staff

    reader = Depends(metrics_reader)

    @r.get("/queue", tags=["console"])
    async def queue(request: Request, staff: Staff = signed_in,
                    limit: Annotated[int, Query(ge=1, le=2000)] = 500) -> dict:
        """Open tickets by stage, with their SLA clocks."""
        async with request.app.state.pool.connection() as conn:
            return await metrics.live_queue(conn, limit=limit)

    @r.get("/events", tags=["console"])
    async def events(request: Request, staff: Staff = signed_in) -> StreamingResponse:
        """Server-sent events: `ticket` and `approval` (something changed: re-read it),
        `reload` (events may have been missed: re-read everything)."""
        broadcaster: Broadcaster = request.app.state.broadcaster
        queue = broadcaster.subscribe()

        async def body() -> AsyncIterator[str]:
            try:
                async for chunk in event_stream(request, queue):
                    yield chunk
            finally:
                broadcaster.unsubscribe(queue)

        return StreamingResponse(body(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @r.get("/metrics", tags=["console"])
    async def get_metrics(
        request: Request, start: date | None = None, end: date | None = None,
        days: Annotated[int, Query(ge=1, le=366)] = 30,
        staff: Staff = reader,
    ) -> dict:
        """The ten dashboard metrics for tickets created from start to end (UTC days, both
        inclusive; default: the last `days` days), with daily, category and tier breakdowns."""
        end = end or datetime.now(UTC).date()
        start = start or end - timedelta(days=days - 1)
        if start > end:
            raise HTTPException(422, "start is after end")
        if (end - start).days > 366:
            raise HTTPException(422, "at most a year at a time")
        async with request.app.state.pool.connection() as conn:
            return await metrics.dashboard(conn, start=start, end=end)

    return r
