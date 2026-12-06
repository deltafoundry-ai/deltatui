"""Tests for the read-only data layer (delta_tui.data)."""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import delta_tui
from delta_tui import data
from delta_tui.data import (
    STALE_AFTER_S,
    MilestoneRollup,
    MilestoneWindow,
    build_rollup,
    load_rollup,
    milestone_windows,
    prompt_phase,
    read_jsonl,
    resolve_event_sources,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
P1 = "Intro.\n\nThis invocation is Phase 1 (Implement) of the protocol."
P2 = "Intro.\n\nThis invocation is Phase 2 (Finalize) of the protocol."
P3 = "This invocation is Phase 3 (Extra)."


def ts(sec: float) -> str:
    return (T0 + timedelta(seconds=sec)).isoformat().replace("+00:00", "Z")


def at(sec: float) -> datetime:
    return T0 + timedelta(seconds=sec)


def start(idx: int, sec: float) -> dict:
    return {"event_type": "MILESTONE_START", "milestone_index": idx, "timestamp": ts(sec)}


def end(idx: int, sec: float, dur=None, status="complete") -> dict:
    rec = {
        "event_type": "MILESTONE_END",
        "milestone_index": idx,
        "status": status,
        "timestamp": ts(sec),
    }
    if dur is not None:
        rec["duration_seconds"] = dur
    return rec


def tool_use(sec, sid="a", tid="t1", name="Read", cmd=None, **extra) -> dict:
    rec = {"type": "tool_use", "tool_name": name, "timestamp": ts(sec), "session_id": sid}
    if tid is not None:
        rec["tool_use_id"] = tid
    if cmd is not None:
        rec["tool_input"] = {"command": cmd}
    rec.update(extra)
    return rec


def result(sec, sid="a", tid="t1", **extra) -> dict:
    rec = {"type": "tool_result", "timestamp": ts(sec), "session_id": sid, "tool_use_id": tid}
    rec.update(extra)
    return rec


def prompt(sec, sid="a", text=P1, **extra) -> dict:
    rec = {"type": "user_prompt_submit", "timestamp": ts(sec), "prompt": text}
    if sid is not None:
        rec["session_id"] = sid
    rec.update(extra)
    return rec


def stop(sec, sid="a") -> dict:
    return {"type": "stop", "timestamp": ts(sec), "session_id": sid}


def write_lines(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def open_row(cli, now=None, lifecycle=None):
    rows = build_rollup(lifecycle or [start(1, 0)], cli, now)
    assert len(rows) == 1
    return rows[0]


def closed_row(cli, dur=1000.0, endsec=1000):
    rows = build_rollup([start(1, 0), end(1, endsec, dur)], cli)
    assert len(rows) == 1
    return rows[0]


# ---------------------------------------------------------------- exports


def test_exports_and_dataclass_fields():
    for name in (
        "MilestoneWindow", "MilestoneRollup", "read_jsonl", "resolve_event_sources",
        "milestone_windows", "prompt_phase", "build_rollup", "load_rollup",
    ):
        assert name in delta_tui.__all__
        assert hasattr(delta_tui, name)
    assert list(MilestoneWindow.__dataclass_fields__) == [
        "index", "start", "end", "status", "duration_s",
    ]
    assert list(MilestoneRollup.__dataclass_fields__) == [
        "index", "status", "duration_s", "tool_calls", "errors", "phases", "phase1_s",
        "phase2_s", "p1_llm_s", "p1_test_s", "p2_llm_s", "p2_test_s", "other_s", "activity",
    ]
    assert data.STALE_AFTER_S == 600.0
    assert data.NOTICE_PREFIX == "<task-notification>"
    with pytest.raises(Exception):
        MilestoneWindow(1, T0, None, "", None).index = 2  # frozen


# ---------------------------------------------------------------- windows


def test_53_pairing_open_and_interrupted():
    lifecycle = [start(1, 0), start(2, 30), end(2, 90, 60)]
    wins = milestone_windows(lifecycle)
    assert [w.index for w in wins] == [1, 2]
    assert wins[0].status == "interrupted" and wins[0].end == at(30)
    assert wins[0].duration_s is None
    assert wins[1].status == "complete" and wins[1].duration_s == 60.0
    cli = [tool_use(10, tid="x"), tool_use(40, tid="y")]
    rows = build_rollup(lifecycle, cli)
    assert [r.tool_calls for r in rows] == [1, 1]


def test_53_resumed_same_index():
    lifecycle = [start(1, 0), start(1, 30), end(1, 90, 60)]
    rows = build_rollup(lifecycle, [tool_use(10, tid="x"), tool_use(40, tid="y")])
    assert [r.tool_calls for r in rows] == [1, 1]
    assert [r.status for r in rows] == ["interrupted", "complete"]


def test_53_open_window_last():
    wins = milestone_windows([start(1, 0), end(1, 10, 10), start(2, 20)])
    assert wins[1].end is None and wins[1].status == "" and wins[1].duration_s is None


def test_53_sorted_by_start_not_file_order():
    wins = milestone_windows([start(2, 60), end(2, 70, 10), start(1, 0), end(1, 10, 10)])
    assert [w.index for w in wins] == [1, 2]


def test_60_orphan_end_and_late_end():
    assert milestone_windows([end(1, 10, 5)]) == []
    wins = milestone_windows([start(1, 0), start(2, 30), end(2, 60, 30.0), end(1, 70, 70.0)])
    assert len(wins) == 2
    assert wins[0].status == "interrupted" and wins[0].end == at(30)
    assert wins[0].duration_s is None
    assert wins[1].status == "complete" and wins[1].duration_s == 30.0


def test_61_unparseable_timestamp():
    bad = {"event_type": "MILESTONE_START", "milestone_index": 1, "timestamp": "not-a-time"}
    assert milestone_windows([bad]) == []
    missing = {"event_type": "MILESTONE_START", "milestone_index": 1}
    assert milestone_windows([missing]) == []
    noindex = {"event_type": "MILESTONE_START", "timestamp": ts(0)}
    assert milestone_windows([noindex]) == []
    rows = build_rollup(
        [start(1, 0), end(1, 60, 60)],
        [{"type": "tool_use", "timestamp": "not-a-time", "tool_use_id": "q"}],
    )
    assert rows[0].tool_calls == 0


def test_timestamp_forms():
    naive = {"event_type": "MILESTONE_START", "milestone_index": 1, "timestamp": "2026-01-01T10:00:00"}
    off = {"event_type": "MILESTONE_START", "milestone_index": 2, "timestamp": "2026-01-01T12:00:00+02:00"}
    wins = milestone_windows([naive, off])
    assert wins[0].start == T0 and wins[0].start.tzinfo is not None
    assert wins[1].start == T0  # same instant; offset preserved
    assert wins[1].start.utcoffset() == timedelta(hours=2)


@pytest.mark.parametrize(
    "value,expected",
    [("12.5", None), (True, None), (None, None), ([1], None), (7, 7.0), (2.5, 2.5)],
)
def test_64_duration_coercion(value, expected):
    rec = end(1, 10, status="failed")
    rec["duration_seconds"] = value
    wins = milestone_windows([start(1, 0), rec])
    assert wins[0].duration_s == expected
    assert wins[0].status == "failed"
    if expected is not None:
        assert isinstance(wins[0].duration_s, float)


# ---------------------------------------------------------------- prompt_phase


def test_56_prompt_phase():
    assert [prompt_phase({"prompt": f"This invocation is Phase {n} (x)"}) for n in (1, 2, 3)] == [1, 2, 3]
    assert prompt_phase({"prompt": "<task-notification>x"}) is None
    assert prompt_phase({"prompt": "<task-notification>This invocation is Phase 2"}) is None
    assert prompt_phase({"prompt": "Phase 2 next"}) is None
    assert prompt_phase({}) is None
    assert prompt_phase({"prompt": 5}) is None


def test_56_phases_distinct():
    cli = [
        prompt(10, "a"),
        prompt(20, "a", "<task-notification>This invocation is Phase 2"),
        prompt(30, "b"),
        prompt(40, "c", P2),
        {"type": "user_prompt_submit", "timestamp": ts(50), "session_id": "d"},
    ]
    assert closed_row(cli).phases == 2


# ---------------------------------------------------------------- counts


def test_54_foreman_session_false_filtered():
    cli = [
        tool_use(1, "x", "u1", foreman_session=True),
        tool_use(2, "x", "u2", foreman_session=False),
        result(3, "x", "u2", is_error=True, foreman_session=False),
        prompt(4, "x", foreman_session=False),
    ]
    row = closed_row(cli)
    assert (row.tool_calls, row.errors, row.phases, row.phase1_s) == (1, 0, 0, None)
    for rec in cli:
        del rec["foreman_session"]
    row = closed_row(cli)
    assert (row.tool_calls, row.errors, row.phases, row.phase1_s) == (2, 2, 1, 0.0)


def test_54_other_foreman_values_kept():
    cli = [
        tool_use(1, tid="n", foreman_session=None),
        tool_use(2, tid="z", foreman_session=0),
        tool_use(3, tid="s", foreman_session="false"),
    ]
    assert closed_row(cli).tool_calls == 3


def test_55_edges():
    life = [start(1, 0), end(1, 60, 60)]
    row = build_rollup(life, [tool_use(0, tid="a"), tool_use(60, tid="b")])[0]
    assert row.tool_calls == 2
    row = build_rollup(
        life, [prompt(10), stop(20), result(30, tid="r", is_error=False)]
    )[0]
    assert (row.phases, row.tool_calls, row.errors) == (1, 0, 0)
    inside = tool_use(0, tid="a", timestamp="2026-01-01T12:00:30+02:00")
    outside = tool_use(0, tid="b", timestamp="2026-01-01T10:00:30+02:00")
    assert build_rollup(life, [inside])[0].tool_calls == 1
    assert build_rollup(life, [outside])[0].tool_calls == 0


def test_is_error_only_not_iserror():
    row = closed_row([result(5, tid="e", isError=True)])
    assert row.errors == 0
    assert closed_row([result(5, tid="e", is_error=True)]).errors == 1


# ---------------------------------------------------------------- fixture


def test_57_fixture_rollup():
    rows = load_rollup(FIXTURE)
    assert len(rows) == 3
    exp = [
        (1, "complete", 42.5, 2, 2, 1, 0.0, None, 0.0, 0.0, None, None, 42.5, ""),
        (2, "complete", 63.0, 1, 1, 1, 0.0, None, 0.0, 0.0, None, None, 63.0, ""),
        (3, "", None, 1, 0, 0, None, None, None, None, None, None, None, ""),
    ]
    got = [tuple(getattr(r, f) for f in MilestoneRollup.__dataclass_fields__) for r in rows]
    assert got == exp


def test_63_fixture_read_only():
    files = sorted(p for p in FIXTURE.rglob("*") if p.is_file())
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
    listing = sorted(FIXTURE.rglob("*"))
    load_rollup(FIXTURE)
    load_rollup(FIXTURE, thread="sample-thread", now=at(0))
    assert sorted(FIXTURE.rglob("*")) == listing
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before


# ---------------------------------------------------------------- resolve


def make_claude(tmp_path: Path, names=("sample-thread.jsonl", "claude_code_events.jsonl")) -> Path:
    cdir = tmp_path / ".claude"
    cdir.mkdir()
    for n in names:
        (cdir / n).write_text("{}\n")
    return cdir


def test_58_resolve_order_and_newest(tmp_path):
    cdir = make_claude(tmp_path, ("old.jsonl", "new.jsonl", "claude_code_events.jsonl"))
    os.utime(cdir / "old.jsonl", (1000, 1000))
    os.utime(cdir / "new.jsonl", (2000, 2000))
    os.utime(cdir / "claude_code_events.jsonl", (3000, 3000))
    life, cli = resolve_event_sources(tmp_path)
    assert life == cdir / "new.jsonl" and cli == cdir / "claude_code_events.jsonl"
    # swap: the older one becomes newest
    os.utime(cdir / "old.jsonl", (4000, 4000))
    assert resolve_event_sources(tmp_path)[0] == cdir / "old.jsonl"
    # named thread read though another is newer
    life, cli = resolve_event_sources(tmp_path, "new")
    assert life == cdir / "new.jsonl" and cli == cdir / "claude_code_events.jsonl"


def test_58_resolve_directory_candidate(tmp_path):
    cdir = make_claude(tmp_path, ("file.jsonl",))
    (cdir / "dir.jsonl").mkdir()
    os.utime(cdir / "file.jsonl", (1000, 1000))
    os.utime(cdir / "dir.jsonl", (2000, 2000))
    assert resolve_event_sources(tmp_path)[0] == cdir / "dir.jsonl"


def test_62_not_found_messages(tmp_path):
    with pytest.raises(FileNotFoundError) as e:
        resolve_event_sources(tmp_path)
    assert str(e.value) == f".claude directory not found: {tmp_path / '.claude'}"
    (tmp_path / ".claude").write_text("regular file")
    for thread in (None, "t"):
        with pytest.raises(FileNotFoundError) as e:
            resolve_event_sources(tmp_path, thread)
        assert str(e.value) == f".claude directory not found: {tmp_path / '.claude'}"
    (tmp_path / ".claude").unlink()
    cdir = make_claude(tmp_path, ("claude_code_events.jsonl",))
    with pytest.raises(FileNotFoundError) as e:
        resolve_event_sources(tmp_path, "t")
    assert str(e.value) == f"Lifecycle file not found: {cdir / 't.jsonl'}"
    with pytest.raises(FileNotFoundError) as e:
        resolve_event_sources(tmp_path)
    assert str(e.value) == f"No lifecycle candidate found in {cdir}"


def test_load_rollup_missing_cli_stream(tmp_path):
    cdir = tmp_path / ".claude"
    write_lines(cdir / "t.jsonl", [start(1, 0), end(1, 5, 5.0)])
    rows = load_rollup(tmp_path)
    assert len(rows) == 1 and rows[0].tool_calls == 0


# ---------------------------------------------------------------- read_jsonl


def test_59_read_jsonl(tmp_path):
    assert read_jsonl(tmp_path / "nope.jsonl") == []
    with pytest.raises(OSError):
        read_jsonl(tmp_path)
    p = tmp_path / "x.jsonl"
    p.write_bytes(
        b'{"a": 1}\nnot json\n[1, 2]\n"str"\n3\n\n{"s": "bad \xff byte"}\n\xff\xfe junk\n'
        + b"[" * 200000
        + b'\n{"z": 2}\n'
    )
    assert read_jsonl(p) == [{"a": 1}, {"s": "bad � byte"}, {"z": 2}]


# ---------------------------------------------------------------- phase times


def test_1_spans_union_and_notice():
    cli = [
        prompt(10, "a"), stop(70, "a"),
        prompt(80, "a", "<task-notification>x"), stop(90, "a"),
        prompt(120, "b"), stop(150, "b"),
        prompt(180, "c", P2), stop(225, "c"),
    ]
    row = closed_row(cli)
    assert row.phase1_s == 110.0 and row.phase2_s == 45.0
    assert closed_row(cli[:-2]).phase2_s is None
    assert closed_row(cli + [result(100, "a", "zz")]).phase1_s == 120.0
    overlap = [prompt(0, "a"), stop(50, "a"), prompt(30, "b"), stop(80, "b")]
    assert closed_row(overlap).phase1_s == 80.0


def phase_records_case2():
    return [
        prompt(0, "a"),
        tool_use(10, "a", "p1", "Bash", ".venv/bin/pytest -q"), result(40, "a", "p1"),
        tool_use(20, "a", "r1"), result(25, "a", "r1"),
        tool_use(50, "a", "g1", "Bash", "git status"), result(60, "a", "g1"),
        tool_use(70, "a", "r2"), result(80, "a", "r2"),
        tool_use(75, "a", "r3"), result(85, "a", "r3"),
        stop(120, "a"),
        prompt(130, "c", P2),
        tool_use(140, "c", "p2", "Bash", "python -m pytest tests"), result(170, "c", "p2"),
        tool_use(172, "c", "r4"), result(175, "c", "r4"),
        stop(180, "c"),
    ]


def test_2_splits_and_other():
    cli = phase_records_case2()
    rows = build_rollup([start(1, 0), end(1, 185, 185)], cli)
    r = rows[0]
    assert (r.phase1_s, r.phase2_s) == (120.0, 50.0)
    assert (r.p1_llm_s, r.p1_test_s, r.p2_llm_s, r.p2_test_s) == (65.0, 30.0, 17.0, 30.0)
    assert r.other_s == 43.0
    assert r.p1_llm_s + r.p1_test_s + r.p2_llm_s + r.p2_test_s + r.other_s == r.duration_s
    cli3 = cli + [prompt(181, "d", P3), stop(183, "d")]
    r3 = build_rollup([start(1, 0), end(1, 185, 185)], cli3)[0]
    assert r3.phases == 3
    assert (r3.phase1_s, r3.phase2_s, r3.p1_llm_s, r3.p1_test_s) == (120.0, 50.0, 65.0, 30.0)
    assert (r3.p2_llm_s, r3.p2_test_s, r3.other_s) == (17.0, 30.0, 43.0)


def test_3_missing_tool_use_id():
    cli = [prompt(0), tool_use(10, tid=None, name="Bash", cmd="pytest"), result(40, tid="x"), stop(60)]
    r = closed_row(cli)
    assert r.phase1_s == 60.0
    assert (r.p1_llm_s, r.p1_test_s, r.other_s) == (None, None, None)
    cli[1]["tool_use_id"] = 7
    r = closed_row(cli)
    assert (r.p1_llm_s, r.p1_test_s, r.other_s) == (None, None, None)


def test_3_none_split_is_per_phase():
    cli = [
        prompt(0), tool_use(5, tid=None), stop(20),
        prompt(30, "b", P2), stop(50, "b"),
    ]
    r = closed_row(cli)
    assert r.p1_llm_s is None and r.p2_llm_s == 20.0 and r.p2_test_s == 0.0
    assert r.other_s is None


def test_4_unanswered_calls():
    cli = [prompt(0), tool_use(30, tid="u", name="Bash", cmd="uv run pytest"), tool_use(40, tid="r"), result(45, tid="r")]
    r = closed_row(cli)
    assert r.phase1_s == 45.0 and r.p1_test_s == 10.0 and r.p1_llm_s == 30.0
    assert r.errors == 1
    cli = [prompt(0, "a"), tool_use(30, "a", "u", "Bash", "uv run pytest"), prompt(35, "b", P2)]
    assert closed_row(cli).errors == 0
    for sid_form in ("absent", None):
        a = tool_use(10, tid="x")
        b = tool_use(20, tid="y")
        for rec in (a, b):
            if sid_form == "absent":
                del rec["session_id"]
            else:
                rec["session_id"] = None
        r = closed_row([a, b])
        assert (r.tool_calls, r.errors) == (2, 0)


@pytest.mark.parametrize(
    "name,cmd,is_test",
    [
        ("Bash", ".venv/bin/pytest -q tests/test_data.py", True),
        ("Bash", "python -m pytest", True),
        ("Bash", "ls .pytest_cache", False),
        ("Bash", "cat pytest.ini", False),
        ("Bash", "pip install pytest-timeout", False),
        ("Bash", "git diff", False),
        ("Read", "pytest", False),
    ],
)
def test_5_test_command(name, cmd, is_test):
    cli = [prompt(0), tool_use(10, tid="t", name=name, cmd=cmd), result(20, tid="t"), stop(30)]
    r = closed_row(cli)
    assert r.p1_test_s == (10.0 if is_test else 0.0)
    assert r.p1_llm_s == 20.0  # the 10 s call is tool time either way


@pytest.mark.parametrize("tool_input", [None, "ls"])
def test_5_non_object_tool_input(tool_input):
    call = tool_use(10, tid="t", name="Bash")
    call["tool_input"] = tool_input
    r = closed_row([prompt(0), call, result(20, tid="t"), stop(30)])
    assert r.p1_test_s == 0.0 and r.p1_llm_s == 20.0


def test_6_phase_naming_and_no_session():
    typed = prompt(0, "a", "just do it")
    r = closed_row([typed, prompt(15, "a"), stop(70, "a")])
    assert r.phase1_s == 55.0
    r = closed_row([prompt(0, None), stop(50, "a")])
    assert r.phases == 1 and r.phase1_s is None


# ---------------------------------------------------------------- open row


def live_records():
    return [prompt(0), tool_use(30, tid="u", name="Bash", cmd="uv run pytest")]


def test_7_live_row():
    r = open_row(live_records(), at(50))
    assert (r.duration_s, r.p1_test_s, r.p1_llm_s, r.other_s) == (50.0, 20.0, 30.0, 0.0)
    assert r.activity == "P1 Test"
    r = open_row(live_records(), at(60))
    assert (r.duration_s, r.p1_test_s, r.other_s) == (60.0, 30.0, 0.0)
    r = open_row(live_records(), None)
    assert r.phase1_s == 30.0 and r.p1_test_s == 0.0
    assert r.duration_s is None and r.other_s is None and r.activity == ""


def test_8_stale():
    base = open_row(live_records(), None)
    stale = open_row(live_records(), at(30 + STALE_AFTER_S + 1))
    assert stale.activity == "(stale)"
    assert stale == MilestoneRollup(**{**base.__dict__, "activity": "(stale)"})
    assert open_row(live_records(), at(30 + STALE_AFTER_S - 1)).activity == "P1 Test"
    assert open_row(live_records(), at(30 + STALE_AFTER_S)).activity == "P1 Test"


def test_8_stale_with_no_records_uses_start():
    assert open_row([], at(STALE_AFTER_S + 1)).activity == "(stale)"
    assert open_row([], at(STALE_AFTER_S)).activity == "Other"


def test_9_activity_names():
    assert open_row([], at(5)).activity == "Other"
    assert open_row([prompt(0)], at(5)).activity == "P1 LLM"
    assert open_row([prompt(0), tool_use(2), result(3)], at(5)).activity == "P1 LLM"
    assert open_row([prompt(0), tool_use(2)], at(5)).activity == "Other"
    assert open_row([prompt(0), stop(2)], at(5)).activity == "Other"
    assert open_row([prompt(0), stop(2), prompt(3, "b", P2)], at(5)).activity == "P2 LLM"
    p2test = [prompt(0, "b", P2), tool_use(2, "b", "t", "Bash", ".venv/bin/pytest -q")]
    assert open_row(p2test, at(5)).activity == "P2 Test"
    assert open_row([prompt(0, "a", "typed words")], at(5)).activity == "Other"
    assert open_row([prompt(0, "a", P3)], at(5)).activity == "Other"


def test_9_equal_timestamp_tie():
    later_prompt = [prompt(0), stop(30), prompt(30, "b", P2)]
    r = open_row(later_prompt, at(40))
    assert r.activity == "P2 LLM" and r.p2_llm_s == 10.0
    later_stop = [prompt(0), prompt(30, "b", P2), stop(30)]
    r = open_row(later_stop, at(40))
    assert r.activity == "Other" and r.p2_llm_s == 0.0


def test_10_gap_accumulates_in_other():
    cli = [prompt(0), stop(20)]
    r = open_row(cli, at(30))
    assert (r.other_s, r.p1_llm_s) == (10.0, 20.0)
    r = open_row(cli, at(45))
    assert (r.other_s, r.p1_llm_s) == (25.0, 20.0)
    lifecycle = [start(1, -100), end(1, -50, 50.0), start(2, 0)]
    rows_now = build_rollup(lifecycle, cli, at(30))
    rows_none = build_rollup(lifecycle, cli, None)
    assert rows_now[0] == rows_none[0]


def test_11_no_float_drift():
    cli = [prompt(0), tool_use(34.234786, tid="u", name="Bash", cmd="uv run pytest")]
    r = open_row(cli, at(50.061567))
    assert r.other_s == 0.0
    assert r.duration_s == 50.061567


def test_12_now_clamped():
    r = open_row(live_records(), at(25))
    assert (r.duration_s, r.p1_llm_s, r.p1_test_s, r.other_s) == (30.0, 30.0, 0.0, 0.0)


def test_naive_now_treated_as_utc():
    r = open_row(live_records(), at(50).replace(tzinfo=None))
    assert r.duration_s == 50.0


def test_closed_rows_ignore_now():
    lifecycle = [start(1, 0), end(1, 100, 100.0)]
    cli = live_records()
    assert build_rollup(lifecycle, cli, at(5000)) == build_rollup(lifecycle, cli, None)


# ---------------------------------------------------------------- read-only


def test_no_writes_in_tmp_copy(tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(FIXTURE, proj)
    snap = lambda: {
        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in proj.rglob("*") if p.is_file()
    }
    before, names = snap(), sorted(proj.rglob("*"))
    load_rollup(proj, now=at(0))
    assert snap() == before and sorted(proj.rglob("*")) == names


# ==========================================================================
# Feed (build_feed / load_feed / attribute_milestone)
# ==========================================================================

from delta_tui.data import (  # noqa: E402
    FollowEvent,
    attribute_milestone,
    build_feed,
    load_feed,
)


def snap(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def non_ms(feed):
    return [e for e in feed if e.kind not in ("milestone_start", "milestone_end")]


def kinds(feed):
    return [e.kind for e in non_ms(feed)]


def test_followevent_fields_and_exports():
    import dataclasses

    assert [f.name for f in dataclasses.fields(FollowEvent)] == [
        "kind", "ts", "milestone", "label", "phase", "is_error",
    ]
    ev = FollowEvent("stop", at(0), None)
    assert ev.label == "" and ev.phase is None and ev.is_error is False
    for name in ("FollowEvent", "attribute_milestone", "build_feed", "load_feed"):
        assert name in delta_tui.__all__
        assert getattr(delta_tui, name) is getattr(data, name)


def test_sample_run_feed_order_error_and_read_only():
    before = snap(FIXTURE)
    feed = load_feed(FIXTURE)
    assert snap(FIXTURE) == before
    stamps = [e.ts for e in feed]
    assert stamps == sorted(stamps)
    errs = [e for e in feed if e.is_error]
    assert len(errs) == 1
    assert errs[0].kind == "tool" and errs[0].label == "Edit" and errs[0].milestone == 1
    assert [e.kind for e in feed].count("milestone_start") == 3
    ends = [e for e in feed if e.kind == "milestone_end"]
    assert [(e.milestone, e.label) for e in ends] == [(1, "complete"), (2, "complete")]
    prompts = [e for e in feed if e.kind == "prompt"]
    assert [(e.milestone, e.phase) for e in prompts] == [(1, 1), (2, 1)]
    assert not any(e.kind == "write" for e in feed)


def test_success_result_emits_no_tool():
    feed = build_feed([start(1, 0)], [tool_use(1), result(2)])
    assert [e.kind for e in feed] == ["milestone_start", "tool"]


def bash_writes(writes="__absent__", sec=10, tid="w1"):
    extra = {} if writes == "__absent__" else {"writes": writes}
    return tool_use(sec, tid=tid, name="Bash", **extra)


PATHS = ["/b/tests/test_x.py", "/b/conftest.py"]


def test_writes_success_error_none_and_nonlist():
    life = [start(1, 0)]
    f = non_ms(build_feed(life, [bash_writes(PATHS), result(11, tid="w1")]))
    assert [e.kind for e in f] == ["tool", "write"]
    assert f[0].label == "Bash"
    assert f[1].label == "test_x.py, conftest.py" and f[1].ts == at(11)
    assert f[1].milestone == 1

    f = non_ms(build_feed(life, [bash_writes(PATHS),
                                 result(11, tid="w1", is_error=True, tool_name="Bash")]))
    assert [e.kind for e in f] == ["tool", "tool", "write"]
    assert [e.is_error for e in f] == [False, True, False]

    f = non_ms(build_feed(life, [bash_writes(PATHS)]))
    assert [e.kind for e in f] == ["tool"]

    for w in ([], "__absent__", "x.py", {"a": "/b/x.py"}, None):
        f = non_ms(build_feed(life, [bash_writes(w), result(11, tid="w1")]))
        assert [e.kind for e in f] == ["tool"], w


def test_two_results_give_one_write_at_the_first():
    f = non_ms(build_feed([start(1, 0)], [
        bash_writes(PATHS), result(12, tid="w1"), result(11, tid="w1"),
    ]))
    assert [e.kind for e in f] == ["tool", "write"]
    assert f[1].ts == at(11)


def test_write_non_string_paths():
    life = [start(1, 0)]
    f = non_ms(build_feed(life, [bash_writes([7, "/b/x.py"]), result(11, tid="w1")]))
    assert [e.kind for e in f] == ["tool", "write"] and f[1].label == "x.py"
    f = non_ms(build_feed(life, [bash_writes([7]), result(11, tid="w1")]))
    assert [e.kind for e in f] == ["tool"]


def test_result_for_unrelated_id_gives_no_write():
    f = non_ms(build_feed([start(1, 0)], [bash_writes(PATHS), result(11, tid="other")]))
    assert [e.kind for e in f] == ["tool"]


def test_phase_prompt_stop_filtering():
    cli = [
        prompt(1, "a"), tool_use(2, "a", "t1"), stop(3, "a"),
        prompt(4, "a", text="<task-notification>done"),
        tool_use(5, "a", "t2"), stop(6, "a"),
        prompt(7, "b", text=P2), stop(8, "b"),
    ]
    f = non_ms(build_feed([start(1, 0)], cli))
    assert [e.kind for e in f] == ["prompt", "tool", "stop", "tool", "prompt", "stop"]
    assert [e.phase for e in f if e.kind == "prompt"] == [1, 2]
    assert [e.ts for e in f if e.kind == "stop"] == [at(3), at(8)]


def test_no_prompt_or_typed_prompt_emit_nothing_and_sessionless_stop_emits():
    nokey = {"type": "user_prompt_submit", "timestamp": ts(1), "session_id": "a"}
    typed = prompt(2, "a", text="please fix the bug")
    bare = {"type": "stop", "timestamp": ts(3)}
    f = non_ms(build_feed([start(1, 0)], [nokey, typed, bare]))
    assert [e.kind for e in f] == ["stop"]


def test_notice_between_phase_prompt_and_stop_and_orphan_stops():
    f = non_ms(build_feed([start(1, 0)], [
        prompt(1, "a"), prompt(2, "a", text="<task-notification>x"), stop(3, "a"),
        stop(4, "x"), prompt(5, "x", text="typed"), stop(6, "x"),
    ]))
    assert [e.kind for e in f] == ["prompt", "stop"]
    assert f[1].ts == at(3)


def test_phase_values_across_retry_and_notice():
    f = build_feed([start(1, 0)], [
        prompt(1, "a"), prompt(2, "a", text="<task-notification>x"),
        prompt(3, "b"), prompt(4, "c", text=P2),
        {"type": "user_prompt_submit", "timestamp": ts(5), "session_id": "d"},
    ])
    assert [e.phase for e in f if e.kind == "prompt"] == [1, 1, 2]


def test_stop_pairs_only_with_a_later_phase_prompt():
    f = non_ms(build_feed([start(1, 0)], [stop(1, "a"), prompt(2, "a"), stop(3, "a")]))
    assert [(e.kind, e.ts) for e in f] == [("prompt", at(2)), ("stop", at(3))]


INTERRUPTED = [start(1, 0), start(2, 100), end(2, 200, 100.0)]


def test_attribution_on_interrupted_records():
    cli = [tool_use(50, tid="t1"), tool_use(150, tid="t2")]
    feed = build_feed(INTERRUPTED, cli)
    tools = [e for e in feed if e.kind == "tool"]
    assert [e.milestone for e in tools] == [1, 2]
    assert [e.milestone for e in feed if e.kind == "milestone_start"] == [1, 2]
    feed = build_feed(INTERRUPTED, cli + [tool_use(100, tid="t3")])
    at_start = [e for e in feed if e.kind == "tool" and e.ts == at(100)]
    assert [e.milestone for e in at_start] == [1]


def test_attribute_milestone_sorts_and_handles_open_and_none():
    wins = milestone_windows(INTERRUPTED)
    assert attribute_milestone(at(100), wins) == 1
    assert attribute_milestone(at(100), list(reversed(wins))) == 1
    assert attribute_milestone(at(150), list(reversed(wins))) == 2
    assert attribute_milestone(at(-1), wins) is None
    assert attribute_milestone(at(500), wins) is None
    open_wins = milestone_windows([start(3, 10)])
    assert open_wins[0].end is None
    assert attribute_milestone(at(9999), open_wins) == 3
    assert attribute_milestone(at(0), open_wins) is None
    assert attribute_milestone(at(0), []) is None


def test_milestone_events_carry_own_index_and_skip_bad_records():
    life = [
        start(1, 0),
        {"event_type": "MILESTONE_START", "milestone_index": 2, "timestamp": "nope"},
        {"event_type": "MILESTONE_START", "timestamp": ts(5)},
        {"event_type": "MILESTONE_END", "milestone_index": 3},
        end(1, 10, 10.0, status="failed"),
    ]
    feed = build_feed(life, [])
    assert [(e.kind, e.milestone, e.label) for e in feed] == [
        ("milestone_start", 1, ""), ("milestone_end", 1, "failed"),
    ]


def foreman_records(flag):
    recs = [
        tool_use(1, "a", "t1"),
        tool_use(2, "a", "t2"),
        result(3, "a", "t2", is_error=True, tool_name="Bash"),
        prompt(4, "x"),
        {"type": "stop", "timestamp": ts(5)},
    ]
    if flag is not None:
        recs[0]["foreman_session"] = True
        for r in recs[1:]:
            r["foreman_session"] = flag
    return recs


def test_foreman_session_false_is_omitted_missing_kept():
    f = non_ms(build_feed([start(1, 0)], foreman_records(False)))
    assert [(e.kind, e.ts) for e in f] == [("tool", at(1))]
    f = non_ms(build_feed([start(1, 0)], foreman_records(None)))
    assert [e.kind for e in f] == ["tool", "tool", "tool", "prompt", "stop"]
    for odd in (None, 0, "false"):
        recs = foreman_records(None)
        for r in recs:
            r["foreman_session"] = odd
        assert len(non_ms(build_feed([start(1, 0)], recs))) == 5


def test_unparseable_cli_timestamp_emits_nothing():
    bad = tool_use(1)
    bad["timestamp"] = "not-a-time"
    assert build_feed([start(1, 0)], [bad]) == build_feed([start(1, 0)], [])
    assert kinds(build_feed([start(1, 0)], [bad])) == []


def test_tool_labels_use_tool_name_never_toolname():
    cli = [
        {"type": "tool_use", "toolName": "Zed", "timestamp": ts(1), "tool_use_id": "t"},
        {"type": "tool_result", "toolName": "Zed", "is_error": True,
         "timestamp": ts(2), "tool_use_id": "t"},
        {"type": "tool_use", "tool_name": "Real", "toolName": "Zed",
         "timestamp": ts(3), "tool_use_id": "u"},
    ]
    f = non_ms(build_feed([start(1, 0)], cli))
    assert [e.label for e in f] == ["", "", "Real"]
    assert f[1].is_error is True


def test_isError_camelcase_is_not_an_error():
    cli = [tool_use(1), result(2, isError=True)]
    assert kinds(build_feed([start(1, 0)], cli)) == ["tool"]
    assert build_rollup([start(1, 0)], cli)[0].errors == 0


def test_cli_ties_keep_file_order_and_sort_is_chronological():
    cli = [tool_use(5, tid="b", name="Second"), tool_use(1, tid="a", name="First"),
           tool_use(5, tid="c", name="Third")]
    f = non_ms(build_feed([start(1, 0)], cli))
    assert [e.label for e in f] == ["First", "Second", "Third"]


def test_load_feed_thread_and_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_feed(tmp_path)
    write_lines(tmp_path / ".claude" / "t1.jsonl", [start(1, 0)])
    write_lines(tmp_path / ".claude" / "t2.jsonl", [start(2, 0), end(2, 5, 5.0)])
    write_lines(tmp_path / ".claude" / "claude_code_events.jsonl", [tool_use(1)])
    assert [e.milestone for e in load_feed(tmp_path, "t2")] == [2, 2, 2]
    assert not (tmp_path / ".claude" / "nope.jsonl").exists()
    with pytest.raises(FileNotFoundError):
        load_feed(tmp_path, "nope")


def test_load_feed_unreadable_stream_raises_oserror(tmp_path):
    (tmp_path / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    with pytest.raises(OSError):
        load_feed(tmp_path)


def test_source_names_no_watch_libraries():
    import inspect

    from delta_tui import app as app_mod

    for mod in (app_mod, data):
        src = inspect.getsource(mod).lower()
        assert "watchdog" not in src and "inotify" not in src
