import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import PID, Op, Process, ask, collect, new_run, rows, workload

from tt_pilot import client
from tt_pilot.cli import main
from tt_pilot.collect import Collector
from tt_pilot.evidence import open_evidence
from tt_pilot.record import flush, follow, record
from tt_pilot.recording import Recording


def test_files_hold_the_rows_as_written(process: Process) -> None:
    process.capacity = 4
    ops = [Op(1, start=2**33 + 100 * i, cycles=70_000, brisc=(2, 4, 6)) for i in range(5)]
    recording = new_run()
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
    assert ask(process, "SELECT DISTINCT start FROM cores") == [(start,)]


def test_another_collector_finishes_what_a_dead_one_began(process: Process) -> None:
    process.capacity = 4
    recording = new_run()
    for i in range(10):
        process.event("e", i + 1)
        if i in {5, 8}:
            Collector(recording, process.path.parent).poll()
    assert recording.status == "running"
    Collector(Recording.find(), process.path.parent).finish(exit_code=None)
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
    assert ask(process, "SELECT value, level FROM health WHERE \"check\" = 'rows_lost'") == [
        (4, "bad")
    ]


def test_the_disk_limit_removes_the_oldest_records(process: Process) -> None:
    process.capacity = 200
    recording = new_run(disk_mb=1)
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
        "SELECT count(*), count(ns), min(replay) FILTER (complete), count_if(complete) FROM steps",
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
    recording = new_run()
    workload(process, [Op(1, start=10_000, cycles=500)])
    process.row("clocks", before_ns=1, after_ns=2, cycles=1)
    process.capacity = 1
    Collector(recording, process.path.parent).poll(final=True)
    assert rows(open_evidence(recording), "SELECT ns FROM steps") == [(500,)]
    assert not list(recording.path.glob("evidence-*"))


def test_evidence_is_built_once(process: Process) -> None:
    recording = collect(process)
    open_evidence(recording).close()
    [file] = recording.path.glob("evidence-*")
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
signal.signal(signal.SIGTERM, stop)
print("ready", flush=True)
time.sleep(30)
"""


def test_a_signal_reaches_the_workload_and_its_last_events_survive() -> None:
    command = [
        sys.executable,
        "-m",
        "tt_pilot",
        "record",
        "--name",
        "signal",
        "--",
        sys.executable,
        "-c",
        WORKLOAD,
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE, env=os.environ, text=True) as recorder:
        assert recorder.stdout is not None
        assert recorder.stdout.readline() == "ready\n"
        spool = (Recording.find("signal").path / "spool").resolve()
        recorder.send_signal(signal.SIGTERM)
        assert recorder.wait(timeout=20) == 3
    recording = Recording.find("signal")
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
    assert record(new_run(), command, buffer_mb=9) == 0
    monkeypatch.setenv("TT_METAL_OPERATION_TIMEOUT_SECONDS", "5")
    assert record(new_run(), command) == 0
    assert capfd.readouterr().out == "2 9 30\n2 256 5\n"


def test_record_finds_commands_of_its_own_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A tt-pilot in the environment of a workload must start what is installed beside it."""
    tool = tmp_path / "bin" / "serve"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nexit 3\n", newline="\n")
    tool.chmod(0o755)
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tool.parent}:/usr/bin:/bin")
    before = signal.getsignal(signal.SIGTERM)
    assert record(new_run(), ["serve"]) == 3
    assert signal.getsignal(signal.SIGTERM) == before


def test_the_command_line_answers_in_json(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    workload(process, [Op(1, start=10_000, cycles=500)])
    collect(process)
    main(["query", "test", "--json", "SELECT view_name FROM duckdb_views() WHERE NOT internal"])
    views = [row["view_name"] for row in json.loads(capsys.readouterr().out)]
    macros = [
        "costs()",
        "costs(per := 'label')",
        "bounds()",
        "gaps()",
        "op_cores(1)",
        "span_ops('x')",
        "step_ops()",
    ]
    for query in (*views, *macros, "SELECT 1 AS x"):
        assert main(["query", "test", query, "--json"]) == 0, query
        assert capsys.readouterr().out[0] == "[", query
    for command in (
        ["query", "test"],
        ["compare", "--recordings", "test", "test"],
        ["query"],
    ):
        assert main([*command, "--json"]) == 0, command
        assert capsys.readouterr().out.startswith("[{"), command
    assert main(["query", "test", "programs"]) == 0  # a table with lists
    assert "a/reader.cpp" in capsys.readouterr().out
    query = "SELECT repeat('x', 80) AS name, NULL AS missing, i FROM range(32) AS t(i)"
    assert main(["query", "test", query]) == 0
    table = capsys.readouterr().out
    assert "missing" in table
    assert table.count("x" * 80) == 32
    assert main(["query", "test", "--rows", "2", query]) == 0
    assert "30 more rows" in capsys.readouterr().out


def test_an_answer_warns_when_many_records_were_lost(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    workload(process, [Op(1, start=10_000, cycles=500)])
    process.row("telemetry", time_ns=10, composed=100, read=2, overwritten=98)
    collect(process)
    assert main(["query", "test", "costs"]) == 0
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


def test_an_unknown_run_lists_the_known_ones(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = collect(process)
    assert main(["query", "nothing"]) == 2
    assert recording.path.name in capsys.readouterr().err


def test_lists_runs_next_to_those_of_another_version(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = collect(process)
    old = recording.path.parent / "20200101-000000-old"
    old.mkdir()
    (old / "run.json").write_text('{"of_before": 1}')
    assert main(["query"]) == 0
    assert recording.path.name in (shown := capsys.readouterr()).out
    assert "1 more recordings" in shown.err
    assert main(["query", "old"]) == 2
    assert "another version" in capsys.readouterr().err


def test_says_why_a_run_has_no_answers(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["record", "--name", "nothing", "--", "true"]) == 0
    assert main(["query", "nothing", "health"]) == 2
    assert capsys.readouterr().err.count("no device records") == 2


def test_the_manifest_leaves_secrets_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TT_API_TOKEN", "hidden")
    monkeypatch.setenv("TT_METAL_HOME", "shown")
    new_run()
    assert Recording.find().environment.get("TT_METAL_HOME") == "shown"
    assert "hidden" not in (Recording.find().path / "run.json").read_text()


def test_names_a_run_whose_collector_died() -> None:
    recording = new_run()
    assert recording.status == "running"
    with subprocess.Popen([sys.executable, "-c", ""]) as gone:
        recording.collector_pid = gone.pid
        os.waitid(os.P_PID, gone.pid, os.WEXITED | os.WNOWAIT)
        assert recording.status == "collector died"  # a zombie, as long as `compare` runs
    assert recording.status == "collector died"


def test_a_warm_workers_collector_flushes_on_request_and_ends_with_it(process: Process) -> None:
    spool = process.path.parent
    recording = new_run("warm")
    (recording.path / "spool").symlink_to(spool)
    process.ops([Op(1, start=2**33, cycles=500)])  # one row in a file that the process still writes
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as worker:
        collector = subprocess.Popen(
            [sys.executable, "-m", "tt_pilot.record", str(recording.path), str(worker.pid)]
        )
        deadline = time.monotonic() + 20
        while Recording.find("warm").collector_pid != collector.pid and time.monotonic() < deadline:
            time.sleep(0.05)
        flush(Recording.find("warm"))
        assert rows(open_evidence(Recording.find("warm")), "SELECT count(*) FROM cores") == [(2,)]
        worker.kill()
    assert collector.wait(timeout=20) == 0
    assert Recording.find("warm").status == "ended"
    assert not spool.exists()


def test_a_workers_recording_without_records_goes(tmp_path: Path) -> None:
    recording = new_run("empty")
    spool = tmp_path / "spool"
    spool.mkdir()
    (recording.path / "spool").symlink_to(spool)
    with subprocess.Popen([sys.executable, "-c", ""]) as gone:
        pass
    follow(recording, gone.pid)
    assert not recording.path.exists()


def test_a_new_worker_starts_for_another_recorder_level(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))  # not the folder of a real worker
    monkeypatch.setenv("TT_PILOT_RECORD", "1")
    before = client.identity()
    monkeypatch.setenv("TT_PILOT_VARIANT", "a")  # what a run sets for itself
    assert client.identity() == before
    monkeypatch.setenv("TT_PILOT_RECORD", "2")
    assert client.identity() != before
    monkeypatch.setenv("TT_PILOT_RECORD", "0")
    assert client.start_recording() == {}


def test_a_new_workers_first_command_records_into_its_own_recording(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A command's environment decides where tt-metal writes, so it must come from the worker that runs it.

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    recorder = client.home() / "recorder.json"
    recorder.write_text(
        json.dumps({"recording": "old", "env": {"TT_METAL_FLIGHT_RECORDER": "old"}})
    )
    ours, theirs = socket.socketpair()
    theirs.sendall(b"x")  # the worker is ready

    def worker() -> tuple[socket.socket, str]:
        recorder.write_text(
            json.dumps({"recording": "new", "env": {"TT_METAL_FLIGHT_RECORDER": "new"}})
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


def test_a_collector_that_never_started_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It must not be asked with a signal, which would reach the client itself."""
    monkeypatch.setattr(client, "home", lambda: tmp_path)
    first, second = (Path(client.start_recording()["TT_METAL_FLIGHT_RECORDER"]) for _ in range(2))
    assert first != second  # also when both begin in the same second
    for spool in (first, second):
        spool.rmdir()
    with pytest.raises(LookupError, match="did not start"):
        flush(Recording.find())


def test_old_recordings_of_warm_workers_go(tmp_path: Path) -> None:

    for i in range(7):
        recording = Recording(tmp_path / f"2026-{i}-warm", client.WORKER, "", 1, 0)
        recording.path.mkdir()
        recording.ended_ns = 1
        recording.save()
    user = Recording(tmp_path / "2026-0-mine-warm", ["python", "bench.py"], "", 1, 0)
    user.path.mkdir()
    user.save()
    client._prune(tmp_path)
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["2026-0-mine-warm", *(f"2026-{i}-warm" for i in range(3, 7))]


def test_attach_refuses_a_running_collector(
    process: Process, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = new_run()
    (recording.path / "spool").symlink_to(process.path.parent)
    assert main(["record", "--attach", str(recording.path)]) != 0
    assert "running" in capsys.readouterr().err


def test_record_leaves_a_live_writers_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tt_pilot.record import _finish

    spool = tmp_path / "spool"
    writer = spool / str(os.getpid())
    writer.mkdir(parents=True)
    definitions = writer / "definitions.jsonl"
    definitions.touch()
    _finish(Collector(new_run(), spool), 0)
    assert definitions.exists()
    assert str(spool) in capsys.readouterr().err


def test_recovered_collector_answers_flush(process: Process) -> None:
    recording = new_run()
    (recording.path / "spool").symlink_to(process.path.parent)
    recording.collector_pid = 999999999
    recording.save()
    process.ops([Op(1, start=1000, cycles=500)])
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as writer:
        process.path.rename(process.path.with_name(str(writer.pid)))
        with subprocess.Popen(
            [sys.executable, "-m", "tt_pilot", "record", "--attach", str(recording.path)]
        ) as collector:
            try:
                deadline = time.monotonic() + 10
                while Recording.find().collector_pid != collector.pid:
                    assert collector.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                flush(Recording.find(), timeout=5)
                assert rows(open_evidence(Recording.find()), "SELECT count(*) FROM cores") == [(2,)]
            finally:
                writer.kill()
                writer.wait()
                collector.wait(timeout=10)
    assert collector.returncode == 0
    assert Recording.find().status == "ended"
    assert not process.path.parent.exists()
