import json
import os
import shutil
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import PID, Op, Process, ask, collect, new_flight, rows, workload

from tt_pilot import client, process
from tt_pilot.cli import main
from tt_pilot.collect import Collector
from tt_pilot.evidence import open_evidence
from tt_pilot.handover import claim, hand_over
from tt_pilot.process import Process as Identity
from tt_pilot.record import record
from tt_pilot.recording import Recording, expire, flights


def test_files_hold_the_rows_as_written(process: Process) -> None:
    process.capacity = 4
    ops = [Op(1, start=2**33 + 100 * i, cycles=70_000, brisc=(2, 4, 6)) for i in range(5)]
    recording = new_flight()
    collector = Collector(recording, process.path.parent)
    process.ops(ops[:3])
    collector.poll()
    # A finished file leaves shared memory at once, and no file waits for another poll.
    assert [file.name for file in process.path.glob("records.*")] == ["records.000001"]
    process.ops(ops[3:])
    collector.finish(exit_code=0)
    found = duckdb.execute(
        f"SELECT pid, x, start_lo, cycles, brisc2 FROM '{recording.path}/records/*.parquet'"
    ).fetchall()
    assert sorted(found) == sorted(
        (PID, x, op.start & 0xFFFFFFFF, 35_000, 3) for op in ops for x in range(2)
    )


def test_core_start_survives_a_48_bit_wrap(process: Process) -> None:
    start = 2**48 + 123
    workload(process, [Op(1, start=start, cycles=100)])
    assert ask(process, "SELECT DISTINCT start_cycle FROM cores") == [(start,)]


def test_another_collector_finishes_what_a_dead_one_began(process: Process) -> None:
    process.capacity = 4
    recording = new_flight()
    for i in range(10):
        process.event("e", i + 1)
        if i in {5, 8}:
            Collector(recording, process.path.parent).poll()
    assert recording.status == "running"
    Collector(Recording.find(), process.path.parent).finish(exit_code=None)
    assert len(Recording.find().files("events")) == 1
    db = open_evidence(Recording.find())
    assert rows(db, "SELECT start_ns FROM events WHERE name = 'e' ORDER BY ALL") == [
        (i + 1,) for i in range(10)
    ]
    assert rows(db, "SELECT value FROM health WHERE \"check\" = 'rows_lost'") == [(0,)]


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
    recording = new_flight(disk_mb=1)
    collector = Collector(recording, process.path.parent)
    workload(process)
    for i in range(1, 101):
        process.replay([Op(1, start=10_000 * i + 500, cycles=500 + i, replay=i, cores=10)])
        collector.poll()
    collector.finish(exit_code=0)
    sizes = [file.stat().st_size for file in recording.files("records")]
    # Leave room for all but two of the files with rows. The one without rows stays.
    other = (1 << 20) - recording.size() + sum(sizes[1:3])
    (recording.path / "records" / "filler").write_bytes(bytes(other))
    collector._keep_limit()
    assert recording.dropped == {"records": 400}
    db = open_evidence(Recording.find())
    assert rows(
        db,
        "SELECT count(*), count(ns), min(replay) FILTER (complete), count_if(complete) FROM replays",
    ) == [(100, 100, 41, 60)]
    assert rows(
        db,
        "SELECT \"check\", value FROM health WHERE \"check\" IN ('rows_lost', 'records_removed')",
    ) == [("rows_lost", 0), ("records_removed", 400)]
    # Even a limit that nothing fits into leaves what may still grow, and the files that name the columns.
    recording.disk_mb = 1
    (recording.path / "records" / "filler").write_bytes(bytes(1 << 20))
    collector._keep_limit()
    assert len(recording.files("records")) == 2


def test_takes_events_from_a_process_without_the_recorder(process: Process) -> None:
    other = process.path.parent / "77"
    other.mkdir()
    (other / "events.jsonl").write_text(
        '{"name":"client.turn","start_ns":5,"end_ns":9,"text":"a"}\nbroken\n{"name":"unfinish'
    )
    found = ask(process, "SELECT pid, name, end_ns - start_ns FROM events WHERE name <> 'process'")
    assert found == [(77, "client.turn", 4)]


def test_a_run_answers_while_it_records(process: Process) -> None:
    recording = new_flight()
    workload(process, [Op(1, start=10_000, cycles=500)])
    process.row("clocks", before_ns=1, after_ns=2, cycles=1)
    process.capacity = 1
    Collector(recording, process.path.parent).poll(final=True)
    assert rows(open_evidence(recording), "SELECT ns FROM replays") == [(500,)]
    assert not list(recording.path.glob("cache-*"))


def test_evidence_is_built_once(process: Process) -> None:
    recording = collect(process)
    open_evidence(recording).close()
    [file] = recording.path.glob("cache-*")
    built = file.stat().st_mtime_ns
    open_evidence(recording).close()
    assert file.stat().st_mtime_ns == built
    assert recording.size() < file.stat().st_size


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


@pytest.mark.usefixtures("no_card")
def test_a_signal_reaches_the_workload_and_its_last_events_survive() -> None:
    command = [
        sys.executable,
        "-m",
        "tt_pilot",
        "record",
        "--",
        sys.executable,
        "-c",
        WORKLOAD,
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE, env=os.environ, text=True) as recorder:
        assert recorder.stdout is not None
        assert recorder.stdout.readline() == "ready\n"
        spool = (Recording.find().path / "spool").resolve()
        recorder.send_signal(signal.SIGTERM)
        assert recorder.wait(timeout=20) == 3
    recording = Recording.find()
    assert recording.status == "failed"
    assert not spool.exists()
    assert any(
        "clean.exit" in log.read_text() for log in (recording.path / "events").glob("*.jsonl")
    )


def test_attach_leaves_a_folder_that_a_user_named(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    spool = process.path.parent
    (spool / "notes.txt").write_text("mine")
    process.path.rename(spool / "999999999")  # no such process
    assert main(["record", "--attach", str(spool)]) == 0
    assert "health" not in capsys.readouterr().err
    assert [file.name for file in spool.iterdir()] == ["notes.txt"]


def test_passes_the_settings_on_but_keeps_those_of_the_user(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    code = "import os; print(*(os.environ[f'TT_METAL_{name}'] for name in (%s)))"
    names = "'FLIGHT_RECORDER_LEVEL', 'FLIGHT_RECORDER_BUFFER_MB', 'OPERATION_TIMEOUT_SECONDS'"
    command = [sys.executable, "-c", code % names]
    assert record(new_flight(), command, buffer_mb=9) == 0
    monkeypatch.setenv("TT_METAL_OPERATION_TIMEOUT_SECONDS", "5")
    assert record(new_flight(), command) == 0
    assert capfd.readouterr().out == "2 9 30\n2 256 5\n"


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
        ["diff", "1", "1"],
        ["log"],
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
    assert main(["query", "1", "--rows", "2", query]) == 0
    assert "30 more rows" in capsys.readouterr().out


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
    assert main(["record", "--", sys.executable, "-c", code]) == 1
    assert "the cores wait" in capsys.readouterr().err
    assert Recording.find().status == "hung"


def test_an_unknown_run_lists_the_known_ones(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = collect(process)
    assert main(["query", "7"]) == 2
    assert f"the newest are: {recording.path.name}" in capsys.readouterr().err


def test_lists_runs_next_to_those_of_another_version(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = collect(process)
    old = recording.path.with_name("7")
    old.mkdir()
    (old / "run.json").write_text('{"of_before": 1}')
    assert main(["log"]) == 0
    assert "record test" in (shown := capsys.readouterr()).out
    assert "1 more flights" in shown.err
    assert main(["query", "7"]) == 2
    assert "another version" in capsys.readouterr().err


def test_says_why_a_run_has_no_answers(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["record", "--", "true"]) == 0
    assert main(["query", "1", "health"]) == 2
    assert capsys.readouterr().err.count("no device records") == 2


def test_the_manifest_leaves_secrets_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TT_API_TOKEN", "hidden")
    monkeypatch.setenv("TT_METAL_HOME", "shown")
    new_flight()
    assert Recording.find().environment.get("TT_METAL_HOME") == "shown"
    assert "hidden" not in (Recording.find().path / "run.json").read_text()


def test_names_a_run_whose_collector_died() -> None:
    recording = new_flight()
    assert recording.status == "running"
    with subprocess.Popen([sys.executable, "-c", ""]) as gone:
        recording.collector = Identity.find(gone.pid)
        os.waitid(os.P_PID, gone.pid, os.WEXITED | os.WNOWAIT)
        assert recording.status == "collector died"  # a zombie, as long as `compare` runs
    assert recording.status == "collector died"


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
    flight.collector = Identity(bystander.pid, started[saved])
    flight.save()
    os.utime(flight.path / "run.json", (1, 1))  # before the bystander started
    assert Recording.find().status == "collector died"
    assert main(["stop", "latest"]) == 2
    assert "collector died" in capsys.readouterr().err
    assert bystander.poll() is None


def test_a_copied_legacy_flight_cannot_claim_a_live_process() -> None:
    flight = new_flight()
    file = flight.path / "run.json"
    content = json.loads(file.read_text())
    del content["collector_started"]
    file.write_text(json.dumps(content))
    assert Recording.find().collector is None
    assert main(["stop", "latest"]) == 2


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


def test_each_flight_of_a_worker_gets_its_own_rows(process: Process, tmp_path: Path) -> None:
    """The collector moves files between two commands, also when the process still writes to one."""
    folder = tmp_path / "state" / "worker"
    folder.mkdir(parents=True)
    (folder / "spool").symlink_to(process.path.parent)
    Recording(folder, "worker", disk_mb=0, collector=None).save()
    process.open_chip()
    process.capture(1, "Op1DeviceOperation")
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as worker:
        identity = Identity.find(worker.pid)
        assert identity
        collector = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tt_pilot.record",
                str(folder),
                str(worker.pid),
                identity.started,
            ]
        )
        found: list[Path] = []
        for i in (1, 2):
            flight = new_flight()
            claim(folder, flight.path)
            if i == 2:
                hand_over(folder, flight=found[0])
                assert (folder / "flight").read_text() == str(flight.path)
            process.row("telemetry", time_ns=i * 10_000 - 1, composed=2 * i - 2, read=2 * i - 2)
            process.replay([Op(1, start=i * 10_000, cycles=500, replay=i)])
            process.row("telemetry", time_ns=i * 10_000 + 1, composed=2 * i, read=2 * i)
            flight.started_ns, flight.ended_ns = i * 10_000 - 2 if i > 1 else 0, i * 10_000 + 2
            flight.save()
            hand_over(folder)
            found.append(flight.path)
        last = new_flight()
        claim(folder, last.path)
        process.event("crash", 30_000)
        worker.kill()
        hand_over(folder, timeout=5, flight=last.path)
    assert collector.wait(timeout=20) == 0
    assert not folder.exists()
    assert not process.path.parent.exists()
    for i, path in enumerate(found, 1):
        db = open_evidence(Recording.load(path / "run.json"))
        assert rows(db, "SELECT replay, trace FROM replays") == [(i, 0)]
        assert rows(db, "SELECT written, stored, lost, removed FROM coverage") == [(2, 2, 0, 0)]
        assert rows(db, "SELECT value FROM health WHERE \"check\" = 'rows_lost'") == [(0,)]
        assert rows(db, "SELECT DISTINCT missing, first_index FROM core_records") == [(0, 0)]
    # A command that ended with its worker is the one that somebody wants to look at.
    events = f"SELECT count(*) FROM '{last.path}/events/*.parquet' WHERE start_ns = 30000"
    assert duckdb.execute(events).fetchall() == [(1,)]


def test_a_flight_between_two_memory_samples_can_be_read(process: Process, tmp_path: Path) -> None:
    worker = Recording(tmp_path / "worker", "worker", disk_mb=0)
    worker.path.mkdir()
    process.open_chip()
    collector = Collector(worker, process.path.parent)
    for _ in range(2):  # within the second that one sample covers
        flight = new_flight()
        collector.hand_over(flight)
        db = open_evidence(Recording.load(flight.path / "run.json"))
        assert rows(db, "SELECT count(*) FROM events WHERE name = 'process'") != [(0,)]


def test_a_new_workers_first_command_records_into_its_own_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A command's environment decides where tt-metal writes, so it must come from the worker that runs it.

    recorder = client.home() / "recorder.json"
    recorder.write_text(json.dumps({"folder": "old", "env": {"TT_METAL_FLIGHT_RECORDER": "old"}}))
    ours, theirs = socket.socketpair()
    theirs.sendall(b"x")  # the worker is ready

    def worker() -> tuple[socket.socket, str]:
        recorder.write_text(
            json.dumps({"folder": "new", "env": {"TT_METAL_FLIGHT_RECORDER": "new"}})
        )
        return ours, "no worker was running"

    sent: list[dict[str, Any]] = []

    def ask(message: dict[str, Any], *_: object) -> Iterator[dict[str, Any]]:
        sent.append(message)
        yield {"begin": 1}
        yield {
            "code": 0,
            "problem": "",
            "seconds": 0,
            "cleanup": 0,
            "weights_reused": 0,
            "weights_loaded": 0,
        }

    monkeypatch.setattr(client, "worker", worker)
    monkeypatch.setattr(client, "ask", ask)
    with theirs:
        ran = client.run(["-c", "pass"])
        assert ran.code == 0
        assert ran.restarts == ["no worker was running"]
        assert ran.mesh_reused is None
    assert sent[0]["env"]["TT_METAL_FLIGHT_RECORDER"] == "new"


def test_a_collector_that_does_not_answer_is_reported(tmp_path: Path) -> None:
    Recording(tmp_path, "worker", collector=None).save()
    with pytest.raises(LookupError, match="does not answer"):
        hand_over(tmp_path, timeout=0.1)


def test_flights_expire_but_their_numbers_go_on() -> None:
    for _ in range(4):
        new_flight()
    old, live, opened, newest = flights()
    for path in (old, opened, newest):
        flight = Recording.load(path / "run.json")
        flight.ended_ns = 1
        flight.save()
    for path in (old, live, newest):
        os.utime(path, (0, 0))
    expire()
    assert flights() == [live, opened, newest]
    shutil.rmtree(opened)
    assert new_flight().path.name == "5"


def test_an_unreadable_flight_does_not_block_or_expire_with_the_others():
    old = new_flight().path
    (old / "run.json").write_text("{")
    os.utime(old, (0, 0))
    (old.parent / "2-backup").mkdir()
    (old.parent / "3").touch()
    assert new_flight().path.name == "2"
    assert main(["log"]) == 0
    assert main(["wait", "1"]) == 2
    expire()
    assert old.exists()


def test_an_older_recording_of_a_signal_still_has_a_shell_exit_code():
    new_flight().finish(-signal.SIGTERM)
    assert Recording.find().status == "stopped"
    assert main(["wait", "latest"]) == 128 + signal.SIGTERM


def test_attach_refuses_a_running_collector(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = new_flight()
    (recording.path / "spool").symlink_to(process.path.parent)
    assert main(["record", "--attach", str(recording.path)]) != 0
    assert "running" in capsys.readouterr().err
    assert main(["record", "--attach", str(recording.path), "--", "true"]) == 2
    assert "either --attach or a command" in capsys.readouterr().err


def test_record_leaves_a_live_writers_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tt_pilot.record import _finish

    spool = tmp_path / "spool"
    writer = spool / str(os.getpid())
    writer.mkdir(parents=True)
    definitions = writer / "definitions.jsonl"
    definitions.touch()
    _finish(Collector(new_flight(), spool), 0)
    assert definitions.exists()
    assert str(spool) in capsys.readouterr().err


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
    saved = Recording.load(flight.path / "run.json")
    assert saved.repository == new_flight().repository == str(repo / ".git")
    assert saved.project == "model"


def test_concurrent_first_queries(process: Process):
    workload(process, [Op(1, 10000, 500)])
    flight = collect(process)

    def query(_: int) -> list[tuple[object, ...]]:
        with open_evidence(Recording.find(flight.path.name)) as db:
            return rows(db, "SELECT replay FROM replays")

    with ThreadPoolExecutor(3) as pool:
        assert list(pool.map(query, range(3))) == [[(1,)]] * 3


def test_cached_query_renews_flight_but_listing_does_not(process: Process):
    flight = collect(process)
    open_evidence(flight).close()
    new_flight()
    os.utime(flight.path, (0, 0))
    open_evidence(flight).close()
    expire()
    assert flight.path.exists()
    os.utime(flight.path, (0, 0))
    main(["log", "--json"])
    expire()
    assert not flight.path.exists()


def test_failed_launch_finishes_without_spool():
    flight = new_flight()
    with pytest.raises(FileNotFoundError):
        record(flight, [str(flight.path / "missing")])
    assert Recording.find().status == "failed"
    assert not (flight.path / "spool").is_symlink()


@pytest.mark.parametrize("code", [0, 7])
def test_command_has_a_flight_without_a_worker(code: int, tmp_path: Path):
    assert (
        main(["run", "--tree", str(tmp_path), sys.executable, "-c", f"raise SystemExit({code})"])
        == code
    )
    flight = Recording.find()
    assert flight.exit_code == code
    assert flight.level == 0
    assert flight.command[:3] == ["--tree", str(tmp_path), sys.executable]
    assert flight.ended_ns
    assert not (flight.path / "records").exists()


def test_compaction_keeps_streams_separate(process: Process):
    other = Process(process.path.parent / "77")
    for writer in (process, other):
        writer.capacity = 2
        for i in range(6):
            writer.event("tick", i + 1)
    flight = collect(process)
    assert sorted(p.name for p in flight.files("events")) == sorted(
        [f"{pid}-000000000000.parquet" for pid in (77, PID)]
    )
    assert rows(
        open_evidence(flight),
        "SELECT pid,count(*) FROM events WHERE name='tick' GROUP BY pid ORDER BY pid",
    ) == sorted([(PID, 6), (77, 6)])
