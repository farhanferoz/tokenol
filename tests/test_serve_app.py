"""Integration tests for the FastAPI app: start server, hit /api/snapshot."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import engine_sessions, engine_turns

import tokenol.serve.state as _state_mod
from tokenol.serve.app import ServerConfig, create_app
from tokenol.serve.state import encode_cwd

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@contextmanager
def _mock_dirs(tmp_path: Path):
    original = _state_mod.get_config_dirs
    _state_mod.get_config_dirs = lambda all_projects=False: [tmp_path]
    try:
        yield
    finally:
        _state_mod.get_config_dirs = original


@pytest.mark.asyncio
async def test_snapshot_endpoint_returns_200(tmp_path: Path) -> None:
    """GET /api/snapshot returns 200 + valid JSON snapshot."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/snapshot")

        # The first build starts the background rollup warm-up, which fills the cache for every session.
        usage = app.state.usage
        sessions = len(usage.index.all())
        assert sessions > 0
        for _ in range(100):
            if usage.rollups.cached_count() == sessions:
                break
            await asyncio.sleep(0.1)
        assert usage.rollups.cached_count() == sessions

    assert resp.status_code == 200
    data = resp.json()
    for key in ["generated_at", "config", "thresholds", "period", "topbar_summary", "tiles", "models"]:
        assert key in data, f"Missing key: {key}"


@pytest.mark.asyncio
async def test_prefs_endpoint_updates_config(tmp_path: Path) -> None:
    """POST /api/prefs updates tick_seconds and reference_usd."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig(tick_seconds=5, reference_usd=50.0), prefs_path=tmp_path / "prefs.json")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/api/prefs", json={"tick_seconds": 10, "reference_usd": 25.0})

    assert resp.status_code == 200
    body = resp.json()
    assert body["tick_seconds"] == 10
    assert body["reference_usd"] == 25.0


@pytest.mark.asyncio
async def test_prefs_get_endpoint(tmp_path: Path) -> None:
    """GET /api/prefs returns current prefs shape."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig(), prefs_path=tmp_path / "prefs.json")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/prefs")

    assert resp.status_code == 200
    body = resp.json()
    for key in ("tick_seconds", "reference_usd", "thresholds"):
        assert key in body


@pytest.mark.asyncio
async def test_prefs_post_unknown_key(tmp_path: Path) -> None:
    """POST /api/prefs with unknown key → 400."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig(), prefs_path=tmp_path / "prefs.json")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/api/prefs", json={"unknown_field": 99})

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_prefs_post_bad_type(tmp_path: Path) -> None:
    """POST /api/prefs with a value of the wrong type, or a number nothing can work with → 400."""
    from httpx import ASGITransport, AsyncClient

    huge = "1" + "0" * 400  # an integer no float can hold
    bodies = ['{"tick_seconds": "not_a_number"}', f'{{"tick_seconds": {huge}}}', '{"reference_usd": NaN}',
              f'{{"reference_usd": {huge}}}', f'{{"thresholds": {{"hit_rate_good_pct": {huge}}}}}',
              f'{{"tick_seconds": {huge * 12}}}', "[]", "not json"]  # 4,812 digits: more than Python reads
    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig(), prefs_path=tmp_path / "prefs.json")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            statuses = [(await client.post("/api/prefs", content=body)).status_code for body in bodies]

    assert statuses == [400] * len(bodies)


@pytest.mark.asyncio
async def test_a_request_that_leaves_much_memory_behind_is_followed_by_a_trim(tmp_path: Path, monkeypatch) -> None:
    """Pages over all of history each left up to 600 MB of freed heap until the next snapshot build."""
    from httpx import ASGITransport, AsyncClient

    from tokenol.engine import engine as engine_module

    megabyte = 1024 * 1024
    resident = {"bytes": 400 * megabyte}
    trims: list[int] = []

    def trim() -> tuple[int, int]:
        trims.append(resident["bytes"] // megabyte)
        resident["bytes"] = 440 * megabyte  # real growth, more than the allowance
        return 0, resident["bytes"]

    monkeypatch.setattr(engine_module, "_rss_bytes", lambda: resident["bytes"])
    monkeypatch.setattr(engine_module, "release_free_memory", trim)
    fixed: list[str] = []
    monkeypatch.setattr(engine_module, "_fix_glibc_thresholds", lambda: fixed.append("before DuckDB allocates"))
    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig(), prefs_path=tmp_path / "prefs.json")
        queries = app.state.usage.queries
        real_totals = queries.totals

        def totals_leaving(growth: int):
            def totals(turn_filter):
                resident["bytes"] += growth * megabyte
                return real_totals(turn_filter)
            return totals

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/api/breakdown/summary?range=all")  # runs the first tick
            trims.clear()
            for growth in (500, 1, 500):
                monkeypatch.setattr(queries, "totals", totals_leaving(growth))
                assert (await client.get("/api/breakdown/summary?range=all")).status_code == 200

    assert trims == [900, 941], "a trim after each heavy request, none after the light one"
    assert fixed, "without fixed thresholds glibc keeps memory where no trim reaches"


@pytest.mark.asyncio
async def test_session_detail_404_unknown(tmp_path: Path) -> None:
    """GET /api/session/<unknown> returns 404."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/session/nonexistent-session-id")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_index_page_returns_html(tmp_path: Path) -> None:
    """GET / returns the index HTML page."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/")

    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_hourly_endpoint_happy_path(tmp_path: Path) -> None:
    """GET /api/hourly/{date} returns expected shape."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/hourly/2026-04-14?metric=hit_pct")

    assert resp.status_code == 200
    data = resp.json()
    for key in ("date", "metric", "y_unit", "series"):
        assert key in data
    assert data["y_unit"] == "percent"
    assert isinstance(data["series"], list)


@pytest.mark.asyncio
async def test_hourly_compare_both_rejects(tmp_path: Path) -> None:
    """project=compare and model=compare simultaneously → 400."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/hourly/2026-04-14?project=compare&model=compare")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_daily_endpoint_happy_path(tmp_path: Path) -> None:
    """GET /api/daily returns expected shape."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/daily?range=7d&metric=cost_per_kw")

    assert resp.status_code == 200
    data = resp.json()
    for key in ("range", "metric", "y_unit", "earliest_available", "series"):
        assert key in data
    assert data["y_unit"] == "usd"


@pytest.mark.asyncio
async def test_daily_insufficient_history(tmp_path: Path) -> None:
    """GET /api/daily?range=90d with only a few days of data → 200 with fallback note,
    not 400 — clients shouldn't have to special-case a well-formed request."""
    # Timestamps relative to today (not a fixed fixture date) so the "only a few days
    # of history" premise holds no matter when this test runs against the 90d window.
    import json
    from datetime import date, timedelta

    ts = (date.today() - timedelta(days=5)).isoformat() + "T10:00:00Z"
    events = [
        {
            "type": "assistant",
            "timestamp": ts,
            "sessionId": "sess-001",
            "requestId": "req-aaa",
            "uuid": "evt-001",
            "isSidechain": False,
            "model": "claude-opus-4-7",
            "message": {
                "id": "msg-aaa",
                "role": "assistant",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 100},
            },
        },
        {
            "type": "assistant",
            "timestamp": ts,
            "sessionId": "sess-001",
            "requestId": "req-bbb",
            "uuid": "evt-002",
            "isSidechain": False,
            "model": "claude-opus-4-7",
            "message": {
                "id": "msg-bbb",
                "role": "assistant",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 2000, "output_tokens": 300, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0},
            },
        },
    ]
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_text("\n".join(json.dumps(e) for e in events) + "\n")

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/daily?range=90d")

    assert resp.status_code == 200
    body = resp.json()
    assert body["range"] == "all"
    assert body["requested_range"] == "90d"
    assert body["have_days"] >= 1
    assert "Only" in body["note"] and "90d" in body["note"]
    assert "series" in body  # full panel still rendered


@pytest.mark.asyncio
async def test_daily_compare_both_rejects(tmp_path: Path) -> None:
    """project=compare and model=compare simultaneously → 400."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/daily?project=compare&model=compare")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_hourly_active_projects_scoped_to_target_date(tmp_path: Path) -> None:
    """GET /api/hourly/{date}.active_projects lists only cwds active on THAT date."""
    import json
    from datetime import datetime, timedelta, timezone

    now = datetime.now(tz=timezone.utc)
    today = now.date()
    yesterday = today - timedelta(days=1)

    def _event(sid: str, cwd: str, model: str, ts: datetime, uid: str) -> str:
        sys_ev = json.dumps(
            {
                "type": "system",
                "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sessionId": sid,
                "uuid": f"sys-{uid}",
                "isSidechain": False,
                "cwd": cwd,
            }
        )
        asst_ev = json.dumps(
            {
                "type": "assistant",
                "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sessionId": sid,
                "requestId": f"req-{uid}",
                "uuid": f"evt-{uid}",
                "isSidechain": False,
                "model": model,
                "message": {
                    "id": f"msg-{uid}",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5},
                },
            }
        )
        return sys_ev + "\n" + asst_ev + "\n"

    proj = tmp_path / "projects"
    proj.mkdir(parents=True)
    # projA active today; projB active only yesterday.
    (proj / "sess-a.jsonl").write_text(
        _event(
            "sess-a",
            "/home/u/projA",
            "claude-opus-4-7",
            now.replace(hour=10, minute=0, second=0, microsecond=0),
            "a",
        )
    )
    (proj / "sess-b.jsonl").write_text(
        _event(
            "sess-b",
            "/home/u/projB",
            "claude-opus-4-7",
            (now - timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0),
            "b",
        )
    )

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            today_resp = await client.get(f"/api/hourly/{today.isoformat()}")
            yest_resp = await client.get(f"/api/hourly/{yesterday.isoformat()}")

    assert today_resp.status_code == 200
    today_projects = [p["value"] for p in today_resp.json()["active_projects"]]
    assert today_projects == ["/home/u/projA"]

    assert yest_resp.status_code == 200
    yest_projects = [p["value"] for p in yest_resp.json()["active_projects"]]
    assert yest_projects == ["/home/u/projB"]


@pytest.mark.asyncio
async def test_daily_active_projects_scoped_to_range(tmp_path: Path) -> None:
    """GET /api/daily?range=7d.active_projects excludes cwds whose only turns are older than 7 days.

    Compare mode still ranks over all history and still plots every ranked project: one with
    no turn in the range gets a zero series, and the order is the all-time cost order."""
    import json
    from datetime import datetime, timedelta, timezone

    now = datetime.now(tz=timezone.utc)

    def _event(sid: str, cwd: str, ts: datetime, uid: str) -> str:
        sys_ev = json.dumps(
            {
                "type": "system",
                "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sessionId": sid,
                "uuid": f"sys-{uid}",
                "isSidechain": False,
                "cwd": cwd,
            }
        )
        asst_ev = json.dumps(
            {
                "type": "assistant",
                "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sessionId": sid,
                "requestId": f"req-{uid}",
                "uuid": f"evt-{uid}",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": f"msg-{uid}",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5},
                },
            }
        )
        return sys_ev + "\n" + asst_ev + "\n"

    proj = tmp_path / "projects"
    proj.mkdir(parents=True)
    # Spread turns across 10 days to satisfy the 7d range history check.
    for i in range(10):
        (proj / f"sess-recent-{i}.jsonl").write_text(_event(f"sess-recent-{i}", "/home/u/recent", now - timedelta(days=i), f"r{i}"))
    # Costliest all-time, but 12 of its 13 turns are 15 days old: first in the all-time ranking,
    # second in the 7-day one.
    (proj / "sess-heavy.jsonl").write_text(
        "".join(_event("sess-heavy", "/home/u/heavyold", now - timedelta(days=15), f"h{i}") for i in range(12))
        + _event("sess-heavy", "/home/u/heavyold", now, "h-today")
    )
    # Old cwd only has a turn 15 days ago — should not appear for range=7d.
    (proj / "sess-old.jsonl").write_text(
        _event(
            "sess-old",
            "/home/u/oldproj",
            now - timedelta(days=15),
            "old",
        )
    )

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp_7d = await client.get("/api/daily?range=7d&metric=cost")
            resp_all = await client.get("/api/daily?range=all&metric=cost")
            resp_compare = await client.get("/api/daily?range=7d&metric=cost&project=compare")

    assert resp_7d.status_code == 200
    projects_7d = sorted(p["value"] for p in resp_7d.json()["active_projects"])
    assert projects_7d == ["/home/u/heavyold", "/home/u/recent"]

    # range=all picks up everything, including the 15-day-old project.
    assert resp_all.status_code == 200
    projects_all = sorted(p["value"] for p in resp_all.json()["active_projects"])
    assert projects_all == ["/home/u/heavyold", "/home/u/oldproj", "/home/u/recent"]

    assert resp_compare.status_code == 200
    series = {s["label"]: s["points"] for s in resp_compare.json()["series"]}
    assert list(series) == ["/home/u/heavyold", "/home/u/recent", "/home/u/oldproj"]
    assert [len(points) for points in series.values()] == [7, 7, 7]
    assert sum(p["turns"] for p in series["/home/u/oldproj"]) == 0  # ranked, but nothing in the range
    assert sum(p["turns"] for p in series["/home/u/heavyold"]) == 1


@pytest.mark.asyncio
async def test_daily_explicit_project_list(tmp_path: Path) -> None:
    """GET /api/daily?project=cwdA,cwdB returns one series per named cwd (no ranking, no 'other')."""
    import json
    from datetime import datetime, timedelta, timezone

    base = datetime.now(tz=timezone.utc) - timedelta(days=2)

    def _events(sid: str, cwd: str, model: str, ts: datetime, uid: str) -> str:
        # A system event carries cwd; the assistant event carries the billable turn.
        sys_ev = json.dumps(
            {
                "type": "system",
                "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sessionId": sid,
                "uuid": f"sys-{uid}",
                "isSidechain": False,
                "cwd": cwd,
            }
        )
        asst_ev = json.dumps(
            {
                "type": "assistant",
                "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sessionId": sid,
                "requestId": f"req-{uid}",
                "uuid": f"evt-{uid}",
                "isSidechain": False,
                "model": model,
                "message": {
                    "id": f"msg-{uid}",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5},
                },
            }
        )
        return sys_ev + "\n" + asst_ev + "\n"

    proj = tmp_path / "projects"
    proj.mkdir(parents=True)
    # Three sessions, three distinct cwds — request only two.
    (proj / "sess-a.jsonl").write_text(_events("sess-a", "/home/u/projA", "claude-opus-4-7", base, "a"))
    (proj / "sess-b.jsonl").write_text(_events("sess-b", "/home/u/projB", "claude-opus-4-7", base, "b"))
    (proj / "sess-c.jsonl").write_text(_events("sess-c", "/home/u/projC", "claude-opus-4-7", base, "c"))

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/daily?project=/home/u/projA,/home/u/projC&range=all&metric=cost")

    assert resp.status_code == 200
    labels = sorted(s["label"] for s in resp.json()["series"])
    assert labels == ["/home/u/projA", "/home/u/projC"]


@pytest.mark.asyncio
async def test_daily_list_list_rejects(tmp_path: Path) -> None:
    """project=<list> combined with model=<list> is still dual-compare → 400."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/daily?project=a,b&model=x,y")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_models_endpoint(tmp_path: Path) -> None:
    """GET /api/models returns models panel shape."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/models?range=today")

    assert resp.status_code == 200
    data = resp.json()
    for key in ("range", "rows", "aggregate"):
        assert key in data


@pytest.mark.asyncio
async def test_recent_endpoint(tmp_path: Path) -> None:
    """GET /api/recent returns recent activity shape."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/recent?window=4h")

    assert resp.status_code == 200
    data = resp.json()
    for key in ("window", "aggregate", "rows"):
        assert key in data


@pytest.mark.asyncio
async def test_model_detail_endpoint(tmp_path: Path) -> None:
    """GET /api/model/{name} returns model detail or 404."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp_ok = await client.get("/api/model/opus-4-7")
            resp_404 = await client.get("/api/model/does-not-exist")

    assert resp_ok.status_code == 200
    data = resp_ok.json()
    for key in ("name", "total_cost", "total_turns", "projects_using_model"):
        assert key in data
    assert resp_404.status_code == 404


@pytest.mark.asyncio
async def test_api_project_invalid_range_returns_400(tmp_path: Path) -> None:
    """GET /api/project/<b64>?range=bogus returns 400."""
    import json

    from httpx import ASGITransport, AsyncClient

    from tokenol.serve.state import encode_cwd

    proj_dir = tmp_path / "projects" / "-repo-proj"
    proj_dir.mkdir(parents=True)
    import datetime

    ts = datetime.date.today().isoformat() + "T10:00:00Z"
    ev = json.dumps(
        {
            "type": "user",
            "timestamp": ts,
            "sessionId": "s1",
            "cwd": "/repo/proj",
            "message": {"role": "user", "content": "hi"},
        }
    )
    asst = json.dumps(
        {
            "type": "assistant",
            "timestamp": ts,
            "sessionId": "s1",
            "requestId": "req-x",
            "uuid": "evt-x",
            "isSidechain": False,
            "model": "claude-opus-4-7",
            "message": {
                "id": "msg-x",
                "role": "assistant",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5},
            },
        }
    )
    (proj_dir / "s1.jsonl").write_text(ev + "\n" + asst + "\n")

    b64 = encode_cwd("/repo/proj")
    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(f"/api/project/{b64}?range=bogus")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_api_project_range_param_passthrough(tmp_path: Path) -> None:
    """range param is reflected in the response payload."""
    import json

    from httpx import ASGITransport, AsyncClient

    from tokenol.serve.state import encode_cwd

    proj_dir = tmp_path / "projects" / "-repo-proj"
    proj_dir.mkdir(parents=True)
    import datetime

    ts = datetime.date.today().isoformat() + "T10:00:00Z"
    ev = json.dumps(
        {
            "type": "user",
            "timestamp": ts,
            "sessionId": "s2",
            "cwd": "/repo/proj",
            "message": {"role": "user", "content": "hi"},
        }
    )
    asst = json.dumps(
        {
            "type": "assistant",
            "timestamp": ts,
            "sessionId": "s2",
            "requestId": "req-y",
            "uuid": "evt-y",
            "isSidechain": False,
            "model": "claude-opus-4-7",
            "message": {
                "id": "msg-y",
                "role": "assistant",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5},
            },
        }
    )
    (proj_dir / "s2.jsonl").write_text(ev + "\n" + asst + "\n")

    b64 = encode_cwd("/repo/proj")
    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(f"/api/project/{b64}?range=7d")

    assert resp.status_code == 200
    assert resp.json()["range_key"] == "7d"


@pytest.mark.asyncio
async def test_search_cwd_prefix(tmp_path: Path) -> None:
    """GET /api/search?q=cwd:... returns only cwd-kind results."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/search?q=cwd:automl")

    assert resp.status_code == 200
    data = resp.json()
    assert "hits" in data
    assert "query" in data
    for hit in data["hits"]:
        assert hit["kind"] == "project"


@pytest.mark.asyncio
async def test_day_page_and_search_prefixes_over_three_sessions(tmp_path: Path) -> None:
    """Four sessions over two days, one below another's directory: the day page's hours and rows, and every search prefix."""
    dst = tmp_path / "projects" / "sess-multi.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "multi.jsonl").read_bytes())
    # A fourth session, in a directory below projA, the day before: it groups under projA as a project,
    # and the 14th must not list it.
    (tmp_path / "projects" / "sess-d.jsonl").write_text(
        '{"type":"system","timestamp":"2026-04-13T09:00:00Z","sessionId":"sess-d","cwd":"/home/u/projA/sub"}\n'
        '{"type":"assistant","timestamp":"2026-04-13T09:01:00Z","sessionId":"sess-d","requestId":"req-d",'
        '"uuid":"evt-d","isSidechain":false,"model":"claude-opus-4-7","message":{"id":"msg-d","role":"assistant",'
        '"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":20,"cache_read_input_tokens":0,'
        '"cache_creation_input_tokens":0}}}\n'
    )

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            day = (await client.get("/api/day/2026-04-14")).json()
            empty_day = await client.get("/api/day/2026-04-12")
            found = {
                q: (await client.get("/api/search", params={"q": q})).json()["hits"]
                for q in ("session:sess-b", "cwd:/home/u/projA", "model:sonnet", "date:2026-04", "verdict:ok", "proja")
            }

    assert empty_day.status_code == 404
    hours = day["hourly"]
    assert [h["turns"] for h in hours[9:13]] == [0, 2, 1, 1]
    assert [h["model_mix"] for h in hours[9:13]] == [
        {},
        {"claude-opus-4-7": 2},
        {"claude-opus-4-7": 1},
        {"claude-sonnet-4-6": 1},
    ]
    assert day["total_cost"] == pytest.approx(sum(h["cost_usd"] for h in hours))
    assert day["total_cost"] > 0
    costs = [r["cost_usd"] for r in day["top_sessions"]]
    assert {r["id"] for r in day["top_sessions"]} == {"sess-a", "sess-b", "sess-c"}
    assert costs == sorted(costs, reverse=True)
    assert [p["cwd"] for p in day["top_projects"]][0] == "/home/u/projA"

    def hrefs(query: str, kind: str) -> list[str]:
        return [h["href"] for h in found[query] if h["kind"] == kind]

    assert hrefs("session:sess-b", "session") == ["/session/sess-b"]
    # sess-a, sess-c and the nested sess-d are one project.
    assert hrefs("cwd:/home/u/projA", "project") == [f"/project/{encode_cwd('/home/u/projA')}"]
    assert hrefs("model:sonnet", "model") == ["/model/sonnet-4-6"]
    assert hrefs("date:2026-04", "day") == ["/day/2026-04-13", "/day/2026-04-14"]
    assert sorted(hrefs("verdict:ok", "session")) == [f"/session/sess-{c}" for c in "abcd"]
    assert all(h["label"].endswith("— OK") for h in found["verdict:ok"])
    # Free text matches each session's own cwd, so the nested directory is a project of its own here.
    assert sorted(hrefs("proja", "session")) == ["/session/sess-a", "/session/sess-c", "/session/sess-d"]
    assert sorted(hrefs("proja", "project")) == sorted(f"/project/{encode_cwd(c)}" for c in ("/home/u/projA", "/home/u/projA/sub"))


@pytest.mark.asyncio
async def test_search_empty_query(tmp_path: Path) -> None:
    """GET /api/search with empty q returns empty hits."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/search?q=")

    assert resp.status_code == 200
    assert resp.json()["hits"] == []


@pytest.mark.asyncio
async def test_models_rows_have_new_fields(tmp_path: Path) -> None:
    """Models rows include context_window_k and tool_error_rate."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/models?range=all")  # all-time so fixture data is included

    assert resp.status_code == 200
    rows = resp.json()["rows"]
    assert rows, "Expected at least one model row"
    row = rows[0]
    assert "context_window_k" in row
    assert "tool_error_rate" in row


@pytest.mark.asyncio
async def test_recent_rows_have_latest_session_id(tmp_path: Path) -> None:
    """Recent activity rows include latest_session_id when activity falls within window."""
    import json
    from datetime import datetime, timezone

    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = json.dumps(
        {
            "type": "assistant",
            "timestamp": now_iso,
            "sessionId": "sess-fresh",
            "requestId": "req-fresh",
            "uuid": "evt-fresh",
            "isSidechain": False,
            "model": "claude-opus-4-7",
            "message": {
                "id": "msg-fresh",
                "role": "assistant",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            },
        }
    )
    dst = tmp_path / "projects" / "sess-fresh.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_text(line + "\n")

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/recent?window=60m")

    assert resp.status_code == 200
    rows = resp.json()["rows"]
    assert rows, "Expected at least one recent row with fresh fixture"
    assert "latest_session_id" in rows[0]


@pytest.mark.asyncio
async def test_model_detail_projects_have_cwd_b64(tmp_path: Path) -> None:
    """Model detail projects_using_model includes cwd_b64 and last_active."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/model/opus-4-7")

    assert resp.status_code == 200
    projects = resp.json()["projects_using_model"]
    assert projects, "Expected at least one project"
    proj = projects[0]
    assert "cwd_b64" in proj
    assert "last_active" in proj


def _write_session_with_text(path: Path, sid: str) -> None:
    """Write a JSONL with user + assistant events containing text content."""
    import json as _json

    user_ev = _json.dumps(
        {
            "type": "user",
            "timestamp": "2026-04-14T10:00:00Z",
            "sessionId": sid,
            "uuid": "u1",
            "isSidechain": False,
            "message": {"role": "user", "content": [{"type": "text", "text": "x" * 600}]},
        }
    )
    asst_ev = _json.dumps(
        {
            "type": "assistant",
            "timestamp": "2026-04-14T10:00:00Z",
            "sessionId": sid,
            "requestId": "req-t1",
            "uuid": "a1",
            "isSidechain": False,
            "model": "claude-opus-4-7",
            "message": {
                "id": "msg-t1",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "assistant reply"}],
                "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5},
            },
        }
    )
    path.write_text(user_ev + "\n" + asst_ev + "\n")


@pytest.mark.asyncio
async def test_turn_detail_happy_path(tmp_path: Path) -> None:
    """GET /api/session/{id}/turn/0 returns expected keys for a known session."""
    sid = "sess-td-001"
    dst = tmp_path / "projects" / f"{sid}.jsonl"
    dst.parent.mkdir(parents=True)
    _write_session_with_text(dst, sid)

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(f"/api/session/{sid}/turn/0")

    assert resp.status_code == 200
    data = resp.json()
    for key in (
        "session_id",
        "turn_idx",
        "ts",
        "model",
        "stop_reason",
        "is_sidechain",
        "cost_components",
        "token_counts",
        "tool_calls",
        "user_prompt",
        "assistant_preview",
        "source_file",
        "source_line",
    ):
        assert key in data, f"Missing key: {key}"
    assert set(data["cost_components"]) == {"input", "output", "cache_read", "cache_creation"}
    assert set(data["token_counts"]) == {"input", "output", "cache_read", "cache_creation", "total_visible"}


@pytest.mark.asyncio
async def test_turn_detail_invalid_idx_returns_404(tmp_path: Path) -> None:
    """GET /api/session/{id}/turn/999 returns 404 when out of range."""
    sid = "sess-td-002"
    dst = tmp_path / "projects" / f"{sid}.jsonl"
    dst.parent.mkdir(parents=True)
    _write_session_with_text(dst, sid)

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(f"/api/session/{sid}/turn/999")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_turn_detail_unknown_session_returns_404(tmp_path: Path) -> None:
    """GET /api/session/unknown/turn/0 returns 404."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/session/no-such-id/turn/0")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_turn_detail_snippet_truncation(tmp_path: Path) -> None:
    """User prompt > 500 chars is truncated with … suffix."""
    sid = "sess-td-003"
    dst = tmp_path / "projects" / f"{sid}.jsonl"
    dst.parent.mkdir(parents=True)
    _write_session_with_text(dst, sid)  # writes 600-char user prompt

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(f"/api/session/{sid}/turn/0")

    assert resp.status_code == 200
    prompt = resp.json()["user_prompt"]
    assert prompt.endswith("…"), f"Expected truncation, got: {prompt!r}"


@pytest.mark.asyncio
async def test_prefs_thresholds_reset_sentinel(tmp_path: Path) -> None:
    """POST /api/prefs with thresholds='reset' restores defaults."""
    from httpx import ASGITransport, AsyncClient

    from tokenol.metrics.thresholds import DEFAULTS  # noqa: PLC0415

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Mutate a threshold
            await client.post("/api/prefs", json={"thresholds": {"hit_rate_good_pct": 50}})
            # Reset
            resp = await client.post("/api/prefs", json={"thresholds": "reset"})

    assert resp.status_code == 200
    got = resp.json()["thresholds"]
    assert got["hit_rate_good_pct"] == DEFAULTS["hit_rate_good_pct"]


@pytest.mark.asyncio
async def test_a_changed_verdict_limit_applies_at_once_everywhere(tmp_path: Path) -> None:
    """Session rollups are cached with their verdict, so a new limit must re-judge the cached ones."""
    from httpx import ASGITransport, AsyncClient

    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())
    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig(), prefs_path=tmp_path / "prefs.json")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            async def verdicts() -> tuple[str, str]:
                page = (await client.get(f"/api/session/{sid}")).json()["verdict"]
                return page, app.state.usage.rollups.rollup(sid).verdict.value

            await client.get("/api/snapshot")
            sid = app.state.usage.engine.session_infos()[0].session_id
            assert await verdicts() == ("OK", "OK")
            await client.post("/api/prefs", json={"thresholds": {"verdict_runaway_window_usd": 0}})
            assert await verdicts() == ("RUNAWAY_WINDOW", "RUNAWAY_WINDOW")

        # A restart starts from the saved limit.
        restarted = create_app(ServerConfig(), prefs_path=tmp_path / "prefs.json")
        async with AsyncClient(transport=ASGITransport(app=restarted), base_url="http://test") as client:
            await client.get("/api/snapshot")
            assert restarted.state.usage.rollups.rollup(sid).verdict.value == "RUNAWAY_WINDOW"
            # The last date there is has no next day to end at.
            assert (await client.get("/api/hourly/9999-12-31")).status_code == 200


@pytest.mark.asyncio
async def test_breakdown_summary_returns_scorecard_fields(tmp_path: Path) -> None:
    """GET /api/breakdown/summary returns all scorecard fields."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/summary?range=all")

    assert resp.status_code == 200
    data = resp.json()
    for key in [
        "range",
        "sessions",
        "turns",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "cost_usd",
        "cache_saved_usd",
    ]:
        assert key in data, f"Missing field: {key}"
    assert data["range"] == "all"
    assert data["sessions"] >= 1
    assert data["turns"] >= 1
    assert isinstance(data["cost_usd"], (int, float))
    assert isinstance(data["cache_saved_usd"], (int, float))


@pytest.mark.asyncio
async def test_breakdown_summary_rejects_unknown_range(tmp_path: Path) -> None:
    """GET /api/breakdown/summary with invalid range → 400."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/summary?range=14d")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_breakdown_daily_tokens_returns_day_array(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/daily-tokens?range=all")

    assert resp.status_code == 200
    data = resp.json()
    assert data["range"] == "all"
    assert "days" in data
    assert len(data["days"]) >= 1
    day = data["days"][0]
    for key in ["date", "input", "output", "cache_creation", "cache_read", "cost_usd"]:
        assert key in day, f"Missing field: {key}"
    # Dates are ISO strings (YYYY-MM-DD).
    assert len(day["date"]) == 10 and day["date"][4] == "-" and day["date"][7] == "-"


@pytest.mark.asyncio
async def test_breakdown_daily_tokens_rejects_unknown_range(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/daily-tokens?range=14d")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_breakdown_route_returns_html(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/breakdown")

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.asyncio
async def test_breakdown_by_project_returns_project_array(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())
    # A project whose only turn was interrupted has nothing to bill: it is not a row.
    (tmp_path / "projects" / "sess-int.jsonl").write_text(
        '{"type":"system","timestamp":"2026-04-14T12:00:00Z","sessionId":"sess-int","uuid":"sys-int","isSidechain":false,"cwd":"/home/u/only-interrupted"}\n'
        '{"type":"assistant","timestamp":"2026-04-14T12:00:00Z","sessionId":"sess-int","requestId":"req-int","uuid":"evt-int",'
        '"isSidechain":false,"model":"claude-opus-4-7","message":{"id":"msg-int","role":"assistant","stop_reason":null}}\n'
    )
    # A nested pair: the child groups under its parent until the parent is forgotten.
    for sid, cwd in (("sess-parent", "/home/u/proj"), ("sess-child", "/home/u/proj/sub")):
        (tmp_path / "projects" / f"{sid}.jsonl").write_text(
            f'{{"type":"system","timestamp":"2026-04-14T12:00:00Z","sessionId":"{sid}","uuid":"sys-{sid}","isSidechain":false,"cwd":"{cwd}"}}\n'
            f'{{"type":"assistant","timestamp":"2026-04-14T12:00:00Z","sessionId":"{sid}","requestId":"req-{sid}","uuid":"evt-{sid}",'
            '"isSidechain":false,"model":"claude-opus-4-7","message":{"id":"msg-' + sid + '","role":"assistant","stop_reason":"end_turn",'
            '"usage":{"input_tokens":10,"output_tokens":5,"cache_read_input_tokens":0,"cache_creation_input_tokens":0}}}\n'
        )

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/by-project?range=all")

    assert resp.status_code == 200
    data = resp.json()
    assert data["range"] == "all"
    assert "projects" in data
    assert len(data["projects"]) >= 1
    assert "/home/u/only-interrupted" not in [pp["cwd"] for pp in data["projects"]]
    p = data["projects"][0]
    for key in [
        "project",
        "cwd",
        "cwd_b64",
        "input",
        "output",
        "cache_hit_rate",
        "input_cost",
        "output_cost",
    ]:
        assert key in p, f"Missing field: {key}"
    # Billable-token sort is descending.
    billable = [pp["input"] + pp["output"] for pp in data["projects"]]
    assert billable == sorted(billable, reverse=True)
    # cache_hit_rate is a decimal or null.
    assert p["cache_hit_rate"] is None or 0.0 <= p["cache_hit_rate"] <= 1.0
    # Costs are non-negative floats.
    assert isinstance(p["input_cost"], (int, float)) and p["input_cost"] >= 0
    assert isinstance(p["output_cost"], (int, float)) and p["output_cost"] >= 0

    # Oracle cross-check: per-project token sums match raw snapshot totals.
    sessions = engine_sessions(app.state.usage)
    expected_input = sum(t.usage.input_tokens for s in sessions for t in s.turns if not t.is_interrupted)
    expected_output = sum(t.usage.output_tokens for s in sessions for t in s.turns if not t.is_interrupted)
    assert sum(p["input"] for p in data["projects"]) == expected_input
    assert sum(p["output"] for p in data["projects"]) == expected_output

    # Cost oracle: per-project input_cost + output_cost sums match
    # cost_for_turn() applied to each non-interrupted turn.
    from tokenol.metrics.cost import cost_for_turn

    expected_input_cost = sum(cost_for_turn(t.model, t.usage).input_usd for s in sessions for t in s.turns if not t.is_interrupted)
    expected_output_cost = sum(cost_for_turn(t.model, t.usage).output_usd for s in sessions for t in s.turns if not t.is_interrupted)
    assert abs(sum(p["input_cost"] for p in data["projects"]) - expected_input_cost) < 1e-9
    assert abs(sum(p["output_cost"] for p in data["projects"]) - expected_output_cost) < 1e-9

    # A child groups under its parent until the parent is forgotten. A forget drops the session
    # and re-reads the index (streaming.py); the next request, with no snapshot build in between,
    # must group the survivors afresh.
    cwds = [p["cwd"] for p in data["projects"]]
    assert "/home/u/proj" in cwds and "/home/u/proj/sub" not in cwds
    app.state.usage.engine.forget(session_ids=["sess-parent"])
    app.state.usage.index.replace_all(app.state.usage.engine.session_infos())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        after_forget = await client.get("/api/breakdown/by-project?range=all")
    cwds = [p["cwd"] for p in after_forget.json()["projects"]]
    assert "/home/u/proj/sub" in cwds and "/home/u/proj" not in cwds


@pytest.mark.asyncio
async def test_breakdown_by_project_rejects_unknown_range(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/by-project?range=14d")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_breakdown_by_model_returns_model_array(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/by-model?range=all")

        assert resp.status_code == 200
        data = resp.json()
        assert data["range"] == "all"
        assert "models" in data
        assert len(data["models"]) >= 1
        m = data["models"][0]
        for key in ["model", "input", "output", "share", "cost_usd", "cost_share"]:
            assert key in m, f"Missing field: {key}"
        # Shares sum to ~1 (floating point tolerance).
        total = sum(mm["share"] for mm in data["models"])
        assert abs(total - 1.0) < 1e-6
        # Cost shares sum to ~1 too, when any model has cost; else they are all 0.
        cost_total = sum(mm["cost_usd"] for mm in data["models"])
        cost_share_total = sum(mm["cost_share"] for mm in data["models"])
        if cost_total > 0:
            assert abs(cost_share_total - 1.0) < 1e-6
        else:
            assert cost_share_total == 0
        # Sort desc by billable tokens.
        billable = [mm["input"] + mm["output"] for mm in data["models"]]
        assert billable == sorted(billable, reverse=True)

        # Oracle cross-check: sums of per-model input/output match raw totals.
        turns = engine_turns(app.state.usage)
        expected_input = sum(t.usage.input_tokens for t in turns if not t.is_interrupted)
        expected_output = sum(t.usage.output_tokens for t in turns if not t.is_interrupted)
        assert sum(mm["input"] for mm in data["models"]) == expected_input
        assert sum(mm["output"] for mm in data["models"]) == expected_output

        # Cost oracle: per-model cost_usd sum matches cost_for_turn() applied
        # to each non-interrupted turn.
        from tokenol.metrics.cost import cost_for_turn

        expected_cost = sum(cost_for_turn(t.model, t.usage).total_usd for t in turns if not t.is_interrupted)
        assert abs(cost_total - expected_cost) < 1e-9


@pytest.mark.asyncio
async def test_breakdown_by_model_rejects_unknown_range(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/by-model?range=14d")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_breakdown_tools_returns_ranked_list(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-multi.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "multi.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/tools?range=all")

    assert resp.status_code == 200
    data = resp.json()
    assert data["range"] == "all"
    assert "tools" in data

    rows = data["tools"]
    # Last row is the unattributed sentinel; preceding rows are real tools.
    assert rows[-1]["name"] == "__unattributed__"
    tool_rows = rows[:-1]
    # multi.jsonl tool aggregate cost_usd: Edit > Read > Bash > Grep
    names = [row["name"] for row in tool_rows]
    assert names == ["Edit", "Read", "Bash", "Grep"]
    # Invocation counts come through on `count`
    counts_by_name = {row["name"]: row["count"] for row in tool_rows}
    assert counts_by_name == {"Read": 4, "Edit": 3, "Bash": 1, "Grep": 1}
    # Costs are positive and sorted desc
    costs = [row["cost_usd"] for row in tool_rows]
    assert costs == sorted(costs, reverse=True)
    assert all(c > 0 for c in costs)


@pytest.mark.asyncio
async def test_breakdown_tools_rejects_unknown_range(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/tools?range=14d")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_breakdown_tools_excludes_interrupted(tmp_path: Path) -> None:
    """Interrupted turns (no usage) must not contribute to tool counts —
    matches the by-project / by-model exclusion convention."""
    dst = tmp_path / "projects" / "sess-int.jsonl"
    dst.parent.mkdir(parents=True)
    # One interrupted assistant turn (no usage field) with a tool_use block.
    dst.write_text(
        '{"type":"assistant","timestamp":"2026-04-14T10:00:00Z","sessionId":"s1","requestId":"r1","uuid":"e1","isSidechain":false,"model":"claude-opus-4-7",'
        '"message":{"id":"m1","role":"assistant","content":[{"type":"tool_use","name":"Read","input":{}}]}}\n'
    )

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/tools?range=all")

    assert resp.status_code == 200
    rows = resp.json()["tools"]
    # Only the __unattributed__ sentinel; no real tools attributed from an interrupted turn.
    assert rows == [{"name": "__unattributed__", "cost_usd": 0.0}]


@pytest.mark.asyncio
async def test_tool_page_returns_html(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/tool/Read")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.asyncio
async def test_api_tool_detail_returns_payload(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-multi.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "multi.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/tool/Read")

    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "Read"
    assert data["total_invocations"] == 4
    by_project = {p["project_label"]: p for p in data["by_project"]}
    assert by_project["projA"]["invocations"] == 3
    assert by_project["projB"]["invocations"] == 1
    # Sorted desc by cost_usd
    costs = [p["cost_usd"] for p in data["by_project"]]
    assert costs == sorted(costs, reverse=True)


@pytest.mark.asyncio
async def test_api_tool_detail_404_on_unknown(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/tool/NoSuchTool")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_api_hourly_reflects_broadcaster_freshness(tmp_path: Path) -> None:
    """Regression: /api/hourly must track the broadcaster, not stale app.state.snapshot_result.

    The same tick must also reach the per-session pieces: the day page's session rows come from
    the rollup cache (warm after the first request), which the tick has to invalidate.
    """
    import asyncio
    from datetime import datetime, timezone

    from httpx import ASGITransport, AsyncClient

    today = datetime.now(tz=timezone.utc).date()
    target_date = today.isoformat()

    def _turn_line(uuid: str, hour: int, minute: int) -> bytes:
        ts = f"{target_date}T{hour:02d}:{minute:02d}:00Z"
        return (
            b'{"type":"assistant","timestamp":"' + ts.encode() + b'",'
            b'"sessionId":"sess-001","requestId":"req-' + uuid.encode() + b'",'
            b'"uuid":"' + uuid.encode() + b'","isSidechain":false,'
            b'"model":"claude-opus-4-7",'
            b'"message":{"id":"msg-' + uuid.encode() + b'","role":"assistant",'
            b'"stop_reason":"end_turn",'
            b'"usage":{"input_tokens":10,"output_tokens":20,'
            b'"cache_read_input_tokens":0,"cache_creation_input_tokens":0}}}\n'
        )

    sess_path = tmp_path / "projects" / "sess-001.jsonl"
    sess_path.parent.mkdir(parents=True)
    sess_path.write_bytes(_turn_line("evt-001", 10, 0) + _turn_line("evt-002", 10, 5))

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        bc = app.state.broadcaster
        # Force the producer to rebuild on every mtime change with no heartbeat delay.
        bc._get_tick_seconds = lambda: 0
        bc._heartbeat_s = 0.0

        agen = bc.subscribe("today").__aiter__()
        try:
            await asyncio.wait_for(agen.__anext__(), timeout=5.0)

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.get(f"/api/hourly/{target_date}?metric=cost_per_kw")
                turns_before = sum(p["turns"] for s in resp.json()["series"] for p in s["points"])
                assert turns_before == 2, f"fixture has 2 assistant turns, /api/hourly saw {turns_before}"
                day_before = (await client.get(f"/api/day/{target_date}")).json()
                assert [r["turns"] for r in day_before["top_sessions"]] == [2]

            sess_path.write_bytes(sess_path.read_bytes() + _turn_line("evt-003", 10, 30))

            # Poll /api/snapshot as the sync barrier — it exercises the same fast-path
            # the fix targets, without reaching into broadcaster internals.
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                snapshot_turns = 0
                for _ in range(200):
                    resp = await client.get("/api/snapshot?period=today")
                    snapshot_turns = sum(s["turns"] for s in resp.json()["hourly_today"]["series"])
                    if snapshot_turns >= 3:
                        break
                    await asyncio.sleep(0.02)
                assert snapshot_turns == 3, f"broadcaster did not pick up appended turn within 4 s (snapshot still reports {snapshot_turns} turns)"

                resp = await client.get(f"/api/hourly/{target_date}?metric=cost_per_kw")
                turns_after = sum(p["turns"] for s in resp.json()["series"] for p in s["points"])
                assert turns_after == 3, f"/api/hourly returned stale turns ({turns_after}); expected 3 after appending one turn"
                day_after = (await client.get(f"/api/day/{target_date}")).json()
                assert [r["turns"] for r in day_after["top_sessions"]] == [3], "day page kept a stale session rollup"
                assert day_after["total_cost"] > day_before["total_cost"]
                assert (await client.get("/api/session/sess-001")).json()["totals"]["turns"] == 3
        finally:
            await agen.aclose()


def test_session_dataclass_has_archived_field() -> None:
    from tokenol.model.events import Session

    s = Session(session_id="x", source_file="", is_sidechain=False)
    assert s.archived is False


def test_daily_range_all_uses_warm_tier(tmp_path, monkeypatch) -> None:
    """range=all surfaces rows from the warm tier when older than the hot window."""
    from collections import Counter
    from datetime import datetime, timezone

    from tokenol.enums import AssumptionTag
    from tokenol.model.events import Session, Turn, Usage

    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path))
    monkeypatch.setenv("TOKENOL_HISTORY_PATH", str(tmp_path / "h.duckdb"))
    # Pin JSONL discovery to an empty tmp dir so the test doesn't pick up the
    # developer's real ~/.claude* corpus during the build sweep.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    from fastapi.testclient import TestClient

    from tokenol.persistence.store import HistoryStore
    from tokenol.serve.app import ServerConfig, create_app

    # Insert one turn well outside any reasonable hot window. The engine reads the store
    # file at start-up, so the file is seeded (and released) before create_app opens it.
    old_ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store = HistoryStore(tmp_path / "h.duckdb")
    store.flush(
        [
            Turn(
                dedup_key="old",
                timestamp=old_ts,
                session_id="s1",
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
        ],
        [Session(session_id="s1", source_file="", is_sidechain=False, cwd="/proj/old")],
    )
    store.close()

    app = create_app(ServerConfig(persist=True))
    with TestClient(app) as client:
        resp = client.get("/api/daily?range=all")
    assert resp.status_code == 200
    payload = resp.json()
    # earliest_available is a stable top-level field reflecting the oldest considered turn.
    # Without warm-tier merge, it would be today (no live JSONL → no in-memory turns).
    assert payload["earliest_available"] <= "2026-01-01"


def test_create_app_attaches_store_and_writes_pidfile(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path))
    monkeypatch.setenv("TOKENOL_HISTORY_PATH", str(tmp_path / "h.duckdb"))

    from tokenol.serve.app import ServerConfig, create_app

    app = create_app(ServerConfig(persist=True))
    # Store attached
    assert app.state.history_store is not None
    # Flush queue attached (object exists; lifespan starts the task)
    assert app.state.flush_queue is not None


def test_lifespan_starts_and_stops_flusher(tmp_path, monkeypatch) -> None:
    """The lifespan startup writes the pidfile; shutdown clears it."""
    import asyncio

    monkeypatch.setenv("TOKENOL_HISTORY_DIR", str(tmp_path))
    monkeypatch.setenv("TOKENOL_HISTORY_PATH", str(tmp_path / "h.duckdb"))

    from tokenol.persistence.forget_handoff import pidfile_path
    from tokenol.serve.app import ServerConfig, create_app

    app = create_app(ServerConfig(persist=True))

    async def go():
        async with app.router.lifespan_context(app):
            assert pidfile_path().exists()
        # Outside the context: pidfile cleared.
        assert not pidfile_path().exists()

    asyncio.run(go())


@pytest.mark.asyncio
async def test_breakdown_tools_includes_cost_and_unattributed(tmp_path: Path) -> None:
    """Tool Mix endpoint surfaces cost_usd per tool plus a sentinel
    __unattributed__ row so the frontend can render the dim reconciliation row."""
    dst = tmp_path / "projects" / "sess-pt.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "per_tool_basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/tools?range=all")

    assert resp.status_code == 200
    data = resp.json()
    assert data["range"] == "all"
    assert "tools" in data
    rows = data["tools"]
    for row in rows:
        assert "cost_usd" in row
        assert "name" in row
    sentinels = [r for r in rows if r["name"] == "__unattributed__"]
    assert len(sentinels) == 1
    assert sentinels[0]["cost_usd"] >= 0


@pytest.mark.asyncio
async def test_tool_detail_includes_scorecards_and_breakdowns(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-pt.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "per_tool_basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/tool/Read")

    assert resp.status_code == 200
    data = resp.json()
    sc = data["scorecards"]
    assert sc["cost_usd"] > 0
    assert sc["invocations"] >= 1
    assert "output_tokens" in sc
    top = sc["top_project"]
    assert "name" in top and "cost_usd" in top and "share" in top
    daily = data["daily_cost"]
    assert len(daily) == 30
    assert all("date" in d and "cost_usd" in d for d in daily)
    bp = data["by_project"]
    assert len(bp) >= 1
    assert all({"cwd_b64", "project_label", "cost_usd", "invocations", "last_active"} <= set(p) for p in bp)
    bm = data["by_model"]
    assert len(bm) >= 1
    assert all({"name", "cost_usd", "invocations"} <= set(m) for m in bm)


@pytest.mark.asyncio
async def test_project_detail_includes_by_tool(tmp_path: Path) -> None:
    import base64

    dst = tmp_path / "projects" / "sess-pt.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "per_tool_basic.jsonl").read_bytes())

    cwd_b64 = base64.urlsafe_b64encode(b"/home/u/per-tool-fixture").decode().rstrip("=")

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # range=all so the fixture's absolute 2026-05-15 timestamps stay
            # in scope regardless of when the suite runs (default is 14d).
            resp = await client.get(f"/api/project/{cwd_b64}?range=all")

    assert resp.status_code == 200
    data = resp.json()
    bt = data["by_tool"]
    assert len(bt) >= 1
    assert all({"name", "cost_usd", "invocations", "last_active"} <= set(r) for r in bt)
    assert bt == sorted(bt, key=lambda r: -r["cost_usd"])


@pytest.mark.asyncio
async def test_model_detail_includes_by_tool(tmp_path: Path) -> None:
    dst = tmp_path / "projects" / "sess-pt.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "per_tool_basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/model/claude-opus-4-7")

    assert resp.status_code == 200
    data = resp.json()
    bt = data["by_tool"]
    assert len(bt) >= 1
    assert all({"name", "cost_usd", "invocations"} <= set(r) for r in bt)
    assert bt == sorted(bt, key=lambda r: -r["cost_usd"])


@pytest.mark.asyncio
async def test_breakdown_tools_mode_excl_cache_read(tmp_path: Path) -> None:
    """GET /api/breakdown/tools?mode=excl_cache_read returns 200, echoes mode,
    and produces a total (sum of tools + unattributed) matching the summary."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/tools?range=all&mode=excl_cache_read")
            summary = await client.get("/api/breakdown/summary?range=all")

    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "excl_cache_read"
    total_attributed = sum(t["cost_usd"] for t in body["tools"])
    assert total_attributed == pytest.approx(summary.json()["cost_usd"], rel=1e-6)


@pytest.mark.asyncio
async def test_breakdown_tools_default_mode_is_prorata(tmp_path: Path) -> None:
    """No mode param == mode=prorata; both produce equal cost_usd per tool
    and echo 'prorata' in the response envelope."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            no_mode = await client.get("/api/breakdown/tools?range=all")
            with_mode = await client.get("/api/breakdown/tools?range=all&mode=prorata")

    a, b = no_mode.json(), with_mode.json()
    assert a["mode"] == "prorata" and b["mode"] == "prorata"
    assert [t["name"] for t in a["tools"]] == [t["name"] for t in b["tools"]]
    for ta, tb in zip(a["tools"], b["tools"], strict=True):
        assert ta["cost_usd"] == tb["cost_usd"]


@pytest.mark.asyncio
async def test_breakdown_tools_invalid_mode_falls_back_to_prorata(tmp_path: Path) -> None:
    """Unknown mode value silently falls back to 'prorata' (intentional divergence
    from `range`, which 400s on bad values — keeps older servers forward-compatible
    with future mode tokens stored in client localStorage). Response echoes the
    effective mode."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/tools?range=all&mode=bogus")

    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "prorata"


@pytest.mark.asyncio
async def test_breakdown_tools_empty_window(tmp_path: Path) -> None:
    """A range covering no turns returns an empty tools list (or just an
    __unattributed__ row with cost 0); both modes handle it without errors."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_pro = await client.get("/api/breakdown/tools?range=7d")
            r_exc = await client.get("/api/breakdown/tools?range=7d&mode=excl_cache_read")

    assert r_pro.status_code == 200 and r_exc.status_code == 200
    for body in (r_pro.json(), r_exc.json()):
        non_unattr = [t for t in body["tools"] if t["name"] != "__unattributed__"]
        assert non_unattr == []
        unattr = [t for t in body["tools"] if t["name"] == "__unattributed__"]
        assert unattr == [] or unattr[0]["cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_api_breakdown_skills(tmp_path: Path) -> None:
    """GET /api/breakdown/skills returns 200 + skills list envelope."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/skills?range=all")

    assert resp.status_code == 200
    body = resp.json()
    assert body["range"] == "all"
    assert isinstance(body["skills"], list)


@pytest.mark.asyncio
async def test_api_skill_detail_404_for_unknown(tmp_path: Path) -> None:
    """GET /api/skill/<unknown> returns 404."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/skill/definitely-not-a-skill")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_skill_page_serves_html(tmp_path: Path) -> None:
    """GET /skill/<name> serves an HTML page."""
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/skill/tiered-review")

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.asyncio
async def test_skills_is_a_breakdown_panel_not_a_tab(tmp_path: Path) -> None:
    """Skills is a peer entity-mix panel on the Breakdown page, not a tab/route.

    The `/skills` landing route is gone (404), and no "Skills" nav tab is
    rendered on Overview or Breakdown — but the Skill Mix panel still ships on
    the Breakdown page and the `/skill/<name>` detail page still serves HTML.
    """
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            skills_route = await client.get("/skills")
            overview = await client.get("/")
            breakdown = await client.get("/breakdown")
            detail = await client.get("/skill/tiered-review")

    # The dedicated landing route never shipped — it now 404s.
    assert skills_route.status_code == 404
    # No "Skills" nav tab on either page.
    assert ">Skills</a>" not in overview.text
    assert ">Skills</a>" not in breakdown.text
    assert 'href="/skills"' not in overview.text
    assert 'href="/skills"' not in breakdown.text
    # The Skill Mix panel still lives on the Breakdown page.
    assert "bp-skills-bars" in breakdown.text
    # Click-through to a per-skill detail page is unchanged.
    assert detail.status_code == 200
    assert "text/html" in detail.headers["content-type"]


@pytest.mark.asyncio
async def test_api_breakdown_skills_populated_end_to_end(tmp_path: Path) -> None:
    """The served snapshot path carries skill attribution end-to-end (regression
    guard for the _build_turns_and_sessions wiring)."""
    dst = tmp_path / "projects" / "sk.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "skills.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            skills_resp = await client.get("/api/breakdown/skills?range=all")
            detail_resp = await client.get("/api/skill/simplify")
            model_resp = await client.get("/api/model/claude-opus-4-8")

    skills = {s["name"] for s in skills_resp.json()["skills"]}
    assert {"tiered-review", "simplify"} <= skills
    detail = detail_resp.json()
    assert detail["name"] == "simplify"
    assert "inline_usd" in detail["split"] and "subagent_usd" in detail["split"]
    assert "by_skill" in model_resp.json()  # cross-link key present


@pytest.mark.asyncio
async def test_api_breakdown_by_model_carries_price_status(tmp_path: Path) -> None:
    """Each model row reports how confident we are in its price."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/by-model?range=all")

    assert resp.status_code == 200
    models = resp.json()["models"]
    assert models  # fixture has model usage
    for m in models:
        assert m["price_status"] in {"known", "estimated", "unpriced"}


@pytest.mark.asyncio
async def test_api_breakdown_skills_reports_invoked_no_cost(tmp_path: Path) -> None:
    """The skills envelope reports skills that ran with no separate cost."""
    dst = tmp_path / "projects" / "sk.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "skills.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/skills?range=all")

    body = resp.json()
    assert "invoked_no_cost" in body
    assert set(body["invoked_no_cost"]) == {"skills", "uses"}
    assert isinstance(body["invoked_no_cost"]["skills"], int)
    assert isinstance(body["invoked_no_cost"]["uses"], int)
    # Grand total over the same window, for the "% of total spend" subheading.
    assert "total_cost" in body
    assert isinstance(body["total_cost"], (int, float))
    assert body["total_cost"] >= sum(s["cost_usd"] for s in body["skills"] if s["name"] != "other")
    # Billable-token totals for the Tokens-view "% of all tokens" subheading.
    assert "total_billable_tokens" in body and "skill_billable_tokens" in body
    assert body["total_billable_tokens"] >= body["skill_billable_tokens"] >= 0


@pytest.mark.asyncio
async def test_api_breakdown_tools_carries_billable_token_totals(tmp_path: Path) -> None:
    """The tools envelope reports billable-token totals for the token share."""
    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())

    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/tools?range=all")

    body = resp.json()
    assert "total_billable_tokens" in body and "nontool_billable_tokens" in body
    # Non-tool tokens are a subset of the billable total.
    assert body["total_billable_tokens"] >= body["nontool_billable_tokens"] >= 0


@pytest.mark.asyncio
async def test_api_breakdown_skills_bad_range_400(tmp_path: Path) -> None:
    from httpx import ASGITransport, AsyncClient

    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/breakdown/skills?range=bogus")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_a_page_opened_during_the_first_read_gets_the_whole_answer(tmp_path: Path, monkeypatch) -> None:
    """The dashboard's stream starts the first read; a chart asked for meanwhile must wait for it."""
    import threading

    from httpx import ASGITransport, AsyncClient

    import tokenol.serve.state as state_mod

    dst = tmp_path / "projects" / "sess-001.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes((FIXTURES_DIR / "basic.jsonl").read_bytes())
    reading, real = threading.Event(), state_mod.parse_file

    def slow(path):
        reading.set()
        time.sleep(0.5)
        return real(path)

    monkeypatch.setattr(state_mod, "parse_file", slow)
    with _mock_dirs(tmp_path):
        app = create_app(ServerConfig(), prefs_path=tmp_path / "prefs.json")
        stream = threading.Thread(target=state_mod.build_snapshot_full, args=(app.state.parse_cache,))
        stream.start()
        assert reading.wait(5)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            summary = (await client.get("/api/breakdown/summary?range=all")).json()
        stream.join()
    assert summary["turns"] == 2
