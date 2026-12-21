"""Parser unit tests."""

import json
from collections import Counter
from pathlib import Path

from tokenol.enums import AssumptionTag
from tokenol.ingest.builder import build_sessions, build_turns
from tokenol.ingest.parser import iter_assistant_events, parse_file

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_basic():
    events = list(parse_file(FIXTURES / "basic.jsonl"))
    assert len(events) == 2
    assert all(e.event_type == "assistant" for e in events)
    assert events[0].model == "claude-opus-4-7"
    assert events[0].usage is not None
    assert events[0].usage.input_tokens == 1000
    assert events[0].usage.output_tokens == 200


def test_parse_captures_cwd_from_any_event_type(tmp_path):
    """Session label should come from the earliest cwd seen — even if it's on a
    user/assistant event — because Claude Code can silently change cwd mid-session
    (e.g. when a task implicitly scopes to a subdir). First-recorded cwd is
    the launch dir, which matches the user's mental model."""
    p = tmp_path / "cwd_drift.jsonl"
    p.write_text(
        '{"type":"user","timestamp":"2026-04-14T10:00:00Z","sessionId":"s1","cwd":"/repo","message":{"role":"user","content":"hi"}}\n'
        '{"type":"system","timestamp":"2026-04-14T10:05:00Z","sessionId":"s1","cwd":"/repo/sub","subtype":"bg"}\n'
    )
    events = list(parse_file(p))
    assert events[0].cwd == "/repo"
    assert events[1].cwd == "/repo/sub"


def test_half_an_emoji_is_read_as_a_replacement_character(tmp_path):
    """Text cut inside an emoji leaves half a surrogate pair, which nothing downstream can encode."""
    p = tmp_path / "cut.jsonl"
    p.write_text(
        r'{"type":"user","timestamp":"2026-04-14T10:00:00Z","sessionId":"s1","cwd":"/\ud83d\ude00/\ud83d/\uDE00x/\\ud83d\ude00"}' "\n"
    )
    (event,) = parse_file(p)
    assert event.cwd == "/\U0001f600/\ufffd/\ufffdx/\\ud83d\ufffd"  # the last is a backslash, then half a pair


def test_parse_interrupted():
    events = list(parse_file(FIXTURES / "interrupted.jsonl"))
    assert len(events) == 1
    assert events[0].usage is None
    assert events[0].stop_reason is None


def test_parse_usage_extracts_1h_cache_breakdown(tmp_path):
    """Real Claude Code logs nest a cache_creation.ephemeral_1h_input_tokens /
    ephemeral_5m_input_tokens breakdown alongside the flat
    cache_creation_input_tokens total. Only the 1h share needs to be pulled
    out — cost.py prices it at the 1-hour rate instead of the 5-minute one."""
    p = tmp_path / "hour_cache.jsonl"
    p.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s1",
                "requestId": "req-1",
                "uuid": "evt-1",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "msg-1",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 6,
                        "output_tokens": 6,
                        "cache_read_input_tokens": 16153,
                        "cache_creation_input_tokens": 17618,
                        "cache_creation": {
                            "ephemeral_1h_input_tokens": 17618,
                            "ephemeral_5m_input_tokens": 0,
                        },
                    },
                },
            }
        )
        + "\n"
    )
    events = list(parse_file(p))
    assert len(events) == 1
    usage = events[0].usage
    assert usage.cache_creation_input_tokens == 17618
    assert usage.cache_creation_1h_input_tokens == 17618


def test_parse_usage_mixed_cache_tiers(tmp_path):
    p = tmp_path / "mixed_cache.jsonl"
    p.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s1",
                "requestId": "req-1",
                "uuid": "evt-1",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "msg-1",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 6,
                        "output_tokens": 6,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 1000,
                        "cache_creation": {
                            "ephemeral_1h_input_tokens": 300,
                            "ephemeral_5m_input_tokens": 700,
                        },
                    },
                },
            }
        )
        + "\n"
    )
    usage = list(parse_file(p))[0].usage
    assert usage.cache_creation_input_tokens == 1000
    assert usage.cache_creation_1h_input_tokens == 300


def test_parse_usage_missing_cache_breakdown_defaults_to_zero_1h():
    """Older logs (predating 1-hour caching) carry no nested cache_creation
    breakdown. These must parse as entirely 5-minute tier, matching how they
    were actually billed — not silently treated as 1-hour."""
    events = list(parse_file(FIXTURES / "basic.jsonl"))
    assert events[0].usage.cache_creation_input_tokens == 100
    assert events[0].usage.cache_creation_1h_input_tokens == 0


def test_parse_sidechain():
    events = list(parse_file(FIXTURES / "sidechain.jsonl"))
    assert len(events) == 1
    assert events[0].is_sidechain is True


def test_dedup_removes_duplicate():
    """Two events with same message.id + requestId should yield only one."""
    deduplicated = list(iter_assistant_events([FIXTURES / "dedup.jsonl"]))
    assert len(deduplicated) == 1


def test_dedup_passthrough_on_missing_ids():
    """Events missing message.id or requestId pass through without dedup."""
    results = list(iter_assistant_events([FIXTURES / "missing_ids.jsonl"]))
    assert len(results) == 1
    ev, tags = results[0]
    assert AssumptionTag.DEDUP_PASSTHROUGH in tags


def test_interrupted_turn_tag():
    """Interrupted turns get INTERRUPTED_TURN_SKIPPED tag."""
    results = list(iter_assistant_events([FIXTURES / "interrupted.jsonl"]))
    assert len(results) == 1
    ev, tags = results[0]
    assert AssumptionTag.INTERRUPTED_TURN_SKIPPED in tags


def test_parse_normalizes_windows_cwd(tmp_path):
    """Windows drive-letter and UNC paths are normalized to POSIX separators at ingestion."""
    p = tmp_path / "sess.jsonl"
    lines = [
        # Drive-letter path with backslashes
        json.dumps(
            {
                "type": "system",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s1",
                "uuid": "u1",
                "isSidechain": False,
                "cwd": r"C:\Users\alice\dev\proj",
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s1",
                "requestId": "r1",
                "uuid": "e1",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                },
            }
        ),
        # UNC path
        json.dumps(
            {
                "type": "system",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s2",
                "uuid": "u2",
                "isSidechain": False,
                "cwd": r"\\fileserver\share\work",
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s2",
                "requestId": "r2",
                "uuid": "e2",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "m2",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                },
            }
        ),
        # POSIX path — untouched
        json.dumps(
            {
                "type": "system",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s3",
                "uuid": "u3",
                "isSidechain": False,
                "cwd": "/home/alice/dev/proj",
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s3",
                "requestId": "r3",
                "uuid": "e3",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "m3",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                },
            }
        ),
    ]
    p.write_text("\n".join(lines) + "\n")

    events = list(parse_file(p))
    by_sid = {e.session_id: e for e in events if e.cwd}
    assert by_sid["s1"].cwd == "C:/Users/alice/dev/proj"
    assert by_sid["s2"].cwd == "//fileserver/share/work"
    assert by_sid["s3"].cwd == "/home/alice/dev/proj"


def test_parse_captures_tool_names_single_use(tmp_path):
    p = tmp_path / "tools.jsonl"
    p.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s1",
                "requestId": "r1",
                "uuid": "e1",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    "content": [
                        {"type": "text", "text": "ok"},
                        {"type": "tool_use", "name": "Read", "input": {}},
                    ],
                },
            }
        )
        + "\n"
    )

    events = list(parse_file(p))
    assert events[0].tool_names == Counter({"Read": 1})
    assert events[0].tool_use_count == 1


def test_parse_captures_tool_names_multiple_per_turn(tmp_path):
    p = tmp_path / "tools_multi.jsonl"
    p.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s1",
                "requestId": "r1",
                "uuid": "e1",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    "content": [
                        {"type": "tool_use", "name": "Read", "input": {}},
                        {"type": "tool_use", "name": "Read", "input": {}},
                        {"type": "tool_use", "name": "Edit", "input": {}},
                        {"type": "text", "text": "done"},
                    ],
                },
            }
        )
        + "\n"
    )

    events = list(parse_file(p))
    assert events[0].tool_names == Counter({"Read": 2, "Edit": 1})
    assert events[0].tool_use_count == 3


def test_parse_skips_unnamed_tool_block(tmp_path):
    """`tool_use` blocks without a `name` field are junk — skip them but don't crash."""
    p = tmp_path / "tools_unnamed.jsonl"
    p.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s1",
                "requestId": "r1",
                "uuid": "e1",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    "content": [
                        {"type": "tool_use", "input": {}},  # no "name" key
                        {"type": "tool_use", "name": "", "input": {}},  # empty name
                        {"type": "tool_use", "name": "Bash", "input": {}},
                    ],
                },
            }
        )
        + "\n"
    )

    events = list(parse_file(p))
    assert events[0].tool_names == Counter({"Bash": 1})
    # tool_use_count still counts all tool_use blocks, per existing semantics.
    assert events[0].tool_use_count == 3


def test_parse_zero_tools(tmp_path):
    """A text-only assistant turn yields an empty Counter, not None."""
    events = list(parse_file(FIXTURES / "basic.jsonl"))
    assert events[0].tool_names == Counter()
    assert events[0].tool_use_count == 0


def test_builder_propagates_tool_names(tmp_path):
    """tool_names on RawEvent must survive through build_turns to Turn."""
    p = tmp_path / "sess.jsonl"
    p.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-04-14T10:00:00Z",
                "sessionId": "s1",
                "requestId": "r1",
                "uuid": "e1",
                "isSidechain": False,
                "model": "claude-opus-4-7",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    "content": [
                        {"type": "tool_use", "name": "Grep", "input": {}},
                        {"type": "tool_use", "name": "Grep", "input": {}},
                    ],
                },
            }
        )
        + "\n"
    )

    turns = build_turns([p])
    assert len(turns) == 1
    assert turns[0].tool_names == Counter({"Grep": 2})
    assert turns[0].tool_use_count == 2


def test_multi_fixture_shape():
    """Sanity-check the multi.jsonl fixture's expected totals."""
    p = FIXTURES / "multi.jsonl"
    turns = build_turns([p])
    sessions = build_sessions(turns, paths=[p])

    assert len(sessions) == 3
    assert {s.cwd for s in sessions} == {"/home/u/projA", "/home/u/projB"}
    assert {t.model for t in turns} == {"claude-opus-4-7", "claude-sonnet-4-6"}

    total_tools: Counter[str] = Counter()
    for t in turns:
        total_tools.update(t.tool_names)
    assert total_tools == Counter({"Read": 4, "Edit": 3, "Bash": 1, "Grep": 1})
