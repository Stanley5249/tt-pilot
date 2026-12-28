"""Copy what processes record into the folder of a flight, as they wrote it.

tt-metal's ``impl/flight_recorder/stream.hpp`` describes the files. Each one names its own columns, and a process never
changes a row or a finished file. So one finished file becomes one Parquet file with the same columns and the process
id, and collection needs no event decoder. The file's name holds the number of its first row, so a hole in the numbers is a
loss.
"""

import json
import mmap
import os
import resource
import shutil
import struct
import tempfile
import threading
import time
from pathlib import Path
from typing import Self

import duckdb
import numpy as np
import numpy.typing as npt

from tt_pilot import hang
from tt_pilot.card import say
from tt_pilot.cores import leave_step_core
from tt_pilot.flight import Flight
from tt_pilot.process import Process, program, stat
from tt_pilot.warm import recorder

HEADER = struct.Struct("<8s4Q")
DATA_OFFSET = 4096
# Seconds without progress after which a program counts as hung.
HANG_SECONDS = 30
SAMPLE_NS = 1_000_000_000
POLL_SECONDS = 0.25
READ_SECONDS = 0.5  # the recorder reads the chips every 50 ms, and chip 1 through Ethernet
LARGE = ("records", "events")  # what the disk limit may remove, the first one first


def read_stream(path: Path) -> tuple[npt.NDArray[np.void], int, bool]:
    """Return the rows of a stream file, the number of the first one, and whether the writer is done with it."""
    with path.open("rb") as file:
        data = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)
    # The writer publishes count before done. Never unlink a file using a count from before it closed.
    done = struct.unpack_from("<Q", data, HEADER.size - 8)[0]
    magic, row_bytes, first, count, _ = HEADER.unpack_from(data)
    if magic != b"TTSTREAM":
        raise ValueError(f"{path} is not a flight recorder stream")
    fields = []
    for column in data[HEADER.size : DATA_OFFSET].split(b"\0", 1)[0].decode().split():
        name, _, size = column.partition(":")
        repeat, _, width = size.rpartition("*")
        fields.append((name, f"<u{width}", (int(repeat or 1),)))
    dtype = np.dtype(fields)
    if dtype.itemsize != row_bytes:
        raise ValueError(f"{path} names {dtype.itemsize} of its {row_bytes} bytes a row")
    return np.frombuffer(data, dtype, count, DATA_OFFSET), first, bool(done)


class Collector:
    """Copy into a flight what the processes of its command record, from a thread, while the block runs."""

    def __init__(self, flight: Flight) -> None:
        """Collect for ``flight``, or do nothing when it records nothing."""
        self.flight = flight
        self.spools: list[Path] = []
        self._begin: dict[tuple[str, str], int] = {}  # the first row of a stream that is ours
        self._sampled = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="collector")
        self._error: Exception | None = None
        self._own: Path | None = None  # the spool that we made, and not the one of the warm worker
        self.db = duckdb.connect(config={"threads": 1, "memory_limit": "64MB"})

    def __enter__(self) -> Self:
        """Start to collect."""
        if self.flight.records:
            self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        """Copy the rest. The flight must be complete when its turn ends."""
        if not self.flight.records:
            return
        self._stop.set()
        self._thread.join()
        usage = resource.getrusage(resource.RUSAGE_SELF)
        self.flight.collector_cpu_s = round(usage.ru_utime + usage.ru_stime, 2)
        self.flight.collector_peak_mb = usage.ru_maxrss // 1024
        if self._error:
            say(f"the recording is incomplete: {self._error}")
        if self._error and self._own:
            say(f"the rest stays in {self._own}, and the next question about the flight copies it")
        elif not self._own or _remove(self._own):  # else the link says whose files they are
            (self.flight.path / "spool").unlink(missing_ok=True)

    def environment(self) -> dict[str, str]:
        """Return what makes a new process record for this flight."""
        if not self.flight.records:
            return {}
        self._own = Path(tempfile.mkdtemp(prefix=f"tt-pilot-{self.flight.number}-", dir="/dev/shm"))
        self.follow(self._own)
        # A server's first long program may be slower than any benchmark's.
        limit = hang.environment(self.flight.path / "hang", HANG_SECONDS)
        return recorder(self._own, self.flight.record) | limit

    def follow(self, spool: Path, *, fresh: bool = True) -> None:
        """Collect from ``spool`` too. What a process recorded there for earlier flights is not ours."""
        if not self.flight.records or spool in self.spools:
            return
        for path in [] if fresh else sorted(spool.glob("*/[!.]*.[0-9]*")):
            rows, first, done = read_stream(path)
            self._begin[path.parent.name, path.stem] = first + len(rows)
            if done:
                path.unlink()
        link = self.flight.path / "spool"  # where another process can add events, see docs/usage.md
        link.unlink(missing_ok=True)
        link.symlink_to(spool)
        self.spools.append(spool)

    def _run(self) -> None:
        leave_step_core()  # before DuckDB starts its threads
        while not self._stop.wait(POLL_SECONDS):
            self._try()
        time.sleep(READ_SECONDS)
        self.db.execute("SET threads = 8")  # nobody measures any more, but the user waits
        self._try(final=True)
        self.db.close()

    def _try(self, *, final: bool = False) -> None:
        """Copy what is there. After an error, such as a full disk, the next time starts with the same rows."""
        try:
            self.poll(final=final)
            self._error = None
        except Exception as error:  # noqa: BLE001, the command goes on without its recording
            self._error = error

    def poll(self, *, final: bool = False) -> None:
        """Copy finished files, and with ``final`` also what the last ones hold so far."""
        for spool in tuple(self.spools):
            for path in sorted(spool.glob("*/[!.]*.[0-9]*")):
                self._copy_rows(path, final=final)
            for path in spool.glob("*/*.jsonl"):
                self._copy_lines(path)
        # A flight that ends between two samples needs one, too, because the views read the file.
        if (now := time.monotonic_ns()) - self._sampled >= SAMPLE_NS or final:
            self._sampled = now
            self._sample_memory(now)
            self._keep_limit()

    def _copy_rows(self, path: Path, *, final: bool) -> None:
        folder = self.flight.path / path.stem
        pid = int(path.parent.name)
        try:
            rows, first, done = read_stream(path)
        except FileNotFoundError:
            return  # The writer needed the space. The next file's number shows the loss.
        stream = (path.parent.name, path.stem)
        begin = self._begin.get(stream, 0)
        # DuckDB takes the rows of the first file for those of every file, so this name comes last. With an empty file
        # first, a query of one second loads the op records of the whole flight.
        empty = folder / f"empty-{pid}-{begin:012}.parquet"
        if not empty.exists():  # it tells a reader the columns and the first row to expect
            folder.mkdir(exist_ok=True)
            self._write(empty, pid, rows[:0])
        skip = max(0, begin - first)
        if (done or final) and len(rows) > skip:
            self._write(folder / f"{pid}-{first + skip:012}.parquet", pid, rows[skip:])
        if done:
            path.unlink(missing_ok=True)

    def _write(self, file: Path, pid: int, rows: npt.NDArray[np.void]) -> None:
        columns = {
            name if rows[name].shape[1] == 1 else f"{name}{i}": rows[name][:, i]
            for name in rows.dtype.names or ()
            for i in range(rows[name].shape[1])
        }
        self.db.register("stream", columns)
        temporary = file.with_suffix(".tmp")
        self.db.execute(f"""
COPY (SELECT {pid}::UINTEGER AS pid, * FROM stream) TO '{temporary}'
(FORMAT parquet, COMPRESSION zstd, PARQUET_VERSION V2, ROW_GROUP_SIZE 65536)""")
        self.db.unregister("stream")
        temporary.replace(file)

    def _copy_lines(self, path: Path) -> None:
        target = self.flight.path / path.stem / f"{path.parent.name}.jsonl"
        target.parent.mkdir(exist_ok=True)
        with path.open("rb") as source, target.open("ab") as copy:
            source.seek(copy.tell())
            data = source.read()
            copy.write(data[: data.rfind(b"\n") + 1])

    def _keep_limit(self) -> None:
        """Above the disk limit, remove the oldest op records. Host events follow only when no records are left to remove."""
        if not self.flight.disk_mb:
            return
        over = self.flight.size() - (self.flight.disk_mb << 20)
        for stream in LARGE:
            files = [f for f in self.flight.files(stream) if not f.stem.startswith("empty-")]
            for file in files[:-1]:  # the newest one may still grow
                if over <= 0:
                    break
                rows = self.db.execute(f"SELECT count(*) FROM '{file}'").fetchall()[0][0]
                self.flight.dropped[stream] = self.flight.dropped.get(stream, 0) + rows
                over -= file.stat().st_size
                file.unlink()
                self.flight.save()

    def _sample_memory(self, now: int) -> None:
        """Append one event per process: its resident memory, CPU time, and what the host has left."""
        free = next(
            int(line.split()[1]) * 1024
            for line in Path("/proc/meminfo").read_text().splitlines()
            if line.startswith("MemAvailable")
        )
        folder = self.flight.path / "events"
        if not folder.exists():
            return
        with (folder / f"{os.getpid()}.jsonl").open("a", newline="\n") as log:
            for pid, warm in (
                *((int(p.name), s != self._own) for s in self.spools for p in s.glob("[0-9]*")),
                (os.getpid(), False),
            ):
                if not (fields := stat(pid)):
                    continue
                cpu_ns = (
                    (int(fields[11]) + int(fields[12])) * 1_000_000_000 // os.sysconf("SC_CLK_TCK")
                )
                values = [pid, int(fields[21]) * mmap.PAGESIZE, cpu_ns, free]
                text = "warm worker" if warm else program(pid)
                line = {"name": "process", "start_ns": now, "args": values, "text": text}
                log.write(json.dumps(line) + "\n")


def recover(flight: Flight) -> None:
    """Collect what is still there of a flight whose tt-pilot was killed, or could not copy all of it."""
    if (
        flight.records
        and not flight.active
        and flight.spool
        and (flight.state == "lost" or not _writer(flight.spool))
    ):
        collector = Collector(flight)
        collector.follow(flight.spool)
        collector.poll(final=True)
        collector.db.close()
        _remove(collector.spools[0])


def _remove(spool: Path) -> bool:
    """Delete the files of a command that ended, unless a process that it left behind still writes them."""
    if writer := _writer(spool):
        say(f"process {writer} still records into {spool}, so its files stay")
        return False
    shutil.rmtree(spool)
    return True


def _writer(spool: Path) -> int | None:
    """Return a process that still writes there."""
    for folder in spool.glob("[0-9]*"):
        definitions = folder / "definitions.jsonl"
        file = definitions if definitions.exists() else folder
        if Process.that_wrote(int(folder.name), file).runs():
            return int(folder.name)
    return None
