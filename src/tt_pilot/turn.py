"""Take turns on the card, in the order of submission.

Two kinds of file locks do it, so no service has to run. Each waiting flight locks a numbered ticket, and the kernel
frees the ticket of a flight that dies. The lowest live ticket may take the lock of the card. A command inherits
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
from typing import Any, Self

from tt_pilot import client
from tt_pilot.process import Process, age_ns, stat
from tt_pilot.recording import Recording, locked, project_of, repository_of

HELD = "TT_PILOT_HELD"
"""The folder of the flight whose turn a process belongs to. A tt-pilot inside of it must not wait for that flight to end."""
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


def _write(fd: int, flight: str) -> None:
    os.ftruncate(fd, 0)
    os.pwrite(fd, flight.encode(), 0)


def _read(fd: int) -> str:
    return os.pread(fd, 4096, 0).decode()


def _waiting() -> dict[int, str]:
    """Return the tickets of the flights that wait, the next one first, and the folder of each flight."""
    found = {}
    with locked(_queue()):  # a new ticket has no lock for a moment, and would look dead
        for file in _queue().glob("[0-9]*"):
            fd = os.open(file, os.O_RDWR)
            try:
                if _lock(fd):  # its flight died
                    file.unlink(missing_ok=True)
                else:
                    found[int(file.name)] = _read(fd)
            finally:
                os.close(fd)
    return dict(sorted(found.items()))


def _take_ticket(flight: str) -> tuple[int, int]:
    """Join the end of the queue. Return the number of the ticket and its open file.

    The numbers of flights cannot order the queue, because each $XDG_STATE_HOME counts its own.
    """
    with locked(_queue()):
        last = max((int(file.name) for file in _queue().glob("[0-9]*")), default=0)
        fd = _open(str(last + 1))
        _lock(fd)
        _write(fd, flight)
    return last + 1, fd


def holder() -> str:
    """Return the folder of the flight that has the turn, or nothing."""
    fd = _open("card")
    try:
        return "" if _lock(fd) else _read(fd)
    finally:
        os.close(fd)


def _flight_of(pid: int) -> str:
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return ""
    prefix = f"{HELD}=".encode()
    return next((v[len(prefix) :].decode() for v in environ.split(b"\0") if v.startswith(prefix)), "")  # fmt: skip


def outsiders() -> dict[int, str]:
    """Processes that have the card open without a turn."""
    worker = client.resident()
    ours = {worker.pid if worker else 0, os.getpid()}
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
    name = str(flight.path.resolve())
    flight.waiting = True
    flight.save()
    begin = time.monotonic()
    number, ticket = _take_ticket(name)
    card = _open("card")
    try:
        try:
            _wait(lambda: _next(number, card), lambda: _blocker(number, flight))
            _write(card, name)
        finally:
            (_queue() / str(number)).unlink(missing_ok=True)
            os.close(ticket)
        # Programs that never asked for a turn may still have the card, and TT-Metal would wait for them in silence.
        _wait(lambda: not outsiders(), _outside)
        flight.waiting = False
        flight.begin()
        if (waited := time.monotonic() - begin) > 1:
            client.say(f"flight {flight.path.name} starts after {waited:.0f} s")
        os.set_inheritable(card, True)
        os.environ[HELD] = name
        yield
    finally:
        os.environ.pop(HELD, None)
        flight.waiting = False
        # Closing is not enough: a daemon that the command started, such as a compiler cache, may keep the lock open.
        fcntl.flock(card, fcntl.LOCK_UN)
        os.close(card)


def _next(number: int, card: int) -> bool:
    return next(iter(_waiting()), None) == number and _lock(card)


def _wait(ready: Callable[[], bool], why: Callable[[], str]) -> None:
    said = ""
    while not ready():
        if (reason := why()) and reason != said:
            client.say(reason)
            said = reason
        time.sleep(POLL_SECONDS)


def _blocker(number: int, flight: Recording) -> str:
    ahead = [name for ticket, name in _waiting().items() if ticket < number]
    first = [now] if (now := holder()) else []
    if not (names := [Path(name).name for name in first + ahead]):
        return ""
    return f"flight {flight.path.name} waits for {', '.join(names)}; see `tt-pilot status`"


def _outside() -> str:
    names = ", ".join(f"{pid} ({command[:80].strip()})" for pid, command in outsiders().items())
    return f"the card is in use without a turn, so wait for process {names}" if names else ""


# -- the queue from outside --------------------------------------------------------------------


def _elapsed(pid: int) -> float | None:
    return round(age_ns(fields) / 1e9, 1) if (fields := stat(pid)) else None


def status() -> list[dict[str, object]]:
    """Return who has the card and who waits, in order. An empty list means that a command can start now."""
    rows: list[dict[str, object]] = []
    now = holder()
    for name in [*([now] if now else []), *_waiting().values()]:
        flight = Recording.load(Path(name) / "run.json")
        rows.append(
            {
                "flight": int(flight.path.name),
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


def _handles_term(pid: int) -> bool:
    text = Path(f"/proc/{pid}/status").read_text()
    caught = next(line for line in text.splitlines() if line.startswith("SigCgt"))
    return bool(int(caught.split()[1], 16) >> (signal.SIGTERM - 1) & 1)


def _whom(process: Process, flight: str) -> tuple[Process, signal.Signals]:
    """Choose the process and the signal that make the process with the card close it.

    SIGTERM ends Python at once and leaves the card open, unless the program handles it as vLLM does. The parent with the
    handler can be a level above the process with the card, but a launcher such as just or pixi is another program.
    """
    chosen = (process, signal.SIGINT)
    with contextlib.suppress(OSError, IndexError):
        program = Path(f"/proc/{process.pid}/exe").readlink()
        above: Process | None = process
        while (
            above
            and Path(f"/proc/{above.pid}/exe").readlink() == program
            and _flight_of(above.pid) == flight
        ):
            if _handles_term(above.pid):
                chosen = (above, signal.SIGTERM)
            above = Process.find(int(stat(above.pid)[1]))
    return chosen


class Job:
    """A command during our turn, and what `tt-pilot stop` and Ctrl-C do to it while the block runs.

    The first request lets the command close the card. A second one sends SIGTERM to the whole command. Ctrl-C in a
    terminal never counts, because impatient users press it twice and SIGTERM may leave the card open.
    """

    def __init__(self, *, own_group: bool) -> None:
        """Choose whether the command gets its own process group. A terminal only talks to its foreground group."""
        self.own_group = own_group
        self._terminal = os.isatty(0)
        self._child: subprocess.Popen[bytes] | None = None
        self._early = False  # a request came before the command started
        self._asked = False
        self._over = False
        self._before: dict[signal.Signals, Any] = {}

    def __enter__(self) -> Self:
        """Take over the signals first, so that none can end us and leave the command behind."""
        for number in (signal.SIGINT, signal.SIGTERM):
            self._before[number] = signal.signal(number, self._hear)
        return self

    def __exit__(self, *_: object) -> None:
        """Give the signals back."""
        for number, handler in self._before.items():
            signal.signal(number, handler)

    def start(self, argv: list[str], env: dict[str, str]) -> None:
        """Start the command, which inherits the lock of the card."""
        self._child = subprocess.Popen(  # noqa: S603
            argv, env=os.environ | env, close_fds=False, process_group=0 if self.own_group else None
        )
        if self._early:
            self.ask()

    def ended(self, *, block: bool = False) -> bool:
        """Whether the command ended. Its number stays taken until `code`, so no signal can reach another process."""
        if not self._over:
            flags = os.WEXITED | os.WNOWAIT | (0 if block else os.WNOHANG)
            self._over = os.waitid(os.P_PID, self._started.pid, flags) is not None
        return self._over

    def code(self) -> int:
        """Wait for the end and return the exit code, which is negative after a signal."""
        self.ended(block=True)
        return self._started.wait()

    def ask(self) -> None:
        """Ask the command to end."""
        if self._over:
            return
        if not self._asked:
            self._asked = True
            self._interrupt()
        elif self.own_group:
            os.killpg(self._started.pid, signal.SIGTERM)
        else:
            os.kill(self._started.pid, signal.SIGTERM)

    @property
    def _started(self) -> subprocess.Popen[bytes]:
        if not self._child:
            raise RuntimeError("the command did not start")
        return self._child

    def _hear(self, number: int, _: object) -> None:
        if not self._child:
            self._early = True
        elif not (self._terminal and number == signal.SIGINT):
            self.ask()
        elif self.own_group and not self._over:  # otherwise, the terminal told the command too
            self._interrupt()

    def _interrupt(self) -> None:
        """Ask the processes with the card to close it. Without the card, the command gets what Ctrl-C sends."""
        flight = os.environ.get(HELD, "")
        skip = {client.resident(), Process.current()}
        found = {
            _whom(process, flight)
            for process in map(Process.find, client.users())
            if process and process not in skip and _flight_of(process.pid) == flight
        }
        for process, number in found:
            process.signal(number)
        if not found:
            os.kill(self._started.pid, signal.SIGINT)


def command(argv: list[str], env: dict[str, str], timeout: float | None) -> int:
    """Run any command during our turn and return its exit code as a shell does."""
    with Job(own_group=not os.isatty(0)) as job:
        job.start(argv, env)
        if timeout is not None:
            end = time.monotonic() + timeout
            while not job.ended() and time.monotonic() < end:
                time.sleep(min(0.05, max(0, end - time.monotonic())))
            if not job.ended():
                client.say(f"no end after {timeout:g} s, so interrupt it")
                job.ask()
                job.code()
                return client.LATE
        code = job.code()
    return code if code >= 0 else 128 - code


def stop(flight: Recording) -> None:
    """Interrupt a flight, waiting or running, and wait until it ended."""
    if flight.status not in {"waiting", "running"}:
        raise LookupError(f"flight {flight.path.name} is {flight.status} already")
    if not (flight.collector and flight.collector.signal(signal.SIGTERM)):
        raise LookupError(f"flight {flight.path.name} ended just now")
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
