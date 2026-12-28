"""The client side: start a worker, send it commands, and replace it when it dies."""

import contextlib
import fcntl
import json
import os
import pwd
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from tt_pilot import hang
from tt_pilot.deadline import GRACE
from tt_pilot.process import Process, boot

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
# A run sets these for itself. TT_PILOT_RECORD decides how the worker starts, so it is not among them.
PER_RUN = ("TT_PILOT_",)
CARDS = Path("/proc/driver/tenstorrent")
# The recorder level of new workers: 0 for none, or 1 or 2 as for `tt-pilot record --level`.
RECORD = "TT_PILOT_RECORD"
TOP_LEVEL = 2
HELD = "TT_PILOT_HELD"
"""The folder of the flight whose turn a process belongs to. A tt-pilot inside of it must not wait for that flight to end."""
# A worker records every op, but a long session must not fill the disk.
RECORD_DISK_MB = 2048


def say(text: str) -> None:
    """Tell the user something apart from the output of the command."""
    sys.stderr.write(f"tt-pilot: {text}\n")


def account() -> Path:
    """The home folder of this account from the user database, because each shell can set its own $HOME."""
    try:
        return Path(pwd.getpwuid(os.geteuid()).pw_dir)
    except KeyError:
        raise LookupError(f"user {os.geteuid()} has no home folder in the user database") from None


def home() -> Path:
    """Where the queue and the worker's socket, lock and log are. There is one card, so there is one queue and one worker.

    No variable of the environment moves it, or two shells of an account could both get the card. $XDG_RUNTIME_DIR also
    goes away when the user logs out, while a command may still run. Locks and processes end with a boot, so each boot
    has its own folder.
    """
    boots = account() / ".local/state/tt-pilot/run"
    boots.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Only the user may reach these folders. Whoever reaches the socket can run code.
    found = boots.lstat()
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.geteuid() or found.st_mode & 0o077:
        raise LookupError(f"{boots} must be a folder that only you can open, as after `chmod 700`")
    path = boots / boot()[:8]  # a socket's path has at most 107 bytes
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def python() -> str:
    """The Python of the workload: the first on PATH, as `pixi run` and `uv run` put it there."""
    if not (found := shutil.which("python")):
        raise LookupError(f"no python on PATH, {WHERE}")
    return str(Path(found).absolute())


def identity() -> str:
    """What a process reads only when it starts. A command with another one needs a new worker."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.startswith(PREFIXES) and (not k.startswith(PER_RUN) or k == RECORD)
    }
    # The worker itself sees when a file of tt-pilot changes, so only the copy matters here.
    return json.dumps([python(), str(PACKAGE), env], sort_keys=True)


def changed(old: str) -> str:
    """Name what differs between an earlier identity and ours. Values may be secrets, so they stay out."""
    try:
        their_python, package, env = json.loads(old)
    except ValueError:  # cut short, or of another version
        return "environment"
    our_python, our_package, our_env = json.loads(identity())
    names = sorted(k for k in env.keys() | our_env.keys() if env.get(k) != our_env.get(k))
    if package != our_package:
        names.insert(0, "copy of tt-pilot")
    if their_python != our_python:
        names.insert(0, "Python executable")
    return ", ".join(names)


def connect() -> socket.socket | None:
    """Reach the worker, if there is one."""
    path = home() / "socket"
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


def users() -> dict[int, str]:
    """Processes that have a card open, of all users."""
    found: dict[int, str] = {}
    for file in CARDS.glob("*/pids"):
        for pid in file.read_text().split():
            try:
                command = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                command = b"?"
            found[int(pid)] = command.replace(b"\0", b" ").decode(errors="replace")
    return found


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
    """End the worker after the commands that wait for it."""
    status()
    if client := connect():
        next(ask({"do": "stop"}, client), None)
    while resident():
        time.sleep(0.05)


def resident() -> Process | None:
    """Return the process of the warm worker while it runs."""
    try:
        process = Process(**json.loads((home() / "process.json").read_text()))
    except (FileNotFoundError, ValueError):  # none yet, or it is being written
        return None
    return process if process.runs() else None


def reset() -> None:
    """Reset the card and wait until its chips answer."""
    # tt-smi looks for the chips too early after some resets and fails, though the reset worked.
    for command in (["tt-smi", "-r"], *[["tt-smi", "-ls"]] * 5):
        done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
        if done.returncode == 0:
            return
        time.sleep(3)
    raise LookupError(
        f"the card does not answer after a reset:\n{done.stdout[-2000:]}{done.stderr[-2000:]}"
    )


def worker() -> tuple[socket.socket, str]:
    """Connect to a worker that fits this environment, and start it if needed. Return why one had to start, or nothing."""
    with (home() / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        wanted = home() / "identity"
        status()
        client = connect()
        last = wanted.read_text() if wanted.exists() else ""
        if client and last == identity():
            return client, ""
        reason = "no worker was running"
        if client:
            client.close()
            reason = f"{changed(last)} changed"
        stop()
        if busy := users():
            names = "\n".join(f"  {pid} {command}" for pid, command in busy.items())
            raise LookupError(f"another process uses the card:\n{names}")
        probe = "import sys; from importlib.util import find_spec; sys.exit(not find_spec('ttnn'))"
        if subprocess.run([python(), "-P", "-c", probe], check=False).returncode:  # noqa: S603
            raise LookupError(f"{python()} has no TTNN, {WHERE}")
        wanted.write_text(identity(), newline="\n")
        if (home() / "open").exists():
            # The last worker died with the card open, so the card may hang.
            say("the last worker did not close the card, so reset it")
            reset()
            (home() / "open").unlink()
            reason = "the last worker did not close the card"
        recorder_env = start_recording()
        with (home() / "log").open("a") as log:
            child = subprocess.Popen(  # noqa: S603
                [python(), "-P", "-c", START, str(PACKAGE.parent), str(home() / "socket")],
                # The worker outlives our turn, so it must not look like a part of it.
                env={k: v for k, v in os.environ.items() if k != HELD} | hang_env() | recorder_env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                cwd=home(),  # tt-metal writes beside it unless its variables name another folder
            )
        if not (
            process := Process.find(child.pid)
        ):  # we did not wait for it, so its number is still taken
            raise OSError(f"cannot read /proc/{child.pid}/stat")
        (home() / "process.json").write_text(json.dumps(asdict(process)), newline="\n")
        if recorder_env:
            follow(process)
        while not (client := connect()):
            if child.poll() is not None:
                raise LookupError(f"the worker did not start, see {home() / 'log'}")
            time.sleep(0.02)
        return client, reason


def hang_env() -> dict[str, str]:
    """What tt-metal reads at start to report a hung program, see `tt_pilot.hang`. Each run sets its own limit."""
    # Without a limit at start, the first wait may not watch for progress.
    return hang.environment(home() / "hang", hang.SECONDS)


def record_level() -> int:
    """The recorder level that new workers get."""
    text = os.environ.get(RECORD, "1")
    if text not in {str(level) for level in range(TOP_LEVEL + 1)}:
        raise LookupError(f"{RECORD} can be 0 to {TOP_LEVEL}, not {text!r}")
    return int(text)


def start_recording() -> dict[str, str]:
    """Make a folder for what a new worker records and return what turns the recorder on, or nothing when it is off.

    A TTNN without the flight recorder ignores the variables, and the collector then removes the empty recording.
    """
    from tt_pilot.record import environment
    from tt_pilot.recording import Recording, state

    (home() / "recorder.json").unlink(missing_ok=True)
    if not (level := record_level()):
        return {}
    # The collector moves files from here to the flights, so both are on one disk.
    workers = state() / "workers"
    workers.mkdir(mode=0o700, parents=True, exist_ok=True)
    recording = Recording(
        Path(tempfile.mkdtemp(dir=workers)),
        "worker",
        level=level,
        disk_mb=RECORD_DISK_MB,
        collector=None,  # the collector writes itself when it starts
    )
    recording.save()
    spool = Path(tempfile.mkdtemp(prefix="tt-pilot-worker-", dir="/dev/shm"))
    (recording.path / "spool").symlink_to(spool)
    env = environment(spool, level=level)
    found = {"folder": str(recording.path), "env": env}
    (home() / "recorder.json").write_text(json.dumps(found), newline="\n")
    return env


def recorder() -> dict[str, Any]:
    """Where the collector of the current worker writes and its recorder's variables, or nothing."""
    try:
        return json.loads((home() / "recorder.json").read_text())
    except FileNotFoundError:
        return {}


def follow(worker: Process) -> None:
    """Start a collector that copies what the worker records until the worker ends."""
    with (home() / "log").open("a") as log:
        subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-P",
                "-m",
                "tt_pilot.record",
                recorder()["folder"],
                str(worker.pid),
                worker.started,
            ],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )


LATE = 124  # the exit code of a command that its time limit ended, as for `timeout`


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
    argv: list[str],
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    files: tuple[int, int, int] = (0, 1, 2),
    flight: Path | None = None,
) -> Ran:
    """Run a command in the worker. What it records goes to the folder of ``flight``."""
    # The worker runs each command in the command's environment, and tt-metal reads its own at the first open.
    common = dict(os.environ) | hang_env()
    restarts: list[str] = []
    ended = ""  # why the worker that we reached before did not take the command
    for _ in range(5):  # a worker that cannot start dies every time
        client, reason = worker()
        if reason:
            restarts.append(ended or reason)
            if restarts[-1] != "no worker was running":
                say(f"{restarts[-1]}, so a new worker starts")
        # Only now is the recording known: a new worker has a new one, and the command may open the mesh first.
        mine = common | recorder().get("env", {}) | (env or {})
        message = {"do": "run", "argv": argv, "cwd": str(Path.cwd()), "env": mine}
        message["flight"] = str(flight) if flight else ""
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
        raise LookupError(f"no worker stays alive, see {home() / 'log'}")
    problem = (
        hang.diagnostics(home() / "hang" / hang.REPORT, started, message["flight"])
        if reply is None
        else ""
    )
    if problem:
        result = Ran(70, problem, restarts)
    elif timeout and timed_out:
        result = Ran(LATE, f"no end after {timeout:g} s", restarts)
    elif reply is None:
        result = Ran(70, f"the worker died, see {home() / 'log'}", restarts)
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
