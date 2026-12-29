"""A flight is one command on the card, and the folder that holds everything about it.

    flights/184/
      flight.json      the command, where it came from, and how it ended
      source.diff      how the checkout differed from its commit
      output.log       what it printed
      tables/          measurements that the command wrote itself, one SQL table per file
      history.jsonl    what people and agents asked about it, and what they saw
      records/ ...     what the flight recorder saw, one folder per stream

The numbers count up for the whole account, so a number finds a flight from every project, shell and worktree.
"""

import contextlib
import fcntl
import json
import os
import pwd
import re
import shlex
import subprocess
import time
from collections.abc import Generator
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from signal import SIGINT, SIGTERM
from typing import Any, Self

from tt_pilot import hang
from tt_pilot.process import Process, shell_code

FLIGHT = "TT_PILOT_FLIGHT"
"""The folder of the flight that a process belongs to."""
TURN = "TT_PILOT_TURN"
"""The folder of the flight that has the card for this process. A flight in a flight shares the turn of the outer one."""
RECORD = ("off", "ops", "waits")
"""What the flight recorder keeps: nothing, every op, or also what kernels wait for."""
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
VALUED = {"--timeout", "--record", "--disk-mb", "--tree"}  # options of ours with a value
OURS = {FLIGHT, TURN, "TT_PILOT_REPORT"}  # `parent` says it better
SECRET = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def home() -> Path:
    """Return where tt-pilot keeps everything: one folder per account, because there is one card.

    The user database names it. No variable moves it, or two shells of an account would have two queues for one card.
    """
    try:
        return Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".local/state/tt-pilot"
    except KeyError:
        raise LookupError(f"user {os.geteuid()} has no home folder in the user database") from None


@contextlib.contextmanager
def locked(path: Path) -> Generator[None]:
    """Hold a folder for one process and thread at a time, without a lock file."""
    fd = os.open(path, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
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


def caller() -> tuple[str, str]:
    """Return the coding agent that runs tt-pilot and its session, as far as the environment tells."""
    if os.environ.get("CLAUDECODE") == "1":
        return "Claude Code", os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    session = os.environ.get("CODEX_THREAD_ID", "")
    return "Codex" if session else "", session


def reason(log: Path) -> str:
    """The line of a log that says why a run failed."""
    text = log.read_text(errors="replace")
    # The last warning of nanobind has no line break, so what follows would hide behind it.
    text = text.replace("nanobind.readthedocs.io/en/latest/refleaks.html", "\n")
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    for i, line in enumerate(lines):
        if "error:" in line:  # of the compiler
            # Kernels are built from a copy. Its folder says nothing.
            return re.sub(r"\S*/kernels/[0-9a-f]{32}/", "", line)[:300]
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
    agent: str = ""
    """The coding agent that started it, or nothing."""
    session: str = ""
    """The session of that agent, so that a night of experiments can be told from another one."""
    parent: int | None = None
    """The flight that started this one and shares its turn."""
    variant: str = ""
    """In a comparison, the edits that this flight ran with, or `base`."""
    round: int | None = None
    """In a comparison, how often the variant ran before. Round 0 of the base warms the card and does not count."""
    directory: str = field(default_factory=lambda: str(Path.cwd()))
    repository: str = ""
    branch: str = ""
    commit: str = ""
    dirty: bool | None = None
    """Whether tracked files differed from the commit."""
    environment: dict[str, str] = field(default_factory=dict)
    record: str = "off"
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
    collector_cpu_s: float = 0
    collector_peak_mb: int = 0
    result: str = ""
    """What a comparison found."""
    worker: dict[str, Any] = field(default_factory=dict)
    """What the warm worker could reuse, when it ran the command."""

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
            newest = next(iter(cls.folders()), Path("0"))
            path = flights / str(int(newest.name) + 1)
            (path / "tables").mkdir(parents=True)
        agent, session = caller()
        outer = os.environ.get(FLIGHT, "")
        given: dict[str, Any] = {
            "parent": int(Path(outer).name) if outer else None,
            "agent": agent,
            "session": session,
        }
        flight = cls(path, command, **(given | about))
        flight.repository = repository_of(flight.directory)
        flight.branch = _git(flight.directory, "branch", "--show-current")
        flight.commit = _git(flight.directory, "rev-parse", "--short=10", "HEAD")
        if flight.commit and (diff := _git(flight.directory, "diff", "--no-ext-diff", "HEAD")):
            (path / "source.diff").write_text(diff + "\n", newline="\n")
        flight.dirty = (path / "source.diff").exists() if flight.commit else None
        flight.environment = {
            key: value
            for key, value in sorted(os.environ.items())
            if key.startswith(("TT_", "TTNN_", "VLLM_"))
            and key not in OURS
            and not any(word in key for word in SECRET)
        }
        flight.save()
        return flight

    @classmethod
    def find(cls, name: str = "latest") -> Self:
        """Resolve a number, ``latest``, or the path of a copied flight."""
        if name == "latest" and (found := cls._latest()):
            return found
        path = home() / "flights" / name if name.isdecimal() else Path(name)
        if not path.is_dir():
            recent = ", ".join(path.name for path in cls.folders()[:8]) or "none"
            raise LookupError(f"no flight {name}. The newest are: {recent}")
        return cls.load(path)

    @classmethod
    def _latest(cls) -> Self | None:
        """Return the newest flight of this agent session, or else of this project, or else of all.

        Others use the card at the same time, so the newest of all is often not the one that the caller means.
        """
        flights = [flight for flight in cls.all() if flight.parent is None]
        _, session = caller()
        project = repository_of(Path.cwd())
        ours = (f for f in flights if session and f.session == session)
        near = (f for f in flights if project and f.repository == project)
        return next(ours, None) or next(near, None) or next(iter(flights), None)

    @classmethod
    def select(cls, names: str) -> list[Self]:
        """Resolve ``all``, one name, or several with commas between them."""
        return cls.all() if names == "all" else [cls.find(name) for name in names.split(",")]

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read a flight. Fields of other versions of tt-pilot are ignored."""
        file = cls(path, process=None).file
        try:
            content = json.loads(file.read_text())
            if kind := content.pop("kind", ""):  # before 0.3
                content["command"] = [kind, *content["command"]]
                content["submitted_realtime_ns"] = content["started_realtime_ns"]
                content["process"] = {
                    "pid": content.get("collector_pid", 0),
                    "started": content.get("collector_started", ""),
                }
                content["started_ns"] = None if content.get("waiting") else content["started_ns"]
                code = content.get("exit_code")
                content["exit_code"] = shell_code(code) if code else code
            if "level" in content:  # before 0.4
                content["record"] = RECORD[content["level"]]
                content["agent"] = content.get("by", "")
            known = {f.name for f in fields(cls)} - {"path"}
            process = content.get("process")
            values = {key: value for key, value in content.items() if key in known}
            return cls(path, **values | {"process": Process(**process) if process else None})
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise LookupError(f"cannot read {file}: {error}") from error

    # -- one flight --------------------------------------------------------------------------

    def save(self) -> None:
        """Replace flight.json in one step, so a reader never sees half of it."""
        self._write({name: value for name, value in asdict(self).items() if name != "path"})

    def _write(self, content: dict[str, Any]) -> None:
        temporary = self.path / "flight.json.tmp"
        temporary.write_text(json.dumps(content, indent=2) + "\n", newline="\n")
        temporary.replace(self.file)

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
        """Change some fields of a finished flight, and leave everything else in its file as it is."""
        with locked(self.path):
            content = json.loads(self.file.read_text()) | changes
            for name, value in changes.items():
                setattr(self, name, value)
            self._write(content)

    @property
    def file(self) -> Path:
        """Where it is saved. Before 0.3, the name was run.json."""
        file, old = self.path / "flight.json", self.path / "run.json"
        return old if old.exists() and not file.exists() else file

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
    def records(self) -> bool:
        """Whether the flight recorder shall keep anything."""
        return self.record != RECORD[0]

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
        """What the command runs, for a list. Python, folders and our own options would hide it."""
        words = [*self.command]
        ours: list[str] = []
        if words[:1] in (["run"], ["record"]):  # flights before 0.4 have `record`
            del words[0]
            while words and words[0].startswith("-") and (word := words.pop(0)) != "--":
                ours += [word, *([words.pop(0)] if word in VALUED and words else [])]
        if len(words) > 1 and Path(words[0]).name.startswith("python") and words[1][:1] != "-":
            del words[0]
        shown = shlex.join(f".../{Path(a).name}" if a.startswith("/") else a for a in words)
        return f"{shown} ({shlex.join(ours)})" if ours else shown

    def trials(self) -> "list[Flight]":
        """Return the runs of a comparison, the oldest first."""
        return [flight for flight in reversed(Flight.all()) if flight.parent == self.number]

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

    def row(self) -> dict[str, Any]:
        """Return its row in the table `flights`, which the command line, the browser and SQL all show."""
        return {
            "flight": self.number,
            "state": self.state,
            "submitted": datetime.fromtimestamp(self.submitted_realtime_ns // 10**9),  # noqa: DTZ006, for people
            "seconds": round(self.seconds, 1) if self.state != "lost" else None,
            "project": self.project,
            "branch": self.branch,
            "commit": self.commit,
            "dirty": self.dirty,
            "agent": self.agent,
            "session": self.session,
            "title": self.title,
            "command": shlex.join(self.command),
            "note": self.note,
            "result": self.result,
            "exit_code": self.exit_code,
            "record": self.record,
            "parent": self.parent,
            "variant": self.variant,
            "round": self.round,
            "directory": self.directory,
            "started_ns": self.started_ns,
            "ended_ns": self.ended_ns,
            "worker": json.dumps(self.worker) if self.worker else None,
            "path": str(self.path),
        }

    def files(self, stream: str) -> list[Path]:
        """List the Parquet files of a stream, oldest first."""
        files = (self.path / stream).glob("*.parquet")
        return sorted(files, key=lambda f: (f.stat().st_mtime_ns, f.name))

    def size(self) -> int:
        """Bytes of the device records."""
        return sum(f.stat().st_size for s in RECORDED for f in (self.path / s).glob("*"))
