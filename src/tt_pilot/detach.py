"""Run a tt-pilot command as a user service, which outlives the shell and the agent that started it."""

import contextlib
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from tt_pilot import client
from tt_pilot.client import HELD
from tt_pilot.recording import Recording

ANSWER = "TT_PILOT_DETACHED"
"""Where the service writes the flight number or the reason it could not start."""
OUTPUT = "output.log"
START_SECONDS = 20


def submit(argv: list[str]) -> str:
    """Start the same command again in a service and return the number of its flight."""
    answer = client.home() / f"detached-{uuid.uuid4().hex}"
    log = answer.with_suffix(".log")
    # systemd rejects names that a shell may export, such as those of functions.
    names = [name for name in os.environ if name.isidentifier() and name != HELD]
    service = [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        f"--unit=tt-pilot-{answer.name}",
        f"--working-directory={Path.cwd()}",
        "--property=KillSignal=SIGINT",
        # A warm worker outlives the command that started it, and killing it would leave the card open.
        "--property=KillMode=process",
        f"--property=StandardOutput=append:{log}",
        f"--property=StandardError=append:{log}",
        *(f"--setenv={name}" for name in names),
        f"--setenv={ANSWER}={answer}",
    ]
    subprocess.run([*service, sys.executable, "-P", "-m", "tt_pilot", *argv], check=True)  # noqa: S603
    end = time.monotonic() + START_SECONDS
    while not answer.exists():
        if time.monotonic() > end:
            raise LookupError(f"the service did not start, see {log}")
        time.sleep(0.05)
    reply = answer.read_text()
    answer.unlink()
    if reply.startswith("error: "):
        log.unlink(missing_ok=True)
        raise LookupError(reply.removeprefix("error: "))
    return reply


def detached() -> bool:
    """Whether this process is the service."""
    return ANSWER in os.environ


def announce(flight: Recording) -> None:
    """Tell the shell that submitted us the flight, and send the output there."""
    if not (name := os.environ.pop(ANSWER, "")):
        return
    answer = Path(name)
    with (flight.path / OUTPUT).open("ab") as log:
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
    with contextlib.suppress(FileNotFoundError):
        answer.with_suffix(".log").unlink()
    _reply(answer, flight.path.name)


def refused(error: Exception) -> None:
    """Wake the submitter if setup failed before announce took over the log."""
    if name := os.environ.pop(ANSWER, ""):
        _reply(Path(name), f"error: {error}")


def _reply(answer: Path, message: str) -> None:
    temporary = answer.with_suffix(".tmp")
    temporary.write_text(message, newline="\n")
    temporary.replace(answer)
