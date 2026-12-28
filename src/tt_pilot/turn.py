"""Take turns on the card, in the order of submission.

Two kinds of file locks do it, so no service has to run. Each waiting flight locks a ticket named after its number, and the
kernel frees the ticket of a flight that dies. The lowest live ticket may take the lock of the card. A command inherits
that lock, so killing tt-pilot cannot give the card away while the command still has it open.
"""

import contextlib
import fcntl
import os
import signal
import subprocess
import time
from collections.abc import Callable, Generator
from pathlib import Path

from tt_pilot import client
from tt_pilot.recording import Recording, locked, project_of, repository_of, state

HELD = "TT_PILOT_HELD"
"""The flight whose turn a process belongs to. A tt-pilot inside of it must not wait for that flight to end."""
POLL_SECONDS = 0.3
STOPPING = 10  # seconds after which `stop` says that a flight still cleans up


def _queue() -> Path:
    folder = client.home() / "queue"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def _open(name: str) -> int:
    return os.open(_queue() / name, os.O_RDWR | os.O_CREAT, 0o600)


def _lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _waiting() -> list[int]:
    """Return the numbers of the flights that wait, the next one first."""
    found = []
    with locked(_queue()):  # a new ticket has no lock for a moment, and would look dead
        for file in _queue().glob("[0-9]*"):
            fd = os.open(file, os.O_RDWR)
            try:
                if _lock(fd):  # its flight died
                    file.unlink(missing_ok=True)
                else:
                    found.append(int(file.name))
            finally:
                os.close(fd)
    return sorted(found)


def holder() -> str:
    """Return the number of the flight that has the turn, or nothing."""
    fd = _open("card")
    try:
        return "" if _lock(fd) else os.pread(fd, 32, 0).decode()
    finally:
        os.close(fd)


def _flight_of(pid: int) -> str:
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return ""
    prefix = f"{HELD}=".encode()
    return next((v[len(prefix) :].decode() for v in environ.split(b"\0") if v.startswith(prefix)), "")  # fmt: skip


def _worker() -> int:
    try:
        return int((client.home() / "pid").read_text())
    except (FileNotFoundError, ValueError):
        return 0


def outsiders() -> dict[int, str]:
    """Processes that have the card open without a turn."""
    ours = {_worker(), os.getpid()}
    now = holder()
    return {
        pid: command
        for pid, command in client.users().items()
        if pid not in ours and not (now and _flight_of(pid) == now)
    }


@contextlib.contextmanager
def turn(flight: Recording) -> Generator[None]:
    """Wait for the card and keep it until the block ends. Start children with ``close_fds=False`` to share the turn."""
    if (outer := os.environ.get(HELD)) and outer == holder():
        yield
        return
    number = flight.path.name
    flight.waiting = True
    flight.save()
    begin = time.monotonic()
    with locked(_queue()):
        ticket = _open(number)
        _lock(ticket)
    card = _open("card")
    try:
        try:
            _wait(lambda: _next(int(number), card), lambda: _blocker(int(number)))
            os.ftruncate(card, 0)
            os.pwrite(card, number.encode(), 0)
        finally:
            (_queue() / number).unlink(missing_ok=True)
            os.close(ticket)
        # Programs that never asked for a turn may still have the card, and TT-Metal would wait for them in silence.
        _wait(lambda: not outsiders(), _outside)
        flight.waiting = False
        flight.begin()
        if (waited := time.monotonic() - begin) > 1:
            client.say(f"flight {number} starts after {waited:.0f} s")
        os.set_inheritable(card, True)
        os.environ[HELD] = number
        yield
    finally:
        os.environ.pop(HELD, None)
        flight.waiting = False
        # Closing is not enough: a daemon that the command started, such as a compiler cache, may keep the lock open.
        fcntl.flock(card, fcntl.LOCK_UN)
        os.close(card)


def _next(number: int, card: int) -> bool:
    return _waiting()[:1] == [number] and _lock(card)


def _wait(ready: Callable[[], bool], why: Callable[[], str]) -> None:
    said = ""
    while not ready():
        if (reason := why()) and reason != said:
            client.say(reason)
            said = reason
        time.sleep(POLL_SECONDS)


def _blocker(number: int) -> str:
    ahead = [str(n) for n in _waiting() if n < number]
    first = [now] if (now := holder()) else []
    if not (names := first + ahead):
        return ""
    return f"flight {number} waits for {', '.join(names)}; see `tt-pilot status`"


def _outside() -> str:
    names = ", ".join(f"{pid} ({command[:80].strip()})" for pid, command in outsiders().items())
    return f"the card is in use without a turn, so wait for process {names}" if names else ""


# -- the queue from outside --------------------------------------------------------------------


def _elapsed(pid: int) -> float | None:
    if not (fields := _stat(pid)):
        return None
    began = int(fields[19]) / os.sysconf("SC_CLK_TCK")
    return round(time.clock_gettime(time.CLOCK_BOOTTIME) - began, 1)


def status() -> list[dict[str, object]]:
    """Return who has the card and who waits, in order. An empty list means that a command can start now."""
    rows: list[dict[str, object]] = []
    now = holder()
    for number in [*([int(now)] if now else []), *_waiting()]:
        path = state() / "flights" / str(number)
        flight = Recording.load(path / "run.json")
        rows.append(
            {
                "flight": number,
                # The one with the turn still waits while a program without a turn has the card.
                "state": "waiting" if flight.waiting else "running",
                "seconds": round((time.monotonic_ns() - flight.started_ns) / 1e9, 1),
                "project": flight.project,
                "command": flight.short_title,
            }
        )
    for pid, command in outsiders().items():
        directory = ""
        with contextlib.suppress(OSError):
            directory = str(Path(f"/proc/{pid}/cwd").readlink())
        row: dict[str, object] = {"flight": None, "state": "no turn", "seconds": _elapsed(pid)}
        project = project_of(directory, repository_of(directory)) if directory else ""
        rows.insert(0, row | {"project": project, "command": f"pid {pid}: {command.strip()}"})
    return rows


def interruptible() -> None:
    """Let Ctrl-C and `tt-pilot stop`, which sends SIGTERM, end a flight cleanly.

    A shell script starts a command with `&` so that it ignores SIGINT, and the programs that it starts inherit that.
    """
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, signal.default_int_handler)


def _stat(pid: int) -> list[str]:
    """Return the fields of /proc/PID/stat from the state on, or nothing when the process is gone."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except OSError:
        return []


def _handles_term(pid: int) -> bool:
    text = Path(f"/proc/{pid}/status").read_text()
    caught = next(line for line in text.splitlines() if line.startswith("SigCgt"))
    return bool(int(caught.split()[1], 16) >> (signal.SIGTERM - 1) & 1)


def _whom(pid: int, number: str) -> tuple[int, signal.Signals]:
    """Choose the process and the signal that make the process with the card close it.

    SIGTERM ends Python at once and leaves the card open, unless the program handles it as vLLM does. The parent with the
    handler can be a level above the process with the card, but a launcher such as just or pixi is another program.
    """
    chosen = (pid, signal.SIGINT)
    with contextlib.suppress(OSError, IndexError):
        program = Path(f"/proc/{pid}/exe").readlink()
        while Path(f"/proc/{pid}/exe").readlink() == program and _flight_of(pid) == number:
            if _handles_term(pid):
                chosen = (pid, signal.SIGTERM)
            pid = int(_stat(pid)[1])
    return chosen


def interrupt(child: subprocess.Popen[bytes]) -> None:
    """Ask a command to close the card and end. Without the card, it gets what Ctrl-C sends."""
    number = os.environ.get(HELD, "")
    skip = {_worker(), os.getpid()}
    found = {_whom(pid, number) for pid in client.users() if pid not in skip and _flight_of(pid) == number}  # fmt: skip
    for pid, what in found or {(child.pid, signal.SIGINT)}:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, what)


def command(argv: list[str], env: dict[str, str], timeout: float | None) -> int:
    """Run any command during our turn and return its exit code as a shell does."""
    # Its own group lets us choose who hears a signal. A terminal only talks to its foreground group.
    terminal = os.isatty(0)
    child = subprocess.Popen(  # noqa: S603
        argv, env=os.environ | env, close_fds=False, process_group=None if terminal else 0
    )
    asked = False

    def end(number: int, _: object) -> None:
        nonlocal asked
        if terminal and number == signal.SIGINT:
            return  # the terminal told the command too
        if asked:
            os.kill(child.pid, signal.SIGTERM) if terminal else os.killpg(child.pid, signal.SIGTERM)
        else:
            asked = True
            interrupt(child)

    before = {number: signal.signal(number, end) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        try:
            code = child.wait(timeout)
        except subprocess.TimeoutExpired:
            client.say(f"no end after {timeout:g} s, so interrupt it")
            end(signal.SIGTERM, None)
            child.wait()
            return client.LATE
        return code if code >= 0 else 128 - code
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def stop(flight: Recording) -> None:
    """Interrupt a flight, waiting or running, and wait until it ended."""
    if flight.status not in {"waiting", "running"}:
        raise LookupError(f"flight {flight.path.name} is {flight.status} already")
    os.kill(flight.collector_pid, signal.SIGTERM)
    told = time.monotonic() + STOPPING
    while Recording.load(flight.path / "run.json").status in {"waiting", "running"}:
        if time.monotonic() > told:
            client.say("it still cleans up. A second `tt-pilot stop` sends SIGTERM to a command")
            told = float("inf")
        time.sleep(0.1)


def wait(flight: Recording) -> int:
    """Wait until a flight ended and return its exit code."""
    while flight.status in {"waiting", "running"}:
        time.sleep(POLL_SECONDS)
        flight = Recording.load(flight.path / "run.json")
    if flight.exit_code is None:
        raise LookupError(f"flight {flight.path.name} has no exit code: {flight.status}")
    return flight.exit_code if flight.exit_code >= 0 else 128 - flight.exit_code
