"""The timeline in Perfetto: nothing missing, times right, and arrows that connect."""

import json
import struct
import threading
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest
import zstandard
from conftest import Op, Process, ask, collect, rows
from perfetto.trace_processor import TraceProcessor

from tt_pilot import cli, perfetto, server
from tt_pilot.evidence import open_evidence

MS = 1_000_000
type Event = dict[str, Any]

SHOWN = {"calls", "chip_use", "clock", "counters", "cores", "events", "firmware", "flows", "moments", "ops", "replays", "telemetry", "timeline", "request_waits", "unread"}  # fmt: skip
HIDDEN = {
    "arrows": "drawn as arrows",
    "chips": "one moment per chip, before its first row",
    "coverage": "a statistic, and `unread` has its time",
    "engine_steps": "joins scheduler.schedule and model.execute of events",
    "raw_events": "events and calls",
    "readings": "raw words of the counters",
    "records": "cores",
    "register_rows": "raw words of the counters",
    "request_steps": "joins tokens and replays, which arrows connect",
    "reported": "a statistic, and `unread` has its time",
    "requests": "a statistic of the request tracks",
    "run": "one row",
    "sources": "what the host reads",
    "step_work": "joins events and replays, which arrows connect",
    "whole_replays": "a part of replays",
    "window_replays": "a statistic",
    "tokens": "request_waits",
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


def fields(data: bytes) -> Iterator[tuple[int, Any]]:
    """Read the fields of a protobuf message."""
    at = 0

    def varint() -> int:
        nonlocal at
        value = shift = 0
        while True:
            byte = data[at]
            at += 1
            value |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return value

    while at < len(data):
        field, kind = divmod(varint(), 8)
        size = {0: 0, 1: 8}.get(kind) if kind != 2 else varint()
        assert size is not None
        yield field, varint() if kind == 0 else data[at : at + size]
        at += size


def read(file: Path) -> list[Event]:
    """Read a trace as Perfetto does: a slice ends where its track says so next."""
    names: dict[int, tuple[int, str]] = {}
    found: list[Event] = []
    open_slices: dict[int, list[Event]] = {}
    for _, data in fields(zstandard.ZstdDecompressor().stream_reader(file.read_bytes()).read()):
        packet = dict(fields(data))
        if track := packet.get(60):
            about = dict(fields(track))
            names[about[1]] = (about.get(5, 0), about[2].decode())
            continue
        parts = list(fields(packet[11]))
        event = dict(parts)
        at, stack = packet[8], open_slices.setdefault(event[11], [])
        if event[9] == 2:
            last = stack.pop()
            last["dur"] = at - last["at"]
            continue
        parent, name = names[event[11]]
        owner = names[parent][1] if parent else ""
        new: Event = {"owner": owner, "track": name, "at": at}
        if event[9] == 4:
            [new["value"]] = struct.unpack("<d", event[44])
        else:
            arrows = [int.from_bytes(value, "little") for field, value in parts if field == 47]
            args = json.loads(dict(fields(event[4]))[9])
            new |= {"name": event[23].decode(), "args": args, "arrows": arrows}
            stack.append(new)
        found.append(new)
    assert not any(open_slices.values())
    return found


def load(db: duckdb.DuckDBPyConnection, folder: Path, **options: Any) -> list[Event]:
    file = folder / "trace.pftrace.zst"
    perfetto.export(db, file, **options)
    return read(file)


def test_every_table_with_times_is_shown_or_has_a_reason(served: duckdb.DuckDBPyConnection) -> None:
    timed = rows(
        served,
        """SELECT DISTINCT table_name FROM information_schema.columns
        WHERE column_name LIKE '%\\_ns' ESCAPE '\\' OR table_name IN ('cores', 'records')""",
    )
    assert {name for (name,) in timed} == SHOWN | HIDDEN.keys()


def test_shows_every_row(served: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    events = load(served, tmp_path, from_s=0, to_s=1e5)
    slices = Counter(e["track"].split()[0] for e in events if "name" in e)
    [(host, ops, steps, unread, cores, requests)] = rows(
        served,
        """SELECT (SELECT count(*) FROM events WHERE name <> 'process') + (SELECT count(*) FROM calls), (SELECT count(*) FROM ops),
        (SELECT count(*) FROM replays) + (SELECT count(*) FROM timeline WHERE name = 'wait for host'), (SELECT count(*) FROM unread), (SELECT count(*) FROM cores),
        (SELECT count(*) + count(DISTINCT request) FROM request_waits)""",
    )
    assert slices["thread"] + slices["main"] == host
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
    assert [(sum("value" in e for e in events),)] == values


def test_a_request_shows_what_it_waited_for(served: duckdb.DuckDBPyConnection) -> None:
    ms = f"round((start_ns - {10 * MS}) / 1e3, 1), round((end_ns - {10 * MS}) / 1e3, 1)"
    assert rows(
        served, f"SELECT engine_step, waiting_for, {ms} FROM request_waits ORDER BY start_ns"
    ) == [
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
    shown = "SELECT engine_step, waiting_for, start_ns, end_ns FROM request_waits ORDER BY start_ns"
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
    errors = "SELECT DISTINCT clock_error_ns > 0 FROM request_waits WHERE engine_step = 2"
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
    parts = "SELECT waiting_for, (start_ns / 1e6)::INT FROM request_waits ORDER BY start_ns"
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
    shown = sorted(
        (e["owner"], e["track"], e["name"], e["at"], e["dur"]) for e in events if "name" in e
    )
    expected = sorted(
        rows(
            served,
            """SELECT '' AS owner, 'flight' AS track, 'record test', 0, max(coalesce(end_ns, start_ns)) FROM
              (SELECT start_ns, end_ns FROM timeline UNION ALL SELECT start_ns, end_ns FROM counters)
            UNION ALL SELECT owner, track, name, start_ns, coalesce(end_ns, start_ns) - start_ns FROM timeline
            UNION ALL SELECT 'chip ' || chip || ' Tensix cores', 'core ' || x || ',' || y, label, start_ns, end_ns - start_ns
            FROM core_times(0, 1e18::BIGINT)""",
        )
    )
    assert shown == expected


def test_arrows_lead_from_the_schedule_to_the_chip_and_the_token(
    served: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    ends: dict[int, list[Event]] = {}
    for event in load(served, tmp_path):
        for arrow in event.get("arrows", ()):
            ends.setdefault(arrow, []).append(event)
    assert Counter((start["name"], end["owner"], end["track"]) for start, end in ends.values()) == {
        ("scheduler.schedule", "host process 4242", "thread 1"): 2,
        ("trace.submit", "chip 0", "replays"): 2,
        ("trace.submit", "chip 1", "replays"): 2,
        ("Eager", "chip 0", "ops"): 1,
        ("Eager", "chip 0 Tensix cores", "core 0,0"): 1,
        ("Op1", "chip 0 Tensix cores", "core 0,0"): 2,
        ("Op2", "chip 0 Tensix cores", "core 0,0"): 2,
        ("Op1", "chip 1 Tensix cores", "core 0,0"): 2,
        ("Op2", "chip 1 Tensix cores", "core 0,0"): 2,
        ("model.execute", "engine 4242", "request 1 (a)"): 2,
        ("wait for read", "host process 4242", "thread 1"): 2,
    }
    for start, end in ends.values():
        assert start["at"] <= end["at"]
        if start["name"] == "model.execute" and end["track"].startswith("request"):
            assert end["name"] in {"prefill", "decode"}


def test_window_leaves_out_the_rest(served: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    events = load(served, tmp_path, from_s=0.0195, to_s=0.0205)
    replays = [e for e in events if e.get("name", "").startswith("replay of")]
    assert {e["args"]["replay"] for e in replays} == {2}


def test_slices_are_cut_at_the_ends_of_the_part(
    served: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    events = load(served, tmp_path, from_s=0.004, to_s=0.0195)
    parts = [e for e in events if "name" in e and e["track"] != "flight"]
    assert min(e["at"] for e in parts) == 4 * MS
    assert max(e["at"] + e["dur"] for e in parts) == 19.5 * MS
    [request] = [e for e in parts if e["name"].startswith("TTFT")]
    assert request["args"]["ttft_ms"] == 8.0  # from all of the request


def test_only_a_saved_file_starts_at_its_part(
    served: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    for link, at, dur in (("", 4 * MS, 15.5 * MS), ("http://here/1", 0, None)):
        events = load(served, tmp_path, from_s=0.004, to_s=0.0195, link=link)
        [flight] = [e for e in events if "name" in e and e["track"] == "flight"]
        assert flight["at"] == at
        assert flight["dur"] == (dur or flight["dur"])


def test_save_writes_a_page_that_opens_the_tables(
    served: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    served.close()
    file = tmp_path / "part.pftrace.zst"
    part = ["--from", "0.004", "--to", "0.0195"]
    assert cli.main(["perfetto", "1", *part, "--save", str(file)]) == 0
    assert file.exists()
    page = (tmp_path / "part.html").read_text(encoding="utf-8")
    assert f'location.replace("{perfetto.UI}/#!/?startupCommands=' in page
    assert "RunQueryAndShowTab" in page
    assert "&visStart=4000000&visEnd=19500000" in page


def test_a_core_that_ran_outside_the_part_is_left_out(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    process.replay([Op(1, 1 * MS, 1 * MS)])
    db = open_evidence(collect(process))
    # The op itself reaches into the part, but no core of it does.
    db.execute(f"CREATE TEMP TABLE longer AS SELECT * REPLACE (end_ns + {MS} AS end_ns) FROM ops")
    db.execute("CREATE TEMP VIEW ops AS FROM longer")
    events = load(db, tmp_path, from_s=0.0025, to_s=0.004)
    assert not [e for e in events if e["owner"].endswith("cores") and "name" in e]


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
    assert sum(e.get("name") == "replay of trace 0" for e in events) == 2


def test_a_part_with_too_many_ops_becomes_an_overview(
    process: Process, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process.open_chip()
    for program in (1, 2):
        process.event("scope", program * 100, program * 100 + 50, text="layer 0")
        process.capture(program, "MatmulDeviceOperation", at=program * 100 + 10)
    process.replay([Op(1, 1 * MS, 1 * MS), Op(2, 3 * MS, 1 * MS)])
    monkeypatch.setattr(perfetto, "MOST", 1)
    file = tmp_path / "trace.pftrace.zst"
    db = open_evidence(collect(process))
    trace = perfetto.export(db, file, from_s=0.001, to_s=0.005, link="http://here/1")
    assert trace.left_out == 4  # both on two cores
    assert set(trace.tables) == {"cores_overview", "layers", "host", "replays"}
    events = read(file)
    names = {e["name"] for e in events if "name" in e}
    assert names == {"record test", "replay of trace 0", "layer 0"}
    [step] = [e for e in events if e.get("name") == "replay of trace 0"]
    assert step["args"]["open_this_part"] == "http://here/1?from=0.0000&to=0.0090"
    assert sum(e["track"] == "core 0,0" for e in events) == 2000
    use = f"SELECT x, in_use_pct FROM core_use({1 * MS}, {5 * MS}, parts := 8) WHERE x = 0"
    assert [value for _, value in rows(db, f"{use} ORDER BY start_ns")] == [100, 100, 0, 0] * 2


def tabs(db: duckdb.DuckDBPyConnection, folder: Path) -> dict[str, list[dict[str, Any]]]:
    """Run the query of every tab in Perfetto's own engine."""
    file = folder / "trace.pftrace.zst"
    names = perfetto.export(db, file, from_s=0, to_s=1).tables
    with TraceProcessor(trace=str(file)) as engine:
        return {
            name: [vars(row) for row in engine.query((perfetto.SQL / f"{name}.sql").read_text())]
            for name in names
        }


def test_every_tab_has_rows(
    served: duckdb.DuckDBPyConnection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown = tabs(served, tmp_path)
    monkeypatch.setattr(perfetto, "MOST", 1)
    shown |= tabs(served, tmp_path)
    assert all(shown.values())
    # `served` has no layers. The next test does.
    assert shown.keys() | {"layers"} == {file.stem for file in perfetto.SQL.glob("*.sql")}


def test_the_ops_tab_keeps_programs_of_one_name_apart(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    for program in (1, 2):
        process.event("scope", program * 100, program * 100 + 50, text="layer 0")
        process.capture(program, "MatmulDeviceOperation", at=program * 100 + 10)
    process.replay([Op(1, 1 * MS, 10_000, fpu=5_000), Op(2, 2 * MS, 30_000, fpu=3_000)])
    shown = tabs(open_evidence(collect(process)), tmp_path)
    assert [(layer["layer"], layer["ops"]) for layer in shown["layers"]] == [("layer 0", 2)]
    ops = [
        (o["op"], o["outputs"], o["mean_us"], o["share_pct"], o["fpu_pct"]) for o in shown["ops"]
    ]
    assert ops == [("Matmul", "out 2", 30, 75, 10), ("Matmul", "out 1", 10, 25, 50)]


def test_a_flight_opens_at_its_slowest_moment(
    served: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    slowest = "SELECT what, at_s, ms, usual_ms FROM moments LIMIT 2"
    assert rows(served, slowest) == [("wait for step", 0.01, 10.0, 8.5), ("queue", 0.002, 1.0, 1.0)]
    file = tmp_path / "trace.pftrace.zst"
    assert perfetto.export(served, file).view == (
        5_013_000,
        24_997_000,
    )  # half its length around it
    assert perfetto.export(served, file, from_s=0.001, to_s=0.002).view == (1 * MS, 2 * MS)


def test_long_replays_are_the_moments_without_requests(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    for replay in range(1, 12):
        late = 5 * MS if replay > 10 else 0
        process.replay([Op(1, replay * MS + late, 500, replay=replay)])
    assert ask(process, "SELECT what, at_s, ms, usual_ms FROM moments") == [
        ("replay of trace 0", 0.01, 6.0, 1.0)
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
    assert dict(
        fields(zstandard.ZstdDecompressor().stream_reader(get(timeline["trace"])).read())
    ).keys() == {1}  # only packets
    assert json.loads(get("/1/timeline?from=0.001&to=0.02")) == timeline
    for path in ("/2", "/1/run.json", "/1/trace-0.pftrace.zst", "/../1", "/1/timeline?from=x"):
        with pytest.raises(urllib.error.HTTPError, match="404"):
            get(path)
