"""Reach the warm worker: start one that fits, send it commands, and replace it when it dies.

One worker serves the account. ``worker.json`` in the run folder says which process it is, the environment that it
started with, and where its flight recorder writes. The file ``open`` exists while it has the card open.
"""

import contextlib
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tt_pilot import hang
from tt_pilot.card import LATE, holder, run_folder, say, users
from tt_pilot.deadline import GRACE
from tt_pilot.flight import FLIGHT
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
# Seconds without an answer, after which a worker counts as hung. A TTNN call may keep Python's lock while it works.
SILENT = 300
PACKAGE = Path(__file__).resolve().parent
WHERE = "so run this in the environment of the workload, such as with `pixi run tt-pilot`"
VARIANT, ROUND = "TT_PILOT_VARIANT", "TT_PILOT_ROUND"
BUFFER_MB = 256  # shared memory that a process may fill while the collector is busy


def python() -> str:
    """The Python of the workload: the first on PATH, as `pixi run` and `uv run` put it there."""
    if not (found := shutil.which("python")):
        raise LookupError(f"no python on PATH, {WHERE}")
    return str(Path(found).absolute())


def identity(level: int) -> dict[str, Any]:
    """What a process reads only when it starts. A command with another one needs a new worker."""
    env = {k: v for k, v in sorted(os.environ.items()) if k.startswith(PREFIXES)}
    # The worker itself sees when a file of tt-pilot changes, so only the copy matters here.
    return {"Python": python(), "tt-pilot": str(PACKAGE), "recorder level": level} | {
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


def connect() -> socket.socket | None:
    """Reach the worker, if there is one."""
    path = run_folder() / "socket"
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(str(path))
    except OSError:
        client.close()
        return None
    return client


def ask(
    message: dict[str, Any], client: socket.socket, files: tuple[int, ...] = ()
) -> Iterator[Any]:
    """Send one message now and return the answers. They stop early when the worker ends."""
    data = json.dumps(message).encode() + b"\n"
    sent = socket.send_fds(client, [data], files) if files else 0
    if sent < len(data):
        client.sendall(data[sent:])
    return _answers(client)


def _answers(client: socket.socket) -> Iterator[Any]:
    with client.makefile("rb") as replies, contextlib.suppress(ConnectionResetError):
        for line in replies:
            if line.endswith(b"\n"):  # the worker may have died mid-message
                yield json.loads(line)


def kill(client: socket.socket) -> None:
    """End the worker of a connection at once. A worker in a hung TTNN call cannot end itself."""
    peer = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    if not (process := Process.find(struct.unpack("3i", peer)[0])):
        return
    # The worker may have ended and its number gone to another program.
    try:
        command = Path(f"/proc/{process.pid}/cmdline").read_bytes()
    except OSError:
        return
    if b"tt_pilot.worker" in command:
        process.signal(signal.SIGKILL)


def status() -> Any:
    """Return the current job or kill a worker that cannot answer even a status request."""
    if client := connect():
        client.settimeout(SILENT)
        try:
            return next(ask({"do": "status"}, client), None)
        except TimeoutError:
            say(f"the worker did not answer for {SILENT} s, so end it")
            kill(client)
        finally:
            client.close()
    return None


def stop() -> None:
    """End the worker after the commands that wait for it, and free the memory of its records."""
    status()
    if client := connect():
        with client:
            next(ask({"do": "stop"}, client), None)
    while resident():
        time.sleep(0.05)
    # Another flight that got the card meanwhile may still collect them.
    if (spool := about().get("spool")) and holder() in ("", os.environ.get(FLIGHT, "")):
        shutil.rmtree(spool, ignore_errors=True)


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


def recorder(spool: Path, level: int, buffer_mb: int = BUFFER_MB) -> dict[str, str]:
    """Return the variables that make TTNN record into ``spool``. A TTNN without the flight recorder ignores them."""
    if not level:
        return {}
    return {
        "TT_METAL_FLIGHT_RECORDER": str(spool),
        "TT_METAL_FLIGHT_RECORDER_LEVEL": str(level),
        "TT_METAL_FLIGHT_RECORDER_BUFFER_MB": str(buffer_mb),
        # The DRAM that tt-metal reserves for a profiler; it gives each core a ring of 8192 records or more.
        "TT_METAL_PROFILER_PROGRAM_SUPPORT_COUNT": "5000",
    }


def worker(level: int) -> tuple[socket.socket, str]:
    """Connect to a worker that fits this environment, and start one if needed. Return why it had to start, or nothing.

    The caller has the turn on the card, so nobody else starts one now.
    """
    status()
    client, last, wanted = connect(), about(), identity(level)
    if client and last.get("identity") == wanted:
        return client, ""
    reason = "no worker was running"
    if client:
        client.close()
        reason = f"{changed(last.get('identity', {}), wanted)} changed"
    stop()
    if busy := users():
        names = "\n".join(f"  {pid} {command}" for pid, command in busy.items())
        raise LookupError(f"another process uses the card:\n{names}")
    probe = "import sys; from importlib.util import find_spec; sys.exit(not find_spec('ttnn'))"
    if subprocess.run([python(), "-P", "-c", probe], check=False).returncode:  # noqa: S603
        raise LookupError(f"{python()} has no TTNN, {WHERE}")
    folder = run_folder()
    if (folder / "open").exists():
        # The last worker died with the card open, so the card may hang.
        reason = "the last worker did not close the card"
        say(f"{reason}, so reset it")
        reset()
    spool = Path(tempfile.mkdtemp(prefix="tt-pilot-worker-", dir="/dev/shm"))
    with (folder / "log").open("a") as log:
        child = subprocess.Popen(  # noqa: S603
            [python(), "-P", "-c", START, str(PACKAGE.parent), str(folder / "socket")],
            # The worker outlives our turn, so it must not look like a part of it. The first wait only watches for
            # progress with a limit from the start. Each command sets its own.
            env={k: v for k, v in os.environ.items() if k != FLIGHT}
            | hang.environment(folder / "hang", hang.SECONDS)
            | recorder(spool, level),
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
    while not (client := connect()):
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
    restarts: list[str] = field(default_factory=list)
    """Why each new worker started for this command. Empty when a running one took it."""
    seconds: float | None = None
    cleanup: float | None = None
    mesh_reused: bool | None = None
    weights_reused: int | None = None
    weights_loaded: int | None = None


def run(
    collector: "Collector",
    argv: list[str],
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    files: tuple[int, int, int] = (0, 1, 2),
) -> Ran:
    """Run a command in the worker, during the turn of the flight that ``collector`` records."""
    flight = collector.flight
    restarts: list[str] = []
    ended = ""  # why the worker that we reached before did not take the command
    folder = run_folder()
    for _ in range(5):  # a worker that cannot start dies every time
        client, reason = worker(flight.level)
        if reason:
            restarts.append(ended or reason)
            if restarts[-1] != "no worker was running":
                say(f"{restarts[-1]}, so a new worker starts")
        # TT-Metal reads the environment of the command when it opens the mesh, so the recorder must be in it.
        spool = Path(about()["spool"])
        mine = dict(os.environ) | hang.environment(folder / "hang", hang.SECONDS) | (env or {})
        mine |= recorder(spool, flight.level)
        collector.follow(spool, fresh=bool(reason))
        message = {"do": "run", "argv": argv, "cwd": str(Path.cwd()), "env": mine}
        message["flight"] = str(flight.path)
        answers = ask(message, client, files)
        # The first answer comes when it is our turn. Until then, a worker that dies is not our fault.
        while not select.select([client], [], [], SILENT)[0]:
            status()  # the command before ours may hang
        answer: dict[str, Any] = next(answers, {})
        if "begin" not in answer:
            again = answer.get("again")
            ended = f"{again} changed" if again else "the worker ended before the command began"
            client.close()
            continue
        started = answer["begin"]
        reply, timed_out = _wait(client, answers, timeout)
        break
    else:
        raise LookupError(f"no worker stays alive, see {folder / 'log'}")
    problem = (
        hang.diagnostics(folder / "hang" / hang.REPORT, started, message["flight"])
        if reply is None
        else ""
    )
    if problem:
        result = Ran(70, problem, restarts)
    elif timeout and timed_out:
        result = Ran(LATE, f"no end after {timeout:g} s", restarts)
    elif reply is None:
        result = Ran(70, f"the worker died, see {folder / 'log'}", restarts)
    else:
        result = Ran(**reply, restarts=restarts)
    note = result.problem or (
        f"{result.seconds} s and {result.cleanup} s of cleanup, "
        f"reused {result.weights_reused} weights and loaded {result.weights_loaded}"
    )
    os.write(files[2], f"tt-pilot: {note}\n".encode())
    return result


def _wait(
    client: socket.socket, answers: Iterator[Any], timeout: float | None
) -> tuple[dict[str, Any] | None, bool]:
    """Give the worker time to clean up after a timeout or Ctrl-C before killing it."""
    # Closing our side interrupts the command.
    late = threading.Timer(timeout or 0, client.shutdown, [socket.SHUT_WR])
    dead = threading.Timer((timeout or 0) + GRACE + 2, kill, [client])
    if timeout:
        late.start()
        dead.start()
    try:
        return next(answers, None), late.finished.is_set()
    except KeyboardInterrupt:
        client.shutdown(socket.SHUT_WR)
        client.settimeout(GRACE + 2)
        try:
            while client.recv(1 << 16):
                pass
        except TimeoutError:
            kill(client)
        raise
    finally:
        late.cancel()
        dead.cancel()
        client.close()
