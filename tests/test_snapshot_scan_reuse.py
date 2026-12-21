"""A snapshot tick must not re-scan the filesystem the SSE gate just scanned.

The broadcaster decides whether to build by globbing every JSONL and stat'ing it
(`compute_active_keys`). `build_snapshot_full` then globbed the same ~3,900 files
again, and `select_edge_paths` stat'ed each of them a third time — all to recover
information the gate already held. Profiling a live server put `find_jsonl_files`
at roughly a fifth of remaining CPU, almost entirely inside `glob._iterdir`.

Passing the gate's key set through removes the second glob and the third stat:
the key is (path, size, mtime_ns), so the mtimes edge selection needs are in it.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from conftest import engine_sessions, engine_turns

from tokenol.serve import state as state_mod
from tokenol.serve.state import (
    ParseCache,
    build_snapshot_full,
    compute_active_keys,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _corpus(tmp_path: Path) -> Path:
    proj = tmp_path / "projects"
    proj.mkdir(parents=True)
    (proj / "sess-001.jsonl").write_bytes((FIXTURES / "basic.jsonl").read_bytes())
    return tmp_path


def test_passing_active_keys_skips_the_second_glob(tmp_path, monkeypatch) -> None:
    root = _corpus(tmp_path)
    monkeypatch.setattr(state_mod, "get_config_dirs", lambda all_projects=False: [root])

    calls = 0
    real = state_mod.find_jsonl_files

    def counting(dirs=None):
        nonlocal calls
        calls += 1
        return real(dirs)

    monkeypatch.setattr(state_mod, "find_jsonl_files", counting)

    keys = compute_active_keys(all_projects=False)
    calls = 0  # the gate's own scan is expected; count only what the build adds
    build_snapshot_full(ParseCache(), all_projects=False, active_keys=keys)
    assert calls == 0, f"build re-globbed the corpus {calls} time(s) despite being handed the keys"


def test_result_is_identical_with_and_without_precomputed_keys(tmp_path, monkeypatch) -> None:
    """The optimisation must be invisible in the output."""
    root = _corpus(tmp_path)
    monkeypatch.setattr(state_mod, "get_config_dirs", lambda all_projects=False: [root])

    keys = compute_active_keys(all_projects=False)
    with_keys_cache, without_cache = ParseCache(), ParseCache()
    build_snapshot_full(with_keys_cache, all_projects=False, active_keys=keys)
    build_snapshot_full(without_cache, all_projects=False)

    with_keys, without = engine_turns(with_keys_cache.usage), engine_turns(without_cache.usage)
    assert len(with_keys) == len(without)
    assert [t.dedup_key for t in with_keys] == [t.dedup_key for t in without]
    assert {s.session_id for s in engine_sessions(with_keys_cache.usage)} == {
        s.session_id for s in engine_sessions(without_cache.usage)
    }


def test_new_file_is_still_picked_up_on_the_next_tick(tmp_path, monkeypatch) -> None:
    """Reusing the gate's keys must not make the build blind to new work."""
    root = _corpus(tmp_path)
    monkeypatch.setattr(state_mod, "get_config_dirs", lambda all_projects=False: [root])

    cache = ParseCache()
    build_snapshot_full(cache, all_projects=False, active_keys=compute_active_keys(all_projects=False))
    first = engine_turns(cache.usage)

    # Distinct ids: a byte copy would dedup against the first file and prove nothing.
    second_text = (
        (FIXTURES / "basic.jsonl")
        .read_text()
        .replace("-aaa", "-zz1")
        .replace("-bbb", "-zz2")
        .replace("evt-0", "evt-9")
        .replace("sess-001", "sess-002")
    )
    (root / "projects" / "sess-002.jsonl").write_text(second_text)
    build_snapshot_full(cache, all_projects=False, active_keys=compute_active_keys(all_projects=False))
    second = engine_turns(cache.usage)

    assert len(second) > len(first), "a newly added file was not picked up"


def test_two_builds_at_once_read_each_file_once(tmp_path, monkeypatch) -> None:
    """Each dashboard period has its own producer; their ticks must take turns, not repeat the work."""
    root = _corpus(tmp_path)
    monkeypatch.setattr(state_mod, "get_config_dirs", lambda all_projects=False: [root])
    parsed: list[Path] = []
    real = state_mod.parse_file

    def slow(path):
        parsed.append(path)
        time.sleep(0.2)  # long enough for the other build to reach the same file
        return real(path)

    monkeypatch.setattr(state_mod, "parse_file", slow)
    cache = ParseCache()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda period: build_snapshot_full(cache, period=period), ("all", "30d")))
    assert len(results) == 2
    assert len(parsed) == 1, "both builds parsed the same file"
