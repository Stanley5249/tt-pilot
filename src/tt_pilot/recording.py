"""Recording folders: where a recording lives, and what it says about itself."""

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Self

from tt_pilot.client import alive

SECRET = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def recordings_root() -> Path:
    """Return the folder that holds all runs."""
    return Path(os.environ.get("TT_PILOT_RECORDINGS_DIR", "artifacts/recordings")).expanduser()


@dataclass
class Recording:
    """One recording on disk. Every field but ``path`` is in its run.json."""

    path: Path
    command: list[str] = field(default_factory=list)
    note: str = ""
    level: int = 1
    disk_mb: int = 0
    started_realtime_ns: int = field(default_factory=time.time_ns)
    started_ns: int = field(default_factory=time.monotonic_ns)
    ended_ns: int | None = None
    exit_code: int | None = None
    collector_pid: int = field(default_factory=os.getpid)
    collector_cpu_s: float = 0
    collector_peak_mb: int = 0
    environment: dict[str, str] = field(default_factory=dict)
    dropped: dict[str, int] = field(default_factory=dict)
    """Rows that the disk limit removed from each stream."""

    @classmethod
    def create(cls, command: list[str], *, name: str, note: str, level: int, disk_mb: int) -> Self:
        """Make an empty recording folder."""
        ending = f"-{name}" if name else ""
        while (path := recordings_root() / f"{time.strftime('%Y%m%d-%H%M%S')}{ending}").exists():
            time.sleep(0.1)  # another one began in this second
        recording = cls(path, command, note, level, disk_mb)
        recording.path.mkdir(parents=True)
        recording.environment = {
            key: value
            for key, value in sorted(os.environ.items())
            if key.startswith(("TT_", "TTNN_", "VLLM_")) and not any(word in key for word in SECRET)
        }
        recording.save()
        return recording

    @classmethod
    def find(cls, name: str = "latest") -> Self:
        """Resolve a path, a folder name, a unique part of one, or ``latest``."""
        if (direct := Path(name) / "run.json").is_file():
            return cls.load(direct)
        files = sorted(recordings_root().glob("*/run.json"))
        matches = files[-1:] if name == "latest" else [f for f in files if name in f.parent.name]
        if len(matches) != 1:
            recent = ", ".join(f.parent.name for f in (matches or files)[-8:]) or "none"
            raise LookupError(
                f"{name!r} matches {len(matches)} runs in {recordings_root()}; recent: {recent}"
            )
        return cls.load(matches[0])

    @classmethod
    def load(cls, file: Path) -> Self:
        """Read a run.json."""
        try:
            return cls(path=file.parent, **json.loads(file.read_text()))
        except TypeError:
            raise LookupError(f"another version of tt-pilot made {file.parent}") from None

    def save(self) -> None:
        """Replace run.json in one step, so a reader never sees half of it."""
        content = {name: value for name, value in asdict(self).items() if name != "path"}
        temporary = self.path / "run.json.tmp"
        temporary.write_text(json.dumps(content, indent=2) + "\n", newline="\n")
        temporary.replace(self.path / "run.json")

    @property
    def status(self) -> str:
        """Return how the recording ended, also when nobody wrote that down."""
        if self.ended_ns is not None:
            return (
                "complete"
                if self.exit_code == 0
                else "ended"
                if self.exit_code is None
                else "failed"
            )
        return "running" if alive(str(self.collector_pid)) else "collector died"

    def files(self, stream: str) -> list[Path]:
        """List a stream's Parquet files, oldest first."""
        return sorted(
            (self.path / stream).glob("*.parquet"), key=lambda f: (f.stat().st_mtime_ns, f.name)
        )

    def size(self) -> int:
        """Bytes on disk, without what can be computed again."""
        return sum(f.stat().st_size for f in self.path.glob("*/*") if f.is_file())
