import io
import json
import random
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import Op, Process, ask, collect, empty_process, rows, workload

from tt_pilot.cli import columns, main
from tt_pilot.evidence import open_evidence, open_window
from tt_pilot.programs import by_command, compare
from tt_pilot.recording import Recording


def step(replay: int, at: int, *cycles: int, gap: int = 100) -> list[Op]:
    """Run programs 1, 2, ... after each other."""
    ops = []
    for program, length in enumerate(cycles, start=1):
        ops.append(Op(program, start=at, cycles=length, replay=replay))
        at += length + gap
    return ops


def test_own_time_and_gaps_add_up_to_the_step(process: Process) -> None:
    workload(process, [Op(1, 10_000, 1000), Op(2, 10_400, 1000), Op(3, 12_000, 500)])
    db = open_evidence(collect(process))
    assert rows(db, "SELECT own_ns, gap_ns FROM ops ORDER BY start_ns") == [
        (1000, 0),
        (400, 0),
        (500, 600),
    ]
    assert rows(db, "SELECT ns, complete FROM steps") == [(2500, True)]


def test_a_background_op_owns_no_time(process: Process) -> None:
    prefetcher = Op(9, start=10_000, cycles=5000)
    workload(process, [prefetcher, *step(1, 10_100, 500, 500, 500, 500, 500)])
    costs = ask(
        process,
        "SELECT what, us, limit_by FROM costs(per := 'label') WHERE what IN ('Op1', 'Op9') ORDER BY 1",
    )
    assert costs == [("Op1", 0.5, "data"), ("Op9", 0.0, "background")]


def test_the_first_op_of_a_segment_owns_nothing_unless_it_opens_the_trace(process: Process) -> None:
    workload(process, step(1, 10_000, 500, 500))
    late = step(2, 20_000, 500, 500)
    process.replay(late, read=False)
    process.ops([Op(2, late[1].start, 500, replay=2, segment=1)])
    assert ask(process, "SELECT replay, program, own_ns, gap_ns FROM ops ORDER BY ALL") == [
        (1, 1, 500, 0), (1, 2, 500, 100), (2, 2, None, None),
    ]  # fmt: skip


def test_a_step_is_complete_when_every_record_arrived(process: Process) -> None:
    workload(process, step(1, 10_000, 500, 500))
    partial = step(2, 20_000, 500, 500)
    process.replay(partial, read=False)
    process.ops(partial[:1])
    process.replay(step(3, 30_000, 500, 900), read=False)
    assert ask(process, "SELECT complete, ns FROM steps ORDER BY replay") == [
        (True, 1100),
        (False, 1100),
        (False, 1500),
    ]


def test_ops_after_a_trace_do_not_belong_to_its_step(process: Process) -> None:
    workload(process, *(step(replay, 10_000 * replay, 500) for replay in (1, 2, 3)))
    process.capture(9, "Eager", trace=None)
    for replay, read in ((4, True), (5, False)):
        at = 10_000 * replay
        process.replay(
            [*step(replay, at, 500), Op(9, start=at + 3000, cycles=500, replay=replay)], read=read
        )
    steps = ask(process, "SELECT ns, ops, complete FROM steps ORDER BY replay")
    assert steps == [*[(500, 1, True)] * 4, (None, None, False)]


def test_eager_tail_on_every_replay(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Target")
    process.capture(2, "Eager", trace=None)
    for i in range(1, 4):
        process.replay(step(i, i * 10000, 500, 800), read=i != 2)
    assert ask(
        process, "SELECT ns, starved_ns, tail_ns, inferred_size FROM steps ORDER BY replay"
    ) == [
        (500, 9001, 900, False),
        (None, None, None, False),
        (500, None, 900, False),
    ]


def test_slow_steps_tell_other_ops_from_idle_time(process: Process) -> None:
    workload(process, *(step(replay, 10_000 * replay, 500) for replay in range(1, 9)))
    process.capture(9, "Prefill", trace=None)
    prefill = Op(9, start=90_600, cycles=30_000, replay=9)
    process.replay([*step(9, 90_000, 500), prefill])
    process.replay(step(10, 130_000, 500))
    assert ask(
        process,
        "SELECT replay, read, step_extra_ms, other_ops, other_ops_ms, idle_ms, longest_op FROM slow_steps()",
    ) == [(9, True, 0, 1, 0.03, 0.01, "Prefill")]


@pytest.mark.parametrize("last_ns", [0, 5])
def test_chip_lost_before_telemetry(process: Process, last_ns: int) -> None:
    workload(process, step(1, 10_000, 500))
    process.open_chip(1)
    process.row("telemetry", time_ns=10**9, composed=2, read=2)
    process.define(
        kind="unreadable", opening=0, chip=1, time_ns=7, last_ns=last_ns, text="no answer"
    )
    db = open_evidence(collect(process))
    assert rows(db, "SELECT written, lost, error FROM coverage WHERE chip=1") == [
        (None, None, "no answer")
    ]
    assert rows(db, """SELECT level FROM health WHERE "check" LIKE 'chip1_unreadable%'""") == [
        ("bad",)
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
    db = open_evidence(collect(process))
    assert rows(
        db, "SELECT chip, seconds, written, stored, lost, lost_pct, removed, error FROM coverage"
    ) == [(0, 2, 15, 10, 5, 33.33, 0, None), (1, 1, 8, 0, 0, 0, 8, "no answer")]
    assert rows(db, "SELECT chip, x, written, missing FROM core_records ORDER BY x") == [
        (0, 0, 5, 0),
        (0, 1, 10, 5),
    ]
    bad = "SELECT \"check\" FROM health WHERE level = 'bad' AND \"check\" LIKE 'chip%'"
    assert rows(db, bad) == [("chip1_unreadable_s",), ("chip0_lost_pct",), ("chip0_invalid",)]


def test_one_step_is_compared_with_the_usual_one(process: Process) -> None:
    usual = [step(replay, 10_000 * replay, 500, 500) for replay in range(1, 10)]
    workload(process, *usual, step(10, 100_000, 500, 2500))
    assert ask(process, "SELECT program, us, usual_us, extra_us FROM step_diff(10)") == [
        (1, 0.5, 0.5, 0.0),
        (2, 2.5, 0.7, 1.8),
    ]


def test_both_chips_have_steps_of_their_own(process: Process) -> None:
    workload(process, [Op(1, 10_000, 500)])
    process.open_chip(1)
    process.replay([Op(1, 10_000, 900, chip=1)], sent=False)
    db = open_evidence(collect(process))
    assert rows(db, "SELECT chip, ns FROM steps ORDER BY chip") == [(0, 500), (1, 900)]
    assert rows(db, "SELECT us FROM costs(on_chip := 1)") == [(0.9,)]


def test_the_definition_says_how_many_cores_an_op_has(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Wide", cores=4)
    process.ops([Op(1, start=10_000, cycles=500, cores=3)])
    assert ask(process, "SELECT whole FROM ops") == [(False,)]


# Shares of an op's time in percent. Waits are the recording time of a kernel, then its time on buffers and semaphores.
@pytest.mark.parametrize(
    ("verdict", "shares"),
    [
        ("compute: fpu", {"fpu": 80, "unpacker": 99}),
        # An unpacker that waits for a full register still counts as busy.
        ("compute: sfpu", {"sfpu": 82, "unpacker": 100}),
        ("compute: unpack", {"fpu": 10, "unpacker": 80, "packer": 70}),
        ("compute: pack", {"fpu": 10, "unpacker": 50, "packer": 80}),
        (
            "compute: fpu",
            {"fpu": 45, "unpacker": 50, "brisc": (100, 90, 0), "ncrisc": (100, 90, 0)},
        ),
        ("compute: code", {"brisc": (100, 90, 0), "ncrisc": (100, 90, 0)}),
        ("data: move", {"brisc": (100, 90, 0), "ncrisc": (100, 5, 0)}),
        ("data: sync", {"brisc": (100, 1, 70), "ncrisc": (100, 90, 0)}),
        ("data", {}),
    ],
)
def test_names_what_held_an_op_back(
    process: Process, verdict: str, shares: dict[str, int | tuple[int, ...]]
) -> None:
    counters = {
        name: share * 1000 if isinstance(share, int) else tuple(part * 1000 for part in share)
        for name, share in shares.items()
    }
    workload(process, [Op(1, 10_000, 100_000, **counters)])  # type: ignore[arg-type]
    db = open_evidence(collect(process))
    assert rows(db, "SELECT limit_by FROM ops") == [(verdict,)]
    assert rows(db, "SELECT limit_by, pct FROM limits()") == [(verdict, 100.0)]


def test_limits_show_the_verdicts_that_the_most_common_one_hides(process: Process) -> None:
    quick = [Op(1, 10_000 * replay, 1000, replay=replay, fpu=100) for replay in (1, 2)]
    slow = Op(1, 30_000, 8000, replay=3, fpu=6000)
    workload(process, *([op] for op in [*quick, slow]))
    db = open_evidence(collect(process))
    assert rows(db, "SELECT us, limit_by FROM costs()") == [(3.3, "data")]
    assert rows(db, "SELECT limit_by, samples, us, pct, math, buffer_share FROM limits()") == [
        ("compute: fpu", 1, 2.7, 80.0, 0.75, None),
        ("data", 2, 0.7, 20.0, 0.1, None),
    ]


def test_thresholds_change_only_the_verdicts_of_limits(process: Process) -> None:
    waits = {"brisc": (1000, 200, 100), "ncrisc": (1000, 900, 0)}
    prefetcher = Op(9, start=10_000, cycles=9000)
    workload(process, [prefetcher, *(Op(p, 9000 + 1100 * p, 1000, fpu=400, **waits) for p in range(1, 7))])  # type: ignore[arg-type]  # fmt: skip
    db = open_evidence(collect(process))
    verdicts = "SELECT limit_by, samples, us, pct, sync_share FROM limits(per := 'scope'{})"
    before = rows(db, "FROM ops ORDER BY program")
    background = ("background", 1, 0.0, 0.0, None)
    for threshold, verdict in {
        "": "data: move",
        ", math_min := 0.4": "compute: fpu",
        ", wait_min := 0.2": "compute: fpu",
        ", buffer_min := 0.2": "data: buffer",
    }.items():
        assert rows(db, verdicts.format(threshold)) == [(verdict, 6, 6.0, 100.0, 0.1), background]
    assert rows(db, "FROM ops ORDER BY program") == before
    assert {row[0] for row in rows(db, "SELECT limit_by FROM ops")} == {"background", "data: move"}


def test_limits_leave_out_ops_without_a_time_of_their_own(process: Process) -> None:
    workload(process, step(1, 10_000, 500, 500))
    late = step(2, 20_000, 500, 500)
    process.replay(late, read=False)
    process.ops([Op(2, late[1].start, 500, replay=2, segment=1)])
    db = open_evidence(collect(process))
    assert rows(db, "SELECT count(*) FROM ops WHERE own_ns IS NULL") == [(1,)]
    assert rows(db, "SELECT what, samples, us FROM limits(per := 'label') ORDER BY 1") == [
        ("Op1", 1, 0.5),
        ("Op2", 1, 0.5),
    ]


def test_ops_tell_how_coarse_their_times_are(process: Process) -> None:
    workload(process, [Op(1, 10_000, 1000), Op(2, 20_000, 10_000_000, brisc=(9_000_000, 255, 0))])
    assert ask(
        process, "SELECT resolution_cycles, brisc_buffer, buffer_share FROM ops ORDER BY program"
    ) == [(1, 0, None), (256, 0, 0.0)]


def test_places_steps_after_their_submission(process: Process) -> None:
    workload(process, step(1, 10_000, 500), step(2, 20_000, 500))
    db = open_evidence(collect(process))
    found = rows(db, "SELECT queued_ns, starved_ns, period_ns FROM steps ORDER BY replay")
    assert found == [(499, 19_501 - 10_500, 10_000), (499, None, None)]
    assert rows(db, "SELECT value FROM health WHERE \"check\" = 'steps_before_submit'") == [(0,)]


def test_gaps_name_what_the_dispatcher_sent(process: Process) -> None:
    process.event("trace.launch", 3, args=(2, 40_960))
    workload(process, step(1, 10_000, 500, 500, gap=5000))
    assert ask(process, "SELECT label, after, gap_us, sent_bytes FROM gaps() LIMIT 1") == [
        ("Op2", "Op1", 5.0, 40_960)
    ]


def test_marks_spread_over_the_cores_that_set_them(process: Process) -> None:
    quick = Op(1, 10_000, 100_000, cores=1, marks=(0, 4000, *[0] * 8))
    slow = Op(1, 10_000, 100_000, cores=1, marks=(0, 8000, *[0] * 8))
    workload(process, [quick], [replace(slow, start=210_000, replay=2)])
    found = ask(process, "SELECT what, mark, cores, min_us, mean_us, samples FROM marks()")
    assert found == [("Op1", 1, 1.0, 6.0, 6.0, 2)]


def test_step_ops_come_in_the_order_they_start(process: Process) -> None:
    workload(process, [Op(1, 10_000, 500), Op(3, 11_000, 500), Op(2, 12_000, 600)])
    assert ask(process, "SELECT program, at_us, run_us FROM step_ops()") == [
        (1, 0.0, 0.5),
        (3, 1.0, 0.5),
        (2, 2.0, 0.6),
    ]


def test_perfetto_holds_what_overlaps_the_window(process: Process) -> None:
    workload(process, step(1, 10_000, 500, 500), step(2, 20_000, 500, 500))
    process.event("model.execute", 9_000, 12_000)
    db = open_evidence(collect(process))
    shown = (
        "SELECT name, count(*) FROM perfetto(10000, 12000) WHERE ph = '{}' GROUP BY 1 ORDER BY 1"
    )
    names = rows(db, shown.format("X"))
    # Each op shows on its chip and on its two cores.
    assert names == [
        ("Op1", 3),
        ("Op2", 3),
        ("decode", 1),
        ("model.execute", 1),
        ("replay of trace 0", 1),
    ]
    assert ("thread_name", 6) in rows(db, shown.format("M"))


def test_span_selects_the_ops_it_sent(process: Process) -> None:
    process.open_chip()
    for program in (1, 2, 3):
        process.capture(program, f"Eager{program}", trace=None, at=100 + program * 10)
    process.event("model.execute", 105, 125)
    process.ops([Op(p, start=5000 * p, cycles=500, replay=0) for p in (1, 2, 3)])
    assert ask(process, "SELECT label FROM span_ops('model.execute') ORDER BY 1") == [
        ("Eager1",),
        ("Eager2",),
    ]


def test_bounds_take_the_math_and_the_best_read_rate(process: Process) -> None:
    slow = Op(1, start=10_000, cycles=10_000, fpu=8000)
    idle = Op(2, start=21_000, cycles=10_000, fpu=1000)
    workload(process, [slow, idle])
    assert ask(process, "SELECT ops_us, gaps_us, math_us, least_us FROM bounds()") == [
        (20.0, 1.0, 9.0, 9.0)
    ]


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
    db = open_evidence(collect(process))
    columns = "cached, prefilled, output, queue_ms, ttft_ms, token_ms, worst_token_ms, stalled_by_prefill_ms, finished"
    assert rows(db, f"SELECT {columns} FROM requests") == [
        (40, 60, 4, 1.0, 11.0, 10.0, 40.0, 30.0, True)
    ]
    assert rows(db, "SELECT kind, n FROM engine ORDER BY ALL") == [
        ("decode", 2),
        ("prefill", 1),
        ("prefill + decode", 1),
    ]


def engine_step(process: Process, number: int, at: int, end: int) -> None:
    """Record a step that decodes a token of the request in slot 0."""
    process.event("runner.execute", at, end, (number,))
    process.event("model.execute", at, end, (number, 1, 0, 0), f"0:{number}-{number + 1}d")
    process.event("runner.read_tokens", end, end + 1000, (number,))


def test_a_slow_request_leads_to_its_schedule_replays_and_ops(process: Process) -> None:
    process.open_chip()
    for program in (1, 2):
        process.capture(program, f"Op{program}")
    process.capture(9, "Prefill", trace=None, at=10_100)
    process.capture(8, "Lost", trace=None, at=10_200)
    process.capture(7, "Warmup", trace=None)
    process.event("request.arrived", 6000, args=(1,), text="a")
    process.event("request.scheduled", 9000, args=(0, 1, 0, 1), text="a")
    # The schedules of steps 0 and 1 both end before step 0 runs, and an empty one comes between them.
    for at, number in ((2000, 1), (3000, 0), (4000, 2)):
        process.event("scheduler.schedule", at, at + 500, (number, 3, 250_000, number))
    engine_step(process, 0, 10_000, 15_000)
    engine_step(process, 1, 20_000, 45_000)
    process.ops([Op(7, 5000, 500, replay=0), Op(9, 11_000, 2000, replay=0)])
    process.replay(step(1, 21_000, 500, 900))
    process.replay(step(2, 31_000, 700, 500), read=False)
    process.event("trace.submit", 39_000, args=(3,))  # the chip never told of this one
    process.event("trace.submit", 50_000, args=(4,))  # no step sent this one
    db = open_evidence(collect(process))
    assert rows(
        db,
        "SELECT step, running, waiting, kv_pct, replays FROM engine_steps ORDER BY step",
    ) == [(0, 1, 3, 25.0, 0), (1, 2, 3, 25.0, 3)]
    columns = "step, wait_ms, running, chip, replay, complete, sent, ops, slow_op, slow_op_ms"
    slow = "(SELECT arg_max(request, ttft_ms) FROM requests)"
    assert rows(
        db,
        f"SELECT {columns} FROM request_steps WHERE request = {slow} ORDER BY step, replay, chip",
    ) == [
        (0, 0.01, 1, 0, None, None, 2, 1, "Prefill", 0.002),
        (0, 0.01, 1, None, None, None, 2, 0, None, None),
        (1, 0.03, 2, 0, 1, True, None, 2, "Op2", 0.001),
        (1, 0.03, 2, 0, 2, False, None, 0, None, None),
        (1, 0.03, 2, None, 3, None, None, 0, None, None),
    ]


def test_an_engine_step_stays_without_a_schedule_or_a_model_run(process: Process) -> None:
    process.open_chip()
    for at, number in ((100, 0), (200, 2)):
        process.event("scheduler.schedule", at, at + 10, (1, 0, 0, number))
    engine_step(process, 0, 10_000, 14_000)
    db = open_evidence(collect(process))
    # Nothing names step 0, and step 1 never finished.
    assert rows(db, "SELECT step, running, replays, model_ms FROM engine_steps ORDER BY step") == [
        (0, None, 0, 0.004),
        (1, 1, None, None),
    ]


def test_counts_the_drafts_that_a_model_keeps(process: Process) -> None:
    process.event("request.arrived", 1, args=(10,), text="a")
    process.event("request.scheduled", 1, args=(0, 10, 0, 10), text="a")
    # Three drafts of which two are kept, two of which none is, and a last step whose result nobody sees.
    steps = [(10, "0:0-10", 0), (20, "0:10-14d", 1), (30, "0:13-16d", 1), (40, "0:14-18d", 1)]
    for number, (end, text, decodes) in enumerate(steps):
        counts = (number, decodes, 1 - decodes, 0 if decodes else 10)
        process.event("model.execute", end - 8, end, counts, text)
    db = open_evidence(collect(process))
    assert rows(db, "FROM drafts") == [(1, 2, 2, 1, 50.0), (2, 2, 1, 1, 100.0), (3, 1, 1, 0, 0.0)]
    assert rows(db, "SELECT output FROM requests") == [(1 + 3 + 1 + 1,)]


def test_puts_both_chips_side_by_side(process: Process) -> None:
    workload(process, *(step(i, 10_000 * i, 500, 500) for i in range(1, 9)))
    db = open_evidence(collect(process))
    assert rows(db, "SELECT count(*) FROM both_chips()") == [(0,)]


def test_compare_shows_the_spread_of_a_side_beside_the_change(tmp_path: Path) -> None:
    dbs = []
    for number, cycles in enumerate((500, 600, 900)):
        other = empty_process(tmp_path / str(number))
        workload(other, step(1, 10_000, cycles, 500))
        dbs.append(open_evidence(collect(other, str(number))))
    found = compare(dbs[:1], dbs[2:], by="label")
    assert [(row["name"], row["change_us"], row["spread_us"]) for row in found] == [
        ("step", 0.4, None),
        ("Op1", 0.4, None),
        ("Op2", 0.0, None),
    ]
    assert compare(dbs[:2], dbs[2:], by="label")[0]["spread_us"] == 0.1


def test_costs_have_no_interval_when_one_op_was_read_once(process: Process) -> None:
    process.open_chip()
    process.capture(1, "Same")
    process.capture(2, "Same")
    first = [Op(1, 10_000, 500), Op(2, 11_000, 500)]
    process.replay(first)
    second = [replace(op, start=op.start + 10_000, replay=2) for op in first]
    process.replay(second, read=False)
    process.ops(second[:1])
    assert ask(process, "SELECT n, samples, ci95_us FROM costs(per := 'label')") == [(2, 1, None)]


@pytest.mark.parametrize("by", ["op", "label", "scope"])
def test_compare_tells_an_unread_op_from_a_removed_one(
    process: Process, tmp_path: Path, by: str
) -> None:
    for program in (1, 2):  # each op has a scope of its own
        process.event("scope", program, program + 1, text=f"part {program}", stream="captures")
    steps = [step(i, 10_000 * i, 500, 500) for i in (1, 2, 3)]
    workload(process, *steps)
    before = open_evidence(collect(process))
    found: list[dict[str, object]] = []
    for name in ("unread", "removed"):
        other = empty_process(tmp_path / name)
        for program in (1, 2):
            other.event("scope", program, program + 1, text=f"part {program}", stream="captures")
        other.open_chip()
        for program in (1, 2):
            other.capture(program, f"Op{program}DeviceOperation")
        for ops in steps:
            other.replay(ops[:1], records=4 if name == "unread" else None)
        rows = compare([before], [open_evidence(collect(other, name))], by=by)
        found.append(next(row for row in rows if "2" in row["name"]))
    assert [(row["new_us"], row["change_us"]) for row in found] == [(None, None), (0, -0.6)]


# -- the programs of tt-pilot compare ---------------------------------------------------------------

type Replay = tuple[int, dict[int, int], bool]
"""A trace, the cycles of each program in it, and whether its records arrived."""


def run_command(
    process: Process, variant: str, number: int, comparison: int = 0, **phases: list[Replay]
) -> None:
    """Record one command of a warm worker. The phase `unnamed` has no name."""
    commands = process.written.get("commands", 0)
    process.written["commands"] = commands + 1
    at = begin = 1_000_000 + 2_000_000 * commands
    for phase, replays in phases.items():
        entered = at + 10_000
        for trace, programs, read in replays:
            at += 50_000
            ops: list[Op] = []
            start = at
            for program, cycles in programs.items():
                ops.append(Op(program, start, cycles, replay=process.written["replays"] + 1))
                start += cycles
            process.replay(ops, trace=trace, read=read)
        at += 50_000
        if phase != "unnamed":
            process.event("tt-pilot.phase", entered, at, text=phase)
    text = json.dumps(
        {"variant": variant, "round": number, "code": 0, "comparison": str(comparison)}
    )
    process.event("tt-pilot.command", begin, at + 10_000, text=text)


def programs(process: Process, *labels: str, trace: int | None = None) -> None:
    """Capture programs 1, 2, ..., each in a trace of its own or all in one."""
    process.open_chip()
    for program, label in enumerate(labels, start=1):
        process.capture(program, f"{label}Operation", trace=program - 1 if trace is None else trace)


def explain(process: Process, **rounds: range) -> tuple[list[tuple[object, ...]], list[str]]:
    found, withheld = by_command(open_evidence(collect(process)), 0, rounds)
    names = ("variant", "phase", "program", "change_us")
    return [tuple(row[name] for name in names) for row in found], withheld


def test_a_breakdown_adds_up_to_the_step(process: Process, tmp_path: Path) -> None:
    programs(process, "A", "B", "C", trace=0)
    # The base's first run compiles and is left out. B gets slower, and C goes.
    for variant, number, b, c in [
        ("base", 0, 9000, 2000), ("base", 1, 5000, 2000), ("v", 0, 7000, 0), ("base", 2, 5000, 2000),
    ]:  # fmt: skip
        ran = {1: 5000, 2: b} | ({3: c} if c else {})
        run_command(process, variant, number, decode=[(0, ran, True)] * 3)
    recording = collect(process)
    # The window holds every file here, because all of them were written after time 0.
    (tmp_path / "window").mkdir()
    for db in (open_evidence(recording), open_window(recording, 0, tmp_path / "window")):
        moved, withheld = by_command(db, 0, {"v": range(1, 3)})
        assert {row["program"]: row["change_us"] for row in moved} == {
            "step": 0, "B": 2, "C": -2, "A": 0,
        }  # fmt: skip
        assert withheld == []


def test_identical_code_never_shows_a_change(process: Process) -> None:
    """Whatever records are lost, the answer is no change or none at all."""
    programs(process, "Same", "Same")
    rng = random.Random(1)
    for number in range(1, 7):
        for variant, run in (("base", number), ("v", number - 1)):
            replays = [
                (trace, {trace + 1: 10_000 * (trace + 1)}, rng.random() > 0.2)
                for trace in (0, 1, 0, 1)
            ]
            run_command(process, variant, run, unnamed=replays)
    db = open_evidence(collect(process))
    answered = 0
    for first in range(1, 6):
        moved, withheld = by_command(db, 0, {"v": range(first, first + 2)})
        assert all(row["change_us"] == 0 for row in moved)
        answered += len(withheld) < 2
    assert rows(db, "SELECT count(*) > 5 FROM steps WHERE NOT complete") == [(True,)]


@pytest.mark.parametrize("gone", [1, 2])
def test_runs_that_the_disk_limit_removed_do_not_hide_the_others(
    process: Process, gone: int
) -> None:
    programs(process, "A")
    for number in range(1, 4):
        for variant, cycles in (("base", 5000), ("v", 7000)):
            kept = number > gone
            run_command(process, variant, number, unnamed=[(0, {1: cycles}, kept)] * 2)
    recording = collect(process)
    recording.dropped["records"] = 100
    recording.save()
    moved, withheld = by_command(open_evidence(recording), 0, {"v": range(1, 4)})
    if gone == 1:
        assert {row["program"]: row["change_us"] for row in moved} == {
            "step": 2, "A": 2,
        }  # fmt: skip
        assert withheld == []
    else:  # one run of the base does not show how much its runs differ
        assert moved == []
        assert "the disk limit removed the oldest ones" in withheld[0]


def test_one_lost_replay_moves_no_trace(process: Process) -> None:
    programs(process, "Same", "Same")
    same = [(0, {1: 10_000}, True), (1, {2: 20_000}, True)]
    for number in (1, 2):
        run_command(process, "base", number, unnamed=same)
    run_command(process, "v", 0, unnamed=[(0, {1: 10_000}, False), same[1]])
    assert explain(process, v=range(1, 3)) == (
        [("v", "", "step", 0.0), ("v", "", "Same", 0.0)],
        ["v: too few runs have a full record of trace 1 on chip 0"],
    )


def test_phases_keep_traces_apart_in_any_order(process: Process) -> None:
    programs(process, "Same", "Same")
    short, long = [(0, {1: 10_000}, True)] * 2, [(1, {2: 20_000}, True)] * 2
    for number in (1, 2):
        run_command(process, "base", number, prefill=short, decode=long)
    run_command(process, "swapped", 0, decode=long, prefill=short)
    run_command(process, "slower", 0, prefill=short, decode=[(1, {2: 21_000}, True)] * 2)
    run_command(process, "more", 0, prefill=short * 2, decode=long)
    beside = range(1, 3)
    assert explain(process, swapped=beside, slower=beside, more=beside) == (
        [
            *(
                (variant, phase, label, 0.0)
                for variant, phase in [
                    ("swapped", "prefill"),
                    ("swapped", "decode"),
                    ("slower", "prefill"),
                ]
                for label in ("step", "Same")
            ),
            ("slower", "decode", "step", 1.0),
            ("slower", "decode", "Same", 1.0),
            ("more", "decode", "step", 0.0),
            ("more", "decode", "Same", 0.0),
        ],
        ["more prefill: the runs did not replay the same traces in the same order"],
    )


def test_the_base_shows_how_much_a_program_varies(process: Process) -> None:
    programs(process, "A")
    for number, cycles in enumerate((10_000, 11_000, 10_000, 11_000), start=1):
        run_command(process, "base", number, decode=[(0, {1: cycles}, True)] * 3)
    run_command(process, "v", 0, decode=[(0, {1: 11_000}, True)] * 3)
    found, withheld = by_command(open_evidence(collect(process)), 0, {"v": range(1, 5)})
    assert not withheld
    assert found[1]["change_us"] == 0.5
    assert (found[1]["base_fastest_run_us"], found[1]["base_slowest_run_us"]) == (10, 11)


def test_later_runs_of_the_base_do_not_count(process: Process) -> None:
    programs(process, "A")
    for number, cycles in enumerate((10_000, 10_000, 20_000, 20_000), start=1):
        run_command(process, "base", number, decode=[(0, {1: cycles}, True)] * 2)
    run_command(process, "v", 0, decode=[(0, {1: 15_000}, True)] * 2)
    assert explain(process, v=range(1, 3))[0][0] == ("v", "decode", "step", 5.0)


def test_a_chip_that_is_slow_for_most_of_a_run_counts_as_throttled(process: Process) -> None:
    workload(process, step(1, 10_000_000, 500))
    cycles = 100_000_000
    for n in range(1, 11):  # 100 ms at full speed came before this second at 880 MHz
        cycles += 88_000_000
        at = (n + 1) * 100_000_000
        process.row("clocks", before_ns=at - 1, after_ns=at + 1, cycles=cycles, chip=0)
    ((share,),) = ask(process, """SELECT value FROM health WHERE "check" = 'chip0_throttled_pct'""")
    assert share == pytest.approx(90.9, abs=0.1)


def test_a_comparison_shows_that_the_clock_changed(process: Process) -> None:
    # The variant runs as many cycles as the base, after the chip lowered its clock.
    process.open_chip(slow_from=7_000_000, slow=1.1)
    process.capture(1, "AOperation")
    for variant, number in (("base", 0), ("base", 1), ("base", 2), ("v", 0)):
        run_command(process, variant, number, decode=[(0, {1: 50_000}, True)] * 2)
    moved, _ = by_command(open_evidence(collect(process)), 0, {"v": range(1, 3)})
    assert {(row["program"], row["clock_pct"], row["change_us"]) for row in moved} == {
        ("step", -9.09, 5), ("A", -9.09, 5),
    }  # fmt: skip


def test_a_changing_clock_widens_the_error_of_a_slow_chip(process: Process) -> None:
    # Two thirds of the run are slow, so the usual clock is the slow one.
    process.open_chip(slow_from=33_000_000, slow=2)
    process.capture(1, "AOperation")
    process.replay([Op(1, 10_000_000, 500, replay=1)])
    process.replay([Op(1, 50_000_000, 500, replay=2)])
    fast, slow = ask(process, "SELECT error_ns FROM ops ORDER BY start_ns")
    assert fast == (1,)
    assert slow[0] == pytest.approx(67_000_000, rel=0.01)


def test_the_error_of_an_op_covers_both_ends(process: Process) -> None:
    process.open_chip(slow_from=33_000_000, slow=2)
    process.capture(1, "AOperation")
    process.replay([Op(1, 32_000_000, 2_000_000, replay=1)])  # the clock halves before it ends
    process.replay([Op(1, 99_999_000, 2_000, replay=2)])  # no clock reading came after it
    db = open_evidence(collect(process))
    changed, unknown = rows(db, "SELECT error_ns FROM ops ORDER BY start_ns")
    assert changed[0] == pytest.approx(67_000_000, rel=0.01)
    assert unknown == (None,)
    assert rows(db, "SELECT error_ns FROM steps ORDER BY start_ns") == [changed, unknown]


def test_a_moved_recording_gives_the_same_answers(process: Process, tmp_path: Path) -> None:
    workload(process, step(1, 10_000, 500, 500), step(2, 20_000, 500, 500))
    recording = collect(process)
    query = "SELECT track, name, start_ns, end_ns, error_ns, detail FROM timeline ORDER BY ALL"
    before = rows(open_evidence(recording), query)
    moved = tmp_path / "elsewhere"
    shutil.copytree(recording.path, moved)
    assert [file.name for file in moved.glob("evidence-*")]
    assert rows(open_evidence(Recording.load(moved / "run.json")), query) == before
    assert len(list(moved.glob("evidence-*"))) == 1  # the copied cache named the old path


def test_startup_counts_overlapping_parts_once(process: Process) -> None:
    ms = 1_000_000
    workload(process, step(1, 5000 * ms, 500))
    spans = [
        ("worker.load_model", 100, 1100, ()), ("op.build", 500, 800, ()), ("op.build", 700, 900, ()),
        ("worker.warmup", 1200, 3000, ()), ("queue.write", 1300, 1400, (0, 10**9)), ("trace.end", 2500, 2600, (0,)),
        ("op.build", 4000, 5000, ()),  # after the server was ready
    ]  # fmt: skip
    for name, start, end, args in spans:
        process.event(name, start * ms, end * ms, args)
    process.event("trace.begin", 2000 * ms, args=(0,))
    recording = collect(process)
    recording.started_ns = 0
    recording.save()
    db = open_evidence(recording)
    assert rows(db, "SELECT part, n, busy_s, first_s, last_s, gb FROM startup") == [
        ("whole", None, 3.0, 0.0, 3.0, None),
        ("warm up", 1, 1.8, 1.2, 3.0, None),
        ("load model", 1, 1.0, 0.1, 1.1, None),
        ("capture traces", 1, 0.6, 2.0, 2.6, None),
        ("build programs", 2, 0.4, 0.5, 0.9, None),
        ("write to chips", 1, 0.1, 1.3, 1.4, 1.0),
        ("open chips", 1, 0.0, 0.0, 0.0, None),
        ("read from chips", None, None, None, None, None),
        ("wait for chips", None, None, None, None, None),
        ("other", None, 0.2, None, None, None),
    ]
    db.close()
    recording.dropped["events"] = 1  # so the oldest events may be gone
    recording.save()
    found = rows(
        open_evidence(recording), "SELECT part, busy_s FROM startup WHERE busy_s IS NOT NULL"
    )
    assert found == [("whole", 3.0)]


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
    recording = collect(process)
    for _ in range(3):
        assert ask_built(recording) == [(7, 3, 2, "Same"), (8, None, None, "unknown")]


def ask_built(recording: Recording) -> list[tuple[object, ...]]:
    for old in recording.path.glob("evidence-*"):
        old.unlink()
    db = open_evidence(recording)
    try:
        return rows(
            db,
            "SELECT c.program, c.number, c.cores, o.label FROM calls c JOIN ops o USING (pid, program) ORDER BY 1",
        )
    finally:
        db.close()


def test_help_has_a_question_for_every_name(process: Process) -> None:
    process.open_chip()
    db = open_evidence(collect(process))
    found = rows(db, "SELECT name, question FROM help")
    assert {"health", "costs", "ops"} <= {name for name, _ in found}
    assert [name for name, question in found if not str(question).endswith("?")] == []
    assert rows(db, "SELECT details FROM help WHERE name = 'whole_replays'") == [
        (
            "Every op has all its cores and a time of its own, so an op that is not there did not run.",
        )
    ]


def test_every_column_has_a_meaning(process: Process) -> None:
    process.open_chip()
    db = open_evidence(collect(process))
    arguments = {
        "core_times": "0, 1",
        "core_use": "0, 1",
        "op_cores": "1",
        "perfetto": "0, 1",
        "readings_at": "0",
        "span_ops": "'model.execute'",
        "step_diff": "1",
    }
    used = {
        (str(name), str(column[0]))
        for name, parameters in rows(db, "SELECT name, len(parameters) FROM help")
        for column in rows(
            db,
            f"DESCRIBE FROM {name}" + (f"({arguments.get(str(name), '')})" if parameters else ""),
        )
    }
    special = set(rows(db, "SELECT view, name FROM columns WHERE view IS NOT NULL"))
    assert special <= used
    shared = [str(name) for (name,) in rows(db, "SELECT name FROM columns WHERE view IS NULL")]
    assert sorted(shared) == sorted({column for _, column in used - special})


def test_columns_explains_a_query_without_running_it(process: Process) -> None:
    process.open_chip()
    db = open_evidence(collect(process))
    found = columns(db, "SELECT own_ns, chip + 1 AS other FROM ops")
    assert [(row["column"], row["meaning"] is None) for row in found] == [
        ("own_ns", False),
        ("other", True),
    ]
    [value] = [row["meaning"] for row in columns(db, "counters") if row["column"] == "value"]
    assert value == "The number, in `unit`."


def test_query_reads_sql_from_stdin(
    process: Process, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    process.open_chip()
    recording = collect(process)
    sql = """-- quotes and $1 need no escaping here
SELECT 'it''s' AS "a b" """
    monkeypatch.setattr("sys.stdin", io.StringIO(sql))
    assert main(["query", str(recording.path), "-", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"a b": "it's"}]


def test_resumed_prefill_waits_for_output_tokens_already_known(process: Process) -> None:
    process.event("request.arrived", 1, args=(10,), text="a")
    process.event("request.scheduled", 2, args=(0, 10, 0, 10), text="a")
    process.event("model.execute", 3, 4, (0, 0, 1, 10), "0:0-10")
    process.event("request.preempted", 5, text="a")
    process.event("request.scheduled", 6, args=(0, 10, 0, 11), text="a")
    process.event("model.execute", 7, 8, (1, 0, 1, 10), "0:0-10")
    process.event("model.execute", 9, 10, (2, 0, 1, 1), "0:10-11")
    db = open_evidence(collect(process))
    assert rows(db, "SELECT ready_ns FROM tokens ORDER BY step") == [(4,), (None,), (10,)]
    assert rows(db, "SELECT output FROM requests") == [(2,)]


def test_overlapping_comparisons_do_not_share_base_runs(process: Process) -> None:
    programs(process, "A", trace=0)
    run_command(process, "base", 1, decode=[(0, {1: 5000}, True)] * 3)
    run_command(process, "base", 1, comparison=1, decode=[(0, {1: 9000}, True)] * 3)
    run_command(process, "v", 0, decode=[(0, {1: 7000}, True)] * 3)
    run_command(process, "base", 2, decode=[(0, {1: 5000}, True)] * 3)
    found, withheld = explain(process, v=range(1, 3))
    assert not withheld
    assert ("v", "decode", "A", 2) in found
