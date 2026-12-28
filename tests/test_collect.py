import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pytest
from conftest import PID, Op, Process, ask, collect, empty_process, new_flight, rows, workload

from tt_pilot import process
from tt_pilot.cli import main
from tt_pilot.collect import Collector
from tt_pilot.database import open_flight
from tt_pilot.flight import Flight
from tt_pilot.process import Process as Identity


def test_files_hold_the_rows_as_written(process: Process) -> None:
    process.capacity = 4
    ops = [Op(1, start=2**33 + 100 * i, cycles=70_000, brisc=(2, 4, 6)) for i in range(5)]
    flight = new_flight()
    collector = Collector(flight)
    collector.follow(process.path.parent)
    process.ops(ops[:3])
    collector.poll()
    # A finished file leaves shared memory at once, and no file waits for another poll.
    assert [file.name for file in process.path.glob("records.*")] == ["records.000001"]
    process.ops(ops[3:])
    collector.poll(final=True)
    flight.finish(0)
    found = duckdb.execute(
        f"SELECT pid, x, start_lo, cycles, brisc2 FROM '{flight.path}/records/*.parquet'"
    ).fetchall()
    assert sorted(found) == sorted(
        (PID, x, op.start & 0xFFFFFFFF, 35_000, 3) for op in ops for x in range(2)
    )


def test_core_start_survives_a_48_bit_wrap(process: Process) -> None:
    start = 2**48 + 123
    workload(process, [Op(1, start=start, cycles=100)])
    assert ask(process, "SELECT DISTINCT start_cycle FROM cores") == [(start,)]


def test_a_missing_file_counts_as_lost_rows(process: Process) -> None:
    process.capacity = 4
    for i in range(10):
        process.event("e", i + 1)
    (process.path / "events.000001").unlink()
    assert ask(process, "SELECT value, grade FROM health WHERE \"check\" = 'rows_lost'") == [
        (4, "bad")
    ]


def test_the_disk_limit_removes_the_oldest_records(process: Process) -> None:
    process.capacity = 200
    flight = new_flight(disk_mb=1)
    collector = Collector(flight)
    collector.follow(process.path.parent)
    workload(process)
    for i in range(1, 101):
        process.replay([Op(1, start=10_000 * i + 500, cycles=500 + i, replay=i, cores=10)])
        collector.poll()
    collector.poll(final=True)
    flight.finish(0)
    sizes = [file.stat().st_size for file in flight.files("records")]
    # Leave room for all but two of the files with rows. The one without rows stays.
    other = (1 << 20) - flight.size() + sum(sizes[1:3])
    (flight.path / "records" / "filler").write_bytes(bytes(other))
    collector._keep_limit()
    assert flight.dropped == {"records": 400}
    db = open_flight(Flight.find())
    assert rows(
        db,
        "SELECT count(*), count(ns), min(replay) FILTER (complete), count_if(complete) FROM replays",
    ) == [(100, 100, 41, 60)]
    assert rows(
        db,
        "SELECT \"check\", value FROM health WHERE \"check\" IN ('rows_lost', 'records_removed')",
    ) == [("rows_lost", 0), ("records_removed", 400)]
    # Even a limit that nothing fits into leaves what may still grow, and the files that name the columns.
    flight.disk_mb = 1
    (flight.path / "records" / "filler").write_bytes(bytes(1 << 20))
    collector._keep_limit()
    assert len(flight.files("records")) == 2


def test_takes_events_from_a_process_without_the_recorder(process: Process) -> None:
    other = process.path.parent / "77"
    other.mkdir()
    (other / "events.jsonl").write_text(
        '{"name":"client.turn","start_ns":5,"end_ns":9,"text":"a"}\nbroken\n{"name":"unfinish'
    )
    found = ask(process, "SELECT pid, name, end_ns - start_ns FROM events WHERE name <> 'process'")
    assert found == [(77, "client.turn", 4)]


def test_a_run_answers_while_it_records(process: Process) -> None:
    flight = new_flight()
    workload(process, [Op(1, start=10_000, cycles=500)])
    process.row("clocks", before_ns=1, after_ns=2, cycles=1)
    process.capacity = 1
    collector = Collector(flight)
    collector.follow(process.path.parent)
    collector.poll(final=True)
    assert rows(open_flight(flight), "SELECT ns FROM replays") == [(500,)]
    assert not list(flight.path.glob("cache-*"))


def test_evidence_is_built_once(process: Process) -> None:
    flight = collect(process)
    open_flight(flight).close()
    [file] = flight.path.glob("cache-*")
    built = file.stat().st_mtime_ns
    open_flight(flight).close()
    assert file.stat().st_mtime_ns == built
    assert flight.size() < file.stat().st_size


WORKLOAD = """
import os, pathlib, signal, sys, time
spool = pathlib.Path(os.environ["TT_METAL_FLIGHT_RECORDER"])
log = spool / str(os.getpid()) / "events.jsonl"
log.parent.mkdir()
(log.parent / "definitions.jsonl").touch()
def stop(*_):
    log.write_text('{"name":"clean.exit","start_ns":1}\\n')
    sys.exit(3)
signal.signal(signal.SIGINT, stop)
print("ready", flush=True)
time.sleep(30)
"""


@pytest.mark.usefixtures("child_folders")
def test_a_signal_reaches_the_workload_and_its_last_events_survive() -> None:
    command = [
        sys.executable,
        "-m",
        "tt_pilot",
        "run",
        "--record",
        "1",
        sys.executable,
        "-c",
        WORKLOAD,
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE, env=os.environ, text=True) as recorder:
        assert recorder.stdout is not None
        assert recorder.stdout.readline() == "ready\n"
        spool = (Flight.find().path / "spool").resolve()
        recorder.send_signal(signal.SIGTERM)
        assert recorder.wait(timeout=20) == 3
    flight = Flight.find()
    assert flight.state == "failed"
    assert not spool.exists()
    assert any("clean.exit" in log.read_text() for log in (flight.path / "events").glob("*.jsonl"))


def test_the_command_line_answers_in_json(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    workload(process, [Op(1, start=10_000, cycles=500)])
    collect(process)
    main(["query", "1", "--json", "SELECT view_name FROM duckdb_views() WHERE NOT internal"])
    views = [row["view_name"] for row in json.loads(capsys.readouterr().out)]
    macros = [
        "costs()",
        "costs(per := 'label')",
        "bounds()",
        "op_cores(1)",
        "trace_ops()",
    ]
    for query in (*views, *macros, "SELECT 1 AS x"):
        assert main(["query", "1", query, "--json"]) == 0, query
        assert capsys.readouterr().out[0] == "[", query
    for command in (
        ["query", "1"],
        ["query", "all"],
        ["query", "1", "--columns", "costs"],
        ["compare", "1", "1"],
        ["ls"],
    ):
        assert main([*command, "--json"]) == 0, command
        assert capsys.readouterr().out.startswith("[{"), command
    assert main(["query", "1", "programs"]) == 0  # a table with lists
    assert "a/reader.cpp" in capsys.readouterr().out
    query = "SELECT repeat('x', 80) AS name, NULL AS missing, i FROM range(32) AS t(i)"
    assert main(["query", "1", query]) == 0
    table = capsys.readouterr().out
    assert "missing" in table
    assert table.count("x" * 80) == 32
    assert main(["query", "1", "-n", "2", query]) == 0
    assert "more than 2 rows" in capsys.readouterr().out


def test_an_answer_warns_when_many_records_were_lost(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    workload(process, [Op(1, start=10_000, cycles=500)])
    process.row("telemetry", time_ns=10, composed=100, read=2, overwritten=98)
    collect(process)
    assert main(["query", "1", "costs"]) == 0
    assert "chip 0 lost 98.0% of its op records" in capsys.readouterr().err


def test_record_prints_why_a_program_hung(capsys: pytest.CaptureFixture[str]) -> None:
    """The command stands for tt-metal, which runs the report's command when a wait sees no progress."""
    code = (
        "import json, os, pathlib\n"
        "folder = pathlib.Path(os.environ['TT_METAL_DISPATCH_TIMEOUT_COMMAND_TO_EXECUTE'].split()[-1])\n"
        "folder.mkdir()\n"
        "(folder / 'report.json').write_text(json.dumps({'summary': 'the cores wait'}))\n"
        "raise SystemExit(1)"
    )
    assert main(["run", "--record", "1", sys.executable, "-c", code]) == 1
    assert "the cores wait" in capsys.readouterr().err
    assert Flight.find().state == "hung"


def test_an_unknown_run_lists_the_known_ones(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    flight = collect(process)
    assert main(["query", "7"]) == 2
    assert f"The newest are: {flight.path.name}" in capsys.readouterr().err


def test_the_manifest_leaves_secrets_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TT_API_TOKEN", "hidden")
    monkeypatch.setenv("TT_METAL_HOME", "shown")
    new_flight()
    assert Flight.find().environment.get("TT_METAL_HOME") == "shown"
    assert "hidden" not in (Flight.find().path / "flight.json").read_text()


def test_names_a_run_whose_collector_died() -> None:
    flight = new_flight()
    assert flight.state == "running"
    with subprocess.Popen([sys.executable, "-c", ""]) as gone:
        flight.process = Identity.find(gone.pid)
        os.waitid(os.P_PID, gone.pid, os.WEXITED | os.WNOWAIT)
        assert flight.state == "lost"  # a zombie, as long as `compare` runs
    assert flight.state == "lost"


@pytest.fixture
def bystander() -> Iterator[subprocess.Popen[bytes]]:
    """A program that got the number of a collector that died."""
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as process:
        yield process
        process.kill()


@pytest.mark.parametrize("saved", ["identity", "other boot", "number"])
def test_a_reused_number_is_not_the_collector(
    saved: str, bystander: subprocess.Popen[bytes], capsys: pytest.CaptureFixture[str]
) -> None:
    flight = new_flight()
    now = Identity.find(bystander.pid)
    assert now
    boot, _, tick = now.started.partition(":")
    started = {"identity": f"{boot}:{int(tick) - 1}", "other boot": f"0:{tick}", "number": ""}
    flight.process = Identity(bystander.pid, started[saved])
    flight.save()
    os.utime(flight.path / "flight.json", (1, 1))  # before the bystander started
    assert Flight.find().state == "lost"
    assert main(["stop", "latest"]) == 2
    assert "lost" in capsys.readouterr().err
    assert bystander.poll() is None


@pytest.mark.parametrize("pidfd", [True, False])
def test_a_signal_reaches_only_the_process_that_was_saved(
    pidfd: bool,  # noqa: FBT001
    bystander: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process, "PIDFD", pidfd)
    found = Identity.find(bystander.pid)
    assert found
    assert not Identity(found.pid, "earlier").signal(signal.SIGKILL)
    assert bystander.poll() is None
    assert found.signal(signal.SIGKILL)
    assert bystander.wait(timeout=20) == -signal.SIGKILL
    assert not found.signal(signal.SIGKILL)


def test_a_number_reused_after_the_check_gets_no_signal(
    bystander: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Identity.find(bystander.pid)
    assert found

    def signaled(pid: int, _: int) -> None:
        pytest.fail(f"signaled whatever has the number {pid} now")

    def ends_after_the_check(_: Identity) -> bool:
        bystander.kill()
        bystander.wait(timeout=20)
        monkeypatch.setattr(os, "kill", signaled)
        return True

    monkeypatch.setattr(Identity, "runs", ends_after_the_check)
    ran = found.signal(signal.SIGTERM)
    monkeypatch.undo()
    assert not ran


def test_project_survives_a_removed_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, work = tmp_path / "model", tmp_path / "dev"
    git = shutil.which("git")
    assert git
    for args in (
        ["init", "-q", str(repo)],
        [
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "initial",
            "--allow-empty",
        ],
        ["-C", str(repo), "worktree", "add", "-q", "--detach", str(work)],
    ):
        subprocess.run([git, *args], check=True)
    (work / "src").mkdir()
    monkeypatch.chdir(work / "src")
    flight = new_flight()
    monkeypatch.chdir(repo)
    shutil.rmtree(work)
    saved = Flight.load(flight.path)
    assert saved.repository == new_flight().repository == str(repo / ".git")
    assert saved.project == "model"


def test_concurrent_first_queries(process: Process):
    workload(process, [Op(1, 10000, 500)])
    flight = collect(process)

    def query(_: int) -> list[tuple[object, ...]]:
        with open_flight(Flight.find(flight.path.name)) as db:
            return rows(db, "SELECT replay FROM replays")

    with ThreadPoolExecutor(3) as pool:
        assert list(pool.map(query, range(3))) == [[(1,)]] * 3


@pytest.mark.parametrize("code", [0, 7])
def test_any_command_has_a_flight(code: int):
    argv = ["run", "--note", "why", sys.executable, "-c", f"raise SystemExit({code})"]
    assert main(argv) == code
    flight = Flight.find()
    assert (flight.exit_code, flight.level, flight.note) == (code, 0, "why")
    assert flight.command == ["run", *argv[3:]]
    assert not flight.recorded


def test_a_command_writes_tables_of_its_flight() -> None:
    code = "import os; open(os.environ['TT_PILOT_FLIGHT'] + '/tables/x.csv', 'w').write('a\\n7\\n')"
    assert main(["run", sys.executable, "-c", code]) == 0
    assert rows(open_flight(Flight.find()), "FROM x") == [(7,)]


def test_add_leaves_the_file_of_the_user_in_place(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    new_flight().finish(0)
    (tmp_path / "loss.csv").write_text("step,loss\n1,0.5\n")
    (tmp_path / "notes.txt").touch()
    assert main(["add", "1", str(tmp_path / "loss.csv")]) == 0
    assert main(["query", "1", "loss", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"step": 1, "loss": 0.5}]
    assert main(["add", "1", str(tmp_path / "notes.txt")]) == 2
    assert main(["add", "1", str(tmp_path / "nothing.csv")]) == 2


def test_a_warm_worker_gives_each_flight_its_own_rows(process: Process) -> None:
    """The worker writes on into the files that it has open while the flights change."""
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    found = []
    for i in (1, 2):
        flight = new_flight()
        with Collector(flight) as collector:
            collector.follow(process.path.parent, fresh=i == 1)
            process.row("telemetry", time_ns=i * 10_000 - 1, composed=2 * i - 2, read=2 * i - 2)
            process.replay([Op(1, start=i * 10_000, cycles=500, replay=i)])
            process.row("telemetry", time_ns=i * 10_000 + 1, composed=2 * i, read=2 * i)
        flight.started_ns = i * 10_000 - 2 if i > 1 else 0
        flight.finish(0)
        found.append(flight)
    assert process.path.exists()  # it is the worker's
    for i, flight in enumerate(found, 1):
        db = open_flight(flight)
        assert rows(db, "SELECT replay, trace FROM replays") == [(i, 0)]
        assert rows(db, "SELECT written, stored, lost, removed FROM coverage") == [(2, 2, 0, 0)]
        assert rows(db, "SELECT value FROM health WHERE \"check\" = 'rows_lost'") == [(0,)]


def test_the_files_of_a_process_that_still_records_stay(capsys: pytest.CaptureFixture[str]) -> None:
    with Collector(new_flight()) as collector:
        spool = Path(collector.environment()["TT_METAL_FLIGHT_RECORDER"])
        (spool / str(os.getpid())).mkdir()
        (spool / str(os.getpid()) / "definitions.jsonl").touch()
    assert str(spool) in capsys.readouterr().err
    assert spool.exists()
    shutil.rmtree(spool)
    with Collector(new_flight()) as collector:
        spool = Path(collector.environment()["TT_METAL_FLIGHT_RECORDER"])
    assert not spool.exists()


def test_a_question_collects_what_a_killed_tt_pilot_left() -> None:
    flight = new_flight()
    spool = Path(Collector(flight).environment()["TT_METAL_FLIGHT_RECORDER"])
    writer = empty_process(spool.parent, spool / str(PID))
    writer.capacity = 4
    collector = Collector(flight)
    collector.follow(spool)
    for i in range(10):
        writer.event("e", i + 1)
        if i in {5, 8}:
            collector.poll()
    flight.process = Identity(1, "another boot")
    flight.save()
    assert Flight.find().state == "lost"
    db = open_flight(Flight.find())
    assert rows(db, "SELECT count(*) FROM events WHERE name = 'e'") == [(10,)]
    assert rows(db, "SELECT value FROM health WHERE \"check\" = 'rows_lost'") == [(0,)]
    assert not spool.exists()
    assert rows(open_flight(Flight.find()), "SELECT count(*) FROM events WHERE name = 'e'") == [
        (10,)
    ]


# -- the folder of a flight ------------------------------------------------------------------------


def test_old_records_go_and_the_story_stays(process: Process) -> None:
    old = collect(process)
    open_flight(old).close()
    old.revise(note="slow reads", moments=[{"what": "wait"}])
    live, opened = new_flight(), new_flight()
    (live.path / "records").mkdir()
    (opened.path / "records").mkdir()
    opened.finish(0)
    for flight in (old, live, opened):
        os.utime(flight.path, (0, 0))
    main(["ls"])  # a look at the list keeps nothing
    open_flight(opened).close()
    assert new_flight().number == 4
    assert [Flight.load(f.path).recorded for f in (old, live, opened)] == [False, True, True]
    assert not list(old.path.glob("cache-*"))
    found = Flight.find("1")
    assert (found.expired, found.note, found.state) == (True, "slow reads", "done")
    assert rows(open_flight(found), "SELECT count(*) FROM replays") == [(0,)]
    assert Flight.find("1").moments == [{"what": "wait"}]


def test_a_question_keeps_a_note_that_came_meanwhile() -> None:
    new_flight().finish(0)
    read_before = Flight.find("1")
    assert main(["note", "1", "slow", "reads"]) == 0
    open_flight(read_before).close()
    assert (Flight.find("1").note, Flight.find("1").moments) == ("slow reads", [])


def test_an_unreadable_flight_does_not_block_the_others(capsys: pytest.CaptureFixture[str]) -> None:
    old = new_flight().path
    (old / "flight.json").write_text("{")
    os.utime(old, (0, 0))
    (old.parent / "2-backup").mkdir()
    (old.parent / "3").touch()
    assert new_flight().number == 4
    assert main(["ls"]) == 0
    assert main(["wait", "1"]) == 2
    assert "cannot read" in capsys.readouterr().err
    assert old.exists()


def test_a_flight_of_an_earlier_version_opens() -> None:
    old = new_flight().path
    (old / "flight.json").unlink()
    content = {
        "kind": "record", "command": ["python", "x.py"], "directory": "/repo", "level": 2, "started_ns": 5, "started_realtime_ns": 9,
        "ended_ns": 10**9, "exit_code": -15, "collector_pid": 1, "note": "before", "of_before": 1,
    }  # fmt: skip
    (old / "run.json").write_text(json.dumps(content))
    flight = Flight.find("1")
    assert (flight.command, flight.note) == (["record", "python", "x.py"], "before")
    assert (flight.exit_code, flight.state) == (128 + signal.SIGTERM, "stopped")
    assert rows(open_flight(flight), "SELECT count(*) FROM health") != [(0,)]
