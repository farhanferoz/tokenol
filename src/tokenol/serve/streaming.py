"""SSE broadcaster: one shared producer fans out diffs to N subscribers per period.

Each connected dashboard tab is a subscriber. Without sharing, N tabs cause N
independent snapshot rebuilds per tick (the rebuild dominates serve CPU). The
broadcaster groups subscribers by the only request-scoped axis — `period` — and
runs one background task per group that builds the snapshot once and fans the
payload out to every subscriber's queue. Each subscriber tracks its own
`prev_payload` so the wire format (full first message, shallow-diff thereafter)
is preserved per-tab regardless of when they joined.

Idle back-off: after `IDLE_THRESHOLD` seconds with no payload changes, the
producer's tick stretches to `max(tick * 3, 15)` until the next change.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tokenol.model.events import Turn
    from tokenol.persistence.flusher import FlushQueue
    from tokenol.persistence.forget_handoff import ForgetRequest
    from tokenol.persistence.store import HistoryStore

from tokenol.engine.context import UsageContext
from tokenol.engine.ingest import naive_utc
from tokenol.persistence.marks import clear_marks
from tokenol.serve.state import (
    ParseCache,
    SnapshotResult,
    build_snapshot_full,
    compute_active_keys,
)

log = logging.getLogger(__name__)

IDLE_THRESHOLD = 30.0
IDLE_TICK_FLOOR = 15
SUBSCRIBER_QUEUE_MAXSIZE = 2
# Time-windowed panels (recent_activity = last 60 min, day boundaries) drift even
# when no JSONL files change, so we force a rebuild at this cadence regardless of
# the file-mtime gate. Keeps idle CPU near zero between heartbeats.
DEFAULT_HEARTBEAT_S = 60.0
# How long shutdown waits for a forget under way. One batch of the writer takes a few seconds; a
# forget that is still waiting after this is handed to the next start instead.
FORGET_STOP_TIMEOUT_S = 10.0


def _shallow_diff(prev: dict, curr: dict) -> dict:
    """Return only top-level keys whose values changed."""
    return {k: v for k, v in curr.items() if prev.get(k) != v}


def _effective_tick(tick: int, idle_seconds: float) -> int:
    if idle_seconds >= IDLE_THRESHOLD:
        return max(tick * 3, IDLE_TICK_FLOOR)
    return tick


def _forget_from_engine(usage: UsageContext, forget_args: dict) -> None:
    """Drop the same history from the engine, then bring the session index and rollups in line."""
    usage.engine.forget(**forget_args)
    usage.index.replace_all(usage.engine.session_infos())
    usage.rollups.clear()


def _forgets_turn(usage: UsageContext | None, forget_args: dict) -> Callable[[Turn], bool]:
    """Which turns *forget_args* covers, by the rule the store and the engine apply to their rows."""
    if forget_args.get("all"):
        return lambda turn: True
    if "older_than" in forget_args:
        cutoff = naive_utc(forget_args["older_than"])
        return lambda turn: naive_utc(turn.timestamp) < cutoff
    if "cwd" in forget_args:
        infos = usage.index.all() if usage is not None else []
        session_ids = {info.session_id for info in infos if info.cwd == forget_args["cwd"]}
    else:
        session_ids = set(forget_args["session_ids"])
    return lambda turn: turn.session_id in session_ids


def _apply_forget(cache: ParseCache, store: HistoryStore, flush_queue: FlushQueue, forget_args: dict) -> None:
    """Forget from the queue, the store, the engine and, for everything, the read marks.

    The writer is stopped first, at the end of the batch it is on (seconds, during a backfill),
    and only then are ticks held off, for the deletion alone: pages and the other periods'
    snapshots go on while this waits. With both stopped, no forgotten turn can be on its way to
    the store and land there afterwards.
    """
    with flush_queue.writes_paused(), cache.tick_lock:
        doomed = _forgets_turn(cache.usage, forget_args)  # asks the index, which the forget empties
        store.forget(**forget_args)
        flush_queue.discard(doomed)
        if cache.usage is not None:
            _forget_from_engine(cache.usage, forget_args)
        if forget_args.get("all"):
            cache._known_passthrough_locs = set()
            # The store is empty now, so every file must be read again
            # on the next start. A surviving mark would skip it forever.
            cache._last_mtime_ns_by_path = {}
            cache._marks_dirty = False
            clear_marks()


def _put_back(request: ForgetRequest, reason: str) -> None:
    """Leave a forget that was not applied for the next --persist start, unless a newer one is waiting there."""
    from tokenol.persistence.forget_handoff import request_path, submit_forget_request

    if request_path().exists():
        log.warning(
            "forget %s %s was not applied (%s) and another request is waiting: submit it again",
            request.kind, request.value or "", reason,
        )
        return
    submit_forget_request(request)
    log.warning(
        "forget %s %s was not applied (%s); the next --persist start applies it",
        request.kind, request.value or "", reason,
    )


class _Subscriber:
    __slots__ = ("queue",)

    def __init__(self) -> None:
        # Bounded queue: producer drops the oldest entry on overflow rather than
        # blocking, so a slow client can't stall fan-out to other subscribers.
        self.queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_MAXSIZE)


class _Group:
    """One producer task + its subscriber set, keyed by `period`."""

    def __init__(
        self,
        period: str,
        build_payload: Callable[[str], dict],
        compute_keys: Callable[[], frozenset[tuple[str, int, int]]],
        get_tick_seconds: Callable[[], int],
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        forget_hook: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.period = period
        self._build_payload = build_payload
        self._compute_keys = compute_keys
        self._get_tick_seconds = get_tick_seconds
        self._heartbeat_s = heartbeat_s
        self._forget_hook = forget_hook
        self.subscribers: set[_Subscriber] = set()
        self.task: asyncio.Task | None = None
        self.last_payload: dict | None = None

    async def run(self) -> None:
        """Producer loop with a two-stage gate:

        1. Stat all JSONL files (cheap). If the (path, size, mtime_ns) set is
           unchanged AND the last build is younger than `heartbeat_s`, skip the
           build entirely — most idle ticks land here, so per-tick CPU is just
           the cost of stat'ing a few hundred files.
        2. Otherwise rebuild and fan out.
        """
        prev_payload: dict | None = None
        prev_keys: frozenset[tuple[str, int, int]] | None = None
        last_change_ts = time.monotonic()
        last_built_at: float = 0.0
        loop = asyncio.get_running_loop()
        try:
            while True:
                tick = int(self._get_tick_seconds())
                idle_seconds = time.monotonic() - last_change_ts
                sleep_for = _effective_tick(tick, idle_seconds)

                # Per-tick forget probe — cheap when no request is pending.
                if self._forget_hook is not None:
                    try:
                        await self._forget_hook()
                    except Exception:
                        log.exception("forget hook failed — continuing tick")

                try:
                    keys = await loop.run_in_executor(None, self._compute_keys)
                except Exception:
                    log.exception("active-keys probe failed — forcing build")
                    keys = None

                now = time.monotonic()
                stale = (now - last_built_at) >= self._heartbeat_s
                changed = keys is None or keys != prev_keys
                if not (changed or stale or prev_payload is None):
                    await asyncio.sleep(sleep_for)
                    continue

                try:
                    curr = await loop.run_in_executor(None, self._build_payload, self.period, keys)
                except Exception:
                    log.exception("snapshot build failed — skipping tick")
                    await asyncio.sleep(sleep_for)
                    continue

                if prev_payload is None or _shallow_diff(prev_payload, curr):
                    last_change_ts = time.monotonic()
                self.last_payload = curr
                prev_payload = curr
                prev_keys = keys
                last_built_at = now

                for sub in list(self.subscribers):
                    self._push(sub, curr)

                await asyncio.sleep(sleep_for)
        except asyncio.CancelledError:
            raise

    @staticmethod
    def _push(sub: _Subscriber, payload: dict) -> None:
        """Non-blocking fan-out; on overflow, drop the oldest entry and replace.

        We never want a stuck client to back-pressure the producer.
        """
        try:
            sub.queue.put_nowait(payload)
            return
        except asyncio.QueueFull:
            pass
        with contextlib.suppress(asyncio.QueueEmpty):
            sub.queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            sub.queue.put_nowait(payload)


class SnapshotBroadcaster:
    """Shared producer for /api/stream: one task per `period`, fan-out to all tabs.

    The broadcaster is created once per app and held on `app.state.broadcaster`.
    Subscribers use `subscribe(period)` as an async generator yielding SSE-
    formatted strings.
    """

    def __init__(
        self,
        parse_cache: ParseCache,
        all_projects: bool,
        get_reference_usd: Callable[[], float],
        get_tick_seconds: Callable[[], int],
        get_thresholds: Callable[[], dict],
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        history_store: HistoryStore | None = None,
        flush_queue: FlushQueue | None = None,
        on_forget: Callable[[], None] | None = None,
    ) -> None:
        self._parse_cache = parse_cache
        self._all_projects = all_projects
        self._get_reference_usd = get_reference_usd
        self._get_tick_seconds = get_tick_seconds
        self._get_thresholds = get_thresholds
        self._heartbeat_s = heartbeat_s
        self._history_store = history_store
        self._flush_queue = flush_queue
        # Called on the event loop after a forget request has been applied to
        # the store and the engine, so app-level caches built from the store
        # (the hydrated warm tier, the merged snapshot) are dropped in the same
        # tick. Without it a forget left deleted turns being served from the
        # warm cache until it happened to be rebuilt.
        self._on_forget = on_forget
        # The forget being applied, and its request: shutdown must not close the store under it.
        self._forgetting: tuple[asyncio.Future[None], ForgetRequest] | None = None
        self._groups: dict[str, _Group] = {}
        self._lock = asyncio.Lock()

    def _compute_active_keys(self) -> frozenset[tuple[str, int, int]]:
        return compute_active_keys(self._all_projects)

    def _build_payload(self, period: str, active_keys: frozenset[tuple[str, int, int]] | None = None) -> dict:
        result: SnapshotResult = build_snapshot_full(
            self._parse_cache,
            all_projects=self._all_projects,
            reference_usd=self._get_reference_usd(),
            tick_seconds=int(self._get_tick_seconds()),
            period=period,
            thresholds=self._get_thresholds(),
            history_store=self._history_store,
            flush_queue=self._flush_queue,
            active_keys=active_keys,
        )
        return result.payload

    async def process_pending_forget(self) -> None:
        """Consume any pending forget request and apply it to the store + engine.

        Called once per broadcaster tick. Cheap when no request is pending — just
        a single os.stat() inside take_forget_request().
        """
        from tokenol.persistence.forget_handoff import take_forget_request

        # A store alone is not permission to write to one. Since the derivation
        # store may be the read-only handle a plain `serve` opens, "can we write?"
        # is flush_queue, which exists only under --persist. Returning BEFORE
        # take_forget_request() matters: that call unlinks the request file, so a
        # read-only server would consume the request and then fail to act on it,
        # leaving the user with a silently discarded delete.
        if self._history_store is None or self._flush_queue is None:
            return
        if self._forgetting is not None:
            if not self._forgetting[0].done():
                return  # one at a time: the next request stays on disk until this one is through
            await self._finish_forget()  # its tab was closed before the outcome was seen
        req = take_forget_request()
        if req is None:
            return

        loop = asyncio.get_running_loop()
        try:
            cache = self._parse_cache
            store = self._history_store
            # The engine keyword is the store's: both match sessions by the same stored columns.
            if req.kind == "session" and req.value:
                forget_args: dict = {"session_ids": [req.value]}
            elif req.kind == "project" and req.value:
                forget_args = {"cwd": req.value}
            elif req.kind == "older_than" and req.value:
                from datetime import datetime, timezone

                cutoff = datetime.fromisoformat(req.value)
                if cutoff.tzinfo is None:
                    cutoff = cutoff.replace(tzinfo=timezone.utc)
                # The store compares wall-clock UTC and drops the offset, so convert it here.
                forget_args = {"older_than": cutoff.astimezone(timezone.utc)}
            elif req.kind == "all":
                forget_args = {"all": True}
            else:
                forget_args = {}

            if forget_args:
                applying = loop.run_in_executor(None, _apply_forget, cache, store, self._flush_queue, forget_args)
                self._forgetting = applying, req
                # Cancelling this task would not stop the thread: _finish_forget then sees to it.
                await asyncio.shield(applying)
                self._forgetting = None

            if self._on_forget is not None:
                self._on_forget()
        except Exception:
            self._forgetting = None
            log.exception("processing forget request failed")

    async def subscribe(self, period: str) -> AsyncGenerator[str, None]:
        sub = _Subscriber()
        async with self._lock:
            grp = self._groups.get(period)
            if grp is None:
                grp = _Group(
                    period,
                    self._build_payload,
                    self._compute_active_keys,
                    self._get_tick_seconds,
                    heartbeat_s=self._heartbeat_s,
                    forget_hook=self.process_pending_forget,
                )
                grp.task = asyncio.create_task(grp.run(), name=f"snapshot-broadcaster:{period}")
                self._groups[period] = grp
            grp.subscribers.add(sub)
            # Bootstrap a late-joining subscriber with the most recent payload so
            # they don't wait a full tick for their first message.
            if grp.last_payload is not None:
                _Group._push(sub, grp.last_payload)

        prev_payload: dict | None = None
        try:
            while True:
                payload = await sub.queue.get()
                data = payload if prev_payload is None else _shallow_diff(prev_payload, payload)
                prev_payload = payload
                if data:
                    yield f"data: {json.dumps(data)}\n\n"
        finally:
            async with self._lock:
                grp.subscribers.discard(sub)
                if not grp.subscribers:
                    if grp.task is not None:
                        grp.task.cancel()
                    self._groups.pop(period, None)

    async def shutdown(self) -> None:
        async with self._lock:
            tasks = [g.task for g in self._groups.values() if g.task is not None]
            for t in tasks:
                t.cancel()
            self._groups.clear()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        await self._finish_forget()

    async def _finish_forget(self) -> None:
        """Let a forget under way complete before the store closes; put its request back if it did not."""
        if self._forgetting is None:
            return
        applying, request = self._forgetting
        self._forgetting = None
        _, late = await asyncio.wait({applying}, timeout=FORGET_STOP_TIMEOUT_S)
        if late or applying.exception() is not None:
            _put_back(request, "still waiting at the stop" if late else repr(applying.exception()))

    def group_count(self) -> int:
        """Number of active producer groups (testing aid)."""
        return len(self._groups)

    def cached_payload(self, period: str) -> dict | None:
        """Latest broadcast payload for *period*, or None if no group is live."""
        grp = self._groups.get(period)
        return grp.last_payload if grp is not None else None
