"""Turns on a card that is a list of processes, taken by real tt-pilot processes."""

import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from multiprocessing.process import BaseProcess
from pathlib import Path

import pytest
from conftest import Process

from tt_pilot import client, turn
from tt_pilot.cli import main
from tt_pilot.recording import Recording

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
    client.CARDS = cards
    client.account = lambda: cards.parent / "account"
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
        return [f.parent for f in Path(os.environ["XDG_STATE_HOME"]).glob("tt-pilot/flights/*/run.json")]  # fmt: skip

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
    until(lambda: [r["state"] for r in turn.status()] == ["running"] + ["waiting"] * 3)
    assert [r["flight"] for r in turn.status()] == [1, 2, 3, 4]
    desk.finish("a")
    assert [end(p) for p in (first, *others)] == [0] * 4
    assert desk.lines() == [f"{name} {what}" for name in "abcd" for what in ("began", "ended")]
    assert turn.status() == []


@pytest.mark.parametrize(
    ("variable", "value"),
    [("XDG_RUNTIME_DIR", "other"), ("XDG_RUNTIME_DIR", None), ("XDG_STATE_HOME", "other")],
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
    until(lambda: [r["state"] for r in turn.status()] == ["running", "waiting"])
    desk.finish("a")
    assert [end(running), end(waiting)] == [0, 0]
    assert desk.lines() == ["a began", "a ended", "b began", "b ended"]


def test_the_queue_must_be_private(tmp_path: Path):
    client.home()
    (tmp_path / "account/.local/state/tt-pilot/run").chmod(0o770)
    with pytest.raises(LookupError, match="only you"):
        client.home()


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
        (row,) = turn.status()
        assert row["state"] == "no turn"
        assert end(desk.pilot("run", *desk.job("b", 0))) == 0
    assert desk.lines() == ["outside began", "outside ended", "b began", "b ended"]


def test_stop_reaches_the_process_with_the_card(desk: Desk):
    # A launcher that dies of SIGINT would leave its child behind.
    launcher = [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"]  # fmt: skip
    running = desk.pilot("run", *launcher, *desk.job("a", 30))
    until(lambda: desk.lines() == ["a began"])
    waiting = desk.pilot("run", *desk.job("b", 30))
    until(lambda: Recording.find("2").status == "waiting")
    assert main(["stop", "2"]) == 0
    assert end(waiting) == 128 + signal.SIGINT
    assert Recording.find("2").status == "stopped"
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


@pytest.mark.parametrize("kind", ["run", "record"])
def test_only_a_second_stop_ends_a_command_that_ignores_the_first(desk: Desk, kind: str):
    code = [sys.executable, "-c", STUBBORN, str(desk.cards), str(desk.log)]
    running = desk.pilot(kind, "--", *code)
    until(lambda: desk.lines() == ["began"])
    collector = Recording.find().collector
    assert collector
    assert collector.signal(signal.SIGTERM)  # as `stop` does, without the wait for the end
    until(lambda: desk.lines() == ["began", "interrupted"])
    assert Recording.find().status == "running"
    assert main(["stop", "latest"]) == 0
    assert end(running) == 128 + signal.SIGTERM
    assert Recording.find().status == "stopped"
    assert (
        Recording.find().exit_code == 128 + signal.SIGTERM
    )  # in run.json and history as `wait` returns it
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
    assert [end(quick), end(slow)] == [0, client.LATE]
    assert desk.lines()[2:] == ["b began", "b ended", "c began", "c closed"]


def test_a_script_in_a_turn_can_use_tt_pilot(desk: Desk):
    inner = (
        "import sys; from pathlib import Path; from test_turn import pilot; "
        f"pilot(Path({str(desk.cards)!r}), ['run', *sys.argv[1:]])"
    )
    path = os.pathsep.join([str(Path(__file__).parent), str(Path(client.__file__).parents[1])])
    outer = ["env", f"PYTHONPATH={path}", sys.executable, "-c", inner, *desk.job("a", 0)]
    assert end(desk.pilot("run", *outer)) == 0
    assert desk.lines() == ["a began", "a ended"]


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch):
    if not shutil.which("systemd-run") or not Path(f"/run/user/{os.getuid()}/systemd").exists():
        pytest.skip("needs a systemd user session")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus")


@pytest.mark.usefixtures("no_card", "service")
def test_detached_flight_outlives_its_shell(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
):
    code = "import os; print('from', os.environ['MARK'], flush=True); raise SystemExit(5)"
    monkeypatch.setenv("MARK", "me")
    assert main(["run", "-d", sys.executable, "-c", code]) == 0
    number = capfd.readouterr().out.strip()
    assert main(["wait", number]) == 5
    assert main(["log", number]) == 0
    assert "from me\n" in capfd.readouterr().out


@pytest.mark.usefixtures("no_card", "service")
def test_detached_setup_error_reaches_the_shell(capfd: pytest.CaptureFixture[str]):
    assert main(["run", "-d", "no-such-command-for-tt-pilot"]) == 2
    assert "no command no-such-command-for-tt-pilot" in capfd.readouterr().err


@pytest.mark.usefixtures("no_card", "service")
def test_detached_attach_announces_its_flight(process: Process, capfd: pytest.CaptureFixture[str]):
    spool = process.path.parent
    process.path.rename(spool / "999999999")
    assert main(["record", "-d", "--attach", str(spool)]) == 0
    number = capfd.readouterr().out.strip()
    assert number == Recording.find().path.name
    until(lambda: Recording.find(number).status == "ended")
