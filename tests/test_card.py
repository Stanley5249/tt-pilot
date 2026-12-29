"""Turns on a card that is a list of processes, taken by real tt-pilot processes."""

import multiprocessing
import os
import pty
import pwd
import shutil
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Iterator
from multiprocessing.process import BaseProcess
from pathlib import Path

import pytest
from conftest import account

from tt_pilot import card
from tt_pilot.cli import main
from tt_pilot.flight import Flight, home

SPAWN = multiprocessing.get_context("spawn")
# Opens the card, writes when it began and ended, and closes the card on Ctrl-C but not on SIGTERM. `Desk.finish` ends it early.
JOB = """
import os, sys, time
from pathlib import Path
name, seconds, cards, log = sys.argv[1], float(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
mine = cards / str(os.getpid())
mine.mkdir(parents=True)
(mine / "pids").write_text(str(os.getpid()))
def say(what):
    with log.open("a") as file:
        file.write(f"{name} {what}\\n")
say("began")
try:
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0 and not log.with_name(f"{name}.done").exists():
        time.sleep(min(left, 0.05))
    say("ended")
except KeyboardInterrupt:
    say("closed")
    sys.exit(3)
finally:
    (mine / "pids").unlink()
"""


def pilot(cards: Path, argv: list[str]) -> None:
    card.DRIVER = cards
    pwd.getpwuid = account(cards.parent)  # ty: ignore
    # As in a shell script that starts it with `&`.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    sys.exit(main(argv))


class Desk:
    """Starts tt-pilot as agents do."""

    def __init__(self, folder: Path) -> None:
        self.cards, self.log, self.script = folder / "cards", folder / "log", folder / "job"
        self.script.write_text(JOB)
        self.started: list[BaseProcess] = []

    def job(self, name: str, seconds: float) -> list[str]:
        return [sys.executable, str(self.script), name, str(seconds), str(self.cards), str(self.log)]  # fmt: skip

    def finish(self, name: str) -> None:
        self.log.with_name(f"{name}.done").touch()

    def pilot(self, *argv: str) -> BaseProcess:
        """Start it and wait until it has its flight."""
        before = {path.name for path in self.flights()}
        process = SPAWN.Process(target=pilot, args=(self.cards, list(argv)))
        process.start()
        self.started.append(process)
        until(lambda: {path.name for path in self.flights()} - before)
        return process

    def flights(self) -> list[Path]:
        return [f.parent for f in home().glob("flights/*/flight.json")]

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


def until(ready: Callable[[], object], seconds: float = 20) -> None:
    end = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.02)


def end(process: BaseProcess) -> int | None:
    # `join` would also wait for a daemon that a command left behind.
    until(lambda: process.exitcode is not None)
    return process.exitcode


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    desk = Desk(tmp_path)
    yield desk
    for process in desk.started:
        process.kill()


def test_flights_run_one_at_a_time_in_order(desk: Desk):
    first = desk.pilot("run", *desk.job("a", 30))
    until(lambda: desk.lines() == ["a began"])
    others = [desk.pilot("run", *desk.job(name, 0)) for name in "bcd"]
    until(lambda: [r["state"] for r in card.status()] == ["running"] + ["waiting"] * 3)
    assert [r["flight"] for r in card.status()] == [1, 2, 3, 4]
    desk.finish("a")
    assert [end(p) for p in (first, *others)] == [0] * 4
    assert desk.lines() == [f"{name} {what}" for name in "abcd" for what in ("began", "ended")]
    assert card.status() == []


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("XDG_RUNTIME_DIR", "other"),
        ("XDG_RUNTIME_DIR", None),
        ("XDG_STATE_HOME", "other"),
        ("HOME", "other"),
    ],
)
def test_an_account_has_one_queue_in_every_environment(
    desk: Desk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str | None
):
    # A command that has not opened the card yet cannot be seen on it. Only the queue keeps the other one away.
    seen, desk.cards = desk.cards, tmp_path / "unseen"
    slow, quick = desk.job("a", 30), desk.job("b", 0)
    desk.cards = seen
    monkeypatch.setenv(variable, str(tmp_path / "one"))
    running = desk.pilot("run", *slow)
    until(lambda: desk.lines() == ["a began"])
    if value:
        monkeypatch.setenv(variable, str(tmp_path / value))
    else:
        monkeypatch.delenv(variable)
    waiting = desk.pilot("run", *quick)
    until(lambda: [r["state"] for r in card.status()] == ["running", "waiting"])
    desk.finish("a")
    assert [end(running), end(waiting)] == [0, 0]
    assert desk.lines() == ["a began", "a ended", "b began", "b ended"]


def test_the_queue_must_be_private(tmp_path: Path):
    card.run_folder()
    (tmp_path / ".local/state/tt-pilot/run").chmod(0o770)
    with pytest.raises(LookupError, match="only you"):
        card.run_folder()


def test_killed_waiter_leaves_the_queue(desk: Desk):
    desk.pilot("run", *desk.job("a", 1.5))
    until(lambda: desk.lines() == ["a began"])
    dead = desk.pilot("run", *desk.job("dead", 0))
    last = desk.pilot("run", *desk.job("b", 0))
    dead.kill()
    assert end(last) == 0
    assert desk.lines() == ["a began", "a ended", "b began", "b ended"]


def test_command_keeps_its_turn_when_tt_pilot_is_killed(desk: Desk):
    killed = desk.pilot("run", *desk.job("a", 2))
    until(lambda: desk.lines() == ["a began"])
    killed.kill()
    assert end(desk.pilot("run", *desk.job("b", 0))) == 0
    assert desk.lines() == ["a began", "a ended", "b began", "b ended"]


def test_leftover_daemon_does_not_keep_the_turn(desk: Desk):
    daemon = "import subprocess; print(subprocess.Popen(['sleep', '20'], close_fds=False).pid)"
    assert end(desk.pilot("run", sys.executable, "-c", daemon)) == 0
    begin = time.monotonic()
    assert end(desk.pilot("run", *desk.job("b", 0))) == 0
    assert time.monotonic() - begin < 10


def test_waits_for_a_program_without_a_turn(desk: Desk):
    with subprocess.Popen(desk.job("outside", 2)):
        until(lambda: desk.lines() == ["outside began"])
        (row,) = card.status()
        assert row["state"] == "no turn"
        assert end(desk.pilot("run", *desk.job("b", 0))) == 0
    assert desk.lines() == ["outside began", "outside ended", "b began", "b ended"]


def test_stop_reaches_the_process_with_the_card(desk: Desk):
    # A launcher that dies of SIGINT would leave its child behind.
    launcher = [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"]  # fmt: skip
    running = desk.pilot("run", *launcher, *desk.job("a", 30))
    until(lambda: desk.lines() == ["a began"])
    waiting = desk.pilot("run", *desk.job("b", 30))
    until(lambda: Flight.find("2").state == "waiting")
    assert main(["stop", "2"]) == 0
    assert end(waiting) == 128 + signal.SIGINT
    assert Flight.find("2").state == "stopped"
    assert main(["stop", "1"]) == 0
    assert end(running) == main(["wait", "1"]) == 3
    assert desk.lines() == ["a began", "a closed"]


# Has the card open, and says when somebody interrupts it, but goes on.
STUBBORN = """
import os, signal, sys, time
from pathlib import Path
cards, log = map(Path, sys.argv[1:])
def say(what):
    with log.open("a") as file:
        file.write(what + "\\n")
signal.signal(signal.SIGINT, lambda *_: say("interrupted"))
(cards / "0").mkdir(parents=True)
(cards / "0/pids").write_text(str(os.getpid()))
say("began")
end = time.monotonic() + 30
while time.monotonic() < end:
    time.sleep(0.1)
"""


@pytest.mark.parametrize("record", ["off", "ops"])
def test_only_a_second_stop_ends_a_command_that_ignores_the_first(desk: Desk, record: str):
    code = [sys.executable, "-c", STUBBORN, str(desk.cards), str(desk.log)]
    running = desk.pilot("run", "--record", record, *code)
    until(lambda: desk.lines() == ["began"])
    pilot = Flight.find().process
    assert pilot
    assert pilot.signal(signal.SIGTERM)  # as `stop` does, without the wait for the end
    until(lambda: desk.lines() == ["began", "interrupted"])
    assert Flight.find().state == "running"
    assert main(["stop", "latest"]) == 0
    assert end(running) == 128 + signal.SIGTERM
    assert Flight.find().state == "stopped"
    assert Flight.find().exit_code == 128 + signal.SIGTERM  # as `wait` returns it
    assert desk.lines() == ["began", "interrupted"]


SERVER = """
import signal, subprocess, sys
def end(*_):
    child.send_signal(signal.SIGINT)
    child.wait()
    sys.exit(0)
child = subprocess.Popen(sys.argv[1:])
signal.signal(signal.SIGTERM, end)
signal.pause()
"""


def test_stop_lets_a_server_shut_down_its_engine(desk: Desk):
    server = desk.pilot("run", "env", sys.executable, "-c", SERVER, *desk.job("a", 30))
    until(lambda: desk.lines() == ["a began"])
    assert main(["stop", "latest"]) == 0
    assert end(server) == 0
    assert desk.lines() == ["a began", "a closed"]


def test_timeout_starts_with_the_turn(desk: Desk):
    desk.pilot("run", *desk.job("a", 1.5))
    until(lambda: desk.lines() == ["a began"])
    quick = desk.pilot("run", "--timeout", "1", *desk.job("b", 0.1))
    slow = desk.pilot("run", "--timeout", "0.7", *desk.job("c", 30))
    assert [end(quick), end(slow)] == [0, card.LATE]
    assert desk.lines()[2:] == ["b began", "b ended", "c began", "c closed"]


def test_a_script_in_a_turn_can_use_tt_pilot(desk: Desk):
    inner = (
        "import sys; from pathlib import Path; from test_card import pilot; "
        f"pilot(Path({str(desk.cards)!r}), ['run', *sys.argv[1:]])"
    )
    path = os.pathsep.join([str(Path(__file__).parent), str(Path(card.__file__).parents[1])])
    outer = ["env", f"PYTHONPATH={path}", sys.executable, "-c", inner, *desk.job("a", 0)]
    assert end(desk.pilot("run", *outer)) == 0
    assert desk.lines() == ["a began", "a ended"]
    # The inner command is a flight of its own, which shares the turn of the outer one.
    assert (Flight.find("2").parent, Flight.find("2").state) == (1, "done")
    assert Flight.find("latest").number == 1


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch):
    if not shutil.which("systemd-run") or not Path(f"/run/user/{os.getuid()}/systemd").exists():
        pytest.skip("needs a systemd user session")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus")


@pytest.mark.usefixtures("child_folders", "service")
def test_detached_flight_outlives_its_shell(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
):
    code = "import os; print('from', os.environ['MARK'], flush=True); raise SystemExit(5)"
    monkeypatch.setenv("MARK", "me")
    assert main(["run", "-d", sys.executable, "-c", code]) == 0
    number = capfd.readouterr().out.strip()
    assert main(["wait", number]) == 5
    assert main(["logs", number]) == 0
    assert "from me\n" in capfd.readouterr().out


@pytest.mark.usefixtures("child_folders", "service")
def test_detached_setup_error_reaches_the_shell(capfd: pytest.CaptureFixture[str]):
    assert main(["run", "-d", "no-such-command-for-tt-pilot"]) == 2
    assert "no command no-such-command-for-tt-pilot" in capfd.readouterr().err


@pytest.mark.usefixtures("child_folders")
def test_a_service_that_cannot_start_ends_the_flight(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path
):
    fake = tmp_path / "systemd-run"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert main(["run", "-d", "true"]) == 2
    assert "could not detach" in capfd.readouterr().err
    assert (Flight.find().state, card.status()) == ("failed", [])


def test_a_command_prints_to_the_shell_and_to_the_flight(capfd: pytest.CaptureFixture[str]):
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(4)"
    assert main(["run", sys.executable, "-c", code]) == 4
    shown = capfd.readouterr()
    assert shown.out == "out\n"
    assert "err\n" in shown.err
    assert sorted(Flight.find().output.read_text().split()) == ["err", "out"]
    assert main(["logs", "latest", "-n", "1"]) == 0
    assert capfd.readouterr().out in {"out\n", "err\n"}


def test_an_error_during_the_turn_ends_the_flight_and_frees_the_card():
    flight = Flight.create(["test"])

    def fail() -> None:
        with card.turn(flight):
            assert (
                os.environ["TT_PILOT_TURN"]
                == os.environ["TT_PILOT_FLIGHT"]
                == card.holder()
                == str(flight.path)
            )
            raise ValueError("why")

    with pytest.raises(ValueError, match="why"):
        fail()
    assert (Flight.find().state, Flight.find().result) == ("failed", "why")
    assert card.holder() == ""
    assert "TT_PILOT_FLIGHT" not in os.environ


def test_a_flight_hears_that_the_one_before_it_was_killed(capsys: pytest.CaptureFixture[str]):
    assert main(["run", "sh", "-c", "kill -9 $$"]) == 128 + signal.SIGKILL
    assert main(["run", "true"]) == 0
    assert "flight 1 before this one was killed" in capsys.readouterr().err
    assert main(["run", "true"]) == 0
    assert "was killed" not in capsys.readouterr().err


def test_status_survives_a_ticket_without_a_folder():
    ticket = card._open("7")
    assert card._lock(ticket)
    assert card.waiting() == [7]
    assert card.status() == []
    os.close(ticket)


def test_a_failed_flight_says_why(desk: Desk):
    # nanobind ends its warning without a line break.
    warning = "See https://nanobind.readthedocs.io/en/latest/refleaks.html"
    code = f"import sys; print('{warning}RuntimeError: no memory'); print('bye'); sys.exit(3)"
    desk.pilot("run", sys.executable, "-c", code).join()
    assert Flight.find().result == "RuntimeError: no memory"


def test_a_reset_asks_the_chips_and_not_tt_smi(desk: Desk, monkeypatch: pytest.MonkeyPatch):
    program = desk.log.with_name("tt-smi")
    program.write_text(f'#!/bin/sh\necho "$1" >> {desk.log}\n[ "$1" = -ls ]\n')
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(program.parent), prepend=os.pathsep)
    left_open = card.run_folder() / "open"
    left_open.touch()
    desk.pilot("reset").join()
    assert (Flight.find().command, Flight.find().state) == (["reset"], "done")
    assert desk.log.read_text().split() == ["-r", "-ls"]
    assert not left_open.exists()


def test_nobody_knows_how_long_a_lost_flight_ran(capsys: pytest.CaptureFixture[str]):
    flight = Flight.create(["lost"])
    flight.start()
    flight.process = None
    flight.save()
    assert main(["show"]) == 0
    assert capsys.readouterr().out.startswith("flight     1\nstate      lost\n")


def test_a_command_on_a_terminal_keeps_the_terminal_and_a_copy():
    code = "import os; print(os.isatty(1), os.get_terminal_size().columns); print('last')"
    flight = Flight.create(["test"], record="off")
    ours, theirs = pty.openpty()
    termios.tcsetwinsize(theirs, (30, 77))
    before = [os.dup(1), os.dup(2)]
    for number in (1, 2):
        os.dup2(theirs, number)
    try:
        with card.output(flight) as (out, err):
            subprocess.run([sys.executable, "-c", code], stdout=out, stderr=err, check=True)
    finally:
        for number, old in enumerate(before, start=1):
            os.dup2(old, number)
    assert flight.output.read_text() == "True 77\nlast\n"
    assert os.read(ours, 1 << 16) == b"True 77\r\nlast\r\n"


def test_a_full_disk_does_not_stop_the_command(capfd: pytest.CaptureFixture[str]) -> None:
    flight = Flight.create(["test"])
    flight.output.symlink_to("/dev/full")
    with card.output(flight) as (out, _):
        for _ in range(4):  # more than a pipe holds
            os.write(out, b"x" * 60_000)
    shown = capfd.readouterr()
    assert shown.out == "x" * 240_000
    assert shown.err.count("cannot keep more of the output") == 1
