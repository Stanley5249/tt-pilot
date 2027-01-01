import io
import json
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import duckdb
import pytest
from conftest import Op, Process, ask, collect, new_flight, rows, workload

from tt_pilot.cli import main
from tt_pilot.database import ABOUT, MEANINGS, SERVING, open_flights, tables
from tt_pilot.database import ask as ask_flight
from tt_pilot.flight import Flight
from tt_pilot.hang import Wait


def step(replay: int, at: int, *cycles: int, gap: int = 100) -> list[Op]:
    """Run programs 1, 2, ... after each other."""
    ops = []
    for program, length in enumerate(cycles, start=1):
        ops.append(Op(program, start=at, cycles=length, replay=replay))
        at += length + gap
    return ops


def test_own_time_and_gaps_add_up_to_the_replay(process: Process) -> None:
    workload(process, [Op(1, 10_000, 1000), Op(2, 10_400, 1000), Op(3, 12_000, 500)])
    db = open_flights([collect(process)])
    assert rows(db, "SELECT own_ns, idle_before_ns FROM ops ORDER BY start_ns") == [
        (1000, 0),
        (400, 0),
        (500, 600),
    ]
    assert rows(db, "SELECT ns, complete FROM replays") == [(2500, True)]


def test_the_first_op_of_a_segment_owns_nothing_unless_it_opens_the_trace(process: Process) -> None:
    workload(process, step(1, 10_000, 500, 500))
    late = step(2, 20_000, 500, 500)
    process.replay(late, read=False)
    process.ops([Op(2, late[1].start, 500, replay=2, segment=1)])
    assert ask(process, "SELECT replay, call, own_ns, idle_before_ns FROM ops ORDER BY ALL") == [
        (1, 1, 500, 0), (1, 2, 500, 100), (2, 2, None, None),
    ]  # fmt: skip


def test_a_replay_is_complete_when_every_record_arrived(process: Process) -> None:
    workload(process, step(1, 10_000, 500, 500))
    partial = step(2, 20_000, 500, 500)
    process.replay(partial, read=False)
    process.ops(partial[:1])
    process.replay(step(3, 30_000, 500, 900), read=False)
    assert ask(process, "SELECT complete, ns FROM replays ORDER BY replay") == [
        (True, 1100),
        (False, 1100),
        (False, 1500),
    ]


def test_ops_after_a_trace_do_not_belong_to_its_replay(process: Process) -> None:
    workload(process, *(step(replay, 10_000 * replay, 500) for replay in (1, 2, 3)))
    process.capture(9, "Eager", trace=None)
    for replay, read in ((4, True), (5, False)):
        at = 10_000 * replay
        process.replay(
            [*step(replay, at, 500), Op(9, start=at + 3000, cycles=500, replay=replay)], read=read
        )
    steps = ask(process, "SELECT ns, ops, complete FROM replays ORDER BY replay")
    assert steps == [*[(500, 1, True)] * 4, (None, None, False)]


def test_eager_tail_on_every_replay(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Target")
    process.capture(2, "Eager", trace=None)
    for i in range(1, 4):
        process.replay(step(i, i * 10000, 500, 800), read=i != 2)
    assert ask(
        process,
        "SELECT ns, wait_for_host_ns, after_last_op_ns, inferred_size FROM replays ORDER BY replay",
    ) == [
        (500, 9001, 900, False),
        (None, None, None, False),
        (500, None, 900, False),
    ]


@pytest.mark.parametrize("last_ns", [0, 5])
def test_chip_lost_before_telemetry(process: Process, last_ns: int) -> None:
    workload(process, step(1, 10_000, 500))
    process.open_chip(1)
    process.row("telemetry", time_ns=10**9, composed=2, read=2)
    process.define(
        kind="unreadable", opening=0, chip=1, time_ns=7, last_ns=last_ns, text="no answer"
    )
    db = open_flights([collect(process)])
    assert rows(db, "SELECT written, lost, error FROM coverage WHERE chip = 1") == [
        (None, None, "no answer")
    ]


def test_coverage_names_the_chip_and_cores_that_lost_records(process: Process) -> None:
    workload(process, step(1, 10_000, 500))
    process.open_chip(1)
    for replay in (1, 2, 3):
        process.ops(step(replay, 10_000 * replay, 500))
    process.indexes[0, 1] += 5  # the cores overwrote these before the host came
    process.ops(step(4, 40_000, 500))
    process.row("telemetry", time_ns=10**9, composed=1)
    process.row("telemetry", time_ns=2 * 10**9, composed=15, read=10, overwritten=4, invalid=1)
    process.row("telemetry", time_ns=10**9, composed=8, read=8, chip=1)
    process.define(kind="unreadable", opening=0, chip=1, time_ns=7, last_ns=5, text="no answer")
    db = open_flights([collect(process)])
    assert rows(
        db,
        "SELECT chip, written, stored, lost, lost_pct, removed, error FROM coverage WHERE source = 'ops'",
    ) == [(0, 15, 10, 5, 33.33, 0, None), (1, 8, 0, 0, 0, 8, "no answer")]


def test_both_chips_have_replays_of_their_own(process: Process) -> None:
    workload(process, [Op(1, 10_000, 500)])
    process.open_chip(1)
    process.replay([Op(1, 10_000, 900, chip=1)], sent=False)
    db = open_flights([collect(process)])
    assert rows(db, "SELECT chip, ns FROM replays ORDER BY chip") == [(0, 500), (1, 900)]
    assert rows(db, "SELECT own_us FROM trace_ops WHERE chip = 1") == [(0.9,)]


def test_the_definition_says_how_many_cores_an_op_has(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Wide", cores=4)
    process.ops([Op(1, start=10_000, cycles=500, cores=3)])
    assert ask(process, "SELECT whole FROM ops") == [(False,)]


def test_ops_tell_how_coarse_their_times_are(process: Process) -> None:
    workload(process, [Op(1, 10_000, 1000), Op(2, 20_000, 10_000_000, brisc=(9_000_000, 255, 0))])
    assert ask(
        process, "SELECT resolution_cycles, brisc_buffer, buffer_share FROM ops ORDER BY call"
    ) == [(1, 0, None), (256, 0, 0.0)]


def test_places_replays_after_their_submission(process: Process) -> None:
    workload(process, step(1, 10_000, 500), step(2, 20_000, 500))
    db = open_flights([collect(process)])
    found = rows(db, "SELECT queued_ns, wait_for_host_ns, period_ns FROM replays ORDER BY replay")
    assert found == [(499, 19_501 - 10_500, 10_000), (499, None, None)]


def test_follows_a_request_through_the_engine(process: Process) -> None:
    ms = 1_000_000
    process.event("request.arrived", 1, args=(100,), text="a")
    process.event("request.scheduled", 1 * ms, args=(0, 100, 40, 100), text="a")
    # A prefill step for `a`, a decode step, a decode step beside another prefill, and a decode step.
    steps = [
        (11, "0:40-100", 0, 1, 60),
        (21, "0:100-101d", 1, 0, 0),
        (61, "0:101-102d 1:0-512", 1, 1, 512),
        (71, "0:102-103d", 1, 0, 0),
    ]
    for number, (end, text, decodes, prefills, tokens) in enumerate(steps):
        process.event(
            "model.execute",
            (end - 9) * ms,
            (end - 1) * ms,
            (number, decodes, prefills, tokens),
            text,
        )
        process.event("runner.read_tokens", (end - 1) * ms, end * ms, (number,))
    process.event("request.released", 72 * ms, text="a")
    db = open_flights([collect(process)])
    columns = "cached, prefilled, output, queue_ms, ttft_ms, token_ms, worst_token_ms, released_ns"
    assert rows(db, f"SELECT {columns} FROM requests") == [
        (40, 60, 4, 1.0, 11.0, 10.0, 40.0, 72 * ms)
    ]


def engine_step(process: Process, number: int, at: int, end: int) -> None:
    """Record a step that decodes a token of the request in slot 0."""
    process.event("runner.execute", at, end, (number,))
    process.event("model.execute", at, end, (number, 1, 0, 0), f"0:{number}-{number + 1}d")
    process.event("runner.read_tokens", end, end + 1000, (number,))


def test_a_changing_clock_widens_the_error_of_a_slow_chip(process: Process) -> None:
    # Two thirds of the run are slow, so the usual clock is the slow one.
    process.open_chip(slow_from=33_000_000, slow=2)
    process.capture(1, "AOperation")
    process.replay([Op(1, 10_000_000, 500, replay=1)])
    process.replay([Op(1, 50_000_000, 500, replay=2)])
    fast, slow = ask(process, "SELECT clock_error_ns FROM ops ORDER BY start_ns")
    assert fast == (1,)
    assert slow[0] == pytest.approx(67_000_000, rel=0.01)


def test_the_error_of_an_op_covers_both_ends(process: Process) -> None:
    process.open_chip(slow_from=33_000_000, slow=2)
    process.capture(1, "AOperation")
    process.replay([Op(1, 32_000_000, 2_000_000, replay=1)])  # the clock halves before it ends
    process.replay([Op(1, 99_999_000, 2_000, replay=2)])  # no clock reading came after it
    db = open_flights([collect(process)])
    changed, unknown = rows(db, "SELECT clock_error_ns FROM ops ORDER BY start_ns")
    assert changed[0] == pytest.approx(67_000_000, rel=0.01)
    assert unknown == (None,)
    assert rows(db, "SELECT clock_error_ns FROM replays ORDER BY start_ns") == [changed, unknown]


def test_a_moved_recording_gives_the_same_answers(process: Process, tmp_path: Path) -> None:
    workload(process, step(1, 10_000, 500, 500), step(2, 20_000, 500, 500))
    flight = collect(process)
    query = "SELECT label, start_ns, end_ns, clock_error_ns FROM ops ORDER BY ALL"
    before = rows(open_flights([flight]), query)
    moved = tmp_path / "elsewhere"
    shutil.copytree(flight.path, moved)
    assert [file.name for file in moved.glob("cache-*")]
    assert rows(open_flights([Flight.load(moved)]), query) == before
    assert len(list(moved.glob("cache-*"))) == 1  # the copied cache named the old path


def test_an_op_on_several_chip_ranges_takes_the_widest_program_with_the_lowest_number(
    process: Process,
) -> None:
    process.open_chip()
    for number, cores in ((5, 2), (3, 2), (1, 1)):
        process.define(kind="op", program=number, name="SameOperation", cores=cores, inputs="in", outputs="out", attributes="")  # fmt: skip
    # Op 7 has two widest programs, and op 8 a program without a definition.
    for runtime, numbers in ((7, (5, 3, 1)), (8, (4,))):
        for number in numbers:
            process.event("op", runtime, runtime + 1, (runtime, number, 1, 0), stream="captures")
    process.replay([Op(7, 10_000, 500), Op(8, 11_000, 500)])
    flight = collect(process)
    for _ in range(3):
        assert ask_built(flight) == [(7, 3, 2, "Same"), (8, None, None, "unknown")]


def ask_built(flight: Flight) -> list[tuple[object, ...]]:
    for old in flight.path.glob("cache-*"):
        old.unlink()
    db = open_flights([flight])
    try:
        return rows(
            db,
            "SELECT c.call, c.program, c.cores, o.label FROM calls c JOIN ops o USING (pid, call) ORDER BY 1",
        )
    finally:
        db.close()


def test_query_reads_sql_from_stdin(
    process: Process, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    process.open_chip()
    flight = collect(process)
    sql = """-- quotes and $1 need no escaping here
SELECT 'it''s' AS "a b" """
    monkeypatch.setattr("sys.stdin", io.StringIO(sql))
    assert main(["query", str(flight.path), "-", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"a b": "it's"}]
    # A program gets all rows, unless it sets a limit.
    for limit, count in (("", 200), ("-n 3", 3), ("-n 0", 200)):
        assert main(["query", str(flight.path), "FROM range(200)", "--json", *limit.split()]) == 0
        assert len(json.loads(capsys.readouterr().out)) == count


def test_resumed_prefill_waits_for_output_tokens_already_known(process: Process) -> None:
    process.event("request.arrived", 1, args=(10,), text="a")
    process.event("request.scheduled", 2, args=(0, 10, 0, 10), text="a")
    process.event("model.execute", 3, 4, (0, 0, 1, 10), "0:0-10")
    process.event("request.preempted", 5, text="a")
    process.event("request.scheduled", 6, args=(0, 10, 0, 11), text="a")
    process.event("model.execute", 7, 8, (1, 0, 1, 10), "0:0-10")
    process.event("model.execute", 9, 10, (2, 0, 1, 1), "0:10-11")
    db = open_flights([collect(process)])
    assert rows(db, "SELECT ready_ns FROM tokens ORDER BY engine_step") == [(4,), (None,), (10,)]
    assert rows(db, "SELECT output FROM requests") == [(2,)]


def test_missing_submission_has_unknown_queue_time(process: Process):
    process.open_chip()
    process.capture(1, "Op1")
    process.replay(step(1, 10000, 500), sent=False)
    assert ask(process, "SELECT queued_ns FROM replays") == [(None,)]


# -- the measurements of the command, and what one may ask -----------------------------------------


def test_a_background_op_owns_no_time(process: Process) -> None:
    prefetcher = Op(9, start=10_000, cycles=5000)
    workload(process, [prefetcher, *step(1, 10_100, 500, 500, 500, 500, 500)])
    query = (
        "SELECT label, own_us, background FROM trace_ops WHERE label IN ('Op1', 'Op9') ORDER BY 1"
    )
    assert ask(process, query) == [("Op1", 0.5, False), ("Op9", 0.0, True)]


def test_an_engine_step_leads_to_its_schedule_replays_and_requests(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Op1")
    process.capture(9, "Prefill", trace=None, at=10_100)
    process.event("request.arrived", 6000, args=(1,), text="a")
    process.event("request.scheduled", 9000, args=(0, 1, 0, 1), text="a")
    # The schedules of steps 0 and 1 both end before step 0 runs, and nothing names step 2.
    for at, number in ((2000, 1), (3000, 0), (4000, 2)):
        process.event("scheduler.schedule", at, at + 500, (number, 3, 250_000, number))
    for number, at, end in ((0, 10_000, 15_000), (1, 20_000, 45_000), (2, 60_000, 61_000)):
        process.event("model.execute", at, end, (number, 1, 0, 0), f"0:{number}-{number + 1}d")
        process.event("runner.read_tokens", end, end + 1000, (number,))
    process.ops([Op(9, 11_000, 2000, replay=0)])
    process.replay(step(1, 21_000, 500))
    process.event("trace.submit", 39_000, args=(3,))  # the chip never told of this one
    db = open_flights([collect(process)])
    steps = "SELECT engine_step, running, kv_pct, replays FROM engine_steps ORDER BY 1"
    assert rows(db, steps) == [(0, 1, 25.0, 0), (1, 2, 25.0, 2), (2, None, None, None)]
    work = "SELECT engine_step, chip, replay, complete, sent, ops FROM step_work ORDER BY 1, 3"
    assert rows(db, work) == [
        (0, 0, None, None, 1, 1),
        (1, 0, 1, True, None, 1),
        (1, None, 3, None, None, None),
    ]
    waits = "SELECT name, start_ns, end_ns FROM request_waits WHERE engine_step IS NULL OR engine_step < 2 ORDER BY start_ns"
    assert rows(db, waits) == [
        ("queue", 6000, 9000), ("wait for step", 9000, 11_000), ("decode", 11_000, 13_000), ("wait for read", 13_000, 16_000),
        ("wait for step", 16_000, 21_000), ("decode", 21_000, 21_500), ("wait for read", 21_500, 46_000),
    ]  # fmt: skip


def test_a_command_brings_tables_that_join_ours(process: Process) -> None:
    workload(process, step(1, 10_000, 500), step(2, 20_000, 700))
    flight = collect(process)
    losses = flight.tables / "losses.jsonl"
    losses.write_text('{"replay": 1, "loss": 0.5}\n{"replay": 2, "loss": 0.25}\n')
    for part in ("000001", "000002"):  # each part has a file per table, as shuai writes its rounds
        folder = flight.tables / "rounds" / part
        folder.mkdir(parents=True)
        duckdb.sql(f"COPY (SELECT {int(part)} AS round, 1 AS samples) TO '{folder}/games.parquet'")
    (flight.tables / "ops.csv").write_text("a,b\n1,2\n")  # a name of ours
    # A query of the workload relates its measurements to ours, and can use another one that comes later.
    (flight.tables / "best.sql").write_text(
        "-- The best step.\nSELECT min(loss) AS loss FROM timed"
    )
    (flight.tables / "timed.sql").write_text(
        "SELECT loss, r.ns FROM losses l JOIN replays r USING (flight, replay)"
    )
    db = open_flights([flight])
    assert rows(db, "FROM timed ORDER BY loss") == [(0.25, 700), (0.5, 500)]
    assert rows(db, "SELECT round FROM games ORDER BY 1") == [(1,), (2,)]
    assert rows(db, "SELECT a, b FROM workload_ops") == [(1, 2)]
    found = {table["name"]: table for table in tables([flight])}
    assert (found["best"]["about"], found["best"]["source"]) == ("The best step.", "workload")
    # tt-pilot knows what its own columns mean, and claims nothing about others with the same name.
    assert [c["meaning"] for c in found["timed"]["columns"]] == [None, None]
    # Several flights are one database, and each row says which flight it comes from.
    other = new_flight()
    (other.tables / "losses.jsonl").write_text('{"replay": 1, "loss": 0.75}\n')
    other.finish(0)
    query = (
        "SELECT flight, loss, ns FROM losses LEFT JOIN replays USING (flight, replay) ORDER BY 1, 2"
    )
    assert ask_flight("1,2", query)["rows"] == [(1, 0.25, 700), (1, 0.5, 500), (2, 0.75, None)]
    assert ask_flight("all", "SELECT flight, loss FROM losses ORDER BY 2 DESC LIMIT 1")["rows"] == [
        (2, 0.75)
    ]


def test_a_table_that_is_not_complete_breaks_no_other(process: Process) -> None:
    flight = collect(process)
    (flight.tables / "bad.parquet").write_bytes(b"PAR1")
    (flight.tables / "worse.sql").write_text("SELECT nothing FROM ops")
    (flight.tables / "empty.jsonl").touch()
    db = open_flights([flight])
    assert "bad.parquet" in str(rows(db, "SELECT problem FROM bad"))
    assert "nothing" in str(rows(db, "SELECT problem FROM worse"))


def test_a_flight_remembers_its_questions(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    flight = collect(process)
    ask_flight([flight], "SELECT 1 AS x")
    with pytest.raises(duckdb.Error):
        ask_flight([flight], "SELECT nothing")
    ask_flight([flight], "FROM range(301)", limit=300)
    assert main(["show", "1"]) == 0
    shown = capsys.readouterr().out
    assert main(["wait", "7"]) == 2  # about no flight, so the account keeps it
    with pytest.raises(SystemExit):
        main(["run", "--record", "all", "x"])
    query = "SELECT command, sql, row_count, more, error IS NULL FROM history ORDER BY asked"
    assert ask_flight([flight], query)["rows"] == [
        ("query", "SELECT 1 AS x", 1, False, True),
        ("query", "SELECT nothing", None, None, False),
        ("query", "FROM range(301)", 300, True, True),
        ("show", None, None, None, True),
    ]
    assert ask_flight([flight], "SELECT json_array_length(rows) FROM history WHERE more")[
        "rows"
    ] == [(300,)]
    assert ask_flight([flight], "SELECT printed FROM history WHERE command = 'show'")["rows"] == [
        (shown,)
    ]
    query = (
        "SELECT command, flight, error FROM history WHERE command IN ('wait', 'run') ORDER BY asked"
    )
    [(_, _, error), wrong] = ask_flight("all", query)["rows"]
    assert "no flight 7" in error
    assert wrong == ("run", None, "wrong arguments")


@pytest.mark.parametrize(
    "query",
    [
        "COPY (SELECT 1) TO 'x.csv'",
        "SELECT 1; SELECT 2",
        "FROM read_text('/etc/hostname')",
        "SET threads = 1",
    ],
)
def test_the_browser_can_only_read_flights(process: Process, query: str) -> None:
    flight = collect(process)
    with pytest.raises((LookupError, duckdb.Error)):
        ask_flight([flight], query, browser=True)
    with ThreadPoolExecutor(4) as pool:  # one page asks several questions at once
        found = pool.map(partial(ask_flight, browser=True), [[flight]] * 8, ["coverage"] * 8)
        assert len([*found]) == 8


def test_every_table_answers_in_every_flight(process: Process) -> None:
    """A question that works for one flight works for others, and every column of ours has a meaning."""
    nothing = new_flight()
    nothing.finish(0)
    process.open_chip()
    for flight in (nothing, collect(process)):
        found = tables([flight])
        assert {*ABOUT, *SERVING} == {table["name"] for table in found}
        for table in found:
            ask_flight([flight], table["name"])
            assert table["about"]
            assert [c["name"] for c in table["columns"] if not c["meaning"]] == []
    used = {column["name"] for table in found for column in table["columns"]}
    assert set(re.findall(r"^  \('(\w+)'", MEANINGS, re.MULTILINE)) == used


def test_a_hang_is_a_table_with_a_row_per_core() -> None:
    flight = Flight.create(["hangs"])
    (flight.path / "hang").mkdir()
    wait = Wait("reader", "brisc", "reader.cpp:12", "cb_wait_front(0, 9);", ["0:1-2", "1:3-4"])
    report = {"summary": "s", "waits": [vars(wait)]}
    (flight.path / "hang/report.json").write_text(json.dumps(report, indent=1))
    flight.finish(70)
    found = ask_flight([flight], "SELECT chip, core, kernel, place, line FROM stuck")["rows"]
    assert found == [
        (0, "1-2", "reader", "reader.cpp:12", "cb_wait_front(0, 9);"),
        (1, "3-4", "reader", "reader.cpp:12", "cb_wait_front(0, 9);"),
    ]


def test_the_order_of_kernels_changes_no_label(process: Process) -> None:
    """TT-Metal lists the kernels of a program in another order in each process."""
    files = ["b_compute.cpp", "a_reader.cpp", "a_compute.cpp"]
    for program, names in enumerate((files, files[::-1]), start=1):
        kernels = [[f"kernels/{name}", "DM"] for name in names]
        process.define(
            kind="op", program=program, name="GenericOpDeviceOperation", cores=1, inputs="", outputs="", attributes="", kernels=kernels,
        )  # fmt: skip
    process.open_chip()
    assert ask(process, "SELECT DISTINCT label, stems FROM programs") == [
        ("generic:a_compute+b_compute", ["a_compute", "a_reader", "b_compute"])
    ]


def test_a_wrong_table_names_the_right_ones(process: Process) -> None:
    workload(process, step(1, 10_000, 500))
    with pytest.raises(LookupError, match=r"no table health, but .*coverage.*ops.*requests"):
        ask_flight([collect(process)], "health")


def test_browsing_tables_while_a_query_has_the_active_flight_open() -> None:
    flight = new_flight()
    assert flight.active
    with open_flights([flight]) as query:
        assert any(table["name"] == "ops" for table in tables([flight]))
        assert rows(query, "SELECT count(*) FROM ops") == [(0,)]
    assert not list(flight.path.glob("cache-*"))
