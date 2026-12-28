"""Flights and their recordings: where they live, and what they say about themselves.

A flight is one command of a user: ``run``, ``compare`` or ``record``. All flights of this machine share one folder and one
count, so a number finds a flight from any project.
"""

import contextlib
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import time
from collections.abc import Generator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from signal import SIGINT, SIGTERM
from typing import Any, Self

from tt_pilot import hang
from tt_pilot.process import Process, shell_code

SECRET = ("KEY", "TOKEN", "SECRET", "PASSWORD")


NS_PER_MS = 1_000_000
IDLE_DAYS = 3  # after which a flight goes


def state() -> Path:
    """Return the folder of what tt-pilot keeps on this machine."""
    root = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(root) / "tt-pilot"


def flights() -> list[Path]:
    """Return the folders of all flights, the newest last."""
    paths = (state() / "flights").glob("[0-9]*")
    return sorted(
        (p for p in paths if p.name.isdecimal() and p.is_dir()), key=lambda p: int(p.name)
    )


def repository_of(directory: str) -> str:
    """Return the Git folder that all worktrees of a project share, or nothing."""
    with contextlib.suppress(OSError, subprocess.CalledProcessError):
        return subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],  # noqa: S607
            cwd=directory,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    return ""


def project_of(directory: str, repository: str) -> str:
    """Return the display name of a project."""
    if not repository:
        return Path(directory).name
    common = Path(repository)
    return common.parent.name if common.name == ".git" else common.name.removesuffix(".git")


@contextlib.contextmanager
def locked(path: Path, *, wait: bool = True) -> Generator[None]:
    """Serialize publishers across processes and threads, without creating a lock file."""
    fd = os.open(path, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def expire() -> None:
    """Delete the flights that nobody opened for some days. The newest one stays, because the next number follows it."""
    oldest = time.time() - IDLE_DAYS * 86400
    for path in flights()[:-1]:
        with (
            contextlib.suppress(FileNotFoundError, BlockingIOError, LookupError),
            locked(path, wait=False),
        ):
            if path.stat().st_mtime < oldest and not Recording.load(path / "run.json").active:
                shutil.rmtree(path, ignore_errors=True)


@dataclass
class Recording:
    """One flight and what was recorded of it. Every field but ``path`` is in its run.json."""

    path: Path
    kind: str = "record"
    """The subcommand, or ``worker`` for what a worker recorded and no flight has yet."""
    command: list[str] = field(default_factory=list)
    directory: str = field(default_factory=lambda: str(Path.cwd()))
    repository: str = ""
    note: str = ""
    waiting: bool = False
    """Whether it still waits for its turn on the card. Its times then count from the submission."""
    level: int = 1
    disk_mb: int = 0
    started_realtime_ns: int = field(default_factory=time.time_ns)
    started_ns: int = field(default_factory=time.monotonic_ns)
    ended_ns: int | None = None
    exit_code: int | None = None
    """Shell exit status, including 128 plus the signal number."""
    collector: Process | None = field(default_factory=Process.current)
    """The process that writes this folder. None until it starts. In run.json, it is `collector_pid` and `collector_started`."""
    collector_cpu_s: float = 0
    collector_peak_mb: int = 0
    environment: dict[str, str] = field(default_factory=dict)
    dropped: dict[str, int] = field(default_factory=dict)
    """Rows that the disk limit removed from each stream."""
    result: str = ""
    """What a comparison found."""
    moments: list[dict[str, Any]] | None = None
    """The view ``moments``, the slowest one first. Unknown until the cache of the flight is built."""

    @classmethod
    def create(
        cls, kind: str, command: list[str], *, note: str = "", level: int, disk_mb: int
    ) -> Self:
        """Begin a flight with the next number."""
        expire()
        (state() / "flights").mkdir(mode=0o700, parents=True, exist_ok=True)
        number = int(paths[-1].name) + 1 if (paths := flights()) else 1
        while True:
            path = state() / "flights" / str(number)
            try:
                path.mkdir()
                break
            except FileExistsError:  # another flight began just now
                number += 1
        recording = cls(path, kind, command, note=note, level=level, disk_mb=disk_mb)
        recording.repository = repository_of(recording.directory)
        recording.environment = {
            key: value
            for key, value in sorted(os.environ.items())
            if key.startswith(("TT_", "TTNN_", "VLLM_")) and not any(word in key for word in SECRET)
        }
        recording.save()
        return recording

    @classmethod
    def find(cls, name: str = "latest") -> Self:
        """Resolve the number of a flight, ``latest``, or the path of a copied one."""
        paths = flights()
        found = {path.name: path for path in paths}
        if name == "latest" and paths:
            return cls.load(paths[-1] / "run.json")
        path = found.get(name, Path(name))
        if not (path / "run.json").is_file():
            recent = ", ".join(path.name for path in paths[-8:]) or "none"
            raise LookupError(f"no flight {name}, the newest are: {recent}")
        return cls.load(path / "run.json")

    @classmethod
    def load(cls, file: Path) -> Self:
        """Read a run.json."""
        try:
            content = {**json.loads(file.read_text())}
        except (ValueError, TypeError) as error:
            raise LookupError(f"cannot read {file}: {error}") from error
        if isinstance(code := content.get("exit_code"), int):
            content["exit_code"] = shell_code(code)
        pid, started = content.pop("collector_pid", 0), content.pop("collector_started", "")
        collector = Process(pid, started) if pid and started else None
        try:
            return cls(path=file.parent, collector=collector, **content)
        except TypeError:
            raise LookupError(f"another version of tt-pilot made {file.parent}") from None

    def save(self) -> None:
        """Replace run.json in one step, so a reader never sees half of it."""
        content = {n: v for n, v in asdict(self).items() if n not in {"path", "collector"}}
        content["collector_pid"] = self.collector.pid if self.collector else 0
        content["collector_started"] = self.collector.started if self.collector else ""
        temporary = self.path / "run.json.tmp"
        temporary.write_text(json.dumps(content, indent=2) + "\n", newline="\n")
        temporary.replace(self.path / "run.json")

    def begin(self) -> None:
        """Count the time from now, when the turn on the card begins."""
        self.started_realtime_ns, self.started_ns = time.time_ns(), time.monotonic_ns()
        self.save()

    def finish(self, code: int | None) -> None:
        """Publish completion only after all streams have arrived."""
        self.ended_ns = time.monotonic_ns()
        self.exit_code = code
        with locked(self.path):
            if (self.path / "records").is_dir():
                from tt_pilot.collect import compact

                compact(self)
            self.save()
        from tt_pilot.history import finished

        finished(self)

    def accessed(self) -> None:
        """Renew retention on analysis, including cache hits. Leave external copies alone."""
        if self.path.parent == state() / "flights":
            os.utime(self.path)

    @property
    def project(self) -> str:
        """Display name of the repository shared by all its worktrees."""
        return project_of(self.directory, self.repository)

    def listing(self) -> dict[str, Any]:
        """The fields shared by the flight list and log."""
        return {
            "flight": int(self.path.name),
            "started": self.started_realtime_ns // 10**6,
            "project": self.project,
            "seconds": (
                (self.ended_ns if self.ended_ns is not None else time.monotonic_ns())
                - self.started_ns
            )
            / 1e9,
            "status": self.status,
            "slowest": self.headline,
            "note": self.note,
            "command": self.title,
            "directory": self.directory,
            "repository": self.repository,
        }

    @property
    def headline(self) -> str:
        """What to look at first."""
        if self.result or not self.moments:
            return self.result
        slowest = self.moments[0]
        if slowest.get("chip") is not None:

            def duration(key: str) -> str:
                value = slowest[key]
                if value is None:
                    return "unknown"
                return f"{value / NS_PER_MS:,.3f} ms" if value >= NS_PER_MS else f"{value:,} ns"

            return (
                f"chip {slowest['chip']} replay {slowest['replay']} to {slowest['next_replay']}: "
                f"{slowest['ms']:,.1f} ms at {slowest['at_s']:.2f} s, "
                f"execution {duration('execution_ns')}, submission gap {duration('wait_for_host_ns')}, "
                f"next queued {duration('next_queued_ns')}"
            )
        return f"{slowest['what']} {slowest['ms']:,.1f} ms at {slowest['at_s']:.2f} s"

    @property
    def title(self) -> str:
        """The command as the user typed it."""
        return shlex.join([self.kind, *self.command])

    @property
    def short_title(self) -> str:
        """The command for a list, where the folder of a script far away would hide the rest."""
        return shlex.join(
            [self.kind, *(f".../{Path(a).name}" if a.startswith("/") else a for a in self.command)]
        )

    @property
    def status(self) -> str:
        """Return how the recording ended, also when nobody wrote that down."""
        if self.ended_ns is not None:
            if self.exit_code and (self.path / "hang" / hang.REPORT).exists():
                return "hung"
            if self.exit_code in {128 + SIGINT, 128 + SIGTERM}:
                return "stopped"  # as a user ends a server
            return {0: "complete", None: "ended"}.get(self.exit_code, "failed")
        if not (self.collector and self.collector.runs()):
            return "collector died"
        return "waiting" if self.waiting else "running"

    @property
    def active(self) -> bool:
        """Whether the flight still waits for the card or runs, so that it may still change."""
        return self.status in {"waiting", "running"}

    def files(self, stream: str) -> list[Path]:
        """List a stream's Parquet files, oldest first."""
        return sorted(
            (self.path / stream).glob("*.parquet"), key=lambda f: (f.stat().st_mtime_ns, f.name)
        )

    def size(self) -> int:
        """Bytes on disk, without what can be computed again."""
        return sum(f.stat().st_size for f in self.path.glob("*/*") if f.is_file())


def history() -> tuple[list[Recording], int]:
    """Return newest flights first and count incompatible recordings."""
    found = []
    other = 0
    for path in reversed(flights()):
        try:
            found.append(Recording.load(path / "run.json"))
        except LookupError:
            other += 1
        except FileNotFoundError:
            continue
    return found, other
