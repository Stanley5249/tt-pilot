"""Run a command under the flight recorder, or finish what another recorder left."""

import shutil
import sys
import tempfile
import time
from pathlib import Path

from tt_pilot import hang
from tt_pilot.collect import Collector
from tt_pilot.cores import leave_step_core
from tt_pilot.handover import FLIGHT, REQUEST
from tt_pilot.process import Process
from tt_pilot.recording import Recording
from tt_pilot.turn import Job

POLL_SECONDS = 0.25


BUFFER_MB = 256  # shared memory that a process may fill while the collector is busy
# Seconds without progress after which a program counts as hung. A server's first long program may be slower than any
# benchmark's, so this is longer than for the warm worker.
HANG_SECONDS = 30


def environment(spool: Path, *, level: int, buffer_mb: int = BUFFER_MB) -> dict[str, str]:
    """Return the variables that turn the recorder on in a child process."""
    return {
        "TT_METAL_FLIGHT_RECORDER": str(spool),
        "TT_METAL_FLIGHT_RECORDER_LEVEL": str(level),
        "TT_METAL_FLIGHT_RECORDER_BUFFER_MB": str(buffer_mb),
        # The DRAM that tt-metal reserves for a profiler; it gives each core a ring of 8192 records or more.
        "TT_METAL_PROFILER_PROGRAM_SUPPORT_COUNT": "5000",
    }


def record(recording: Recording, command: list[str], buffer_mb: int = BUFFER_MB) -> int:
    """Run ``command``, collect into ``recording``, and return the exit code."""
    spool = Path(tempfile.mkdtemp(prefix=f"tt-pilot-{recording.path.name}-", dir="/dev/shm"))
    (recording.path / "spool").symlink_to(spool)
    recorder = environment(spool, level=recording.level, buffer_mb=buffer_mb)
    recorder |= hang.environment(recording.path.resolve() / "hang", HANG_SECONDS)
    # In a group of its own, a server hears Ctrl-C only through us, and can shut down its engine itself.
    with Job(own_group=True) as job:
        try:
            job.start(command, recorder)
        except OSError:
            (recording.path / "spool").unlink()
            spool.rmdir()
            recording.finish(1)
            raise
        collector = Collector(recording, spool)
        while not job.ended():
            collector.poll()
            time.sleep(POLL_SECONDS)
        code = job.code()
        _finish(
            collector, code
        )  # still inside, because a second stop must not cut the recording short
        return code


def _writes(folder: Path) -> bool:
    """Whether the process still runs that TT-Metal named this folder of a spool after."""
    definitions = folder / "definitions.jsonl"
    file = definitions if definitions.exists() else folder
    return Process.that_wrote(int(folder.name), file).runs()


def attach(recording: Recording, spool: Path) -> None:
    """Collect from processes that another command started, live or after a crash."""
    collector = Collector(recording, spool)
    try:
        while any(_writes(folder) for folder in spool.iterdir() if folder.name.isdecimal()):
            collector.poll()
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        print(f"tt-pilot: detached from {spool}", file=sys.stderr)
        collector.finish(None)  # Ctrl-C is how a user detaches. The process still needs its files.
        (recording.path / "spool").unlink(missing_ok=True)
        return
    _finish(collector, None)


def _finish(collector: Collector, exit_code: int | None) -> None:
    # Only writers already gone before the last poll are safe to remove.
    finished = []
    for definitions in collector.spool.glob("[0-9]*/definitions.jsonl"):
        if _writes(definitions.parent):
            print(
                f"tt-pilot: process {definitions.parent.name} is still recording in {collector.spool}",
                file=sys.stderr,
            )
        else:
            finished.append(definitions.parent)
    if collector.recording.kind == "worker":
        # The client holds the worker directory lock while waiting for this handover.
        # Only the client publishes the completed flight.
        _hand_over(collector)
    else:
        collector.finish(exit_code)
    (collector.recording.path / "spool").unlink(missing_ok=True)
    for folder in finished:
        shutil.rmtree(folder)
    if not any(collector.spool.iterdir()):
        collector.spool.rmdir()


# -- a warm worker ---------------------------------------------------------------------------


def follow(recording: Recording, worker: Process) -> None:
    """Collect from a warm worker until it ends, and give each flight its part."""
    leave_step_core()  # before DuckDB starts its threads
    collector = Collector(recording, (recording.path / "spool").resolve())
    recording.collector = Process.current()
    recording.save()
    request = recording.path / REQUEST
    while worker.runs():
        if request.exists():
            _hand_over(collector)
            request.unlink()
        else:
            collector.poll()
        time.sleep(POLL_SECONDS)
    _finish(collector, None)
    shutil.rmtree(recording.path)


def _hand_over(collector: Collector) -> None:
    file = collector.recording.path / FLIGHT
    try:
        flight = Recording.load(Path(file.read_text()) / "run.json")
    except (OSError, LookupError):  # no command since the last flight, or its folder is gone
        return
    collector.hand_over(flight)
    file.unlink()


if __name__ == "__main__":
    follow(Recording.load(Path(sys.argv[1]) / "run.json"), Process(int(sys.argv[2]), sys.argv[3]))
