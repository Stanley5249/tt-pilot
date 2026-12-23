"""Run a command under the flight recorder, or finish what another recorder left."""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tt_pilot import hang
from tt_pilot.client import alive
from tt_pilot.collect import Collector
from tt_pilot.cores import leave_step_core
from tt_pilot.recording import Recording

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
    # Its own group keeps a terminal's Ctrl-C from reaching the child twice.
    child = subprocess.Popen(command, env=dict(os.environ) | recorder, process_group=0)  # noqa: S603
    before = {
        number: signal.signal(number, lambda number, _: child.send_signal(number))
        for number in (signal.SIGINT, signal.SIGTERM)
    }
    collector = Collector(recording, spool)
    while child.poll() is None:
        collector.poll()
        time.sleep(POLL_SECONDS)
    _finish(collector, child.returncode)
    for number, handler in before.items():
        signal.signal(number, handler)
    return child.returncode


def attach(recording: Recording, spool: Path) -> None:
    """Collect from processes that another command started, live or after a crash."""
    collector = Collector(recording, spool)
    try:
        while any(alive(process.name) for process in spool.iterdir() if process.name.isdecimal()):
            _poll(collector)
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
        if alive(definitions.parent.name):
            print(
                f"tt-pilot: process {definitions.parent.name} is still recording in {collector.spool}",
                file=sys.stderr,
            )
        else:
            finished.append(definitions.parent)
    collector.finish(exit_code)
    (collector.recording.path / "spool").unlink(missing_ok=True)
    for folder in finished:
        shutil.rmtree(folder)
    if not any(collector.spool.iterdir()):
        collector.spool.rmdir()


# -- a warm worker ---------------------------------------------------------------------------

FLUSHED = (
    "flushed"  # a file in the recording: the monotonic time of the last request that it answered
)


def _poll(collector: Collector) -> None:
    # A request belongs to the recording. Its collector can change during recovery.
    folder = collector.recording.path
    request = folder / "flush"
    if not request.exists():
        collector.poll()
        return
    request.unlink()
    when = time.monotonic_ns()
    collector.poll(final=True)
    temporary = folder / "flushed.tmp"
    temporary.write_text(str(when), newline="\n")
    temporary.replace(folder / FLUSHED)


def follow(recording: Recording, pid: int) -> None:
    """Collect from a warm worker until it ends."""
    leave_step_core()  # before DuckDB starts its threads
    spool = (recording.path / "spool").resolve()
    collector = Collector(recording, spool)
    recording.collector_pid = os.getpid()
    recording.save()
    while alive(str(pid)):
        _poll(collector)
        time.sleep(POLL_SECONDS)
    _finish(collector, None)
    if not (recording.path / "definitions").is_dir():
        shutil.rmtree(
            recording.path
        )  # its TTNN has no flight recorder, or it never opened the card


def flush(recording: Recording, timeout: float = 30) -> None:
    """Wait until the collector of a warm worker has copied every row up to now."""
    if not recording.collector_pid:
        raise LookupError(f"the collector of {recording.path} did not start")
    if recording.ended_ns is not None or not alive(str(recording.collector_pid)):
        return
    asked = time.monotonic_ns()
    (recording.path / "flush").touch()
    end = time.monotonic() + timeout
    file = recording.path / FLUSHED
    while time.monotonic() < end:
        if file.exists() and int(file.read_text() or 0) >= asked:
            return
        if not alive(str(recording.collector_pid)):
            return
        time.sleep(0.05)
    raise LookupError(f"the collector of {recording.path} did not answer for {timeout:g} s")


if __name__ == "__main__":
    follow(Recording.load(Path(sys.argv[1]) / "run.json"), int(sys.argv[2]))
