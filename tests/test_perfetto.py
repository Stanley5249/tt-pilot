"""The timeline in Perfetto: nothing missing, times right, and arrows that connect."""

import gzip
import json
import threading
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import Op, Process, ask, collect, rows

from tt_pilot import perfetto, server
from tt_pilot.evidence import open_evidence

MS = 1_000_000
type Event = dict[str, Any]

SHOWN = {"calls", "chip_use", "clock", "counters", "cores", "events", "firmware", "flows", "moments", "ops", "steps", "telemetry", "timeline", "token_times", "unread"}  # fmt: skip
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
    "reported": "a statistic, and `unread` has its time",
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
    events = load(served, tmp_path, from_s=0, to_s=1e6)
    at = tracks(events)
    slices = Counter(at[e["tid"]][1].split()[0] for e in events if e["ph"] == "X")
    [(host, ops, steps, unread, cores, requests)] = rows(
        served,
        """SELECT (SELECT count(*) FROM events WHERE name <> 'process') + (SELECT count(*) FROM calls), (SELECT count(*) FROM ops),
        (SELECT count(*) FROM steps) + (SELECT count(*) FROM timeline WHERE name = 'wait for host'), (SELECT count(*) FROM unread), (SELECT count(*) FROM cores),
        (SELECT count(*) + count(DISTINCT request) FROM token_times)""",
    )
    assert slices["thread"] == host
    assert slices["ops"] + slices["background"] == ops == 9
    assert slices["replays"] == steps == 6
    assert slices["missing"] == unread
    assert slices["core"] == cores == 18
    assert slices["request"] == requests  # each request holds its parts
    assert slices["engine"] == 2
    query = (
        "SELECT count(*) + (SELECT count(*) FROM chip_use) FROM counters WHERE value IS NOT NULL"
    )
    values = rows(served, query)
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
        ("decode + prefill chunk", 0.5, 1000.9),
        ("decode + prefill chunk", 0.5, 1000.9),  # the engine step
        ("replay of trace 0", 1000.0, 1000.9),
        ("untraced ops", 0.501, 1.2),
        ("wait for read", 1000.9, 31000.0),
    ]
    errors = "SELECT DISTINCT error_ns > 0 FROM token_times WHERE step = 2"
    assert rows(db, errors) == [(True,)]  # the ends of a part come from a chip


def test_an_engine_step_tells_how_busy_the_chips_were(served: duckdb.DuckDBPyConnection) -> None:
    busy = "SELECT (detail->>'chip_busy_pct')::DOUBLE FROM timeline WHERE track = 'engine steps'"
    assert rows(served, busy) == [(94.7,)] * 2  # two ops of 900 ns, 100 ns apart


def test_a_request_that_lost_its_place_shows_it(process: Process) -> None:
    process.open_chip()
    process.capture(1, "PromptDeviceOperation")
    process.event("request.scheduled", 1 * MS, args=(0, 10, 0, 10), text="a")
    process.event("request.preempted", 15 * MS, text="a")
    process.event("request.scheduled", 18 * MS, args=(0, 10, 0, 11), text="a")
    for step, (at, text) in enumerate([(10, "0:0-10"), (20, "0:0-10"), (30, "0:10-11")], 1):
        process.event("model.execute", at * MS, (at + 3) * MS, (step, 0, 1, 10), text=text)
        process.replay([Op(1, (at + 2) * MS, MS, replay=step)])
        process.event("runner.read_tokens", (at + 4) * MS, (at + 5) * MS, (step,))
    parts = "SELECT part, (start_ns / 1e6)::INT FROM token_times ORDER BY start_ns"
    assert rows(open_evidence(collect(process)), parts) == [
        ("wait for step", 1),
        ("prefill", 12),
        ("wait for read", 13),
        ("preempted", 15),
        ("prefill", 22),
        ("wait for step", 23),
        ("prefill", 32),
        ("wait for read", 33),
    ]


def test_times_match_the_recording(served: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    events = load(served, tmp_path)
    at = tracks(events)
    shown = sorted((*at[e["tid"]], e["name"], e["ts"], e["dur"]) for e in events if e["ph"] == "X")
    expected = sorted(
        rows(
            served,
            """SELECT 'flight' AS owner, 'command' AS track, 'record test', 0, ended_ns / 1e3 FROM run
            UNION ALL SELECT owner, track, name, start_ns / 1e3, (coalesce(end_ns, start_ns) - start_ns) / 1e3 FROM timeline
            UNION ALL SELECT 'chip ' || chip || ' Tensix cores', 'core ' || x || ',' || y, label, start_ns / 1e3, (end_ns - start_ns) / 1e3
            FROM core_times(0, 1e18::BIGINT)""",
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
        ("schedule", ("host process 4242", "thread 1")): 2,
        ("submit", ("chip 0", "replays")): 2,
        ("submit", ("chip 1", "replays")): 2,
        ("send", ("chip 0", "ops")): 1,
        ("last core", ("chip 0 Tensix cores", "core 0,0")): 5,
        ("last core", ("chip 1 Tensix cores", "core 0,0")): 4,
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
    assert {e["args"]["replay"] for e in events if at.get(e["tid"], "")[1:] == ("replays",) and e["ph"] == "X" and e["name"] != "wait for host"} == {2}  # fmt: skip


def test_slices_are_cut_at_the_ends_of_the_part(
    served: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    events = load(served, tmp_path, from_s=0.004, to_s=0.0195)
    at = tracks(events)
    parts = [e for e in events if e["ph"] == "X" and at[e["tid"]][0] != "flight"]
    ends = [(e["ts"], e["ts"] + e["dur"]) for e in parts]
    assert min(start for start, _ in ends) == 4000
    assert max(end for _, end in ends) == 19500
    [request] = [e for e in events if e["name"].startswith("TTFT")]
    assert request["args"]["ttft_ms"] == 8.0  # from all of the request


def test_ops_of_a_layer_lie_inside_it(process: Process) -> None:
    process.open_chip()
    for program, layer in ((1, 0), (2, 0), (3, 1)):
        process.event("scope", program * 100, program * 100 + 50, text=f"layer {layer}")
        process.capture(program, "MatmulDeviceOperation", at=program * 100 + 10)
    for replay in (1, 2):
        process.replay([Op(p, replay * MS + p * 1000, 900, replay=replay) for p in (1, 2, 3)])
    db = open_evidence(collect(process))
    layers = f"""SELECT name, start_ns % {MS}, end_ns % {MS}, (detail->>'ops')::INT FROM timeline
        WHERE track = 'ops' AND name LIKE 'layer%' ORDER BY start_ns"""
    assert rows(db, layers) == [("layer 0", 1000, 2900, 2), ("layer 1", 3000, 3900, 1)] * 2


def test_use_of_a_chip_adds_ops_that_overlap(process: Process) -> None:
    process.open_chip()
    for program in (1, 2):
        process.capture(program, "MatmulDeviceOperation")
    process.replay([Op(1, 1000, 1000), Op(2, 1500, 1000)])
    use = "SELECT start_ns, value FROM chip_use WHERE counter = 'Tensix cores in use' ORDER BY 1"
    shown = rows(open_evidence(collect(process)), use)
    assert shown == [(1000, 100), (1500, 200), (2000, 100), (2500, 0)]


def test_a_step_without_an_end_still_shows(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    process.replay([Op(1, 10_000, 500)])
    process.replay([Op(1, 20_000, 500, replay=2)], records=5, read=False)
    db = open_evidence(collect(process))
    events = load(db, tmp_path)
    assert sum(e["name"] == "replay of trace 0" for e in events) == 2


def test_a_part_with_too_many_ops_becomes_an_overview(
    process: Process, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process.open_chip()
    for program in (1, 2):
        process.event("scope", program * 100, program * 100 + 50, text="layer 0")
        process.capture(program, "MatmulDeviceOperation", at=program * 100 + 10)
    process.replay([Op(1, 1 * MS, 1 * MS), Op(2, 3 * MS, 1 * MS)])
    monkeypatch.setattr(perfetto, "MOST", 1)
    file = tmp_path / "trace.json.gz"
    db = open_evidence(collect(process))
    trace = perfetto.export(db, file, from_s=0.001, to_s=0.005, link="http://here/1")
    assert trace.left_out == 4  # both on two cores
    assert trace.tables == {"cores_overview": "Tensix cores", "layers": "Layers", "host": "Host"}
    events = json.loads(gzip.decompress(file.read_bytes()))
    names = {e["name"] for e in events if e["ph"] == "X"}
    assert names == {"record test", "replay of trace 0", "layer 0"}
    [step] = [e for e in events if e["name"] == "replay of trace 0"]
    assert step["args"]["open_this_part"] == "http://here/1?from=0.0000&to=0.0090"
    assert sum(e["name"] == "core 0,0 in use" for e in events) == 2000
    use = f"SELECT x, in_use_pct FROM core_use({1 * MS}, {5 * MS}, parts := 8) WHERE x = 0"
    assert [value for _, value in rows(db, f"{use} ORDER BY start_ns")] == [100, 100, 0, 0] * 2


def test_a_flight_opens_at_its_slowest_moment(
    served: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    slowest = "SELECT what, at_s, ms, usual_ms FROM moments LIMIT 2"
    assert rows(served, slowest) == [("wait for step", 0.01, 10.0, 8.5), ("queue", 0.002, 1.0, 1.0)]
    file = tmp_path / "trace.json.gz"
    assert perfetto.export(served, file).view == (
        5_013_000,
        24_997_000,
    )  # half its length around it
    assert perfetto.export(served, file, from_s=0.001, to_s=0.002).view == (1 * MS, 2 * MS)


def test_long_steps_are_the_moments_without_requests(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    for replay in range(1, 12):
        late = 5 * MS if replay > 10 else 0
        process.replay([Op(1, replay * MS + late, 500, replay=replay)])
    assert ask(process, "SELECT what, at_s, ms, usual_ms FROM moments") == [
        ("step of trace 0", 0.01, 6.0, 1.0)
    ]


@pytest.fixture
def address() -> Iterator[str]:
    with server.Server(port=0) as running:
        threading.Thread(target=running.serve_forever, daemon=True).start()
        host, port = running.server_address[:2]
        assert host == "127.0.0.1"
        yield f"http://127.0.0.1:{port}"
        running.shutdown()


def test_serves_flights_and_nothing_else(served: duckdb.DuckDBPyConnection, address: str) -> None:
    served.close()

    def get(path: str) -> bytes:
        with urllib.request.urlopen(address + path) as answer:  # noqa: S310
            return answer.read()

    [flight] = json.loads(get("/flights"))
    assert (flight["flight"], flight["command"], flight["status"]) == (1, "record test", "complete")
    assert flight["moments"][0]["what"] == "wait for step"
    assert b"<title>" in get("/")
    assert b"<title>" in get("/1")
    timeline = json.loads(get("/1/timeline?from=0.001&to=0.02"))
    assert timeline["title"] == "1 record test"
    assert "&visStart=1000000&visEnd=20000000" in timeline["address"]
    assert json.loads(gzip.decompress(get(timeline["trace"])))
    assert json.loads(get("/1/timeline?from=0.001&to=0.02")) == timeline
    for path in ("/2", "/1/run.json", "/1/trace-0.json.gz", "/../1", "/1/timeline?from=x"):
        with pytest.raises(urllib.error.HTTPError, match="404"):
            get(path)
