"""Who has the card, who waits for it, and how a flight gets it and gives it back.

File locks do it, so no service has to run. A waiting flight locks a ticket with its number, and the kernel frees the
ticket of a flight that dies. The lowest live ticket may lock the card. A command inherits that lock, so killing
tt-pilot cannot give the card away while the command still has it open.
"""

import contextlib
import fcntl
import os
import pty
import signal
import stat as modes
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from tt_pilot.flight import FLIGHT, TURN, Flight, home, locked, project_of, repository_of
from tt_pilot.process import Process, age_ns, boot, shell_code, stat

if TYPE_CHECKING:
    from tt_pilot.collect import Collector

POLL_SECONDS = 0.3
STOPPING = 10  # seconds after which `stop` says that a flight still cleans up
LATE = 124  # the exit code of a command that its time limit ended, as for `timeout`
DRIVER = Path("/proc/driver/tenstorrent")
COLUMNS = ("flight", "state", "seconds", "project", "branch", "agent", "note", "command")


def say(text: str) -> None:
    """Tell the user something apart from the output of the command."""
    sys.stderr.write(f"tt-pilot: {text}\n")


def run_folder() -> Path:
    """Return the folder of the queue and the warm worker. Locks and processes end with a boot, so each boot has its own.

    $XDG_RUNTIME_DIR would go away when the user logs out, while a command may still run.
    """
    boots = home() / "run"
    boots.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Whoever reaches the socket of the worker can run code.
    found = boots.lstat()
    if not modes.S_ISDIR(found.st_mode) or found.st_uid != os.geteuid() or found.st_mode & 0o077:
        raise LookupError(f"{boots} must be a folder that only you can open, as after `chmod 700`")
    path = boots / boot()[:8]  # a socket's path has at most 107 bytes
    (path / "queue").mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def worker() -> Process | None:
    """Return the process of the warm worker while it runs."""
    from tt_pilot import warm

    return warm.resident()


def users() -> dict[int, str]:
    """Return the processes that have the card open, of all users, and their commands."""
    found: dict[int, str] = {}
    for file in DRIVER.glob("*/pids"):
        for pid in file.read_text().split():
            try:
                command = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                command = b"?"
            found[int(pid)] = command.replace(b"\0", b" ").decode(errors="replace").strip()
    return found


# -- the queue ---------------------------------------------------------------------------------


def _open(name: str) -> int:
    return os.open(run_folder() / "queue" / name, os.O_RDWR | os.O_CREAT, 0o600)


def _lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def waiting() -> list[int]:
    """Return the numbers of the flights that wait, the next one first."""
    found = []
    queue = run_folder() / "queue"
    with locked(queue):  # a new ticket has no lock for a moment, and would look dead
        for file in queue.glob("[0-9]*"):
            fd = os.open(file, os.O_RDWR)
            if _lock(fd):  # its flight died
                file.unlink()
            else:
                found.append(int(file.name))
            os.close(fd)
    return sorted(found)


def holder() -> str:
    """Return the folder of the flight that has the turn, or nothing."""
    fd = _open("card")
    try:
        return "" if _lock(fd) else os.pread(fd, 4096, 0).decode()
    finally:
        os.close(fd)


def _shares(pid: int, folder: str) -> bool:
    """Say whether a process uses the turn of a flight. What version 0.3 started names only its flight."""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return False
    return bool(folder) and any(f"{name}={folder}".encode() in environ for name in (TURN, FLIGHT))


def outsiders() -> dict[int, str]:
    """Return the processes that have the card open without a turn."""
    warm = worker()
    ours = {warm.pid if warm else 0, os.getpid()}
    now = holder()
    return {
        pid: command
        for pid, command in users().items()
        if pid not in ours and not _shares(pid, now)
    }


@contextlib.contextmanager
def turn(flight: Flight) -> Generator[None]:
    """Wait for the card, keep it for the block, and write down how the flight ends, whatever happens.

    The block sets ``flight.exit_code``. Start children with ``close_fds=False`` to share the turn.
    """
    _interruptible()
    outer = {name: os.environ.get(name, "") for name in (FLIGHT, TURN)}
    card = None
    try:
        # A flight of version 0.3 only names itself.
        if (shared := outer[TURN] or outer[FLIGHT]) and shared == holder():
            os.environ[TURN] = shared
        else:
            card = _join(flight)
            os.environ[TURN] = str(flight.path)
        flight.start()
        os.environ[FLIGHT] = str(flight.path)
        yield
    except KeyboardInterrupt:
        flight.exit_code = 128 + signal.SIGINT
        raise
    except Exception as error:
        flight.result = str(error)
        raise
    finally:
        for name, value in outer.items():
            os.environ.pop(name, None)
            os.environ |= {name: value} if value else {}
        try:
            flight.finish(1 if flight.exit_code is None else flight.exit_code)
        finally:
            if card:
                # Closing is not enough: a daemon that the command started, such as a compiler cache, may keep it open.
                fcntl.flock(card, fcntl.LOCK_UN)
                os.close(card)


def _join(flight: Flight) -> int:
    """Wait in line and return the lock of the card."""
    begin = time.monotonic()
    queue, number = run_folder() / "queue", flight.number
    with locked(queue):
        ticket = _open(str(number))
        _lock(ticket)
    card = _open("card")
    try:
        _wait(lambda: waiting()[:1] == [number] and _lock(card), lambda: _blocker(number))
        before = os.pread(card, 4096, 0).decode()
        os.ftruncate(card, 0)
        os.pwrite(card, str(flight.path).encode(), 0)
        # Programs that never asked for a turn may still have the card, and TT-Metal would wait for them in silence.
        _wait(lambda: not outsiders(), _outside)
    except BaseException:
        os.close(card)
        raise
    finally:
        with locked(queue):  # others may be reading the tickets
            (queue / str(number)).unlink(missing_ok=True)
        os.close(ticket)
    if (waited := time.monotonic() - begin) > 1:
        say(f"flight {number} starts after {waited:.0f} s")
    _look_back(before)
    os.set_inheritable(card, True)
    return card


def _look_back(before: str) -> None:
    """Warn when the flight before this one was killed, because then nobody closed the card."""
    with contextlib.suppress(LookupError):
        last = Flight.load(Path(before))
        if last.state == "lost" or (last.exit_code or 0) > 128 + signal.SIGINT:
            say(
                f"flight {last.number} before this one was killed. "
                "If the card does not open now, use `tt-pilot reset`"
            )


def _wait(ready: Callable[[], bool], why: Callable[[], str]) -> None:
    said = ""
    while not ready():
        if (reason := why()) and reason != said:
            say(reason)
            said = reason
        time.sleep(POLL_SECONDS)


def _blocker(number: int) -> str:
    ahead = [str(ticket) for ticket in waiting() if ticket < number]
    names = [Path(now).name, *ahead] if (now := holder()) else ahead
    return f"flight {number} waits for {', '.join(names)}; see `tt-pilot status`" if names else ""


def _outside() -> str:
    names = ", ".join(f"{pid} ({command[:80]})" for pid, command in outsiders().items())
    return f"the card is in use without a turn, so wait for process {names}" if names else ""


def status() -> list[dict[str, object]]:
    """Return who has the card and who waits, in order. An empty list means that a command can start now."""
    rows: list[dict[str, object]] = []
    for pid, command in outsiders().items():
        directory = ""
        with contextlib.suppress(OSError):
            directory = str(Path(f"/proc/{pid}/cwd").readlink())
        seconds = round(age_ns(found) / 1e9, 1) if (found := stat(pid)) else None
        project = project_of(directory, repository_of(directory)) if directory else ""
        row: dict[str, object] = dict.fromkeys(COLUMNS, "")
        row |= {"flight": None, "state": "no turn", "seconds": seconds}
        rows.append(row | {"project": project, "command": f"pid {pid}: {command}"})
    now = holder()
    folders = [Path(now)] if now else []
    for path in [*folders, *(home() / "flights" / str(n) for n in waiting())]:
        if any(row["flight"] == int(path.name) for row in rows):
            continue  # it holds both locks for a moment
        with contextlib.suppress(LookupError):  # its folder is gone
            row = Flight.load(path).row()
            rows.append({name: row[name] for name in COLUMNS})
    return rows


def _interruptible() -> None:
    """Let Ctrl-C and `tt-pilot stop`, which sends SIGTERM, end a flight cleanly.

    A shell script starts a command with `&` so that it ignores SIGINT, and the programs that it starts inherit that.
    """
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, signal.default_int_handler)


# -- the command with the turn -----------------------------------------------------------------


def _handles_term(pid: int) -> bool:
    text = Path(f"/proc/{pid}/status").read_text()
    caught = next(line for line in text.splitlines() if line.startswith("SigCgt"))
    return bool(int(caught.split()[1], 16) >> (signal.SIGTERM - 1) & 1)


def _whom(process: Process, turn: str) -> tuple[Process, signal.Signals]:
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
            and _shares(above.pid, turn)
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

    def start(self, argv: list[str], env: dict[str, str], out: int, err: int) -> None:
        """Start the command, which inherits the lock of the card."""
        self._child = subprocess.Popen(  # noqa: S603
            argv,
            env=os.environ | env,
            stdout=out,
            stderr=err,
            close_fds=False,
            process_group=0 if self.own_group else None,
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
        """Wait for the end and return the shell exit status."""
        self.ended(block=True)
        return shell_code(self._started.wait())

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
        turn = os.environ.get(TURN, "")
        skip = {worker(), Process.current()}
        found = {
            _whom(process, turn)
            for process in map(Process.find, users())
            if process and process not in skip and _shares(process.pid, turn)
        }
        for process, number in found:
            process.signal(number)
        if not found:
            os.kill(self._started.pid, signal.SIGINT)


def command(
    collector: "Collector", argv: list[str], env: dict[str, str], timeout: float | None
) -> int:
    """Run any command during our turn and return its exit code as a shell does."""
    flight = collector.flight
    env |= collector.environment()
    # In a group of its own, a server hears Ctrl-C only through us, and can shut down its engine itself.
    with output(flight) as (out, err), Job(own_group=not os.isatty(0) or flight.records) as job:
        job.start(argv, env, out, err)
        end = time.monotonic() + (timeout or float("inf"))
        while not job.ended() and time.monotonic() < end:
            time.sleep(0.05)
        if late := not job.ended():
            say(f"no end after {timeout:g} s, so interrupt it")
            job.ask()
        code = job.code()
        return LATE if late else code


def _terminal() -> tuple[int, int]:
    """Make a terminal that looks like ours, because many programs print less to a pipe."""
    ours, theirs = pty.openpty()
    mode = termios.tcgetattr(theirs)
    mode[1] &= ~termios.OPOST  # the real terminal ends the lines
    termios.tcsetattr(theirs, termios.TCSANOW, mode)
    termios.tcsetwinsize(theirs, termios.tcgetwinsize(1))
    return ours, theirs


def _copy(source: int, target: int, log: int) -> None:
    """Show what a command prints and keep it. Read on whatever fails, because a command that nobody reads never ends."""
    places = [log, target]
    with contextlib.suppress(OSError):  # a terminal ends with an error
        while data := os.read(source, 1 << 16):
            for place in tuple(places):
                try:
                    _write(place, data)
                except OSError as error:  # our reader may be gone, as after `| head`
                    places.remove(place)
                    if place == log:
                        say(f"cannot keep more of the output: {error}")


def _write(place: int, data: bytes) -> None:
    while data:
        data = data[os.write(place, data) :]


@contextlib.contextmanager
def output(flight: Flight) -> Generator[tuple[int, int]]:
    """Return where a command prints, so that we show it and `tt-pilot logs` does so later."""
    if flight.output.exists() and os.path.samestat(os.fstat(1), flight.output.stat()):
        yield 1, 2  # a detached flight
        return
    log = os.open(flight.output, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    ends = {target: _terminal() if os.isatty(target) else os.pipe() for target in (1, 2)}
    if os.isatty(1) and os.isatty(2):  # one terminal keeps the order of what the command prints
        for end in ends.pop(2):
            os.close(end)
    copies = [
        threading.Thread(target=_copy, args=(source, target, log), daemon=True)
        for target, (source, _) in ends.items()
    ]
    for thread in copies:
        thread.start()
    try:
        yield ends[1][1], ends.get(2, ends[1])[1]
    finally:
        for _, end in ends.values():
            os.close(end)
        for thread in copies:
            thread.join(1)  # a daemon that the command left may keep its end open


def stop(flight: Flight) -> None:
    """Interrupt a flight, waiting or running, and wait until it ended."""
    if not flight.active:
        raise LookupError(f"flight {flight.number} is {flight.state} already")
    if not (flight.process and flight.process.signal(signal.SIGTERM)):
        raise LookupError(f"flight {flight.number} ended just now")
    told = time.monotonic() + STOPPING
    while Flight.load(flight.path).active:
        if time.monotonic() > told:
            say("it still cleans up. A second `tt-pilot stop` sends SIGTERM to a command")
            told = float("inf")
        time.sleep(0.1)


def wait(flight: Flight) -> int:
    """Wait until a flight ended and return its exit code."""
    while flight.active:
        time.sleep(POLL_SECONDS)
        flight = Flight.load(flight.path)
    if flight.exit_code is None:
        raise LookupError(f"flight {flight.number} has no exit code: {flight.state}")
    return flight.exit_code
