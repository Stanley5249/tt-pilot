"""The timeline in Perfetto: nothing missing, times right, and arrows that connect."""

import gzip
import json
import threading
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import Op, Process, collect, rows

from tt_pilot import perfetto
from tt_pilot.cli import main
from tt_pilot.evidence import open_evidence

MS = 1_000_000
type Event = dict[str, Any]

SHOWN = {"calls", "clock", "counters", "cores", "events", "firmware", "flows", "ops", "steps", "telemetry", "timeline", "token_times", "unread"}  # fmt: skip
HIDDEN = {
    "arrows": "drawn as arrows",
    "chips": "one moment per chip, before its first row",
    "coverage": "a statistic, and `unread` has its time",
    "engine_steps": "joins scheduler.schedule and model.execute of events",
    "raw_events": "events and calls",
    "readings": "raw words of the counters",
    "records": "cores",
    "register_rows": "raw words of the counters",
    "request_steps": "joins tokens and steps, which arrows connect",
    "requests": "a statistic of the request tracks",
    "run": "one row",
    "sources": "what the host reads",
    "step_work": "joins events and steps, which arrows connect",
    "whole_replays": "a part of steps",
    "window_steps": "a statistic",
    "tokens": "token_times",
    "windows": "the commands and phases of events",
}


@pytest.fixture
def served(process: Process) -> duckdb.DuckDBPyConnection:
    """Record one request that takes two engine steps, an op outside traces and a register read."""
    process.open_chip()
    process.open_chip(chip=1)
    for program in (1, 2):
        process.capture(program, f"Op{program}DeviceOperation")
    process.capture(9, "EagerDeviceOperation", trace=None, at=1 * MS)
    process.ops([Op(9, 1 * MS + 500, 700, replay=0)])
    process.event("request.arrived", 2 * MS, args=(100,), text="a")
    process.event("request.scheduled", 3 * MS, args=(0, 100, 0, 100), text="a")
    for step, at in ((1, 10 * MS), (2, 20 * MS)):
        prompt = (0, 1, 100) if step == 1 else (1, 0, 0)
        row = "0:0-100" if step == 1 else "0:100-101d"
        process.event("scheduler.schedule", at - 2000, at - 1500, (1, 0, 0, step + 1))
        process.event("model.execute", at - 1000, at + 5000, (step, *prompt), text=row)
        process.event("runner.read_tokens", at + 6000, at + 9000, (step,))
        for chip in (0, 1):
            ops = [Op(p, at + 1000 * p, 900, replay=step, chip=chip) for p in (1, 2)]
            process.replay(ops, sent=chip == 0)
    process.source(0, "dram", ("read",), 5 * MS, noc=0, channel=0, bank=0)
    for at in (5, 10, 15):
        process.read_block(0, at * MS, [at * 1000])
    process.row("telemetry", time_ns=4 * MS, composed=5, read=5)
    return open_evidence(collect(process))


def load(db: duckdb.DuckDBPyConnection, folder: Path, **options: Any) -> list[Event]:
    file = folder / "trace.json.gz"
    perfetto.export(db, file, **options)
    events: list[Event] = json.loads(gzip.decompress(file.read_bytes()))
    assert all(e["ts"] >= 0 and e["dur"] >= 0 for e in events)  # Perfetto rejects null
    return events


def tracks(events: list[Event]) -> dict[int, tuple[str, str]]:
    owners = {e["pid"]: e["args"]["name"] for e in events if e["name"] == "process_name"}
    return {
        e["tid"]: (owners[e["pid"]], e["args"]["name"])
        for e in events
        if e["name"] == "thread_name"
    }


def test_every_table_with_times_is_shown_or_has_a_reason(served: duckdb.DuckDBPyConnection) -> None:
    timed = rows(
        served,
        """SELECT DISTINCT table_name FROM information_schema.columns
        WHERE column_name LIKE '%\\_ns' ESCAPE '\\' OR table_name IN ('cores', 'records')""",
    )
    assert {name for (name,) in timed} == SHOWN | HIDDEN.keys()


def test_shows_every_row(served: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    events = load(served, tmp_path, from_s=0, to_s=1e6, cores=True)
    at = tracks(events)
    slices = Counter(at[e["tid"]][1].split()[0] for e in events if e["ph"] == "X")
    [(host, ops, steps, unread, cores, requests)] = rows(
        served,
        """SELECT (SELECT count(*) FROM events WHERE name <> 'process') + (SELECT count(*) FROM calls), (SELECT count(*) FROM ops),
        (SELECT count(*) FROM steps), (SELECT count(*) FROM unread), (SELECT count(*) FROM cores),
        (SELECT count(*) FROM token_times)""",
    )
    assert slices["thread"] == host
    assert slices["ops"] + slices["background"] == ops == 9
    assert slices["traces"] == steps == 4
    assert slices["unread"] == unread
    assert slices["core"] == cores == 18
    assert slices["request"] == requests
    values = rows(served, "SELECT count(*) FROM counters WHERE value IS NOT NULL")
    assert [(sum(e["ph"] == "C" for e in events),)] == values


def test_a_request_shows_what_it_waited_for(served: duckdb.DuckDBPyConnection) -> None:
    ms = f"round((start_ns - {10 * MS}) / 1e3, 1), round((end_ns - {10 * MS}) / 1e3, 1)"
    assert rows(served, f"SELECT step, part, {ms} FROM token_times ORDER BY start_ns") == [
        (None, "queue", -8000.0, -7000.0),
        (1, "wait for step", -7000.0, 1.0),
        (1, "prefill", 1.0, 2.9),
        (1, "wait for read", 2.9, 9.0),
        (2, "wait for step", 9.0, 10001.0),
        (2, "decode", 10001.0, 10002.9),
        (2, "wait for read", 10002.9, 10009.0),
    ]


def test_a_step_without_chip_times_is_not_called_decode(process: Process) -> None:
    process.open_chip()
    process.event("request.scheduled", 1 * MS, args=(0, 100, 0, 100), text="a")
    process.event("model.execute", 2 * MS, 3 * MS, (1, 0, 1, 100), text="0:0-100")
    process.event("model.execute", 4 * MS, 5 * MS, (2, 1, 0, 0), text="0:100-101d")
    shown = "SELECT step, part, start_ns, end_ns FROM token_times ORDER BY start_ns"
    assert rows(open_evidence(collect(process)), shown) == [
        (1, "no chip times", 1 * MS, 3 * MS),
        (2, "no chip times", 3 * MS, 5 * MS),
    ]


def test_a_step_with_other_prompts_shows_both_parts(process: Process) -> None:
    process.open_chip()
    process.capture(1, "DecodeDeviceOperation")
    process.capture(9, "PromptDeviceOperation", trace=None, at=10 * MS)
    process.event("request.scheduled", 1 * MS, args=(0, 100, 0, 100), text="a")
    process.event("model.execute", 2 * MS, 3 * MS, (1, 0, 1, 100), text="0:0-100")
    process.event("model.execute", 9 * MS, 12 * MS, (2, 1, 1, 50), text="0:100-101d 1:0-50")
    process.ops([Op(9, 10 * MS + 500, 700, replay=0)])
    process.replay([Op(1, 11 * MS, 900, replay=1)])
    process.event("runner.read_tokens", 40 * MS, 41 * MS, (2,))
    db = open_evidence(collect(process))
    shown = f"SELECT name, (start_ns - {10 * MS}) / 1e3, (end_ns - {10 * MS}) / 1e3 FROM timeline"
    assert rows(db, f"{shown} WHERE owner LIKE 'engine%' AND start_ns > {3 * MS} ORDER BY ALL") == [
        ("decode + prefill of others", 0.5, 1000.9),
        ("trace 0", 1000.0, 1000.9),
        ("untraced ops", 0.501, 1.2),
        ("wait for read", 1000.9, 31000.0),
    ]
    errors = "SELECT DISTINCT error_ns > 0 FROM token_times WHERE step = 2"
    assert rows(db, errors) == [(True,)]  # the ends of a part come from a chip


def test_times_match_the_recording(served: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    events = load(served, tmp_path)
    at = tracks(events)
    shown = sorted((*at[e["tid"]], e["name"], e["ts"], e["dur"]) for e in events if e["ph"] == "X")
    zero = "(SELECT least(min(start_ns), (SELECT min(start_ns) FROM counters)) FROM timeline)"
    expected = sorted(
        rows(
            served,
            f"SELECT owner, track, name, (start_ns - {zero}) / 1e3, (coalesce(end_ns, start_ns) - start_ns) / 1e3 FROM timeline",
        )
    )
    assert [row[:3] for row in shown] == [row[:3] for row in expected]
    for row, wanted in zip(shown, expected, strict=True):
        assert row[3:] == pytest.approx(wanted[3:], abs=1e-3)


def test_arrows_lead_from_the_schedule_to_the_chip_and_the_token(
    served: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    events = load(served, tmp_path)
    at = tracks(events)
    slices = [e for e in events if e["ph"] == "X"]

    def around(end: Event) -> set[str]:
        """Return the slices that hold one end of an arrow."""
        return {
            s["name"]
            for s in slices
            if s["tid"] == end["tid"] and s["ts"] <= end["ts"] <= s["ts"] + s["dur"]
        }

    ends = {e["id"]: e for e in events if e["ph"] == "f"}
    starts = [e for e in events if e["ph"] == "s"]
    assert len(starts) == len(ends)
    found = Counter((s["name"], at[ends[s["id"]]["tid"]]) for s in starts)
    assert found == {
        ("schedule", ("process 4242", "thread 1")): 2,
        ("submit", ("chip 0", "traces")): 2,
        ("submit", ("chip 1", "traces")): 2,
        ("send", ("chip 0", "ops")): 1,
        ("token", ("engine 4242", "request 1 (a)")): 2,
    }
    for start in starts:
        end = ends[start["id"]]
        assert start["ts"] <= end["ts"]
        assert events.index(start) < events.index(end)  # Perfetto drops an end without a start
        assert around(start)
        assert around(end)
        if start["name"] == "submit":  # the engine step holds its submissions
            assert {"model.execute", "trace.submit"} <= around(start)
        if start["name"] == "token":
            assert around(end) & {"prefill", "decode"}


def test_window_leaves_out_the_rest(served: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    events = load(served, tmp_path, from_s=0.0195, to_s=0.0205)
    at = tracks(events)
    assert {e["args"]["replay"] for e in events if at.get(e["tid"], "")[1:] == ("traces",) and e["ph"] == "X"} == {2}  # fmt: skip


def test_a_step_without_an_end_still_shows(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    process.replay([Op(1, 10_000, 500)])
    process.replay([Op(1, 20_000, 500, replay=2)], records=5, read=False)
    db = open_evidence(collect(process))
    events = load(db, tmp_path)
    assert sum(e["name"] == "trace 0" for e in events) == 2


def test_serves_a_page_with_the_trace_only_to_this_machine(tmp_path: Path) -> None:
    (tmp_path / perfetto.TRACE).write_bytes(b"trace")
    with perfetto.server(tmp_path, "a <run>", port=0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host, port = server.server_address[:2]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as answer:
            assert "<title>a &lt;run&gt;</title>" in answer.read().decode()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/{perfetto.TRACE}") as answer:
            assert answer.read() == b"trace"
        server.shutdown()
    assert host == "127.0.0.1"


def test_cores_of_a_whole_recording_are_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["perfetto", "--cores"]) == 2
    assert "--to" in capsys.readouterr().err
