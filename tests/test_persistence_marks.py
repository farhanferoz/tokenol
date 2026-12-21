"""Per-file parse marks survive a restart, but only once their turns are stored.

Without persisted marks every cold start re-parses the whole corpus (5,120
files, over five minutes measured on the live server) to rediscover what the
store already holds. With them, an unchanged file costs one stat().

The invariant that makes this safe: a mark reaches disk only after the flusher
reports every enqueued turn WRITTEN, so a crash can never leave a mark that
outruns the data. On plain `serve` (no writer) marks are neither loaded nor
saved: nothing persists the derived turns there, so skipping a file would drop
them entirely.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from conftest import engine_turns, seed_history_store

import tokenol.serve.state as _state_mod
from tokenol.engine import UsageContext, UsageEngine
from tokenol.serve.state import ParseCache, build_snapshot_full

FIXTURES_DIR = Path(__file__).parent / "fixtures"
# basic.jsonl holds two assistant turns, both dated 2026-04-14.
BASIC_JSONL_TURNS = 2


def test_marks_round_trip_and_tolerate_garbage(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path / "hist"))
    from tokenol.persistence.marks import clear_marks, load_marks, marks_path, save_marks

    assert load_marks() == {}
    marks = {tmp_path / "a.jsonl": 123, tmp_path / "b.jsonl": 456}
    save_marks(marks)
    assert marks_path().is_file()
    assert load_marks() == marks
    assert not list(marks_path().parent.glob("*.tmp")), "temp file left behind"

    marks_path().write_text("{not json")
    assert load_marks() == {}

    clear_marks()
    clear_marks()  # idempotent
    assert not marks_path().exists()


@pytest.fixture
def persist_setup(tmp_path, monkeypatch):
    pytest.importorskip("duckdb")
    from tokenol.persistence.flusher import FlushQueue
    from tokenol.persistence.store import HistoryStore

    (tmp_path / "projects").mkdir(parents=True)
    src = tmp_path / "projects" / "sess-001.jsonl"
    src.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path / ".tokenol"))
    monkeypatch.setattr(_state_mod, "get_config_dirs", lambda all_projects=False: [tmp_path])
    db = tmp_path / ".tokenol" / "history.duckdb"
    db.parent.mkdir(parents=True)
    seed_history_store(db, days_ago=5, turns=3)
    store = HistoryStore(db)
    queue = FlushQueue(store, count_threshold=1_000_000, interval_seconds=1000)
    yield store, queue, src
    store.close()


def _stored_keys(store) -> set[str]:
    """Every dedup key the store file holds (raw SQL: the store has no read API for turns)."""
    with store._lock:
        return {r[0] for r in store._con.execute("SELECT dedup_key FROM turns").fetchall()}


def _restart(store):
    """A restart in start-up order: the engine reads the store file, then the writer reopens it.

    Returns (usage context, reopened store, a fresh flush queue on it).
    """
    from tokenol.persistence.flusher import FlushQueue
    from tokenol.persistence.store import HistoryStore

    path = store.path
    store.close()
    usage = UsageContext.open(path)
    reopened = HistoryStore(path)
    return usage, reopened, FlushQueue(reopened, count_threshold=1_000_000, interval_seconds=1000)


@pytest.mark.asyncio
async def test_marks_are_saved_only_after_the_flush_is_written(persist_setup, monkeypatch) -> None:
    store, queue, src = persist_setup
    from tokenol.persistence.marks import marks_path

    monkeypatch.setattr(_state_mod, "_MARKS_SAVE_INTERVAL_SECONDS", 0.0)
    # A file whose read fails must never be marked: a mark would skip it on every later start.
    broken = src.with_name("broken.jsonl")
    broken.write_bytes(src.read_bytes())
    real = _state_mod.parse_file

    def flaky(path):
        if path == broken:
            raise OSError("simulated read failure")
        return real(path)

    monkeypatch.setattr(_state_mod, "parse_file", flaky)
    cache = ParseCache()

    # Nor may a file whose turns the engine refuses: it is tried again, and holds back no other.
    refused = src.with_name("refused.jsonl")
    refused.write_text(src.read_text().replace("sess-001", "sess-refused").replace("msg-", "msg-r-"))
    others = [src.with_name(f"other{i}.jsonl") for i in range(30)]
    for i, other in enumerate(others):
        other.write_text(src.read_text().replace("msg-", f"msg-{i}-"))
    real_add = UsageEngine.add_turns
    writes: list[int] = []

    def picky(engine, turns, sessions):
        writes.append(len(turns))
        if any(t.session_id == "sess-refused" for t in turns):
            raise RuntimeError("simulated engine failure")
        return real_add(engine, turns, sessions)

    with monkeypatch.context() as m:
        m.setattr(UsageEngine, "add_turns", picky)
        build_snapshot_full(cache, history_store=store, flush_queue=queue)
    assert set(cache._last_mtime_ns_by_path) == {src, *others}
    assert len(engine_turns(cache.usage)) == 31 * BASIC_JSONL_TURNS
    assert len(writes) <= 12, "one refused file must not cost a write for every other file"

    build_snapshot_full(cache, history_store=store, flush_queue=queue)  # parses, enqueues
    assert len(engine_turns(cache.usage)) == 32 * BASIC_JSONL_TURNS, "the refused file was not tried again"
    assert not marks_path().exists(), "marks written before the turns were flushed"

    build_snapshot_full(cache, history_store=store, flush_queue=queue)  # still unflushed
    assert not marks_path().exists()

    await queue._drain_once()
    assert queue.all_written()
    build_snapshot_full(cache, history_store=store, flush_queue=queue)  # first tick after the write
    assert marks_path().is_file()
    saved = json.loads(marks_path().read_text())
    assert saved == {str(p): p.stat().st_mtime_ns for p in (src, refused, *others)}, "only a file that was read may be marked"


@pytest.mark.asyncio
async def test_a_restart_skips_files_whose_marks_are_persisted(persist_setup, monkeypatch) -> None:
    store, queue, src = persist_setup
    monkeypatch.setattr(_state_mod, "_MARKS_SAVE_INTERVAL_SECONDS", 0.0)
    first = ParseCache()
    build_snapshot_full(first, history_store=store, flush_queue=queue)
    await queue._drain_once()
    build_snapshot_full(first, history_store=store, flush_queue=queue)  # saves marks

    parsed: list[Path] = []
    real = _state_mod.parse_file

    def spy(path):
        parsed.append(path)
        return real(path)

    monkeypatch.setattr(_state_mod, "parse_file", spy)

    # "Restart": a fresh ParseCache against the same store and sidecar.
    usage, store, queue = _restart(store)
    second = ParseCache()
    second.usage = usage
    build_snapshot_full(second, history_store=store, flush_queue=queue)

    assert parsed == [], f"unchanged files were re-parsed after restart: {parsed}"
    # The skipped file's turns are in the store, and the engine loaded them from it:
    # known to the dedup check, and held exactly once.
    stored = {k for k in _stored_keys(store) if not k.startswith("warm-")}
    assert len(stored) == BASIC_JSONL_TURNS, "the skipped file's turns must be in the store"
    assert usage.engine.known_keys(stored) == stored
    assert len(usage.engine.session_turns("sess-001")) == BASIC_JSONL_TURNS, "old turns were rebuilt into the engine"

    # A file that changed while the server was down IS parsed again.
    time.sleep(0.01)
    src.write_bytes(src.read_bytes() + b"\n")
    build_snapshot_full(second, history_store=store, flush_queue=queue)
    assert parsed == [src]
    assert len(usage.engine.session_turns("sess-001")) == BASIC_JSONL_TURNS, "the re-read file added duplicates"
    store.close()


@pytest.mark.asyncio
async def test_a_session_stored_without_its_project_gets_it_from_its_transcript(persist_setup, monkeypatch) -> None:
    """0.9.0 and earlier stored a third of a real history that way. Only the details may come back with it:
    a turn the transcript has and the store lacks may have been forgotten on purpose."""
    store, queue, src = persist_setup
    monkeypatch.setattr(_state_mod, "_MARKS_SAVE_INTERVAL_SECONDS", 0.0)
    src.write_text(src.read_text().replace('"isSidechain"', '"cwd":"/proj/one","isSidechain"'))
    other = src.with_name("sess-other.jsonl")
    other.write_text(src.read_text().replace("sess-001", "sess-other").replace("msg-", "other-"))
    first = ParseCache()
    build_snapshot_full(first, history_store=store, flush_queue=queue)
    await queue._drain_once()
    build_snapshot_full(first, history_store=store, flush_queue=queue)  # saves marks
    details = "SELECT cwd, source_file FROM sessions WHERE session_id = 'sess-001'"
    whole = store._con.execute(details).fetchone()
    assert all(whole), "precondition: stored with its project"
    forgotten = store._con.execute("SELECT min(dedup_key) FROM turns WHERE session_id = 'sess-001'").fetchone()
    store._con.execute("DELETE FROM turns WHERE dedup_key = ?", forgotten)
    turns = _stored_keys(store)
    store._con.execute("UPDATE sessions SET cwd = NULL, source_file = NULL WHERE session_id = 'sess-001'")

    parsed: list[Path] = []
    real = _state_mod.parse_file
    monkeypatch.setattr(_state_mod, "parse_file", lambda path: parsed.append(path) or real(path))
    usage, store, queue = _restart(store)
    second = ParseCache()
    second.usage = usage
    build_snapshot_full(second, history_store=store, flush_queue=queue)
    await queue._drain_once()

    assert parsed == [src], "only the transcript of the incomplete session is read again"
    assert usage.index.project_cwd("sess-001") == whole[0]
    assert store._con.execute(details).fetchone() == whole
    assert _stored_keys(store) == turns, "the repair brought a forgotten turn back"
    assert usage.engine.known_keys(forgotten) == set()
    store.close()


@pytest.mark.asyncio
async def test_save_cadence_is_bounded(persist_setup, monkeypatch) -> None:
    """First eligible tick saves; a change inside the interval waits its turn.

    The "never saved yet" sentinel must NOT be a clock reading. It was 0.0, and
    time.monotonic()'s origin is arbitrary — uptime, on Linux — so on a
    long-running machine 0.0 read as "never" and the first tick saved, while on
    a freshly booted CI runner it read as "saved just now" and nothing saved at
    all. That is why this test went red on 3.10/3.11/3.12 and green here. The
    `is None` assertion below is the regression pin; the rest of the test then
    drives the interval by moving the recorded time, never the clock.
    """
    store, queue, src = persist_setup
    from tokenol.persistence import marks as marks_mod

    saves: list[dict] = []
    monkeypatch.setattr(_state_mod, "save_marks", lambda m: saves.append(dict(m)))
    monkeypatch.setattr(_state_mod, "_MARKS_SAVE_INTERVAL_SECONDS", 1000.0)

    cache = ParseCache()
    build_snapshot_full(cache, history_store=store, flush_queue=queue)
    assert cache._marks_saved_at is None, "'never saved' must not be expressed as a clock value"
    assert saves == [], "nothing is written before the flush"

    await queue._drain_once()
    build_snapshot_full(cache, history_store=store, flush_queue=queue)
    assert len(saves) == 1, "the first eligible tick must save whatever the machine's uptime"
    assert saves[0] == {src: src.stat().st_mtime_ns}
    assert cache._marks_saved_at is not None

    # Change the file again, still inside the interval: must NOT save.
    time.sleep(0.01)
    src.touch()
    build_snapshot_full(cache, history_store=store, flush_queue=queue)
    await queue._drain_once()
    build_snapshot_full(cache, history_store=store, flush_queue=queue)
    assert len(saves) == 1, f"a change inside the interval must not trigger a save, got {len(saves)}"

    # Once the interval has elapsed, the pending change is written.
    cache._marks_saved_at -= 2 * _state_mod._MARKS_SAVE_INTERVAL_SECONDS
    build_snapshot_full(cache, history_store=store, flush_queue=queue)
    assert saves[1:] == [{src: src.stat().st_mtime_ns}], f"a change after the interval must save exactly once more, got {len(saves)} saves"
    assert marks_mod.marks_path().exists() is False, "save was stubbed; nothing should touch disk here"


def test_plain_serve_never_loads_or_saves_marks(persist_setup, monkeypatch) -> None:
    """No flush queue means no writer, so marks are inert even if a stale file exists."""
    store, _queue, src = persist_setup
    from tokenol.persistence.marks import marks_path, save_marks

    save_marks({src: src.stat().st_mtime_ns})  # a mark left by an earlier --persist run
    before = marks_path().stat().st_mtime_ns
    parsed: list[Path] = []
    real = _state_mod.parse_file

    def spy(path):
        parsed.append(path)
        return real(path)

    monkeypatch.setattr(_state_mod, "parse_file", spy)

    build_snapshot_full(ParseCache(), history_store=store, flush_queue=None)

    assert parsed == [src], "plain serve must parse the file despite the stale mark"
    assert marks_path().stat().st_mtime_ns == before, "plain serve must not touch the marks file"


@pytest.mark.asyncio
async def test_forget_all_clears_the_marks(tmp_path, monkeypatch) -> None:
    pytest.importorskip("duckdb")
    from datetime import datetime, timezone

    from httpx import ASGITransport, AsyncClient

    from tokenol.persistence.forget_handoff import (
        ForgetRequest,
        request_path,
        submit_forget_request,
    )
    from tokenol.persistence.marks import marks_path, save_marks
    from tokenol.serve.app import ServerConfig, create_app

    (tmp_path / "projects").mkdir(parents=True)
    src = tmp_path / "projects" / "sess-001.jsonl"
    src.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path / ".tokenol"))
    monkeypatch.setattr(_state_mod, "get_config_dirs", lambda all_projects=False: [tmp_path])
    (tmp_path / ".tokenol").mkdir(parents=True, exist_ok=True)
    save_marks({src: src.stat().st_mtime_ns})

    app = create_app(ServerConfig(persist=True), prefs_path=tmp_path / "prefs.json")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.get("/api/breakdown/summary?range=all")
        assert app.state.parse_cache._last_mtime_ns_by_path, "marks were not loaded"
        submit_forget_request(ForgetRequest(kind="all", value=None, submitted_at=datetime.now(tz=timezone.utc)))
        await app.state.broadcaster.process_pending_forget()

    assert app.state.parse_cache._last_mtime_ns_by_path == {}
    assert not marks_path().exists(), "forget-all left marks that would skip every file on the next start"

    # A request the last stop put back is applied as the server starts, with no dashboard open and
    # before any file is read: applied later, it would also take what was logged since.
    submit_forget_request(ForgetRequest(kind="all", value=None, submitted_at=datetime.now(tz=timezone.utc)))
    async with app.router.lifespan_context(app):
        assert not request_path().exists()


@pytest.mark.asyncio
async def test_marks_are_distrusted_when_the_store_is_empty(persist_setup, monkeypatch) -> None:
    """A store deleted out from under its marks must not silence every file.

    Marks assert "this file's turns are already in the store". If the store
    goes away (deleted by hand, or replaced with a fresh one) while the sidecar
    survives, honouring the marks would skip every transcript and serve an
    empty dashboard for ever, with nothing in the logs. An empty store plus
    non-empty marks is that contradiction, so the marks lose.
    """
    store, queue, src = persist_setup
    from tokenol.persistence.marks import marks_path, save_marks

    monkeypatch.setattr(_state_mod, "_MARKS_SAVE_INTERVAL_SECONDS", 0.0)
    first = ParseCache()
    build_snapshot_full(first, history_store=store, flush_queue=queue)
    await queue._drain_once()
    build_snapshot_full(first, history_store=store, flush_queue=queue)
    assert marks_path().is_file()
    saved_marks = json.loads(marks_path().read_text())
    assert saved_marks, "precondition: marks were written"

    # The store loses every row, but the sidecar survives.
    store.forget(all=True)
    assert _stored_keys(store) == set()
    save_marks({src: src.stat().st_mtime_ns})

    parsed: list[Path] = []
    real = _state_mod.parse_file

    def spy(path):
        parsed.append(path)
        return real(path)

    monkeypatch.setattr(_state_mod, "parse_file", spy)

    second = ParseCache()
    build_snapshot_full(second, history_store=store, flush_queue=queue)

    assert parsed == [src], "an empty store must re-read every file despite its marks"
    assert len(second.usage.engine.session_turns("sess-001")) >= BASIC_JSONL_TURNS, "the re-read turns were not recovered"
