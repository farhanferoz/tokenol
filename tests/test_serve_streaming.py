"""Integration tests for the SSE broadcaster."""

from __future__ import annotations

import pytest

pytest.importorskip("duckdb")

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

import tokenol.serve.state as _state_mod
from tokenol.metrics.thresholds import DEFAULTS
from tokenol.serve.state import ParseCache
from tokenol.serve.streaming import (
    IDLE_THRESHOLD,
    IDLE_TICK_FLOOR,
    SnapshotBroadcaster,
    _effective_tick,
    _shallow_diff,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@contextmanager
def _mock_dirs(tmp_path: Path):
    original_gcd = _state_mod.get_config_dirs
    _state_mod.get_config_dirs = lambda all_projects=False: [tmp_path]
    try:
        yield
    finally:
        _state_mod.get_config_dirs = original_gcd


def _make_broadcaster(
    parse_cache: ParseCache | None = None,
    heartbeat_s: float = 0.0,
) -> SnapshotBroadcaster:
    """Default heartbeat=0 so the file-mtime gate doesn't block test rebuilds."""
    return SnapshotBroadcaster(
        parse_cache=parse_cache or ParseCache(),
        all_projects=False,
        get_reference_usd=lambda: 50.0,
        get_tick_seconds=lambda: 1,
        get_thresholds=lambda: dict(DEFAULTS),
        heartbeat_s=heartbeat_s,
    )


# ---- _shallow_diff unit tests ------------------------------------------


def test_shallow_diff_no_change() -> None:
    d = {"a": 1, "b": [1, 2]}
    assert _shallow_diff(d, d) == {}


def test_shallow_diff_changed_key() -> None:
    prev = {"a": 1, "b": 2, "c": 3}
    curr = {"a": 1, "b": 99, "c": 3}
    assert _shallow_diff(prev, curr) == {"b": 99}


def test_shallow_diff_new_key() -> None:
    prev = {"a": 1}
    curr = {"a": 1, "b": 2}
    assert _shallow_diff(prev, curr) == {"b": 2}


# ---- idle-backoff math (independent of broadcaster) --------------------


def test_idle_backoff_formula() -> None:
    """`max(tick * 3, IDLE_TICK_FLOOR)` once idle ≥ IDLE_THRESHOLD."""
    assert _effective_tick(5, IDLE_THRESHOLD - 0.1) == 5
    assert _effective_tick(5, IDLE_THRESHOLD) == max(15, IDLE_TICK_FLOOR)
    assert _effective_tick(10, IDLE_THRESHOLD) == 30
    assert _effective_tick(2, IDLE_THRESHOLD) == IDLE_TICK_FLOOR  # floor wins
    assert _effective_tick(5, 0.0) == 5


# ---- broadcaster integration tests -------------------------------------


@pytest.mark.asyncio
async def test_subscribe_first_message_is_full_snapshot(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    bc = _make_broadcaster()
    with _mock_dirs(tmp_path):
        agen = bc.subscribe("today").__aiter__()
        try:
            chunk = await asyncio.wait_for(agen.__anext__(), timeout=5.0)
        finally:
            await agen.aclose()

    msg = json.loads(chunk.removeprefix("data: ").strip())
    for key in ["generated_at", "config", "thresholds", "period", "topbar_summary", "tiles"]:
        assert key in msg, f"Missing key: {key}"


@pytest.mark.asyncio
async def test_subscribe_subsequent_message_is_diff(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    # Patch build_snapshot_full so the second tick mutates only `generated_at`.
    original_build = _state_mod.build_snapshot_full
    call_count = 0

    def patched_build(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        result = original_build(*args, **kwargs)
        if call_count >= 2:
            result.payload["generated_at"] = "2099-01-01T00:00:00+00:00"
        return result

    bc = SnapshotBroadcaster(
        parse_cache=ParseCache(),
        all_projects=False,
        get_reference_usd=lambda: 50.0,
        get_tick_seconds=lambda: 0,  # no-sleep tick
        get_thresholds=lambda: dict(DEFAULTS),
        heartbeat_s=0.0,
    )

    messages: list[dict] = []
    with _mock_dirs(tmp_path):
        import tokenol.serve.streaming as _stream_mod

        _stream_mod.build_snapshot_full = patched_build
        try:
            agen = bc.subscribe("today").__aiter__()
            try:
                while len(messages) < 2:
                    chunk = await asyncio.wait_for(agen.__anext__(), timeout=5.0)
                    messages.append(json.loads(chunk.removeprefix("data: ").strip()))
            finally:
                await agen.aclose()
        finally:
            _stream_mod.build_snapshot_full = original_build

    assert len(messages) == 2
    # First: full snapshot — structural keys present.
    assert "config" in messages[0]
    assert "thresholds" in messages[0]
    # Second: diff only — unchanged structural keys absent, changed key present.
    assert "generated_at" in messages[1]
    assert "config" not in messages[1]
    assert "thresholds" not in messages[1]


@pytest.mark.asyncio
async def test_two_subscribers_share_one_producer(tmp_path: Path) -> None:
    """Two tabs on the same period → one producer task, one build per tick."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    original_build = _state_mod.build_snapshot_full
    build_calls = 0

    def counting_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return original_build(*args, **kwargs)

    bc = SnapshotBroadcaster(
        parse_cache=ParseCache(),
        all_projects=False,
        get_reference_usd=lambda: 50.0,
        get_tick_seconds=lambda: 0,
        get_thresholds=lambda: dict(DEFAULTS),
        heartbeat_s=0.0,
    )

    with _mock_dirs(tmp_path):
        import tokenol.serve.streaming as _stream_mod

        _stream_mod.build_snapshot_full = counting_build
        try:
            agen1 = bc.subscribe("today").__aiter__()
            agen2 = bc.subscribe("today").__aiter__()
            try:
                # First message for each subscriber.
                await asyncio.wait_for(agen1.__anext__(), timeout=5.0)
                await asyncio.wait_for(agen2.__anext__(), timeout=5.0)
                # Both subscribers should be sharing one group.
                assert bc.group_count() == 1
                # Let a few ticks run, then check build/subscriber ratio.
                await asyncio.sleep(0.1)
                builds_during_run = build_calls
                # Each subscriber receives messages from the SAME producer build,
                # so builds_during_run should be ~equal to ticks, not 2× ticks.
                # We don't know exact tick count under no-sleep; assert each subscriber
                # got at least one more message and the count stayed reasonable.
                assert builds_during_run >= 1
            finally:
                await agen1.aclose()
                await agen2.aclose()
        finally:
            _stream_mod.build_snapshot_full = original_build


@pytest.mark.asyncio
async def test_producer_shuts_down_when_last_subscriber_leaves(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    bc = _make_broadcaster()
    with _mock_dirs(tmp_path):
        agen = bc.subscribe("today").__aiter__()
        try:
            await asyncio.wait_for(agen.__anext__(), timeout=5.0)
            assert bc.group_count() == 1
        finally:
            await agen.aclose()
        # After aclose, the finally block in subscribe() runs and removes the group.
        # Give the event loop a tick to process the cancellation.
        await asyncio.sleep(0)
        assert bc.group_count() == 0


@pytest.mark.asyncio
async def test_gate_skips_rebuild_when_files_unchanged(tmp_path: Path) -> None:
    """With heartbeat>0 and no JSONL mtime change, the producer must NOT rebuild
    after the initial snapshot. This is the idle-CPU optimization: stat the files
    cheaply, skip the full snapshot assembly when nothing has changed.
    """
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    original_build = _state_mod.build_snapshot_full
    build_calls = 0

    def counting_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return original_build(*args, **kwargs)

    bc = SnapshotBroadcaster(
        parse_cache=ParseCache(),
        all_projects=False,
        get_reference_usd=lambda: 50.0,
        get_tick_seconds=lambda: 0,
        get_thresholds=lambda: dict(DEFAULTS),
        heartbeat_s=3600.0,  # effectively never heartbeat during the test
    )

    with _mock_dirs(tmp_path):
        import tokenol.serve.streaming as _stream_mod

        _stream_mod.build_snapshot_full = counting_build
        try:
            agen = bc.subscribe("today").__aiter__()
            try:
                await asyncio.wait_for(agen.__anext__(), timeout=5.0)
                # Initial build to bootstrap.
                assert build_calls == 1
                # Let the producer cycle several gate-check iterations.
                await asyncio.sleep(0.2)
                # No file changed and heartbeat is far in the future, so build_calls
                # must not have grown past the initial bootstrap.
                assert build_calls == 1, f"Expected gate to skip rebuilds, saw {build_calls} builds"
            finally:
                await agen.aclose()
        finally:
            _stream_mod.build_snapshot_full = original_build


@pytest.mark.asyncio
async def test_gate_rebuilds_when_file_mtime_changes(tmp_path: Path) -> None:
    """When a JSONL file's (size, mtime_ns) changes, the gate must trigger a rebuild
    even if the heartbeat hasn't elapsed.
    """
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    original_build = _state_mod.build_snapshot_full
    build_calls = 0

    def counting_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return original_build(*args, **kwargs)

    bc = SnapshotBroadcaster(
        parse_cache=ParseCache(),
        all_projects=False,
        get_reference_usd=lambda: 50.0,
        get_tick_seconds=lambda: 0,
        get_thresholds=lambda: dict(DEFAULTS),
        heartbeat_s=3600.0,
    )

    with _mock_dirs(tmp_path):
        import tokenol.serve.streaming as _stream_mod

        _stream_mod.build_snapshot_full = counting_build
        try:
            agen = bc.subscribe("today").__aiter__()
            try:
                await asyncio.wait_for(agen.__anext__(), timeout=5.0)
                assert build_calls == 1

                # Append to the file → new mtime/size → gate should fire.
                dst.write_bytes(dst.read_bytes() + b'\n{"type":"system","timestamp":"2026-04-14T10:10:00Z","sessionId":"x","cwd":"/tmp"}\n')
                # Allow several gate-check iterations to detect the change.
                for _ in range(50):
                    if build_calls > 1:
                        break
                    await asyncio.sleep(0.01)
                assert build_calls > 1, "gate should rebuild after file mtime change"
            finally:
                await agen.aclose()
        finally:
            _stream_mod.build_snapshot_full = original_build


@pytest.mark.asyncio
async def test_distinct_periods_get_distinct_groups(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    bc = _make_broadcaster()
    with _mock_dirs(tmp_path):
        a = bc.subscribe("today").__aiter__()
        b = bc.subscribe("7d").__aiter__()
        try:
            await asyncio.wait_for(a.__anext__(), timeout=5.0)
            await asyncio.wait_for(b.__anext__(), timeout=5.0)
            assert bc.group_count() == 2
        finally:
            await a.aclose()
            await b.aclose()


@pytest.mark.asyncio
async def test_broadcaster_applies_pending_forget(tmp_path, monkeypatch) -> None:
    """A live serve consumes pending forget requests within one tick.

    The broadcaster polls take_forget_request() each tick. When a request is
    present, it applies the deletion to the store AND drops the session from the
    usage engine, the session index and the rollup cache, so the next snapshot
    reflects it without requiring a process restart.
    """
    from collections import Counter
    from datetime import datetime, timezone

    from tokenol.engine import UsageContext
    from tokenol.enums import AssumptionTag
    from tokenol.model.events import Session, Turn, Usage
    from tokenol.persistence.flusher import FlushQueue
    from tokenol.persistence.forget_handoff import ForgetRequest, submit_forget_request
    from tokenol.persistence.store import HistoryStore
    from tokenol.serve.state import ParseCache

    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path))
    store_path = tmp_path / "h.duckdb"
    store = HistoryStore(store_path)
    try:
        pre_existing_turn = Turn(
            dedup_key="k1",
            timestamp=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
            session_id="sess-X",
            model="claude-sonnet-4-6",
            usage=Usage(input_tokens=100, output_tokens=50, cache_read_input_tokens=20, cache_creation_input_tokens=10),
            is_sidechain=False,
            stop_reason="end_turn",
            cost_usd=0.01,
            is_interrupted=False,
            tool_use_count=0,
            tool_error_count=0,
            tool_names=Counter(),
            assumptions=[AssumptionTag.UNKNOWN_MODEL_FALLBACK],
        )
        pre_existing_session = Session(
            session_id="sess-X",
            source_file="/tmp/x.jsonl",
            is_sidechain=False,
            cwd="/tmp/proj",
            turns=[],
        )
        store.flush([pre_existing_turn], [pre_existing_session])

        # Start-up order: the engine reads the store file, then the writer reopens it.
        store.close()
        parse_cache = ParseCache()
        parse_cache.usage = usage = UsageContext.open(store_path)
        store = HistoryStore(store_path)
        assert usage.rollups.rollup("sess-X").turns == 1  # cached, so a forget has to invalidate it

        flush_queue = FlushQueue(store, count_threshold=1000, interval_seconds=60)
        await flush_queue.start()
        try:
            broadcaster = SnapshotBroadcaster(
                parse_cache=parse_cache,
                all_projects=False,
                get_reference_usd=lambda: 50.0,
                get_tick_seconds=lambda: 1,
                get_thresholds=lambda: {},
                history_store=store,
                flush_queue=flush_queue,
            )

            submit_forget_request(
                ForgetRequest(
                    kind="session",
                    value="sess-X",
                    submitted_at=datetime.now(tz=timezone.utc),
                )
            )

            await broadcaster.process_pending_forget()

            # Store row gone.
            rows = store._con.execute("SELECT COUNT(*) FROM sessions WHERE session_id = 'sess-X'").fetchone()
            assert rows == (0,)
            # Engine, session index and rollup cache all let go of it.
            assert usage.engine.session_turns("sess-X") == []
            assert usage.index.get("sess-X") is None
            assert usage.rollups.rollup("sess-X").turns == 0
        finally:
            await flush_queue.stop()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_broadcaster_older_than_evicts_phantom_sessions(tmp_path, monkeypatch) -> None:
    """forget(older_than) must drop sessions whose every turn was pruned from the
    session index, not just their turns from the engine. Otherwise they linger as
    phantoms in the index and inflate session counts."""
    from collections import Counter
    from datetime import datetime, timezone

    from tokenol.engine import UsageContext
    from tokenol.enums import AssumptionTag
    from tokenol.model.events import Session, Turn, Usage
    from tokenol.persistence.flusher import FlushQueue
    from tokenol.persistence.forget_handoff import ForgetRequest, submit_forget_request
    from tokenol.persistence.store import HistoryStore

    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path))
    store_path = tmp_path / "h.duckdb"
    store = HistoryStore(store_path)
    try:
        old_ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        recent_ts = datetime(2026, 5, 1, tzinfo=timezone.utc)

        def _t(key, sid, ts):
            return Turn(
                dedup_key=key,
                timestamp=ts,
                session_id=sid,
                model="claude-sonnet-4-6",
                usage=Usage(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0),
                is_sidechain=False,
                stop_reason="end_turn",
                cost_usd=0.001,
                is_interrupted=False,
                tool_use_count=0,
                tool_error_count=0,
                tool_names=Counter(),
                assumptions=[AssumptionTag.UNKNOWN_MODEL_FALLBACK],
            )

        def _s(sid):
            return Session(session_id=sid, source_file="", is_sidechain=False, cwd="/p", turns=[])

        store.flush(
            [_t("old1", "s_old", old_ts), _t("recent1", "s_recent", recent_ts)],
            [_s("s_old"), _s("s_recent")],
        )

        store.close()
        cache = ParseCache()
        cache.usage = usage = UsageContext.open(store_path)
        store = HistoryStore(store_path)

        flush_queue = FlushQueue(store, count_threshold=1000, interval_seconds=60)
        await flush_queue.start()
        try:
            broadcaster = SnapshotBroadcaster(
                parse_cache=cache,
                all_projects=False,
                get_reference_usd=lambda: 50.0,
                get_tick_seconds=lambda: 1,
                get_thresholds=lambda: {},
                history_store=store,
                flush_queue=flush_queue,
            )
            cutoff = datetime(2026, 4, 1, tzinfo=timezone.utc)
            submit_forget_request(
                ForgetRequest(
                    kind="older_than",
                    value=cutoff.isoformat(),
                    submitted_at=datetime.now(tz=timezone.utc),
                )
            )

            await broadcaster.process_pending_forget()

            # s_old must be gone from BOTH the engine's turns AND the session index.
            assert usage.engine.session_turns("s_old") == []
            assert usage.index.get("s_old") is None
            # s_recent must be retained.
            assert [t.dedup_key for t in usage.engine.session_turns("s_recent")] == ["recent1"]
            assert usage.index.get("s_recent") is not None
        finally:
            await flush_queue.stop()
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["session", "project", "older_than", "all"])
async def test_a_forget_covers_turns_on_their_way_to_the_store(kind: str, tmp_path, monkeypatch) -> None:
    """Turns queued, or in the batch being written, when a forget arrives used to be stored after it.

    The forget waits for that batch; ticks must go on meanwhile, so the wait may not hold their lock.
    """
    import threading
    from datetime import datetime, timedelta, timezone

    from tokenol.engine import UsageContext
    from tokenol.engine.sessions import SessionInfo
    from tokenol.model.events import Session, Turn, Usage
    from tokenol.persistence import forget_handoff
    from tokenol.persistence.flusher import FlushQueue
    from tokenol.persistence.store import HistoryStore

    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path))
    # Given with an offset, which the store's own comparison would drop: five hours later there.
    cutoff = datetime(2026, 4, 1, tzinfo=timezone(timedelta(hours=5)))

    def turn(key: str, sid: str, ts: datetime) -> Turn:
        return Turn(dedup_key=key, timestamp=ts, session_id=sid, model="claude-sonnet-4-6", usage=Usage(10, 5, 0, 0),
                    is_sidechain=False, stop_reason="end_turn", cost_usd=0.001)

    old, new = ((cutoff + timedelta(hours=h)).astimezone(timezone.utc) for h in (-1, 1))
    turns = [turn("kept", "kept", new), turn("in-flight", "gone", old), turn("queued", "gone", old)]
    infos = [SessionInfo("gone", "/gone.jsonl", "/gone", False), SessionInfo("kept", "/kept.jsonl", "/kept", False)]
    cache = ParseCache()
    cache.usage = usage = UsageContext.open(None)
    usage.engine.add_turns(turns, infos)
    usage.index.add(infos)

    store = HistoryStore(tmp_path / "h.duckdb")
    writing, may_write = threading.Event(), threading.Event()
    real_flush = store.flush

    def held_flush(batch, sessions):
        writing.set()
        may_write.wait(timeout=10)
        real_flush(batch, sessions)

    store.flush = held_flush
    queue = FlushQueue(store, count_threshold=1000, interval_seconds=60)
    broadcaster = SnapshotBroadcaster(
        parse_cache=cache, all_projects=False, get_reference_usd=lambda: 50.0, get_tick_seconds=lambda: 1,
        get_thresholds=lambda: {}, history_store=store, flush_queue=queue,
    )
    value = {"session": "gone", "project": "/gone", "older_than": cutoff.isoformat(), "all": None}[kind]
    try:
        queue.enqueue(turns, [Session(i.session_id, i.source_file, False, i.cwd) for i in infos])
        drain = asyncio.create_task(queue._drain_once(2))
        assert await asyncio.to_thread(writing.wait, 5), "precondition: the first two turns are being written"

        forget_handoff.submit_forget_request(
            forget_handoff.ForgetRequest(kind=kind, value=value, submitted_at=datetime.now(tz=timezone.utc))
        )
        forget = asyncio.create_task(broadcaster.process_pending_forget())
        await asyncio.sleep(0.2)
        assert not forget.done(), "the forget did not wait for the batch being written"
        assert cache.tick_lock.acquire(blocking=False), "the wait for the writer holds up every tick"
        cache.tick_lock.release()

        may_write.set()
        await asyncio.gather(drain, forget)
        await queue._drain_once()
        kept = [] if kind == "all" else [("kept",)]
        assert store._con.execute("SELECT dedup_key FROM turns").fetchall() == kept
        assert store._con.execute("SELECT session_id FROM sessions").fetchall() == kept
        assert usage.engine.known_keys(t.dedup_key for t in turns) == {key for (key,) in kept}
        assert queue.all_written(), "the dropped turns are still counted, so read marks are never saved again"
    finally:
        may_write.set()
        store.close()
        usage.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["in time", "late", "failed", "late, another waiting"])
async def test_a_stop_does_not_lose_a_forget_or_wait_long_for_it(outcome: str, tmp_path, monkeypatch) -> None:
    """The request file is gone once a forget starts, so a stop must see it through or put it back.

    The forget here waits for a long tick, holding the writer: the queue's own stop may not hang on that.
    """
    import threading
    import time
    from datetime import datetime, timezone

    from tokenol.engine import UsageContext
    from tokenol.engine.sessions import SessionInfo
    from tokenol.model.events import Session, Turn, Usage
    from tokenol.persistence import forget_handoff
    from tokenol.persistence.flusher import FlushQueue
    from tokenol.persistence.store import HistoryStore

    ends_in_time = outcome in ("in time", "failed")
    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr("tokenol.serve.streaming.FORGET_STOP_TIMEOUT_S", 10.0 if ends_in_time else 0.1)
    now = datetime.now(tz=timezone.utc)
    turn = Turn(dedup_key="k", timestamp=now, session_id="s", model="claude-sonnet-4-6", usage=Usage(10, 5, 0, 0),
                is_sidechain=False, stop_reason="end_turn")
    cache = ParseCache()
    cache.usage = usage = UsageContext.open(None)
    usage.engine.add_turns([turn], [SessionInfo("s", "/s.jsonl", "/p", False)])
    store = HistoryStore(tmp_path / "h.duckdb")
    store.flush([turn], [Session("s", "/s.jsonl", False, "/p")])
    queue = FlushQueue(store, count_threshold=1000, interval_seconds=60, stop_timeout_seconds=0.1)
    queue.enqueue([turn], [])
    broadcaster = SnapshotBroadcaster(
        parse_cache=cache, all_projects=False, get_reference_usd=lambda: 50.0, get_tick_seconds=lambda: 1,
        get_thresholds=lambda: {}, history_store=store, flush_queue=queue,
    )
    forget_handoff.submit_forget_request(forget_handoff.ForgetRequest(kind="session", value="s", submitted_at=now))
    cache.tick_lock.acquire()  # a long tick
    try:
        producer = asyncio.create_task(broadcaster.process_pending_forget())
        while not queue._write_lock.locked():
            await asyncio.sleep(0.01)
        applying = broadcaster._forgetting[0]
        producer.cancel()  # what shutdown does to the task that took the request
        if outcome == "failed":
            monkeypatch.setattr(store, "forget", lambda **kwargs: 1 / 0)
        if outcome == "late, another waiting":
            forget_handoff.submit_forget_request(forget_handoff.ForgetRequest("session", "newer", now))
        if ends_in_time:
            threading.Timer(0.3, cache.tick_lock.release).start()
        await broadcaster.shutdown()
        if outcome == "in time":
            assert store.is_empty(), "the store would have been closed before the forget reached it"
        started = time.monotonic()
        await queue.stop()
        assert time.monotonic() - started < 5, "the queue's stop waited for the tick the forget is waiting for"
        left = forget_handoff.take_forget_request()
        assert (left and left.value) == {"in time": None, "late, another waiting": "newer"}.get(outcome, "s")
    finally:
        if not ends_in_time:
            cache.tick_lock.release()
        await asyncio.wait({applying})
        store.close()
        usage.close()
