"""Give each flight what a warm worker recorded for it.

One collector follows a worker through many commands. It writes to a folder of its own, and moves the files to the folder of
a flight when that flight ends or another one begins.
"""

import contextlib
import time
from pathlib import Path

from tt_pilot.client import alive
from tt_pilot.recording import Recording, locked

# Files in the folder of a worker's collector: the flight that gets what comes next, and a request to hand it over.
FLIGHT, REQUEST = "flight", "request"
# The recorder reads the chips every 50 ms, and chip 1 through Ethernet.
READ_SECONDS = 0.5


def claim(folder: Path, flight: Path) -> None:
    """Give a flight what the worker records from now on."""
    with locked(folder):
        file = folder / FLIGHT
        if file.exists():
            if file.read_text() == str(flight):
                return
            _flush(folder, 30)
        temporary = folder / "flight.tmp"
        temporary.write_text(str(flight), newline="\n")
        temporary.replace(file)


def hand_over(folder: Path, timeout: float = 30, *, flight: Path | None = None) -> None:
    """A queued job may already have flushed our flight and claimed the next one."""
    with contextlib.suppress(FileNotFoundError), locked(folder):
        if flight is None or (folder / FLIGHT).read_text() == str(flight):
            _flush(folder, timeout)


def _flush(folder: Path, timeout: float) -> None:
    time.sleep(READ_SECONDS)
    request = folder / REQUEST
    end = time.monotonic() + timeout
    # A worker that ended has no folder any more, and its collector gave the flight the rest.
    with contextlib.suppress(FileNotFoundError):
        request.touch()
        while request.exists():
            time.sleep(0.02)
            pid = Recording.load(folder / "run.json").collector_pid  # 0 until the collector starts
            if time.monotonic() > end or (pid and not alive(str(pid))):
                raise LookupError("the collector does not answer, so the flight lacks records")
