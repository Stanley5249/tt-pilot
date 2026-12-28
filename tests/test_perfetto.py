"""The timeline in Perfetto: nothing missing, times right, and arrows that connect."""

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from conftest import Op, Process, ask, collect, rows
from perfetto.trace_processor import TraceProcessor
from starlette.testclient import TestClient

from tt_pilot import cli, perfetto, server
from tt_pilot.evidence import open_evidence
from tt_pilot.history import Connection

MS = 1_000_000
type Event = dict[str, Any]

SHOWN = {"calls", "chip_use", "clock", "counters", "cores", "events", "firmware", "flows", "moments", "ops", "replays", "telemetry", "timeline", "request_waits", "unread"}  # fmt: skip
HIDDEN = {
    "arrows": "drawn as arrows",
    "chips": "one moment per chip, before its first row",
    "commands": "command spans in events",
    "submissions": "trace submissions in events",
    "coverage": "a statistic, and `unread` has its time",
    "eager_calls": "calls outside traces, grouped by model execution",
    "first_token": "summary of the request, chip and op tracks",
    "model_runs": "model.execute spans in events",
    "engine_steps": "joins scheduler.schedule and model.execute of events",
    "raw_events": "events and calls",
    "readings": "raw words of the counters",
    "records": "cores",
    "register_rows": "raw words of the counters",
    "request_life": "arrival and scheduling times on the request tracks",
    "request_steps": "joins tokens and replays, which arrows connect",
    "reported": "a statistic, and `unread` has its time",
    "requests": "a statistic of the request tracks",
    "run": "one row",
    "sources": "what the host reads",
    "step_work": "joins events and replays, which arrows connect",
    "steady_replays": "replays without capture gaps",
    "whole_replays": "a part of replays",
    "window_replays": "a statistic",
    "tokens": "request_waits",
    "windows": "the commands and phases of events",
}


@pytest.fixture
def served(process: Process) -> Connection:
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


def read(file: Path) -> list[Event]:
    """Read slices and counters with Perfetto's own engine. `to` holds the slices that its arrows reach."""
    place = "t.name AS track, coalesce(p.name, '') AS owner FROM {} JOIN track t ON t.id = track_id LEFT JOIN track p ON p.id = t.parent_id"
    with TraceProcessor(trace=str(file)) as engine:

        def ask(query: str) -> list[Event]:
            return [vars(row) for row in engine.query(query)]

        slices = ask(f"SELECT s.id, s.name, ts AS at, dur, arg_set_id, {place.format('slice s')}")
        by_id = {e["id"]: e | {"args": {}, "to": []} for e in slices}
        for arg in ask("SELECT s.id, key, a.int_value, string_value, real_value FROM slice s JOIN args a USING (arg_set_id)"):  # fmt: skip
            values = (arg["int_value"], arg["string_value"], arg["real_value"])
            name = arg["key"].removeprefix("debug.args.")
            by_id[arg["id"]]["args"][name] = next((v for v in values if v is not None), None)
        for arrow in ask("SELECT slice_out, slice_in FROM flow"):
            by_id[arrow["slice_out"]]["to"].append(by_id[arrow["slice_in"]])
        assert all(e["dur"] >= 0 for e in by_id.values())  # each slice ends
        return [*by_id.values(), *ask(f"SELECT ts AS at, value, {place.format('counter')}")]


def load(db: Connection, folder: Path, **options: Any) -> list[Event]:
    file = folder / "trace.pftrace.zst"
    perfetto.export(db, file, **options)
    return read(file)


def test_every_table_with_times_is_shown_or_has_a_reason(served: Connection) -> None:
    timed = rows(
        served,
        """SELECT DISTINCT table_name FROM information_schema.columns
        WHERE column_name LIKE '%\\_ns' ESCAPE '\\' OR table_name IN ('cores', 'records')""",
    )
    assert {name for (name,) in timed} == SHOWN | HIDDEN.keys()


def test_shows_every_row(served: Connection, tmp_path: Path) -> None:
    events = load(served, tmp_path)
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


def test_a_request_shows_what_it_waited_for(served: Connection) -> None:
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


def test_an_engine_step_tells_how_busy_the_chips_were(served: Connection) -> None:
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


def test_times_match_the_recording(served: Connection, tmp_path: Path) -> None:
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
    served: Connection, tmp_path: Path
) -> None:
    arrows = [(start, end) for start in load(served, tmp_path) for end in start.get("to", ())]
    assert Counter((start["name"], end["owner"], end["track"]) for start, end in arrows) == {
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
    for start, end in arrows:
        assert start["at"] <= end["at"]
        if start["name"] == "model.execute" and end["track"].startswith("request"):
            assert end["name"] in {"prefill", "decode"}


def test_window_leaves_out_the_rest(served: Connection, tmp_path: Path) -> None:
    events = load(served, tmp_path, from_s=0.0195, to_s=0.0205)
    replays = [e for e in events if e.get("name", "").startswith("replay of")]
    assert {e["args"]["replay"] for e in replays} == {2}


def test_slices_are_cut_at_the_ends_of_the_part(served: Connection, tmp_path: Path) -> None:
    events = load(served, tmp_path, from_s=0.004, to_s=0.0195)
    parts = [e for e in events if "name" in e and e["track"] != "flight"]
    assert min(e["at"] for e in parts) == 4 * MS
    assert max(e["at"] + e["dur"] for e in parts) == 19.5 * MS
    [request] = [e for e in parts if e["name"].startswith("TTFT")]
    assert request["args"]["ttft_ms"] == 8.0  # from all of the request


def test_only_a_saved_file_starts_at_its_part(served: Connection, tmp_path: Path) -> None:
    for link, at, dur in (("", 4 * MS, 15.5 * MS), ("http://here/1", 0, 19.5 * MS)):
        events = load(served, tmp_path, from_s=0.004, to_s=0.0195, link=link)
        [flight] = [e for e in events if "name" in e and e["track"] == "flight"]
        assert flight["at"] == at
        assert flight["dur"] == dur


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


def tabs(db: Connection, folder: Path) -> dict[str, list[dict[str, Any]]]:
    """Run the query of every tab in Perfetto's own engine."""
    file = folder / "trace.pftrace.zst"
    names = perfetto.export(db, file, from_s=0, to_s=2).tables
    with TraceProcessor(trace=str(file)) as engine:
        return {
            name: [vars(row) for row in engine.query((perfetto.SQL / f"{name}.sql").read_text())]
            for name in names
        }


def test_every_tab_has_rows(
    served: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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


def test_a_flight_opens_at_its_slowest_moment(served: Connection, tmp_path: Path) -> None:
    slowest = "SELECT what, at_s, ms, usual_ms FROM moments LIMIT 2"
    assert rows(served, slowest) == [("wait for step", 0.01, 10.0, 8.5), ("queue", 0.002, 1.0, 1.0)]
    file = tmp_path / "trace.pftrace.zst"
    assert perfetto.export(served, file).view == (
        5_013_000,
        24_997_000,
    )  # half its length around it
    assert perfetto.export(served, file, from_s=0.001, to_s=0.002).view == (1 * MS, 2 * MS)


def test_period_ends_at_the_next_replay_on_this_chip(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    process.capture(1, "Matmul")
    for replay, at, duration in [
        (1, MS, 11_800_000),
        (2, 1321 * MS, 20 * MS),
        (3, 1341 * MS, MS),
        (4, 1343 * MS, MS),
        (5, 1345 * MS, MS),
    ]:
        process.replay([Op(1, at, duration, replay=replay)], trace=replay % 2, sent=replay != 4)
    flight = collect(process)
    db = open_evidence(flight)
    assert rows(
        db,
        "SELECT period_ns, ns, next_trace, wait_for_host_ns, next_queued_ns FROM replays ORDER BY replay",
    ) == [
        (1320 * MS, 11_800_000, 0, 1_308_199_501, 499),
        (20 * MS, 20 * MS, 1, 0, 499),
        (2 * MS, MS, None, None, None),
        (2 * MS, MS, 1, 999_501, 499),
        (None, MS, None, None, None),
    ]
    assert "submission gap 1,308.200 ms" in flight.headline
    assert rows(
        db,
        "SELECT detail->>'next_replay', detail->>'wait_for_host_us' FROM timeline WHERE name = 'replay of trace 1' ORDER BY start_ns",
    )[0] == ("2", "1308199.501")
    shown = tabs(db, tmp_path)["replays"]
    assert any(row["median_wait_for_host_ms"] == 1308.2 for row in shown)


def test_long_replays_are_the_moments_without_requests(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    for replay in range(1, 12):
        late = 5 * MS if replay > 10 else 0
        process.replay([Op(1, replay * MS + late, 500, replay=replay)])
    assert ask(process, "SELECT what, at_s, ms, usual_ms FROM moments") == [
        ("trace 0 period", 0.01, 6.0, 1.0)
    ]


def test_only_serve_starts_the_page(served: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    served.close()
    paths: list[str] = []
    monkeypatch.setattr(server, "serve", paths.append)
    assert cli.main(["log"]) == 0
    assert cli.main(["serve"]) == 0
    assert cli.main(["serve", "latest", "--from", "0.1", "--to", "0.2"]) == 0
    assert cli.main(["serve", "1", "--to", "0"]) == 2
    assert paths == ["", "/1?from=0.1&to=0.2"]


def test_serves_flights_and_nothing_else(served: Connection) -> None:
    served.close()

    client = TestClient(server.app)

    def get(path: str) -> bytes:
        response = client.get(path)
        response.raise_for_status()
        assert response.headers["cache-control"] == "no-store"
        return response.content

    for asset in ("/history", "/1?timeline"):
        assert get(asset)
    [flight] = json.loads(get("/flights"))
    assert (flight["flight"], flight["command"], flight["status"]) == (1, "record test", "complete")
    assert flight["moments"][0]["what"] == "wait for step"
    assert b"<title>" in get("/")
    assert b"<title>" in get("/1")
    viewer = client.get("/perfetto/")
    assert b"frontend_bundle.js" in viewer.content
    assert "connect-src 'self'" in viewer.headers["content-security-policy"]
    assert client.get("/perfetto/..%2Frun.json").status_code == 404
    result = json.loads(get("/1/query?view=replays"))
    events = json.loads(get("/activity"))
    assert events[0]["request"] == "replays"
    assert events[0]["source"] == "Browser"
    assert events[0]["agent"] is None
    assert json.loads(get("/activity")) == events
    saved = json.loads(get(f"/activity/{events[0]['id']}"))
    assert saved["rows"] == result["rows"]
    assert saved["columns"] == result["columns"]
    overview = json.loads(get("/1/query?view=overview"))
    assert overview["view"] == "first_token"
    chips = [dict(zip(overview["columns"], row, strict=True)) for row in overview["rows"]]
    assert [(r["chip"], r["ttft_ms"], r["prefill_ms"]) for r in chips] == [
        (0, 8.009, 7.009),
        (1, 8.009, 7.009),
    ]
    assert len(result["rows"]) == 4
    assert "next_queued_ns" in result["columns"]
    assert "limited_by" in json.loads(get("/1/query?view=limits"))["columns"]
    part = json.loads(get("/1/download?from=0.004&to=0.0195"))
    assert get(part["trace"]).startswith(b"\x28\xb5\x2f\xfd")
    page = part["opener"]
    assert f'location.replace("{perfetto.UI}/#!/?startupCommands=' in page
    assert "RunQueryAndShowTab" in page
    assert "&visStart=4000000&visEnd=19500000" in page
    timeline = json.loads(get("/1/timeline?from=0.001&to=0.02"))
    assert timeline["title"] == "1 record test"
    assert timeline["address"].startswith("/perfetto/#!/")
    assert "&ts=" not in timeline["address"]
    assert "&visStart=1000000&visEnd=20000000" in timeline["address"]
    assert get(timeline["trace"]).startswith(b"\x28\xb5\x2f\xfd")  # zstd
    assert json.loads(get("/1/timeline?from=0.001&to=0.02")) == timeline
    for path in (
        "/2",
        "/1/query?view=run.json",
        "/1/run.json",
        "/1/trace-0.pftrace.zst",
        "/1/..%2Frun.json",
        "/1/timeline?from=x",
    ):
        assert client.get(path).status_code == 404


def test_flight_label_uses_note_and_keeps_command(process: Process, tmp_path: Path) -> None:
    process.event("process", 5 * MS, 5 * MS, (123, 100, 0, 0))
    flight = collect(process)
    flight.note = "PPO R500"
    flight.command = ["train", "/a/long/path/model.safetensors"]
    flight.save()
    with open_evidence(flight) as db:
        events = load(db, tmp_path, from_s=0.004, to_s=0.006, link="http://here/1")
    [label] = [e for e in events if e["track"] == "flight"]
    assert label["name"] == flight.note
    assert label["args"]["command"] == "record train /a/long/path/model.safetensors"
    assert label["at"] + label["dur"] == 6 * MS
