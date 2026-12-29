"""Know a process by more than its number, which the kernel gives to another program after the process ended.

A process is its number, the boot, and the tick at which it started. Whoever saves a process for later saves all of
these. The worker imports this module, so it stays on the standard library.
"""

import errno
import os
import signal
import time
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Self

# The Python of a workload may be built for kernels that had no pidfd.
PIDFD = hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
SLACK_NS = 1_000_000_000  # file times come from a coarser clock than the start of a process


def shell_code(code: int) -> int:
    """Translate a subprocess return code to the exit status reported by a shell."""
    return code if code >= 0 else 128 - code


@cache
def boot() -> str:
    """Return an ID of the time since this machine started. Numbers of processes and their ticks begin again after it."""
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def stat(pid: int) -> list[str]:
    """Return the fields of /proc/PID/stat from the state on, or nothing when the process is gone."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except OSError:
        return []


def program(pid: int) -> str:
    """Return what a process calls itself, or else the script or module that it runs, without folders and arguments."""
    try:
        words = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return ""
    if Path(words[0]).name.startswith("python"):
        rest = iter(words[1:])
        for word in rest:
            if word in {"-W", "-X"}:  # the next word is theirs
                next(rest, "")
            elif word == "-m":
                return next(rest, "")
            elif word == "-c":
                break
            elif word and not word.startswith("-"):
                return Path(word).name
    return Path(words[0]).name.strip()


def age_ns(fields: list[str]) -> int:
    """Return for how long the process with these fields of `stat` has existed."""
    began = int(fields[19]) * 1_000_000_000 // os.sysconf("SC_CLK_TCK")
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) - began


@dataclass(frozen=True)
class Process:
    """One process, even after it ended and its number went to another one."""

    pid: int
    started: str
    """The boot and the tick of its start. Empty when nobody saved them, and then no running process matches."""

    @classmethod
    def find(cls, pid: int) -> Self | None:
        """Return the process that has this number now."""
        fields = stat(pid) if pid > 0 else []
        return cls._of(pid, fields) if fields else None

    @classmethod
    def _of(cls, pid: int, fields: list[str]) -> Self:
        return cls(pid, f"{boot()}:{fields[19]}")

    @classmethod
    def current(cls) -> Self:
        """Return this process."""
        if not (found := cls.find(os.getpid())):
            raise OSError("cannot read /proc/self/stat")
        return found

    @classmethod
    def that_wrote(cls, pid: int, file: Path) -> Self:
        """Identify the writer of a file by its number alone, as TT-Metal saves it.

        The writer ran when it wrote the file. A process that started later only got its number.
        """
        written = file.stat().st_mtime_ns
        fields = stat(pid) if pid > 0 else []
        if fields and time.time_ns() - age_ns(fields) <= written + SLACK_NS:
            return cls._of(pid, fields)
        return cls(pid, "")

    def runs(self) -> bool:
        """Whether it still runs. One that ended stays a zombie while its parent, maybe us, ignores it."""
        fields = stat(self.pid) if self.started else []
        if not fields or Process._of(self.pid, fields) != self:
            return False
        if fields[0] != "Z":
            return True
        try:
            # The first thread can end before the others, which still hold the card.
            return len(list(Path(f"/proc/{self.pid}/task").iterdir())) > 1
        except OSError:
            return False

    def signal(self, number: signal.Signals) -> bool:
        """Send a signal to this process and never to a later one with its number. Return whether it still ran."""
        try:
            # From here on, the descriptor means one process. If that is not ours, ours has ended.
            fd = os.pidfd_open(self.pid) if PIDFD else None
        except ProcessLookupError:
            return False
        except OSError as error:
            if error.errno == errno.EINVAL:  # the number belongs to a thread now
                return False
            if error.errno != errno.ENOSYS:
                raise
            fd = None
        try:
            if not self.runs():
                return False
            if fd is None:
                os.kill(self.pid, number)
            else:
                signal.pidfd_send_signal(fd, number)
        except ProcessLookupError:
            return False
        finally:
            if fd is not None:
                os.close(fd)
        return True
