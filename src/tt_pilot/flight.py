"""A flight is one command on the card, and the folder that holds everything about it.

    flights/184/
      flight.json      the command, where it came from, and how it ended
      output.log       what it printed
      tables/          measurements that the command wrote itself, one SQL table per file or folder
      queries.jsonl    the questions that people and agents asked about it, with the answers
      records/ ...     what the flight recorder saw, one folder per stream

The numbers count up for the whole account, so a number finds a flight from every project, shell and worktree.
"""

import contextlib
import fcntl
import json
import os
import pwd
import shlex
import shutil
import subprocess
import time
from collections.abc import Generator
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from signal import SIGINT, SIGTERM
from typing import Any, Self

from tt_pilot import hang
from tt_pilot.process import Process, shell_code

FLIGHT = "TT_PILOT_FLIGHT"
"""The folder of the flight that a process belongs to."""
RECORDED = (
    "records",
    "replays",
    "events",
    "captures",
    "clocks",
    "telemetry",
    "readings",
    "definitions",
)
SECRET = ("KEY", "TOKEN", "SECRET", "PASSWORD")
IDLE_DAYS = 3  # after which the device records of a flight go


def home() -> Path:
    """Return where tt-pilot keeps everything: one folder per account, because there is one card.

    The user database names it. No variable moves it, or two shells of an account would have two queues for one card.
    """
    try:
        return Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".local/state/tt-pilot"
    except KeyError:
        raise LookupError(f"user {os.geteuid()} has no home folder in the user database") from None


@contextlib.contextmanager
def locked(path: Path, *, wait: bool = True) -> Generator[None]:
    """Hold a folder for one process and thread at a time, without a lock file."""
    fd = os.open(path, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def _git(directory: str | Path, *args: str) -> str:
    with contextlib.suppress(OSError):
        done = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
            env=os.environ | {"GIT_OPTIONAL_LOCKS": "0"},
        )
        return done.stdout.strip() if done.returncode == 0 else ""
    return ""


def repository_of(directory: str | Path) -> str:
    """Return the Git folder that all worktrees of a project share, or nothing."""
    return _git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")


def project_of(directory: str, repository: str) -> str:
    """Return the name that people use for a project."""
    if not repository:
        return Path(directory).name
    common = Path(repository)
    return common.parent.name if common.name == ".git" else common.name.removesuffix(".git")


def caller() -> str:
    """Name who runs tt-pilot, as far as the environment tells. A child process inherits the marks of an agent."""
    if os.environ.get("CLAUDECODE") == "1":
        return "Claude Code"
    return "Codex" if os.environ.get("CODEX_THREAD_ID") else ""


def reason(log: Path) -> str:
    """The line of a log that says why a run failed."""
    lines = [x.strip() for x in log.read_text(errors="replace").splitlines() if x.strip()]
    for i, line in enumerate(lines):
        if "error:" in line:  # of the compiler
            return line[:300]
        if "| critical |" in line:  # of TTNN, before a hang can hide the exception
            return line.split("|")[-1].strip()[:300]
        if line == "info:" and lines[i + 1 :]:  # of TT_FATAL
            return lines[i + 1][:300]
    ours = ("tt-pilot:", "Timeout (")
    found = [x for x in lines if ("Error" in x or x.startswith(ours)) and " of cleanup, " not in x]
    return (found or lines or ["no output"])[-1][:300]


@dataclass
class Flight:
    """One flight. Every field but ``path`` is in its flight.json."""

    path: Path
    command: list[str] = field(default_factory=list)
    """What the user typed after `tt-pilot`, without the options for the flight itself."""
    note: str = ""
    by: str = ""
    """The coding agent that started it, or nothing."""
    parent: int | None = None
    """The flight that started this one and shares its turn."""
    directory: str = field(default_factory=lambda: str(Path.cwd()))
    repository: str = ""
    branch: str = ""
    commit: str = ""
    dirty: bool | None = None
    """Whether tracked files differed from the commit."""
    environment: dict[str, str] = field(default_factory=dict)
    level: int = 0
    """What the flight recorder keeps: 0 nothing, 1 every op, 2 also what kernels wait for."""
    disk_mb: int = 0
    submitted_realtime_ns: int = field(default_factory=time.time_ns)
    started_realtime_ns: int | None = None
    started_ns: int | None = None
    """When its turn began, on the monotonic clock of all measurements. None while it waits."""
    ended_ns: int | None = None
    """None until all of its files are complete."""
    exit_code: int | None = None
    """As a shell reports it, so 128 and the number of a signal that ended it."""
    process: Process | None = field(default_factory=Process.current)
    """The tt-pilot that runs the command and writes this folder."""
    dropped: dict[str, int] = field(default_factory=dict)
    """Rows that the disk limit removed from each stream."""
    expired: bool = False
    """Whether the device records are gone, because nobody opened the flight for some days."""
    collector_cpu_s: float = 0
    collector_peak_mb: int = 0
    result: str = ""
    """What a comparison found."""
    moments: list[dict[str, Any]] | None = None
    """The view ``moments``, the slowest one first. Unknown until somebody asks the flight something."""

    # -- all flights -------------------------------------------------------------------------

    @staticmethod
    def folders() -> list[Path]:
        """Return the folders of all flights, the newest first."""
        paths = [p for p in (home() / "flights").glob("[0-9]*") if p.name.isdecimal()]
        return sorted(paths, key=lambda p: -int(p.name))

    @classmethod
    def all(cls) -> list[Self]:
        """Return all flights, the newest first, without those that cannot be read."""
        found = []
        for path in cls.folders():
            with contextlib.suppress(LookupError):
                found.append(cls.load(path))
        return found

    @classmethod
    def create(cls, command: list[str], **about: Any) -> Self:
        """Take the next number."""
        flights = home() / "flights"
        flights.mkdir(mode=0o700, parents=True, exist_ok=True)
        with locked(flights):
            _expire()
            newest = next(iter(cls.folders()), Path("0"))
            path = flights / str(int(newest.name) + 1)
            (path / "tables").mkdir(parents=True)
        outer = os.environ.get(FLIGHT, "")
        flight = cls(
            path, command, by=caller(), parent=int(Path(outer).name) if outer else None, **about
        )
        flight.repository = repository_of(flight.directory)
        flight.branch = _git(flight.directory, "branch", "--show-current")
        flight.commit = _git(flight.directory, "rev-parse", "--short=10", "HEAD")
        if flight.commit:
            flight.dirty = bool(_git(flight.directory, "status", "--porcelain", "-uno"))
        flight.environment = {
            key: value
            for key, value in sorted(os.environ.items())
            if key.startswith(("TT_", "TTNN_", "VLLM_")) and not any(word in key for word in SECRET)
        }
        flight.save()
        return flight

    @classmethod
    def find(cls, name: str = "latest") -> Self:
        """Resolve a number, ``latest``, or the path of a copied flight."""
        paths = cls.folders()
        if name == "latest" and paths:
            return cls.load(paths[0])
        path = home() / "flights" / name if name.isdecimal() else Path(name)
        if not path.is_dir():
            recent = ", ".join(path.name for path in paths[:8]) or "none"
            raise LookupError(f"no flight {name}. The newest are: {recent}")
        return cls.load(path)

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read a flight. Fields of other versions of tt-pilot are ignored."""
        file = cls(path, process=None).file
        try:
            content = json.loads(file.read_text())
            if kind := content.pop("kind", ""):
                content["command"] = [kind, *content["command"]]
                content["submitted_realtime_ns"] = content["started_realtime_ns"]
                content["process"] = {
                    "pid": content.get("collector_pid", 0),
                    "started": content.get("collector_started", ""),
                }
                content["started_ns"] = None if content.get("waiting") else content["started_ns"]
                content["exit_code"] = (
                    shell_code(content["exit_code"])
                    if content.get("exit_code")
                    else content.get("exit_code")
                )
            known = {f.name for f in fields(cls)} - {"path"}
            process = content.get("process")
            values = {key: value for key, value in content.items() if key in known}
            return cls(path, **values | {"process": Process(**process) if process else None})
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise LookupError(f"cannot read {file}: {error}") from error

    # -- one flight --------------------------------------------------------------------------

    def save(self) -> None:
        """Replace flight.json in one step, so a reader never sees half of it."""
        content = {name: value for name, value in asdict(self).items() if name != "path"}
        temporary = self.path / "flight.json.tmp"
        temporary.write_text(json.dumps(content, indent=2) + "\n", newline="\n")
        temporary.replace(self.path / "flight.json")

    def start(self) -> None:
        """Count the time from now, when its turn begins."""
        self.started_realtime_ns, self.started_ns = time.time_ns(), time.monotonic_ns()
        self.save()

    def finish(self, code: int) -> None:
        """Publish the end, after all files are complete."""
        self.ended_ns, self.exit_code = time.monotonic_ns(), code
        if self.state == "failed" and not self.result and self.output.exists():
            self.result = reason(self.output)
        with locked(self.path):
            self.save()

    def revise(self, **changes: object) -> None:
        """Change a finished flight that the caller locked, and keep what others wrote since we read it."""
        latest = Flight.load(self.path)
        for name, value in changes.items():
            setattr(self, name, value)
            setattr(latest, name, value)
        latest.save()

    def remember(self, sql: str, **answer: object) -> None:
        """Keep a question about the flight and its answer, so that the next reader can follow the investigation."""
        line = {"asked_realtime_ns": time.time_ns(), "by": caller(), "sql": sql} | answer
        with (
            contextlib.suppress(OSError),
            (self.path / "queries.jsonl").open("a", newline="\n") as file,
        ):
            file.write(json.dumps(line, default=str) + "\n")

    @property
    def file(self) -> Path:
        """Where it is saved. Before 0.3, the name was run.json."""
        file = self.path / "flight.json"
        return file if file.exists() else self.path / "run.json"

    @property
    def number(self) -> int:
        """Its number, or 0 for a copy in a folder with another name."""
        return int(self.path.name) if self.path.name.isdecimal() else 0

    @property
    def tables(self) -> Path:
        """Where the command puts its own measurements."""
        return self.path / "tables"

    @property
    def output(self) -> Path:
        """What the command printed."""
        return self.path / "output.log"

    @property
    def spool(self) -> Path | None:
        """Where the command itself records in shared memory, until everything is in the folder."""
        spool = (self.path / "spool").resolve()
        ours = spool.name.startswith(f"tt-pilot-{self.number}-")  # and not that of the warm worker
        return spool if ours and spool.is_dir() else None

    @property
    def recorded(self) -> bool:
        """Whether a chip was recorded."""
        return (self.path / "records").is_dir()

    @property
    def project(self) -> str:
        """The name of the repository that all its worktrees share."""
        return project_of(self.directory, self.repository)

    @property
    def title(self) -> str:
        """The command for a list, where the folder of a script far away would hide the rest."""
        return shlex.join(f".../{Path(a).name}" if a.startswith("/") else a for a in self.command)

    @property
    def seconds(self) -> float:
        """How long it ran, or has waited."""
        if self.started_ns is None and self.ended_ns is not None:
            return 0
        if self.started_ns is None:
            return (time.time_ns() - self.submitted_realtime_ns) / 1e9
        return ((self.ended_ns or time.monotonic_ns()) - self.started_ns) / 1e9

    @property
    def state(self) -> str:
        """Return how it is going or how it ended, also when nobody lived to write that down."""
        if self.ended_ns is not None:
            if self.exit_code and self.hang:
                return "hung"
            if self.exit_code in {128 + SIGINT, 128 + SIGTERM}:
                return "stopped"  # as a user ends a server
            return "failed" if self.exit_code else "done"
        if not (self.process and self.process.runs()):
            return "lost"
        return "waiting" if self.started_ns is None else "running"

    @property
    def hang(self) -> str:
        """Where its program hung, or nothing. The folder ``hang`` has the details."""
        with contextlib.suppress(OSError, ValueError, KeyError):
            return json.loads((self.path / "hang" / hang.REPORT).read_text())["summary"]
        return ""

    @property
    def active(self) -> bool:
        """Whether it may still change."""
        return self.state in {"waiting", "running"}

    def summary(self) -> dict[str, Any]:
        """What the list of flights and the browser show."""
        return {
            "flight": self.number,
            "state": self.state,
            "submitted": self.submitted_realtime_ns // 1_000_000_000,
            "seconds": round(self.seconds, 1) if self.state != "lost" else None,
            "project": self.project,
            "branch": self.branch,
            "by": self.by,
            "command": self.title,
            "note": self.note,
            "result": self.result,
        }

    def files(self, stream: str) -> list[Path]:
        """List the Parquet files of a stream, oldest first."""
        files = (self.path / stream).glob("*.parquet")
        return sorted(files, key=lambda f: (f.stat().st_mtime_ns, f.name))

    def size(self) -> int:
        """Bytes of the device records."""
        return sum(f.stat().st_size for s in RECORDED for f in (self.path / s).glob("*"))


def _expire() -> None:
    """Remove the device records that nobody opened for some days. What the flight was and found stays."""
    oldest = time.time() - IDLE_DAYS * 86400
    for path in Flight.folders():
        with contextlib.suppress(OSError, LookupError), locked(path, wait=False):
            if path.stat().st_mtime > oldest:
                continue
            flight = Flight.load(path)
            if flight.active or flight.expired:
                continue
            for folder in filter(None, (flight.spool, *(path / name for name in RECORDED))):
                shutil.rmtree(folder, ignore_errors=True)
            for file in [*path.glob("cache-*"), *path.glob("trace-*")]:
                file.unlink()
            flight.revise(expired=True)
