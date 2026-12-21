"""Session metadata held in Python beside the engine's tables, and the per-session rollup cache."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Protocol

from tokenol.metrics.rollups import SessionRollup, build_session_rollup
from tokenol.metrics.thresholds import DEFAULTS
from tokenol.metrics.verdicts import compute_verdict
from tokenol.model.events import Session, Turn

if TYPE_CHECKING:
    from tokenol.engine.engine import UsageEngine

# Sessions the engine has no turns for sort after every session that has some.
_NO_TURNS = datetime.max.replace(tzinfo=timezone.utc)


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """What the engine knows about a session besides its turns."""

    session_id: str
    source_file: str
    cwd: str | None
    is_sidechain: bool

    @property
    def complete(self) -> bool:
        """False for a session known by its turns alone, as 0.9.0 and earlier could store one: its
        project is then unknown until its transcript is read again."""
        return bool(self.source_file)


# Root-level directories whose immediate children are user/mount homes, not
# projects: "/home/<user>" and "/mnt/scratch" group projects, they are not one.
_HOME_PARENTS: frozenset[str] = frozenset({"home", "Users", "mnt", "media", "srv"})

# Memoize grouped_project_cwds on a content fingerprint of the sessions list.
# Why content, not `id(sessions)`: Python recycles ids for freed objects, so
# successive derives (or successive test runs) can collide on `id()` and return
# stale results. The fingerprint is cheap to compute (one tuple build) and
# changes whenever a session is added, removed, or has its cwd rewritten.
_GROUPED_CWD_CACHE: dict[tuple, dict[str, str]] = {}
_GROUPED_CWD_CACHE_MAX = 8

# Path depths (PurePosixPath.parts, "/" included) of a filesystem root's children ("/home") and of
# a home directory below a root-level container ("/home/x").
_ROOT_LEVEL_PARTS = 2
_HOME_LEVEL_PARTS = 3

# Sessions whose turns are materialised together when rollups miss the cache (the first project
# page or verdict: search). Every rollup of the real store (2,418 sessions, 711k turns) computed
# cold, RSS after malloc_trim: all at once 1,253 MB (the surviving rollups pin the fragmented
# heap); batches of 100 / 50 / 25 held 525 / 420 / 358 MB, in 6.4 / 8.0 / 7.9 s on a loaded box.
ROLLUP_BATCH_SESSIONS = 25


def is_container_cwd(cwd: str) -> bool:
    """Return True if *cwd* is a directory that holds projects rather than being one.

    A home directory, a filesystem root, or anything above them is a container:
    a session started there (``cd ~ && claude``) is its own project, but it must
    never become the roll-up target for every project underneath it.

    Matched by shape, not against this machine's ``$HOME``, because cwds are
    ingested from other machines too (the DGX Spark sync mirrors its cages in
    here, and it has its own home path). "Home-shaped" means exactly one
    component below a root-level container: ``/home/x``, ``/Users/x``,
    ``/root``, ``/mnt/x``.
    """
    parts = PurePosixPath(cwd).parts
    if len(parts) <= _ROOT_LEVEL_PARTS:  # "/", "/home", "/Users", "/mnt", "/root"
        return True
    return len(parts) == _HOME_LEVEL_PARTS and parts[1] in _HOME_PARENTS


class _HasCwd(Protocol):
    """A session or a session's metadata: all the grouping needs."""

    @property
    def session_id(self) -> str: ...

    @property
    def cwd(self) -> str | None: ...


def grouped_project_cwds(sessions: Sequence[_HasCwd]) -> dict[str, str]:
    """Return {session_id: canonical_cwd}, where nested cwds roll up to their
    shortest active ancestor.

    Example: if both "/dev/proj" and "/dev/proj/backend" appear as cwds, every
    session in "/dev/proj/backend" is remapped to "/dev/proj". Sibling or
    unrelated cwds stay separate. The "(unknown)" sentinel is preserved as-is.

    Container directories (see :func:`is_container_cwd`) are never roll-up
    targets. Without that guard a single ``cd ~ && claude`` session collapses
    every project on the machine into one "<user>" bucket, because the home
    directory is a proper ancestor of all of them.

    O(C²) in the number of distinct cwds; memoized on a content fingerprint so
    a server with many projects doesn't re-do the work on every API request.
    """
    key = tuple((s.session_id, s.cwd or "(unknown)") for s in sessions)
    cached = _GROUPED_CWD_CACHE.get(key)
    if cached is not None:
        return cached

    raw = dict(key)
    cwds = {cwd for cwd in raw.values() if cwd != "(unknown)"}
    groupable = {cwd for cwd in cwds if not is_container_cwd(cwd)}
    remap: dict[str, str] = {}
    for cwd in cwds:
        ancestors = [o for o in groupable if len(o) < len(cwd) and cwd.startswith(o + "/")]
        remap[cwd] = min(ancestors, key=len) if ancestors else cwd
    result = {sid: remap.get(cwd, cwd) for sid, cwd in raw.items()}

    if len(_GROUPED_CWD_CACHE) >= _GROUPED_CWD_CACHE_MAX:
        # Drop oldest entry (insertion order = oldest-first in CPython 3.7+).
        _GROUPED_CWD_CACHE.pop(next(iter(_GROUPED_CWD_CACHE)), None)
    _GROUPED_CWD_CACHE[key] = result
    return result


class SessionIndex:
    """Every session's metadata, its project grouping, and whether its file is gone.

    The grouping is memoised and recomputed only when the session set changes; each
    recomputation is mirrored into the engine's ``sessions.project_cwd``.

    Safe to use from several threads (request handlers, the tick, the warm-up). One lock covers
    the sessions and everything derived from them, held while a derived value is computed and
    written, so no older grouping can replace a newer one; a value is kept only once written.
    """

    def __init__(self, engine: UsageEngine) -> None:
        self._engine = engine
        self._lock = threading.RLock()  # re-entered by replace_all -> add
        self._infos: dict[str, SessionInfo] = {}
        self._first_ts: dict[str, datetime] = {}
        self._ordered: list[SessionInfo] | None = None
        self._project_map: dict[str, str] | None = None
        self._live: tuple[frozenset[str], frozenset[str]] | None = None  # file stems, full paths

    def add(self, infos: Iterable[SessionInfo]) -> None:
        """Register sessions, replacing any with the same id. Resets order and grouping."""
        with self._lock:
            for info in infos:
                self._infos[info.session_id] = info
            self._ordered = None
            self._project_map = None

    def replace_all(self, infos: Iterable[SessionInfo]) -> None:
        """Drop every session, then register *infos* (after a forget removed some from the engine)."""
        with self._lock:
            self._infos = {}  # swapped, not emptied: get() and session() read without the lock
            self.add(infos)

    def get(self, session_id: str) -> SessionInfo | None:
        return self._infos.get(session_id)

    def all(self) -> list[SessionInfo]:
        """Sessions ordered by first turn time (the engine's ``min(ts)``), as the dashboard lists them."""
        with self._lock:
            if self._ordered is None:
                self._first_ts = self._engine.session_first_times()
                self._ordered = sorted(
                    self._infos.values(),
                    key=lambda s: (self._first_ts.get(s.session_id, _NO_TURNS), s.session_id),
                )
            return list(self._ordered)

    def session(self, session_id: str, turns: list[Turn]) -> Session:
        """The ``Session`` of *session_id* holding *turns*; an id the index lacks has empty metadata."""
        info = self._infos.get(session_id)
        return Session(
            session_id=session_id,
            source_file=info.source_file if info else "",
            is_sidechain=info.is_sidechain if info else False,
            cwd=info.cwd if info else None,
            turns=turns,
            archived=self.archived(session_id),
        )

    def set_live_paths(self, paths: Iterable[Path | str]) -> None:
        """The JSONL files present now; a session with no file among them is archived."""
        present = [Path(p) for p in paths]
        self._live = (frozenset(p.stem for p in present), frozenset(map(str, present)))

    def archived(self, session_id: str) -> bool:
        """Neither the file named after the session nor the one it was read from is there.

        Both count: a resumed or sub-agent session is logged in a file with another name, and a
        file can have moved since the history store recorded where it was.
        """
        if self._live is None:
            return False
        stems, files = self._live
        info = self._infos.get(session_id)
        return session_id not in stems and (info is None or info.source_file not in files)

    def project_map(self) -> dict[str, str]:
        """{session_id: grouped project cwd}."""
        with self._lock:
            if self._project_map is None:
                grouping = grouped_project_cwds(list(self._infos.values()))
                self._engine.set_project_cwds(grouping)
                self._project_map = grouping
            return self._project_map

    def project_cwd(self, session_id: str) -> str:
        return self.project_map().get(session_id, "(unknown)")


class SessionRollupCache:
    """One ``SessionRollup`` (verdict set) per session, kept until explicitly invalidated.

    The server invalidates the sessions each tick's new turns touched, and any it forgets.
    Polling the engine for changes instead costs ~1 ms per session, 2-3 s a tick over 2.4k.

    Safe to use from several threads (request handlers, the tick, the background warm-up).
    One lock guards the cache and the generation counters and is never held across an engine
    read or a rollup build. A session's generation is bumped by ``invalidate`` and ``clear``;
    a rollup computed while its generation moved is returned to its caller but not stored,
    so the next ask recomputes it from the newer turns.
    """

    def __init__(self, engine: UsageEngine, index: SessionIndex) -> None:
        self._engine = engine
        self._index = index
        self._thresholds: Mapping[str, float] = DEFAULTS
        self._lock = threading.Lock()
        self._cache: dict[str, SessionRollup] = {}
        self._generation: dict[str, int] = {}
        self._epoch = 0  # bumped by clear(), which invalidates every session at once

    def rollup(self, session_id: str) -> SessionRollup:
        return self.rollups([session_id])[0]

    def set_thresholds(self, thresholds: Mapping[str, float]) -> None:
        """Judge every session by *thresholds* from now on, the cached ones included."""
        with self._lock:
            self._thresholds = dict(thresholds)
            for rollup in self._cache.values():
                rollup.verdict = compute_verdict(rollup, self._thresholds)

    def cached_count(self) -> int:
        with self._lock:
            return len(self._cache)

    def rollups(self, session_ids: Iterable[str]) -> list[SessionRollup]:
        """Rollups in the order asked; misses are computed ``ROLLUP_BATCH_SESSIONS`` sessions per engine read."""
        ids = list(session_ids)
        with self._lock:
            have = {sid: self._cache[sid] for sid in ids if sid in self._cache}
        missing = [sid for sid in dict.fromkeys(ids) if sid not in have]
        for start in range(0, len(missing), ROLLUP_BATCH_SESSIONS):
            batch = missing[start : start + ROLLUP_BATCH_SESSIONS]
            with self._lock:
                started = {sid: (self._epoch, self._generation.get(sid, 0)) for sid in batch}
            turns_by_sid = self._engine.session_turns_many(batch)
            built: dict[str, SessionRollup] = {}
            for sid in batch:
                built[sid] = build_session_rollup(self._index.session(sid, turns_by_sid.get(sid, [])))
            with self._lock:
                for sid, rollup in built.items():
                    rollup.verdict = compute_verdict(rollup, self._thresholds)
                    if started[sid] == (self._epoch, self._generation.get(sid, 0)):
                        self._cache[sid] = rollup
            have.update(built)
        return [have[sid] for sid in ids]

    def invalidate(self, session_ids: Iterable[str]) -> None:
        with self._lock:
            for sid in session_ids:
                self._cache.pop(sid, None)
                self._generation[sid] = self._generation.get(sid, 0) + 1

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._generation.clear()
            self._epoch += 1
