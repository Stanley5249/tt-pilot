"""Reach the warm worker: a process that keeps the mesh and the weights of one command for the next one.

One worker serves the account. Whoever has the turn on the card owns the worker too, so it needs no queue of its own.
``worker.json`` in the run folder says which process it is, the environment that it started with, and where it records. The
file ``open`` exists while it has the card open.
"""

import contextlib
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tt_pilot import hang
from tt_pilot.card import LATE, run_folder, say, users
from tt_pilot.deadline import GRACE
from tt_pilot.flight import FLIGHT, RECORD, TURN
from tt_pilot.process import Process

if TYPE_CHECKING:
    from tt_pilot.collect import Collector

# Installed packages read these when they are imported, and they stay imported.
PREFIXES = (
    "TT_",
    "TTNN_",
    "VLLM_",
    "HF_",
    "HUGGINGFACE_",
    "TRANSFORMERS_",
    "TOKENIZERS_",
    "TORCH_",
    "LD_",
    "OMP_",
    "MKL_",
    "OPENBLAS_",
    "ARCH_NAME",
    "PYTHON",
    "HOME",
    "XDG_",
)
# Starts the worker in the workload's Python, where tt-pilot may not be installed. Our package is found once, by its
# folder, so nothing else from the environment of tt-pilot can be imported there.
START = "import sys; sys.path.insert(0, sys.argv.pop(1)); import tt_pilot; del sys.path[0]; from tt_pilot.worker import main; main()"
PACKAGE = Path(__file__).resolve().parent
BUFFER_MB = 256  # shared memory that a process may fill while the collector is busy
FRESH = "no worker was running"


def script(argv: list[str]) -> list[str]:
    """Return what `python` would run: a file, or ``-m`` or ``-c`` and what follows. Nothing for any other program."""
    if (python := shutil.which("python")) and shutil.which(argv[0]) == python:
        argv = argv[1:]
    if argv[:1] in (["-m"], ["-c"]):
        return argv if argv[1:] else []
    return argv if argv[:1] and argv[0].endswith(".py") else []


def fits() -> bool:
    """Whether the Python of the workload, the first one on PATH, has TTNN. Otherwise a worker has nothing to keep."""
    probe = "import sys; from importlib.util import find_spec; sys.exit(not find_spec('ttnn'))"
    python = shutil.which("python")
    return bool(python) and not subprocess.run([python, "-P", "-c", probe], check=False).returncode  # noqa: S603


def identity(record: str) -> dict[str, Any]:
    """What a process reads only when it starts. A command with another one needs a new worker."""
    env = {k: v for k, v in sorted(os.environ.items()) if k.startswith(PREFIXES)}
    # The worker itself sees when a file of tt-pilot changes, so only the copy matters here.
    return {"Python": shutil.which("python"), "tt-pilot": str(PACKAGE), "--record": record} | {
        name: value for name, value in env.items() if not name.startswith("TT_PILOT_")
    }


def changed(old: dict[str, Any], new: dict[str, Any]) -> str:
    """Name what differs between two identities. Values may be secrets, so they stay out."""
    return ", ".join(k for k in {**new, **old} if old.get(k) != new.get(k))


def about() -> dict[str, Any]:
    """What we know about the last worker that started, which may have ended."""
    try:
        return json.loads((run_folder() / "worker.json").read_text())
    except (FileNotFoundError, ValueError):  # none yet, or it is being written
        return {}


def resident() -> Process | None:
    """Return the process of the worker while it runs."""
    process = Process(**found) if (found := about().get("process")) else None
    return process if process and process.runs() else None


def stop() -> bool:
    """End the worker, and leave a card that the next program can open. Return whether that took a reset."""
    if worker := resident():
        worker.signal(signal.SIGTERM)
        end = (
            time.monotonic() + 2 * GRACE
        )  # it may clean up after a command, and then close the mesh
        while worker.runs():
            if time.monotonic() > end:
                say("the worker does not close the card, so end it")
                worker.signal(signal.SIGKILL)
                end = float("inf")
            time.sleep(0.05)
    if spool := about().get("spool"):
        shutil.rmtree(spool, ignore_errors=True)
    if (run_folder() / "open").exists():
        say("the last worker did not close the card, so reset it")
        reset()
        return True
    return False


def reset() -> None:
    """Reset the card and wait until its chips answer."""
    # tt-smi looks for the chips too early after some resets and fails, though the reset worked.
    for command in (["tt-smi", "-r"], *[["tt-smi", "-ls"]] * 5):
        done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
        if done.returncode == 0:
            (run_folder() / "open").unlink(missing_ok=True)
            return
        time.sleep(3)
    raise LookupError(
        f"the card does not answer after a reset:\n{done.stdout[-2000:]}{done.stderr[-2000:]}"
    )


def recorder(spool: Path, record: str) -> dict[str, str]:
    """Return the variables that make TTNN record into ``spool``. A TTNN without the flight recorder ignores them."""
    if not (level := RECORD.index(record)):
        return {}
    return {
        "TT_METAL_FLIGHT_RECORDER": str(spool),
        "TT_METAL_FLIGHT_RECORDER_LEVEL": str(level),
        "TT_METAL_FLIGHT_RECORDER_BUFFER_MB": str(BUFFER_MB),
        # The DRAM that tt-metal reserves for a profiler; it gives each core a ring of 8192 records or more.
        "TT_METAL_PROFILER_PROGRAM_SUPPORT_COUNT": "5000",
    }


def _connect() -> socket.socket | None:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(str(run_folder() / "socket"))
    except OSError:
        client.close()
        return None
    return client


def _reach(record: str) -> tuple[socket.socket, str]:
    """Connect to a worker that fits this environment, and start one if needed. Return why it had to start, or nothing.

    The caller has the turn on the card, so nobody else talks to the worker or starts one now.
    """
    wanted, reason = identity(record), FRESH
    if client := _connect():
        if not (difference := changed(about().get("identity", {}), wanted)):
            return client, ""
        client.close()
        reason = f"{difference} changed"
    stop()
    if busy := users():
        names = "\n".join(f"  {pid} {command}" for pid, command in busy.items())
        raise LookupError(f"another process uses the card:\n{names}")
    folder = run_folder()
    spool = Path(tempfile.mkdtemp(prefix="tt-pilot-worker-", dir="/dev/shm"))
    with (folder / "log").open("a") as log:
        child = subprocess.Popen(  # noqa: S603
            [str(wanted["Python"]), "-P", "-c", START, str(PACKAGE.parent), str(folder / "socket")],
            # The worker outlives our turn, so it must not look like a part of it. The first wait only watches for
            # progress with a limit from the start. Each command sets its own.
            env={k: v for k, v in os.environ.items() if k not in {FLIGHT, TURN}}
            | hang.environment(folder / "hang", hang.SECONDS)
            | recorder(spool, record),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            cwd=folder,  # tt-metal writes beside it unless its variables name another folder
        )
    if not (process := Process.find(child.pid)):  # nobody waited for it, so its number is taken
        raise OSError(f"cannot read /proc/{child.pid}/stat")
    found = {"process": asdict(process), "identity": wanted, "spool": str(spool)}
    temporary = folder / "worker.json.tmp"
    temporary.write_text(json.dumps(found), newline="\n")
    temporary.replace(folder / "worker.json")
    while not (client := _connect()):
        if child.poll() is not None:
            last = (folder / "log").read_text(errors="replace").splitlines()[-1:]
            raise LookupError(f"the worker did not start: {''.join(last)}, see {folder / 'log'}")
        time.sleep(0.02)
    return client, reason


@dataclass(frozen=True)
class Ran:
    """How a command ended and what it could reuse. None is unknown, because the worker did not answer."""

    code: int
    problem: str = ""
    restarts: list[str] = field(default_factory=list[str])
    """Why each new worker started for this command. Empty when a running one took it."""
    seconds: float | None = None
    cleanup: float | None = None
    mesh_reused: bool | None = None
    weights_reused: int | None = None
    weights_loaded: int | None = None


def _send(client: socket.socket, message: dict[str, Any], files: tuple[int, int, int]) -> None:
    data = json.dumps(message).encode() + b"\n"
    # An empty write would fail when a quick worker has answered and closed already.
    if rest := data[socket.send_fds(client, [data], files) :]:
        client.sendall(rest)


def run(
    collector: "Collector",
    argv: list[str],
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    files: tuple[int, int, int] = (0, 1, 2),
) -> Ran:
    """Run a command in the worker, during the turn of the flight that ``collector`` records."""
    flight, folder = collector.flight, run_folder()
    report = folder / "hang" / hang.REPORT
    restarts: list[str] = []
    ended = ""  # why the worker that we reached before did not take the command
    for _ in range(4):  # a worker that cannot start dies every time
        client, reason = _reach(flight.record)
        if reason:
            restarts.append(ended or reason)
            if restarts[-1] != FRESH:
                say(f"{restarts[-1]}, so a new worker starts")
        # TT-Metal reads the environment of the command when it opens the mesh, so the recorder must be in it.
        spool = Path(about()["spool"])
        mine = dict(os.environ) | hang.environment(folder / "hang", hang.SECONDS) | (env or {})
        mine |= recorder(spool, flight.record)
        collector.follow(spool, fresh=bool(reason))
        message = {"argv": argv, "cwd": str(Path.cwd()), "env": mine, "flight": str(flight.path)}
        with client:
            answers = client.makefile("rb", buffering=0)
            try:
                _send(client, message, files)
                first = _read(answers)
            except (BrokenPipeError, ConnectionResetError):
                first = dict[str, Any]()
            if "begin" not in first:
                again = first.get("again")
                ended = f"{again} changed" if again else "the worker ended before the command began"
                continue
            reply, late = _wait(client, answers, timeout)
        break
    else:
        raise LookupError(f"no worker stays alive, see {folder / 'log'}")
    if reply is None and (problem := hang.diagnostics(report, first["begin"], str(flight.path))):
        result = Ran(70, problem, restarts)
    elif late:
        result = Ran(LATE, f"no end after {timeout:g} s", restarts)
    elif reply is None:
        result = Ran(70, f"the worker died, see {folder / 'log'}", restarts)
    else:
        result = Ran(**reply, restarts=restarts)
    flight.worker = {k: v for k, v in asdict(result).items() if k not in {"code", "problem"}}
    if result.problem:
        os.write(files[2], f"tt-pilot: {result.problem}\n".encode())
    return result


def _read(answers: Any) -> dict[str, Any]:
    """Return the next answer, or nothing when the worker ended, maybe in the middle of one."""
    with contextlib.suppress(ConnectionResetError):
        if (line := answers.readline()).endswith(b"\n"):
            return json.loads(line)
    return {}


def _wait(
    client: socket.socket, answers: Any, timeout: float | None
) -> tuple[dict[str, Any] | None, bool]:
    """Return the answer, and whether the time ran out. After that or Ctrl-C, the worker gets time to clean up."""
    interrupted = late = False
    try:
        late = not select.select([client], [], [], timeout)[0]
    except KeyboardInterrupt:
        interrupted = True
    if late or interrupted:
        client.shutdown(socket.SHUT_WR)  # this interrupts the command
        if not select.select([client], [], [], GRACE + 2)[0] and (worker := resident()):
            worker.signal(signal.SIGKILL)  # a worker in a hung TTNN call cannot end itself
    reply = _read(answers) or None
    if interrupted:
        raise KeyboardInterrupt
    return reply, late
