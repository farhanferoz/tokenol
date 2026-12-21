"""Turns come back from the usage engine as they went in, whichever way they got there.

One fixture of turns with hostile strings (comma, double quote, newline,
non-ASCII in cwd, model-adjacent names, tool and skill names, dedup keys),
interrupted turns, empty and non-empty tool and skill maps, and passthrough keys,
loaded two ways: Python turns through CSV staging, and a store file attached
read-only (after which a writer can open that file in the same process). Each must return field-for-field equal,
time-ordered turns; ``known_keys`` must answer membership; ``forget`` must remove
exactly the right rows for each of its four arguments.
"""

from __future__ import annotations

import ctypes
import dataclasses
import threading
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("duckdb")

from conftest import BASE, HAIKU, HOSTILE_CWD, HOSTILE_SKILL, HOSTILE_TOOL, _priced_turn

from tokenol.engine import SessionInfo, UsageEngine
from tokenol.engine.filters import TurnFilter
from tokenol.engine.queries import UsageQueries
from tokenol.engine.sessions import SessionIndex, SessionRollupCache
from tokenol.enums import AssumptionTag
from tokenol.model.events import (
    EMPTY_ASSUMPTIONS,
    EMPTY_SKILL_NAMES,
    EMPTY_TOOL_COSTS,
    EMPTY_TOOL_NAMES,
    Session,
    Turn,
    Usage,
)
from tokenol.persistence.store import HistoryStore

REL = 1e-12


def _fixture() -> tuple[list[Turn], list[SessionInfo]]:
    plain = Usage(1200, 300, 40_000, 5_000, 2_000)
    worked = _priced_turn(
        'msg,"1"\nx:req_é', "s,1", BASE + timedelta(minutes=5, microseconds=123456),
        usage=plain,
        is_sidechain=False,
        stop_reason="tool_use",
        assumptions=[AssumptionTag.UNKNOWN_MODEL_FALLBACK],
        tool_use_count=3,
        tool_error_count=1,
        tool_names=Counter({"Bash": 2, HOSTILE_TOOL: 1}),
        out_shares={"Bash": 0.5, HOSTILE_TOOL: 0.3},
        in_shares={"Bash": 0.2, HOSTILE_TOOL: 0.1},
        attribution_skill=HOSTILE_SKILL,
        skill_names=Counter({HOSTILE_SKILL: 1}),
    )
    interrupted = _priced_turn(
        "msg_2:req_2", "s,1", BASE + timedelta(minutes=9),
        usage=Usage(),
        is_sidechain=False,
        stop_reason=None,
        is_interrupted=True,
        assumptions=[AssumptionTag.INTERRUPTED_TURN_SKIPPED],
    )
    first = _priced_turn(
        "msg_0:req_0", "s,1", BASE,
        usage=Usage(10, 20, 0, 0, 0),
        is_sidechain=False,
        stop_reason="\\N",  # the staging file's own NULL mark, here as a real string
        assumptions=EMPTY_ASSUMPTIONS,
        tool_names=EMPTY_TOOL_NAMES,
        skill_names=EMPTY_SKILL_NAMES,
    )
    passthrough = _priced_turn(
        "passthrough:/tmp/x.jsonl:12", "s2", BASE + timedelta(hours=1),
        usage=Usage(500, 100, 0, 0, 0),
        is_sidechain=True,
        stop_reason="end_turn",
        assumptions=[AssumptionTag.DEDUP_PASSTHROUGH],
    )
    # Deliberately not in time order: the engine, not the caller, orders a session.
    turns = [worked, interrupted, first, passthrough]
    sessions = [
        SessionInfo("s,1", "/tmp/a,b.jsonl", HOSTILE_CWD + "\rlone return", False),
        SessionInfo("s2", "/tmp/c.jsonl", "/p/two", True),
    ]
    return turns, sessions


def _assert_same(expected: Turn, actual: Turn) -> None:
    for field in dataclasses.fields(Turn):
        want, got = getattr(expected, field.name), getattr(actual, field.name)
        if field.name == "tool_costs":
            assert got.keys() == want.keys()
            for name in want:
                assert got[name].tool_name == name
                for part in ("input_tokens", "output_tokens", "cost_usd"):
                    assert getattr(got[name], part) == pytest.approx(getattr(want[name], part), rel=REL)
        elif isinstance(want, float):
            assert got == pytest.approx(want, rel=REL, abs=1e-15), field.name
        else:
            assert got == want, field.name
    # Empty maps are the shared sentinels, as store hydration returns them.
    for name, sentinel in (
        ("tool_names", EMPTY_TOOL_NAMES),
        ("skill_names", EMPTY_SKILL_NAMES),
        ("tool_costs", EMPTY_TOOL_COSTS),
        ("assumptions", EMPTY_ASSUMPTIONS),
    ):
        if not getattr(expected, name):
            assert getattr(actual, name) is sentinel, name


def _engine(mode: str, tmp_path: Path, turns: list[Turn], sessions: list[SessionInfo]) -> UsageEngine:
    if mode == "csv":
        engine = UsageEngine.open(None)
        assert engine.add_turns(turns, sessions) == len(turns)
        return engine
    path = tmp_path / "h.duckdb"
    store = HistoryStore(path)
    # A non-Claude row in the store must stay out of the engine: excluded, not priced at $0.
    gemini = _priced_turn("gem:1", "g1", BASE, usage=Usage(1, 1, 0, 0, 0), model="gemini-2.5-pro",
                          is_sidechain=False, stop_reason="end_turn")
    store.flush([*turns, gemini], [Session(s.session_id, s.source_file, s.is_sidechain, s.cwd) for s in sessions])
    store.close()
    engine = UsageEngine.open(path)
    assert engine.known_keys(["gem:1"]) == set(), "a non-Claude stored row was loaded"
    # The engine detached the file: a writer opens it read-write in this process and can flush.
    writer = HistoryStore(path)
    writer.flush([_priced_turn("late:1", "s2", BASE + timedelta(days=9), usage=Usage(1, 1, 0, 0, 0),
                               is_sidechain=True, stop_reason=None)], [])
    assert not writer.is_empty()
    writer.close()
    return engine


def _turn_count(engine: UsageEngine) -> int:
    with engine.cursor() as cur:
        return cur.execute("SELECT count(*) FROM turns").fetchone()[0]


def _orphans(engine: UsageEngine) -> int:
    with engine.cursor() as cur:
        return sum(
            cur.execute(
                f"SELECT count(*) FROM {t} WHERE turn_id NOT IN (SELECT turn_id FROM turns)"
            ).fetchone()[0]
            for t in ("turn_tools", "tool_calls", "skill_calls")
        )


@pytest.mark.parametrize("mode", ["csv", "store"])
def test_engine_round_trip_known_keys_and_forget(mode: str, tmp_path: Path) -> None:
    turns, sessions = _fixture()
    engine = _engine(mode, tmp_path, turns, sessions)

    # Round trip: field-for-field equal and time-ordered.
    for sid in ("s,1", "s2"):
        want = sorted((t for t in turns if t.session_id == sid), key=lambda t: t.timestamp)
        got = engine.session_turns(sid)
        assert len(got) == len(want)
        for expected, actual in zip(want, got, strict=True):
            _assert_same(expected, actual)
        assert engine.session_stats(sid) == (len(want), want[-1].timestamp)
    assert engine.session_turns("unknown") == []
    assert engine.session_stats("unknown") == (0, None)

    # Session rows survive hostile strings; project_cwd starts equal to cwd.
    with engine.cursor() as cur:
        rows = cur.execute(
            "SELECT session_id, source_file, cwd, project_cwd, is_sidechain FROM sessions "
            "ORDER BY session_id"
        ).fetchall()
    assert rows == [
        (s.session_id, s.source_file, s.cwd, s.cwd, s.is_sidechain)
        for s in sorted(sessions, key=lambda s: s.session_id)
    ]

    # Membership.
    keys = {t.dedup_key for t in turns}
    assert engine.known_keys([*keys, "absent", ""]) == keys
    assert engine.known_keys([]) == set()

    # A second batch: held keys are skipped, and a model that sorts before every
    # known one must not disturb the ids (and so the prices) of the turns already in.
    newer = _priced_turn(
        "msg_h:req_h", "s3", BASE + timedelta(days=1),
        usage=Usage(70, 30, 10, 0, 0), model=HAIKU, is_sidechain=False, stop_reason="end_turn",
    )
    # A one-row batch whose first line break is a bare carriage return inside a value.
    assert engine.add_turns([], [SessionInfo("s0", "/tmp/s0.jsonl", "/a\rb", False)]) == 0
    assert ("s0", "/a\rb") in {(i.session_id, i.cwd) for i in engine.session_infos()}
    # An empty cwd is not a missing one; both must survive the CSV file.
    batch_sessions = [SessionInfo("s3", "/tmp/s3.jsonl", "", False), SessionInfo("s4", "", None, False)]
    assert engine.add_turns([*turns, newer, newer], batch_sessions) == 1
    with engine.cursor() as cur:
        assert cur.execute(
            "SELECT session_id, source_file, cwd FROM sessions WHERE session_id IN ('s3','s4') ORDER BY 1"
        ).fetchall() == [("s3", "/tmp/s3.jsonl", ""), ("s4", "", None)]
    _assert_same(newer, engine.session_turns("s3")[0])
    for sid in ("s,1", "s2"):
        want = sorted((t for t in turns if t.session_id == sid), key=lambda t: t.timestamp)
        for expected, actual in zip(want, engine.session_turns(sid), strict=True):
            _assert_same(expected, actual)
    assert engine.known_keys(["msg_h:req_h"]) == {"msg_h:req_h"}

    # Freed memory goes back to the system by itself: DuckDB 2 keeps it where malloc_trim cannot reach.
    with engine.cursor() as cur:
        assert cur.execute("SELECT current_setting('allocator_background_threads')").fetchone() == (True,)

    # forget: exactly one argument, and each one removes exactly its rows.
    with pytest.raises(ValueError):
        engine.forget()
    with pytest.raises(ValueError):
        engine.forget(all=True, cwd="/p/two")
    first_cut = BASE + timedelta(minutes=7)  # drops two of s,1's three turns

    def fresh():
        e = UsageEngine.open(None)
        e.add_turns([*turns, newer], [*sessions, SessionInfo("s3", "/tmp/s3.jsonl", None, False)])
        with e.cursor() as cur:  # a grouped project value that differs from the stored cwd
            cur.execute("UPDATE sessions SET project_cwd = '/p/two' WHERE session_id = 's,1'")
        return e

    survivors = {
        "session_ids": (dict(session_ids=["s2", "nope"]), 1, {"s,1": 3, "s2": 0, "s3": 1}),
        # cwd is the stored column: s,1's grouped project_cwd is also /p/two and must not match
        "cwd": (dict(cwd="/p/two"), 1, {"s,1": 3, "s2": 0, "s3": 1}),
        "older_than": (dict(older_than=first_cut), 2, {"s,1": 1, "s2": 1, "s3": 1}),
        "all": (dict(all=True), 5, {"s,1": 0, "s2": 0, "s3": 0}),
    }
    for name, (kwargs, dropped, left) in survivors.items():
        e = fresh()
        assert e.forget(**kwargs) == dropped, name
        for sid, count in left.items():
            assert e.session_stats(sid)[0] == count, (name, sid)
        assert _orphans(e) == 0, name
        e.close()
    # older_than drops a session once none of its turns remain.
    e = fresh()
    e.forget(older_than=BASE + timedelta(hours=2))
    assert e.session_turns("s2") == [] and _turn_count(e) == 1
    with e.cursor() as cur:
        assert cur.execute("SELECT count(*) FROM sessions WHERE session_id IN ('s,1','s2')").fetchone()[0] == 0
    e.close()

    engine.close()

    _check_project_cwd_and_rollup_cache(turns, newer)


def _check_project_cwd_and_rollup_cache(turns: list[Turn], newer: Turn) -> None:
    """Project grouping is mirrored into the engine; a cached rollup lives until invalidated."""
    home = "/home/someuser"
    sessions = [
        SessionInfo("s,1", "/tmp/a.jsonl", "/p/two/deep", False),  # nested: groups under /p/two
        SessionInfo("s2", "/tmp/c.jsonl", "/p/two", True),
        SessionInfo("s3", "/tmp/s3.jsonl", home, False),  # a container is its own project ...
        SessionInfo("s5", "/tmp/s5.jsonl", f"{home}/proj", False),  # ... and nobody's ancestor
    ]
    engine = UsageEngine.open(None)
    engine.add_turns([*turns, newer], sessions)
    index = SessionIndex(engine)
    index.add(sessions)
    expected = {"s,1": "/p/two", "s2": "/p/two", "s3": home, "s5": f"{home}/proj"}
    assert index.project_map() == expected
    with engine.cursor() as cur:
        stored = dict(cur.execute("SELECT session_id, project_cwd FROM sessions").fetchall())
    assert stored == expected
    assert [s.session_id for s in index.all()[:3]] == ["s,1", "s2", "s3"]  # first-turn order

    cache = SessionRollupCache(engine, index)
    first = cache.rollup("s2")
    assert first.turns == 1
    late = _priced_turn("late:2", "s2", BASE + timedelta(days=2), usage=Usage(5, 5, 0, 0, 0),
                        is_sidechain=True, stop_reason=None)
    engine.add_turns([late], [])
    assert cache.rollup("s2") is first  # reused until a tick says otherwise
    cache.invalidate(["s2"])
    assert cache.rollup("s2").turns == 2
    assert [r.session_id for r in cache.rollups(["s3", "s2"])] == ["s3", "s2"]

    # An invalidate landing while a rollup is being computed is not overwritten by the stale result.
    cache.invalidate(["s3"])
    reads: list[list[str]] = []
    real_read = engine.session_turns_many

    def read_then_invalidate(batch):
        turns_by_sid = real_read(batch)
        if not reads:
            cache.invalidate(["s3"])  # a tick adds turns to s3 after this read began
        reads.append(list(batch))
        return turns_by_sid

    engine.session_turns_many = read_then_invalidate
    assert cache.rollup("s3").session_id == "s3"  # the caller still gets its answer ...
    assert len(reads) == 1
    cache.rollup("s3")
    assert len(reads) == 2  # ... but it was not cached, so the next ask recomputed
    cache.rollup("s3")
    assert len(reads) == 2
    engine.close()


def _small_turn(key: str, sid: str, usage: Usage | None = None) -> Turn:
    return _priced_turn(key, sid, BASE, usage=usage or Usage(10, 5, 0, 0, 0), is_sidechain=False,
                        stop_reason="end_turn")


def test_a_store_with_no_turns_or_with_malformed_ones_still_opens(tmp_path: Path, monkeypatch) -> None:
    """One bad stored row, or none at all, must not keep the server from starting or answering."""
    path = tmp_path / "h.duckdb"
    HistoryStore(path).close()
    with monkeypatch.context() as musl:  # its loader answers to glibc's name, without glibc's functions
        musl.setattr(ctypes, "CDLL", lambda name: object())
        UsageEngine.open(path).close()

    store = HistoryStore(path)
    store.flush([_small_turn("bad", "s", Usage(2**31 - 1, 2**31 - 1, 2**31 - 1, 2**31 - 1, 0)), _small_turn("ok", "s")], [])
    with store._lock:
        store._con.execute(
            "UPDATE turns SET tool_use_count = 100000, assumptions = '[\"from_a_newer_version\"]', "
            "tool_names = '{\"Bash\": 9000000000}' WHERE dedup_key = 'bad'"
        )
        store._con.execute("UPDATE turns SET cache_creation_1h_tokens = NULL WHERE dedup_key = 'ok'")
    store.close()
    engine = UsageEngine.open(path)
    ok, bad = sorted(engine.session_turns("s"), key=lambda t: t.usage.input_tokens)
    assert ok.usage == Usage(10, 5, 0, 0, 0), "a missing count must read as 0"
    assert bad.tool_names["Bash"] > 0 and bad.assumptions == []
    queries = UsageQueries(engine)
    assert queries.totals(TurnFilter()).turns == 2  # priced: adds up the token columns
    queries.billable_totals(TurnFilter())
    engine.close()


def test_writers_and_readers_on_several_threads_do_not_collide() -> None:
    """The tick, a forget and the requests' project grouping all write the sessions table."""
    engine = UsageEngine.open(None)
    index = SessionIndex(engine)
    base = [SessionInfo(f"s{i}", "f", f"/w/p{i % 20}/sub{i}", False) for i in range(600)]
    engine.add_turns([_small_turn(f"k{i}", f"s{i}") for i in range(600)], base)
    index.add(base)
    errors: list[BaseException] = []
    stop = threading.Event()

    def run(step) -> None:
        i = 0
        while not stop.is_set():
            try:
                step(i)
            except BaseException as exc:  # noqa: BLE001 - collected and asserted on below
                errors.append(exc)
                return
            i += 1

    def tick(i: int) -> None:
        info = SessionInfo(f"n{i}", "f", f"/w/p{i % 20}", False)
        engine.add_turns([_small_turn(f"nk{i}", info.session_id)], [info])
        index.add([info])

    threads = [threading.Thread(target=run, args=(step,)) for step in (tick, *[lambda _i: index.project_cwd("s1")] * 3)]
    for t in threads:
        t.start()
    time.sleep(1.5)
    stop.set()
    for t in threads:
        t.join()
    assert errors == []
    expected = index.project_map()
    with engine.cursor() as cur:
        assert dict(cur.execute("SELECT session_id, project_cwd FROM sessions").fetchall()) == expected

    # A turn arriving for a session while it is being forgotten is kept. The tick sends no details
    # for a session it already knows, so the engine must notice that the session is gone.
    real = engine._refresh_session_index
    late = threading.Thread(target=engine.add_turns, args=([_small_turn("late", "s1")], []))

    def refresh_with_an_ingest_waiting() -> None:
        late.start()
        late.join(timeout=0.3)
        real()

    engine._refresh_session_index = refresh_with_an_ingest_waiting
    assert engine.forget(session_ids=["s1"]) == 1
    late.join()
    assert [t.dedup_key for t in engine.session_turns("s1")] == ["late"]
    engine.close()
