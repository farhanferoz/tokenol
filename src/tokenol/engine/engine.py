"""The usage engine: dictionary-coded fact tables in DuckDB memory.

One ``UsageEngine`` holds every turn as columns (about 120 MB for 711 k turns)
instead of as Python objects. It is loaded from the history store in SQL, fed
live turns through CSV staging, and materialises one session's turns on demand.

The engine always owns its own in-memory database, in one of two modes:

* ``READ_ONLY_STORE``: a store file exists. The engine attaches it read-only,
  loads, then detaches it (freeing the file cache), so the ``--persist`` writer can
  open the same file read-write afterwards in this process.
* ``MEMORY``: no store; every turn arrives through ``add_turns``.

Searched before writing: ``grep -rn malloc_trim src`` found only a comment in
``serve/state.py``, so ``release_free_memory`` is new here.
"""

from __future__ import annotations

import ctypes
import gc
import logging
import os
import threading
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

import duckdb

from tokenol.engine.codes import decode_assumptions
from tokenol.engine.ingest import (
    BULK_INGEST_ROWS,
    StoreLoader,
    TurnStager,
    TurnTableWriter,
    naive_utc,
    sql_literal,
)
from tokenol.engine.pricing import PRICED_TURN_TOOLS_VIEW, PRICED_TURNS_VIEW, TURNS_TABLE
from tokenol.engine.schema import (
    ENGINE_CATALOG,
    FACT_TABLES_CHILD_FIRST,
    NAMES_TABLE,
    SESSIONS_TABLE,
    SKILL_CALLS_TABLE,
    TOOL_CALLS_TABLE,
    ModelCatalog,
    NameKind,
    create_schema,
)
from tokenol.engine.sessions import SessionInfo
from tokenol.model.events import (
    EMPTY_ASSUMPTIONS,
    EMPTY_SKILL_NAMES,
    EMPTY_TOOL_COSTS,
    EMPTY_TOOL_NAMES,
    ToolCost,
    Turn,
    Usage,
)
from tokenol.model.registry import is_claude
from tokenol.persistence.store import raise_if_lock_conflict

log = logging.getLogger(__name__)

_STORE_ALIAS = "tokenol_store"
_PROC_STATM = Path("/proc/self/statm")
_BYTES_PER_MB = 1024 * 1024
# Parameter numbers from glibc's malloc.h.
_M_TRIM_THRESHOLD = -1
_M_MMAP_THRESHOLD = -3
_TRIM_THRESHOLD_BYTES = 128 * 1024  # glibc's own starting value
_MMAP_THRESHOLD_BYTES = 32 * _BYTES_PER_MB  # the most glibc accepts, on 64-bit systems
# Growth that makes a trim worth its cost: below what one page over all of history leaves
# behind (60-600 MB measured), above the few MB of an ordinary request.
TRIM_GROWTH_BYTES = 32 * _BYTES_PER_MB
# Sessions per batched read; bounds the inlined id list in the SQL text.
SESSION_CHUNK = 500


class EngineMode(str, Enum):
    READ_ONLY_STORE = "read_only_store"
    MEMORY = "memory"


def _rss_bytes() -> int | None:
    """Resident set size of this process, or None where /proc is absent."""
    try:
        pages = int(_PROC_STATM.read_text().split()[1])
        return pages * _page_size()
    except (OSError, ValueError, IndexError):
        return None


def _glibc() -> ctypes.CDLL | None:
    """The C library, or None where it is not glibc (macOS, Windows, and musl, which answers to the name)."""
    try:
        libc = ctypes.CDLL("libc.so.6")
    except OSError:
        return None
    return libc if hasattr(libc, "malloc_trim") and hasattr(libc, "mallopt") else None


def _fix_glibc_thresholds() -> None:
    """Keep glibc from holding on to ever more freed memory at the end of each thread's heap.

    Left alone, glibc raises both thresholds as large blocks are freed, up to 64 MB kept per
    thread heap, and ``malloc_trim`` does not reach there. On the real store on 22 cores
    (DuckDB 1.5.2) every page over all of history left 600-680 MB resident, of which under
    200 MB in use; with the thresholds fixed, 435 MB, and the pages took as long as before.
    The large-block threshold goes to its ceiling, where glibc takes it by itself: at the
    default of 128 KB every query buffer became a system call, and pages took 14 % longer.
    """
    libc = _glibc()
    if libc is not None:
        libc.mallopt(_M_MMAP_THRESHOLD, _MMAP_THRESHOLD_BYTES)
        libc.mallopt(_M_TRIM_THRESHOLD, _TRIM_THRESHOLD_BYTES)


def _return_memory_in_background(con: duckdb.DuckDBPyConnection) -> None:
    """Have DuckDB's own allocator give freed memory back by itself.

    ``release_free_memory`` reaches glibc's heap only. DuckDB 2.0.1 keeps its freed memory in
    its own allocator: after one tools query on the real store 991 MB stayed resident, trim or
    no trim, against 272 MB three seconds later with this on. One switch for the process:
    closing any other DuckDB database turns it off again.
    """
    try:
        con.execute("SET allocator_background_threads = true")
    except duckdb.Error as exc:  # a build without that allocator: memory use only, never a failed start
        log.debug("DuckDB's background memory return is not available: %s", exc)


def _page_size() -> int:
    return os.sysconf("SC_PAGE_SIZE")


def release_free_memory() -> tuple[int | None, int | None]:
    """Ask glibc to return freed heap to the OS; (rss_before, rss_after) in bytes.

    A no-op where glibc has no ``malloc_trim`` (macOS, musl, Windows).
    """
    before = _rss_bytes()
    libc = _glibc()
    if libc is None:
        return before, before
    libc.malloc_trim(0)
    return before, _rss_bytes()


class HeapTrimmer:
    """Returns freed heap after work that grew the process, and leaves small work alone.

    A page over all of history leaves up to 600 MB of freed heap behind (tools, 1.01 M turns,
    DuckDB 1.5.2), and page after page adds up: 388 -> 1,362 MB over 18 of them, 485 MB with a
    trim after each. A trim costs 2-47 ms, so it is made only once there is something to return.
    """

    def __init__(self, growth_bytes: int = TRIM_GROWTH_BYTES) -> None:
        self._growth_bytes = growth_bytes
        self._settled = _rss_bytes()  # resident size when last known to hold no freed heap
        self._trimming = threading.Lock()

    def trim_if_grown(self) -> bool:
        """Trim if the process has grown by more than the allowance since it last settled."""
        rss = _rss_bytes()
        if rss is None or self._settled is None:  # no /proc: nothing to decide by
            return False
        # A snapshot build trims by itself, so the size can also fall between two calls.
        self._settled = min(self._settled, rss)
        if rss - self._settled <= self._growth_bytes or not self._trimming.acquire(blocking=False):
            return False
        try:
            _, self._settled = release_free_memory()
        finally:
            self._trimming.release()
        return True


def _mb(value: int | None) -> str:
    return "n/a" if value is None else f"{value / _BYTES_PER_MB:.0f} MB"


class UsageEngine:
    """Owns the engine's tables, its connection and the ingest and forget paths."""

    def __init__(self, connection: duckdb.DuckDBPyConnection, mode: EngineMode) -> None:
        self.mode = mode
        self.closed = False
        self._con = connection
        # Guards cursor creation only: a connection is not safe for two threads at once.
        self._connection_lock = threading.Lock()
        # Serialises every write: ingest, forget and the project grouping. Reads never take it.
        self._write_lock = threading.Lock()
        self._gc_lock = threading.Lock()
        self._gc_pauses = 0
        self._gc_was_enabled = False
        self._models = ModelCatalog()
        self._writer = TurnTableWriter(release_free_memory)
        self._session_ix: dict[str, int] = {}
        self._next_session_ix = 0
        self._con.execute(f"ATTACH ':memory:' AS {ENGINE_CATALOG}")
        with self.cursor() as cur:
            create_schema(cur)

    @classmethod
    def open(cls, store_path: Path | None) -> UsageEngine:
        """Load the history file at *store_path* if it exists, else start empty; release build memory.

        The engine always owns its own in-memory database. The file is attached
        read-only, loaded, then detached, so a writer may open it afterwards in
        the same process and no file cache stays resident.

        Raises StoreLockedError when another process holds the file's lock.
        """
        started = time.monotonic()
        _fix_glibc_thresholds()
        con = duckdb.connect()
        _return_memory_in_background(con)
        try:
            if store_path is not None and store_path.exists():
                try:
                    con.execute(f"ATTACH {sql_literal(str(store_path))} AS {_STORE_ALIAS} (READ_ONLY)")
                except duckdb.IOException as exc:
                    raise_if_lock_conflict(exc, store_path)
                    raise
                engine = cls(con, EngineMode.READ_ONLY_STORE)
                engine._load(_STORE_ALIAS)
                con.execute(f"DETACH {_STORE_ALIAS}")
            else:
                engine = cls(con, EngineMode.MEMORY)
        except BaseException:
            con.close()  # else the read-only attachment keeps a writer in this process off the file
            raise
        log.info("usage engine open in %s mode after %.1f s", engine.mode.value, time.monotonic() - started)
        return engine

    def close(self) -> None:
        """Free the engine's tables (and, when it owns it, the connection)."""
        with self._connection_lock:
            self.closed = True  # cursor() refuses from here on, which ends a tick still running
            try:
                self._con.close()
            except duckdb.Error as exc:
                # DuckDB 2 refuses while another thread is inside a call; the memory then goes
                # when that call and the connection do.
                log.debug("usage engine closed while still in use: %s", exc)

    @contextmanager
    def cursor(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """A cursor whose default catalog is the engine's. Each statement sees the tables as they are then."""
        with self._connection_lock:  # creating the cursor is the only step under the lock
            if self.closed:
                raise duckdb.ConnectionException("the usage engine is closed")
            cur = self._con.cursor()
        try:
            cur.execute(f"USE {ENGINE_CATALOG}")
            yield cur
        finally:
            cur.close()

    @contextmanager
    def _transaction(self, cur: duckdb.DuckDBPyConnection) -> Iterator[None]:
        cur.begin()
        try:
            yield
        except BaseException:
            cur.rollback()
            raise
        cur.commit()

    @contextmanager
    def snapshot(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """A cursor for reads of several statements: all of them see the same state of the tables."""
        with self.cursor() as cur, self._transaction(cur):
            yield cur

    @contextmanager
    def _gc_paused(self) -> Iterator[None]:
        """Pause the cyclic collector while any thread is inside.

        Counted, because the switch is process-wide: two overlapping readers that each restored
        "how I found it" could leave it off for good.
        """
        with self._gc_lock:
            if self._gc_pauses == 0:
                self._gc_was_enabled = gc.isenabled()
                gc.disable()
            self._gc_pauses += 1
        try:
            yield
        finally:
            with self._gc_lock:
                self._gc_pauses -= 1
                if self._gc_pauses == 0 and self._gc_was_enabled:
                    gc.enable()

    # -- loading and ingest --------------------------------------------------

    def _load(self, source_catalog: str) -> None:
        started = time.monotonic()
        with self._write_lock, self.cursor() as cur:
            has_turns = cur.execute(
                "SELECT count(*) FROM duckdb_tables() WHERE database_name = ? AND table_name = 'turns'",
                [source_catalog],
            ).fetchone()[0]
            rows = 0
            if has_turns:
                # No transaction: a load into an empty engine either completes or
                # aborts open(); inside one, the child inserts peaked at 2.7 GB.
                rows = StoreLoader(self._writer, self._models).load(cur, source_catalog)
                self._models.mark_written()
        self._refresh_session_index()
        self._compact()
        before, after = release_free_memory()
        log.info(
            "usage engine loaded %d turns in %.1f s (resident %s -> %s)",
            rows, time.monotonic() - started, _mb(before), _mb(after),
        )

    def add_turns(self, turns: Sequence[Turn], sessions: Iterable[SessionInfo]) -> int:
        """Add turns the engine does not hold yet, upserting *sessions*; return rows added.

        Non-Claude turns and keys already held (or repeated in the batch) are skipped.
        """
        started = time.monotonic()
        with self._write_lock:
            claude = [t for t in turns if is_claude(t.model)]
            known = self.known_keys(t.dedup_key for t in claude)
            fresh: list[Turn] = []
            for turn in claude:
                if turn.dedup_key not in known:
                    known.add(turn.dedup_key)
                    fresh.append(turn)
            infos = {s.session_id: s for s in sessions}
            for turn in fresh:
                if turn.session_id not in self._session_ix:
                    infos.setdefault(
                        turn.session_id, SessionInfo(turn.session_id, "", None, turn.is_sidechain)
                    )
            allocated = dict(self._session_ix)
            next_ix = self._next_session_ix
            indexed: list[tuple[int, SessionInfo]] = []
            for sid, info in infos.items():
                if sid not in allocated:
                    allocated[sid] = next_ix
                    next_ix += 1
                indexed.append((allocated[sid], info))
            stager = TurnStager(self._writer, self._models)
            with self.cursor() as cur, self._transaction(cur):
                stager.upsert_sessions(cur, indexed)
                rows = stager.add_turns(cur, fresh)
            self._models.mark_written()
            self._session_ix = allocated
            self._next_session_ix = next_ix
        if rows > BULK_INGEST_ROWS:
            self._compact()
            before, after = release_free_memory()
            log.info(
                "usage engine ingested %d turns in %.1f s (resident %s -> %s)",
                rows, time.monotonic() - started, _mb(before), _mb(after),
            )
        return rows

    def _compact(self) -> None:
        """Compress the engine's row groups. An in-memory table is stored raw until a
        checkpoint: on 711 k turns, 240 MiB before and 82 MiB after. Best effort,
        since a checkpoint is refused while another transaction is open."""
        try:
            with self.cursor() as cur:
                cur.execute(f"CHECKPOINT {ENGINE_CATALOG}")
        except duckdb.Error as exc:
            log.warning("usage engine could not compact its tables: %s", exc)

    def known_keys(self, candidates: Iterable[str]) -> set[str]:
        """The subset of *candidates* whose turn the engine already holds."""
        keys = list(set(candidates))
        if not keys:
            return set()
        with self.cursor() as cur:
            rows = cur.execute(
                f"SELECT t.dedup_key FROM {TURNS_TABLE} t "
                "JOIN (SELECT unnest(?) AS k) c ON t.dedup_key = c.k",
                [keys],
            ).fetchall()
        return {r[0] for r in rows}

    def _refresh_session_index(self) -> None:
        with self.cursor() as cur:
            rows = cur.execute(f"SELECT session_id, session_ix FROM {SESSIONS_TABLE}").fetchall()
        self._session_ix = dict(rows)
        # Never reuse an index, even one freed by forget: the counter only grows.
        self._next_session_ix = max(self._next_session_ix, max(self._session_ix.values(), default=-1) + 1)

    # -- forget --------------------------------------------------------------

    def forget(
        self,
        *,
        session_ids: list[str] | None = None,
        cwd: str | None = None,
        older_than: datetime | None = None,
        all: bool = False,
    ) -> int:
        """Drop history from memory; return the number of turns dropped.

        Same keyword contract as ``HistoryStore.forget``: exactly one argument.
        ``cwd`` matches the sessions' stored ``cwd`` column exactly. With
        *older_than*, sessions left with no turns are dropped too.
        """
        given = sum(x for x in (session_ids is not None, cwd is not None, older_than is not None, bool(all)))
        if given != 1:
            raise ValueError("forget requires exactly one of: session_ids, cwd, older_than, all")
        with self._write_lock:
            dropped = self._forget_rows(session_ids, cwd, older_than, all)
            # Under the same lock: an ingest between the delete and this re-read would be lost from
            # the index, and its session then written a second time under a new number.
            self._refresh_session_index()
        return dropped

    def _forget_rows(
        self, session_ids: list[str] | None, cwd: str | None, older_than: datetime | None, everything: bool
    ) -> int:
        with self.cursor() as cur, self._transaction(cur):
            params: list = []
            session_clause = ""  # which session rows go (none for older_than: decided afterwards)
            if everything:
                doomed = "TRUE"
                session_clause = "TRUE"
            elif session_ids is not None:
                ixs = [self._session_ix[s] for s in session_ids if s in self._session_ix]
                if not ixs:
                    return 0
                doomed = "session_ix IN (SELECT unnest(?))"
                session_clause = doomed
                params = [ixs]
            elif cwd is not None:
                doomed = f"session_ix IN (SELECT session_ix FROM {SESSIONS_TABLE} WHERE cwd = ?)"
                session_clause = "cwd = ?"
                params = [cwd]
            else:
                assert older_than is not None
                doomed = "ts < ?"
                params = [naive_utc(older_than)]
            affected: list[int] = []
            if older_than is not None:
                affected = [
                    r[0]
                    for r in cur.execute(
                        f"SELECT DISTINCT session_ix FROM {TURNS_TABLE} WHERE {doomed}", params
                    ).fetchall()
                ]
            doomed_ids = f"SELECT turn_id FROM {TURNS_TABLE} WHERE {doomed}"
            for table in FACT_TABLES_CHILD_FIRST[:-1]:
                cur.execute(f"DELETE FROM {table} WHERE turn_id IN ({doomed_ids})", params)
            dropped = cur.execute(f"DELETE FROM {TURNS_TABLE} WHERE {doomed}", params).fetchone()[0]
            if older_than is not None:
                if affected:
                    cur.execute(
                        f"""DELETE FROM {SESSIONS_TABLE} WHERE session_ix IN (SELECT unnest(?))
                        AND NOT EXISTS (SELECT 1 FROM {TURNS_TABLE} t
                            WHERE t.session_ix = {SESSIONS_TABLE}.session_ix)""",
                        [affected],
                    )
            else:
                cur.execute(f"DELETE FROM {SESSIONS_TABLE} WHERE {session_clause}", params)
        return dropped

    # -- one session ---------------------------------------------------------

    def session_stats(self, session_id: str) -> tuple[int, datetime | None]:
        """Turn count and last timestamp (UTC) of a session: the key for per-session caches."""
        ix = self._session_ix.get(session_id)
        if ix is None:
            return 0, None
        with self.cursor() as cur:
            count, last = cur.execute(
                f"SELECT count(*), max(ts) FROM {TURNS_TABLE} WHERE session_ix = ?", [ix]
            ).fetchone()
        return count, None if last is None else last.replace(tzinfo=timezone.utc)

    def session_turns(self, session_id: str) -> list[Turn]:
        """The session's turns in time order, priced, as the ``Turn``s the Python code consumes."""
        return self.session_turns_many([session_id]).get(session_id, [])

    def session_turns_many(self, session_ids: Iterable[str]) -> dict[str, list[Turn]]:
        """``session_turns`` for many sessions at once; unknown ids are absent from the result.

        One set of statements per chunk of ``SESSION_CHUNK`` sessions instead of per
        session: a statement costs ~8 ms of fixed overhead however few rows it returns.
        """
        index = self._session_ix  # one read: a forget replaces the dict
        wanted = {sid: index[sid] for sid in dict.fromkeys(session_ids) if sid in index}
        sids = list(wanted)
        result: dict[str, list[Turn]] = {}
        # Building ~700k long-lived objects makes the cyclic collector rescan them over and
        # over: measured 8.2 s with it on, 4.4 s off, for every session on the real store.
        with self._gc_paused():
            for start in range(0, len(sids), SESSION_CHUNK):
                chunk = sids[start : start + SESSION_CHUNK]
                result.update(self._read_session_chunk({wanted[sid]: sid for sid in chunk}))
        return result

    def _read_session_chunk(self, sid_by_ix: dict[int, str]) -> dict[str, list[Turn]]:
        # Literal ints (our own ids, never user text): an inlined list is what lets DuckDB
        # filter the turns before the rates join; a bound parameter list did not.
        ixs = ", ".join(str(ix) for ix in sid_by_ix)
        tool, skill = NameKind.TOOL.value, NameKind.SKILL.value
        stop = NameKind.STOP_REASON.value
        with self.snapshot() as cur:
            rows = cur.execute(
                f"""SELECT t.turn_id, t.dedup_key, t.ts, m.model, t.input_tokens, t.output_tokens,
                    t.cache_read_tokens, t.cache_creation_tokens, t.cache_creation_1h_tokens,
                    t.is_sidechain, t.is_interrupted, sr.name, t.tool_use_count, t.tool_error_count,
                    t.unattributed_input_tokens, t.unattributed_output_tokens, sk.name, t.assumptions,
                    p.cost_usd, p.input_usd, p.output_usd, p.cache_read_usd, p.cache_creation_usd,
                    t.session_ix
                FROM {TURNS_TABLE} t
                JOIN models m ON m.model_id = t.model_id
                JOIN {PRICED_TURNS_VIEW} p ON p.turn_id = t.turn_id AND p.session_ix IN ({ixs})
                LEFT JOIN {NAMES_TABLE} sr ON sr.kind = '{stop}' AND sr.name_id = t.stop_reason_id
                LEFT JOIN {NAMES_TABLE} sk ON sk.kind = '{skill}' AND sk.name_id = t.attribution_skill_id
                WHERE t.session_ix IN ({ixs})
                ORDER BY t.session_ix, t.ts, t.turn_id"""
            ).fetchall()
            in_turns = f"SELECT turn_id FROM {TURNS_TABLE} WHERE session_ix IN ({ixs})"
            tool_rows = cur.execute(
                f"""SELECT p.turn_id, n.name, p.input_tokens, p.output_tokens, p.cost_prorata,
                    p.input_share, p.output_share
                FROM {PRICED_TURN_TOOLS_VIEW} p
                JOIN {NAMES_TABLE} n ON n.kind = '{tool}' AND n.name_id = p.tool_id
                WHERE p.session_ix IN ({ixs})
                ORDER BY p.turn_id, p.tool_id"""  # fixed order: float sums must not depend on the batch
            ).fetchall()
            tool_counts = self._counts(cur, TOOL_CALLS_TABLE, "tool_id", tool, in_turns)
            skill_counts = self._counts(cur, SKILL_CALLS_TABLE, "skill_id", skill, in_turns)
        costs: dict[int, dict[str, ToolCost]] = {}
        shares: dict[int, list[float]] = {}  # turn_id -> [summed input share, summed output share]
        for turn_id, name, tin, tout, cost, in_share, out_share in tool_rows:
            costs.setdefault(turn_id, {})[name] = ToolCost(name, tin, tout, cost)
            total = shares.setdefault(turn_id, [0.0, 0.0])
            total[0] += in_share
            total[1] += out_share
        result: dict[str, list[Turn]] = {sid: [] for sid in sid_by_ix.values()}
        for (
            turn_id, key, ts, model, inp, out, cr, cc, cc_1h, sidechain, interrupted, stop_reason,
            tool_uses, tool_errors, unattr_in, unattr_out, skill_name, bits,
            cost, input_usd, output_usd, cache_read_usd, cache_creation_usd, session_ix,
        ) in rows:
            in_total, out_total = shares.get(turn_id, (0.0, 0.0))
            # The share of each side no tool accounts for, priced as the parser prices it.
            unattr_cost = output_usd * max(0.0, 1.0 - out_total) + (
                input_usd + cache_read_usd + cache_creation_usd
            ) * max(0.0, 1.0 - in_total)
            session_id = sid_by_ix[session_ix]
            result[session_id].append(
                Turn(
                    dedup_key=key,
                    timestamp=ts.replace(tzinfo=timezone.utc),
                    session_id=session_id,
                    model=model,
                    usage=Usage(inp, out, cr, cc, cc_1h),
                    is_sidechain=sidechain,
                    stop_reason=stop_reason,
                    assumptions=decode_assumptions(bits) or EMPTY_ASSUMPTIONS,
                    cost_usd=cost,
                    is_interrupted=interrupted,
                    tool_use_count=tool_uses,
                    tool_error_count=tool_errors,
                    tool_names=tool_counts.get(turn_id) or EMPTY_TOOL_NAMES,
                    tool_costs=costs.get(turn_id) or EMPTY_TOOL_COSTS,
                    unattributed_input_tokens=unattr_in,
                    unattributed_output_tokens=unattr_out,
                    unattributed_cost_usd=unattr_cost,
                    attribution_skill=skill_name,
                    skill_names=skill_counts.get(turn_id) or EMPTY_SKILL_NAMES,
                )
            )
        return result

    def set_project_cwds(self, mapping: dict[str, str]) -> None:
        """Write each session's grouped project cwd (session_id -> cwd) in one transaction."""
        if not mapping:
            return
        with self._write_lock, self.cursor() as cur, self._transaction(cur):
            cur.execute(
                f"UPDATE {SESSIONS_TABLE} SET project_cwd = i.project_cwd FROM "
                "(SELECT unnest(?) AS session_id, unnest(?) AS project_cwd) i "
                f"WHERE {SESSIONS_TABLE}.session_id = i.session_id",
                [list(mapping), list(mapping.values())],
            )

    def session_infos(self) -> list[SessionInfo]:
        """Every session row the engine holds, as the metadata the session index keeps."""
        with self.cursor() as cur:
            rows = cur.execute(
                f"SELECT session_id, coalesce(source_file, ''), cwd, is_sidechain FROM {SESSIONS_TABLE} "
                "ORDER BY session_ix"
            ).fetchall()
        return [SessionInfo(sid, source, cwd, bool(sidechain)) for sid, source, cwd, sidechain in rows]

    def session_first_times(self) -> dict[str, datetime]:
        """Each session's first turn time (UTC), the order ``SessionIndex.all`` lists them in."""
        with self.cursor() as cur:
            rows = cur.execute(
                f"SELECT s.session_id, min(t.ts) FROM {SESSIONS_TABLE} s "
                f"JOIN {TURNS_TABLE} t ON t.session_ix = s.session_ix GROUP BY s.session_id"
            ).fetchall()
        return {sid: first.replace(tzinfo=timezone.utc) for sid, first in rows}

    @staticmethod
    def _counts(cur, table: str, column: str, kind: str, in_turns: str) -> dict[int, Counter[str]]:
        counts: dict[int, Counter[str]] = {}
        rows = cur.execute(
            f"""SELECT c.turn_id, n.name, c.n FROM {table} c
            JOIN {NAMES_TABLE} n ON n.kind = '{kind}' AND n.name_id = c.{column}
            WHERE c.turn_id IN ({in_turns})"""
        ).fetchall()
        for turn_id, name, n in rows:
            counts.setdefault(turn_id, Counter())[name] = n
        return counts
