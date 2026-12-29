"""The timeline in Perfetto: nothing missing, times right, and arrows that connect."""

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import pytest
from conftest import Op, Process, collect, rows
from duckdb import DuckDBPyConnection as Connection
from perfetto.trace_processor import TraceProcessor
from starlette.testclient import TestClient

from tt_pilot import perfetto, server
from tt_pilot.database import open_flights
from tt_pilot.flight import Flight

MS = 1_000_000
type Event = dict[str, Any]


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
    return open_flights([collect(process)])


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


def drawn(process: Process, folder: Path) -> Connection:
    """Return the tables of a flight together with the views that the export adds."""
    db = open_flights([collect(process)])
    perfetto.export(db, folder / "trace")
    return db


def test_shows_every_row(served: Connection, tmp_path: Path) -> None:
    events = load(served, tmp_path)
    slices = Counter(e["track"].split()[0] for e in events if "name" in e)
    [(host, ops, steps, unread, cores, requests)] = rows(
        served,
        """SELECT (SELECT count(*) FROM events WHERE name <> 'process') + (SELECT count(*) FROM calls), (SELECT count(*) FROM ops),
        (SELECT count(*) FROM replays) + (SELECT count(*) FROM timeline WHERE name = 'wait for host'), (SELECT count(*) FROM unread), (SELECT count(*) FROM cores),
        (SELECT count(*) FROM request_waits)""",
    )
    assert slices["thread"] + slices["main"] == host
    assert slices["ops"] + slices["background"] == ops == 9
    assert slices["replays"] == steps == 6
    assert slices["missing"] == unread
    assert slices["core"] == cores == 18
    assert slices["request"] == requests
    assert slices["engine_steps"] == 2
    query = "SELECT count(*) + (SELECT count(*) FROM chip_use(0, 1e18::BIGINT)) FROM counters WHERE value IS NOT NULL"
    values = rows(served, query)
    assert [(sum("value" in e for e in events),)] == values


def test_a_request_shows_what_it_waited_for(served: Connection) -> None:
    ms = f"round((start_ns - {10 * MS}) / 1e3, 1), round((end_ns - {10 * MS}) / 1e3, 1)"
    assert rows(served, f"SELECT engine_step, name, {ms} FROM request_waits ORDER BY start_ns") == [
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
    shown = "SELECT engine_step, name, start_ns, end_ns FROM request_waits ORDER BY start_ns"
    assert rows(open_flights([collect(process)]), shown) == [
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
    db = open_flights([collect(process)])
    shown = f"SELECT name, (start_ns - {10 * MS}) / 1e3, (end_ns - {10 * MS}) / 1e3 FROM request_waits WHERE engine_step = 2 ORDER BY 2"
    assert rows(db, shown)[-2:] == [
        ("decode + prefill chunk", 0.5, 1000.9),
        ("wait for read", 1000.9, 31000.0),
    ]
    errors = "SELECT DISTINCT clock_error_ns > 0 FROM request_waits WHERE engine_step = 2"
    assert rows(db, errors) == [(True,)]  # the ends of a part come from a chip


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
    parts = "SELECT name, (start_ns / 1e6)::INT FROM request_waits ORDER BY start_ns"
    assert rows(open_flights([collect(process)]), parts) == [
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
            """SELECT '' AS owner, 'flight' AS track, 'test', 0, max(coalesce(end_ns, start_ns)) FROM
              (SELECT start_ns, end_ns FROM timeline UNION ALL SELECT start_ns, end_ns FROM counters)
            UNION ALL SELECT owner, track, name, start_ns, coalesce(end_ns, start_ns) - start_ns FROM timeline
            UNION ALL SELECT 'chip ' || chip || ' Tensix cores', 'core ' || x || ',' || y, label, start_ns, end_ns - start_ns
            FROM core_times(0, 1e18::BIGINT, 0, 1000)""",
        )
    )
    assert shown == expected


def test_arrows_lead_from_the_host_to_the_op_and_its_last_core(
    served: Connection, tmp_path: Path
) -> None:
    arrows = [(start, end) for start in load(served, tmp_path) for end in start.get("to", ())]
    assert Counter((start["name"], end["owner"], end["track"]) for start, end in arrows) == {
        ("trace.submit", "chip 0", "replays"): 2,
        ("trace.submit", "chip 1", "replays"): 2,
        ("Eager", "chip 0", "ops"): 1,
        ("Eager", "chip 0 Tensix cores", "core 0,0"): 1,
        ("Op1", "chip 0 Tensix cores", "core 0,0"): 2,
        ("Op2", "chip 0 Tensix cores", "core 0,0"): 2,
        ("Op1", "chip 1 Tensix cores", "core 0,0"): 2,
        ("Op2", "chip 1 Tensix cores", "core 0,0"): 2,
    }
    for start, end in arrows:
        assert start["at"] <= end["at"]


def test_window_leaves_out_the_rest(served: Connection, tmp_path: Path) -> None:
    events = load(served, tmp_path, from_s=0.0195, to_s=0.0205)
    replays = [e for e in events if e.get("name") == "trace 0" and e["track"] == "replays"]
    assert {e["args"]["replay"] for e in replays} == {2}


def test_slices_are_cut_at_the_ends_of_the_part(served: Connection, tmp_path: Path) -> None:
    events = load(served, tmp_path, from_s=0.004, to_s=0.0195)
    parts = [e for e in events if "name" in e and e["track"] != "flight"]
    assert min(e["at"] for e in parts) == 4 * MS
    assert max(e["at"] + e["dur"] for e in parts) == 19.5 * MS
    # The flight begins where it began, so a part has the ruler of the whole flight.
    [flight] = [e for e in events if "name" in e and e["track"] == "flight"]
    assert (flight["at"], flight["at"] + flight["dur"]) == (0, 19.5 * MS)
    [step] = [e for e in parts if e["track"] == "engine_steps"]
    assert step["args"]["engine_step"] == 1


def test_a_core_that_ran_outside_the_part_is_left_out(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    process.replay([Op(1, 1 * MS, 1 * MS)])
    db = open_flights([collect(process)])
    # The op itself reaches into the part, but no core of it does.
    db.execute(f"CREATE TEMP TABLE longer AS SELECT * REPLACE (end_ns + {MS} AS end_ns) FROM ops")
    db.execute("CREATE OR REPLACE TEMP VIEW ops AS FROM longer")
    events = load(db, tmp_path, from_s=0.0025, to_s=0.004)
    assert not [e for e in events if e["owner"].endswith("cores") and "name" in e]


def test_ops_of_a_layer_lie_inside_it(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    for program, layer in ((1, 0), (2, 0), (3, 1)):
        process.event("scope", program * 100, program * 100 + 50, text=f"layer {layer}")
        process.capture(program, "MatmulDeviceOperation", at=program * 100 + 10)
    for replay in (1, 2):
        process.replay([Op(p, replay * MS + p * 1000, 900, replay=replay) for p in (1, 2, 3)])
    db = drawn(process, tmp_path)
    layers = f"""SELECT name, start_ns % {MS}, end_ns % {MS}, (detail->>'ops')::INT FROM timeline
        WHERE track = 'ops' AND name LIKE 'layer%' ORDER BY start_ns"""
    assert rows(db, layers) == [("layer 0", 1000, 2900, 2), ("layer 1", 3000, 3900, 1)] * 2


def test_use_of_a_chip_adds_ops_that_overlap(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    for program in (1, 2):
        process.capture(program, "MatmulDeviceOperation")
    process.replay([Op(1, 1000, 1000), Op(2, 1500, 1000)])
    use = "SELECT start_ns, value FROM chip_use(0, 1e18::BIGINT) WHERE counter = 'Tensix cores in use' ORDER BY 1"
    shown = rows(drawn(process, tmp_path), use)
    assert shown == [(1000, 100), (1500, 200), (2000, 100), (2500, 0)]


def test_a_step_without_an_end_still_shows(process: Process, tmp_path: Path) -> None:
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    process.replay([Op(1, 10_000, 500)])
    process.replay([Op(1, 20_000, 500, replay=2)], records=5, read=False)
    db = open_flights([collect(process)])
    events = load(db, tmp_path)
    assert sum(e.get("name") == "trace 0" for e in events) == 2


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
    db = drawn(process, tmp_path)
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
    waits = "SELECT detail->>'wait_for_host_us' FROM timeline WHERE name = 'trace 1' AND track = 'replays' ORDER BY start_ns"
    assert rows(db, waits)[0] == ("1308199.501",)


def test_the_tables_of_a_workload_are_drawn(process: Process, tmp_path: Path) -> None:
    """A row with an end is a slice, and without one every number is a counter."""
    flight = collect(process)
    folder = flight.tables
    folder.mkdir(exist_ok=True)
    (folder / "phases.csv").write_text(
        "name,track,start_ns,end_ns,games\nselfplay,round 1,1000,5000,64\n"
    )
    (folder / "memory.csv").write_text("start_ns,used_gb,limit_gb\n1000,1.5,12\n3000,2.5,12\n")
    events = load(open_flights([flight]), tmp_path)
    [phase] = [e for e in events if e["owner"] == "phases"]
    assert (phase["track"], phase["name"], phase["at"], phase["dur"], phase["args"]["games"]) == (
        "round 1",
        "selfplay",
        1000,
        4000,
        64,
    )
    memory = [(e["track"], e["at"], e["value"]) for e in events if e["owner"] == "memory"]
    assert sorted(memory) == [
        ("limit_gb", 1000, 12),
        ("limit_gb", 3000, 12),
        ("used_gb", 1000, 1.5),
        ("used_gb", 3000, 2.5),
    ]


def test_too_many_slices_leave_out_the_cores(
    served: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(perfetto, "MOST", 1)
    served.close()
    file = perfetto.trace(Flight.find())
    assert file.name.endswith("-without-cores.pftrace.zst")
    events = read(file)
    assert not [e for e in events if e["owner"].endswith("cores")]
    # The mean of each millisecond adds up to the same work as the exact values of a short part.
    use = [e["value"] for e in events if e["track"] == "Tensix cores in use, mean of 1 ms"]
    assert max(use) < 1
    with open_flights([Flight.find()]) as db:
        load(db, file.parent)
        exact = "SELECT start_ns, value, lead(start_ns) OVER (PARTITION BY chip ORDER BY start_ns) AS stop FROM chip_use(0, 1e18::BIGINT) WHERE counter = 'Tensix cores in use'"
        [(area,)] = db.execute(
            f"SELECT sum(value * (stop - start_ns)) / 1e6 FROM ({exact})"
        ).fetchall()
    assert sum(use) == pytest.approx(area, abs=0.02)
    assert {e["name"] for e in events if e["track"] == "Tensix cores"} == {
        "left out by tt-pilot, open a shorter part to see them"
    }
    assert perfetto.trace(Flight.find()) == file
    linked = read(perfetto.trace(Flight.find(), here="http://localhost:9002/"))
    parts = {e["args"].get("open_this_part") for e in linked if e["track"] == "replays"}
    assert parts
    assert all("http://localhost:9002/1/perfetto?from=" in str(part) for part in parts)
    with pytest.raises(LookupError, match="an end after its start"):
        perfetto.trace(Flight.find(), 2, 1)


def test_a_flight_is_named_by_its_note_and_keeps_its_command(
    process: Process, tmp_path: Path
) -> None:
    process.event("process", 5 * MS, 5 * MS, (123, 100, 0, 0))
    flight = collect(process)
    flight.note = "PPO R500"
    flight.command = ["train", "/a/long/path/model.safetensors"]
    flight.save()
    events = load(open_flights([flight]), tmp_path, from_s=0.004, to_s=0.006)
    [label] = [e for e in events if e["track"] == "flight"]
    assert (label["name"], label["args"]["command"]) == (
        flight.note,
        "train /a/long/path/model.safetensors",
    )
    assert label["at"] + label["dur"] == 6 * MS


def test_serves_flights_and_nothing_else(served: Connection) -> None:
    served.close()
    second = Flight.create(["other"], note="b")
    second.finish(1)
    client = TestClient(server.app, base_url="http://127.0.0.1")

    def get(path: str) -> Any:
        response = client.get(path)
        response.raise_for_status()
        return response.json() if "json" in response.headers["content-type"] else response.content

    listed = get("/api/flights")
    assert listed["card"] == []
    assert [(f["flight"], f["command"], f["state"]) for f in listed["flights"]] == [
        (2, "other", "failed"),
        (1, "test", "done"),
    ]
    assert get("/api/1")["recorded"]
    for page in ("/", "/1", "/1,2", "/history", "/1/tables"):
        assert b"<title>" in get(page)
    for file in ("app.js", "app.css"):
        assert get(f"/assets/{file}")

    # The page asks what the command line asks, and both leave the same history.
    result = get("/api/1/query?sql=replays")
    assert len(result["rows"]) == 4
    assert get("/api/1,2/query?sql=SELECT flight, count(*) FROM replays GROUP BY 1")["rows"] == [
        [1, 4]
    ]
    get("/api/1/query?sql=ops&unasked=1")  # the page asks this by itself
    asked = get("/api/1/history")
    assert [row["sql"] for row in asked] == [
        "SELECT flight, count(*) FROM replays GROUP BY 1",
        "FROM replays",
    ]
    assert (
        len(json.loads(get(f"/api/1/history?asked={asked[1]['asked_realtime_ns']}")["rows"])) == 4
    )
    tables = {table["name"]: table for table in get("/api/1/tables")}
    assert tables["requests"]["source"] == "serving"
    assert not tables["requests"]["empty"]
    assert {row["kind"] for row in get("/api/1,1/compare")} == {"trace", "op"}
    assert get("/api/1,2/compare") == []  # flight 2 recorded nothing

    assert client.put("/api/1/note", content="slow reads").json()["note"] == "slow reads"
    another_site = {"sec-fetch-site": "cross-site"}
    assert client.put("/api/1/note", content="x", headers=another_site).status_code == 400
    assert client.get("/api/1/query?sql=ops", headers=another_site).status_code == 400
    assert Flight.find("1").note == "slow reads"

    viewer = client.get("/perfetto/")
    assert b"frontend_bundle.js" in viewer.content
    assert "connect-src 'self'" in viewer.headers["content-security-policy"]
    # The address of a flight leads to Perfetto, which asks for the trace.
    # The form of the page sends the fields that somebody left empty too.
    assert "from" not in client.get("/1/perfetto?from=&to=").text
    for query, first, last in (("from=0.001&to=0.02", 1, 20), ("at=0.01-0.012", 8.5, 13.5)):
        moved = re.search(r"replace\((.*)\)", client.get(f"/1/perfetto?{query}").text)
        page, _, options = json.loads(moved[1] if moved else "").partition("#!/?")
        opened = dict(parse_qsl(options))
        assert page == "/perfetto/"
        assert (opened["visStart"], opened["visEnd"]) == (str(int(first * MS)), str(int(last * MS)))
        assert opened["url"] == "http://127.0.0.1/api/1/perfetto/Flight 1" + (
            f"?{query}" if "from" in query else ""
        )
        assert get(opened["url"]).startswith(b"\x28\xb5\x2f\xfd")  # zstd
    for path in (
        "/api/3",
        "/api/1/perfetto/x?from=x",
        "/api/1/perfetto/x?from=2&to=1",
        "/1/perfetto?from=2&to=1",
        "/api/1/query?sql=DROP VIEW ops",
        "/perfetto/..%2Fflight.json",
        "/assets/..%2F..%2Fserver.py",
    ):
        assert client.get(path).status_code in (400, 404), path
    assert client.get("/api/flights", headers={"host": "example.com"}).status_code == 400
