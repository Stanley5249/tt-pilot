"""Copy what processes record into a recording folder, as they wrote it.

tt-metal's ``impl/flight_recorder/stream.hpp`` describes the files. Each one names its own columns, and a process never
changes a row or a finished file. So one finished file becomes one Parquet file with the same columns and the process
id, and collection needs no event decoder. The file's name holds the number of its first row, so a hole in the numbers is a
loss. Nothing is kept between two polls, so another collector can finish what a dead one began.
"""

import ctypes
import json
import mmap
import os
import resource
import shutil
import struct
import tempfile
import time
from pathlib import Path

import duckdb
import numpy as np
import numpy.typing as npt

from tt_pilot.client import say
from tt_pilot.recording import Recording

HEADER = struct.Struct("<8s4Q")
DATA_OFFSET = 4096
SAMPLE_NS = 1_000_000_000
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
    """Follow every process in a spool folder and write one recording."""

    def __init__(self, recording: Recording, spool: Path) -> None:
        """Collect from ``spool`` into ``recording``."""
        self.recording = recording
        self.spool = spool
        self.db = duckdb.connect(config={"threads": 1, "memory_limit": "64MB"})
        self._sampled = 0
        self._next: dict[
            tuple[str, str], int
        ] = {}  # the first row of each stream that is not copied yet
        self._begin: dict[
            tuple[str, str], int
        ] = {}  # the first row of each stream that this flight gets

    def poll(self, *, final: bool = False) -> None:
        """Copy finished files, and with ``final`` also what the last ones hold so far."""
        for path in sorted(self.spool.glob("*/[!.]*.[0-9]*")):
            self._copy_rows(path, final=final)
        for path in self.spool.glob("*/*.jsonl"):
            self._copy_lines(path)
        # A flight that ends between two samples needs one, too, because the views read the file.
        if (now := time.monotonic_ns()) - self._sampled >= SAMPLE_NS or final:
            self._sampled = now
            self._sample_memory(now)
            self._keep_limit()

    def finish(self, exit_code: int | None) -> None:
        """Copy the rest and complete run.json."""
        self.db.execute(
            "SET threads = 8"
        )  # nobody waits for a host core any more, but the user waits for this
        self.poll(final=True)
        usage = resource.getrusage(resource.RUSAGE_SELF)
        self.recording.collector_cpu_s = round(usage.ru_utime + usage.ru_stime, 2)
        self.recording.collector_peak_mb = usage.ru_maxrss // 1024
        self.recording.finish(exit_code)

    def hand_over(self, flight: Recording) -> None:
        """Move what is copied so far to the flight that it belongs to."""
        self.poll(final=True)
        self._begin = dict(self._next)
        for stream in self.recording.path.iterdir():
            if not stream.is_dir() or stream.is_symlink():
                continue
            target = flight.path / stream.name
            target.mkdir(exist_ok=True)
            for file in stream.iterdir():
                if file.suffix == ".parquet":
                    file.replace(target / file.name)
                elif file.name == f"{os.getpid()}.jsonl":  # our own samples
                    with (target / file.name).open("ab") as log:
                        log.write(file.read_bytes())
                    file.unlink()
                else:  # later flights need these names, too
                    shutil.copy(file, target)
        for name, rows in self.recording.dropped.items():
            flight.dropped[name] = flight.dropped.get(name, 0) + rows
        self.recording.dropped = {}
        flight.save()

    def _copy_rows(self, path: Path, *, final: bool) -> None:
        folder = self.recording.path / path.stem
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
        if done or final:
            self._next[stream] = first + len(rows)
            if len(rows) > skip:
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
        target = self.recording.path / path.stem / f"{path.parent.name}.jsonl"
        target.parent.mkdir(exist_ok=True)
        with path.open("rb") as source, target.open("ab") as copy:
            source.seek(copy.tell())
            data = source.read()
            copy.write(data[: data.rfind(b"\n") + 1])

    def _keep_limit(self) -> None:
        """Above the disk limit, remove the oldest op records. Host events follow only when no records are left to remove."""
        if not self.recording.disk_mb:
            return
        over = self.recording.size() - (self.recording.disk_mb << 20)
        for stream in LARGE:
            files = [f for f in self.recording.files(stream) if not f.stem.startswith("empty-")]
            for file in files[:-1]:  # the newest one may still grow
                if over <= 0:
                    break
                rows = self.db.execute(f"SELECT count(*) FROM '{file}'").fetchall()[0][0]
                self.recording.dropped[stream] = self.recording.dropped.get(stream, 0) + rows
                over -= file.stat().st_size
                file.unlink()
                self.recording.save()

    def _sample_memory(self, now: int) -> None:
        """Append one event per process: its resident memory, CPU time, and what the host has left."""
        free = next(
            int(line.split()[1]) * 1024
            for line in Path("/proc/meminfo").read_text().splitlines()
            if line.startswith("MemAvailable")
        )
        folder = self.recording.path / "events"
        if not folder.exists():
            return
        with (folder / f"{os.getpid()}.jsonl").open("a", newline="\n") as log:
            for pid in (*(int(process.name) for process in self.spool.glob("[0-9]*")), os.getpid()):
                try:
                    stat = Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2].split()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                cpu_ns = (int(stat[11]) + int(stat[12])) * 1_000_000_000 // os.sysconf("SC_CLK_TCK")
                values = [pid, int(stat[21]) * mmap.PAGESIZE, cpu_ns, free]
                log.write(json.dumps({"name": "process", "start_ns": now, "args": values}) + "\n")


# first minus the preceding row count changes at every gap. Empty files anchor
# the start of a stream even when its first data file has been evicted.
_RUNS = """
WITH files AS (
 SELECT file_name, num_rows, replace(parse_filename(file_name,true),'empty-','') AS stem,
   split_part(stem,'-',1) AS pid, split_part(stem,'-',2)::BIGINT AS first
 FROM parquet_file_metadata(?)
), parts AS (
 SELECT *, first - sum(num_rows) OVER (PARTITION BY pid ORDER BY first,num_rows
    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) + num_rows AS gap
 FROM files)
SELECT list(file_name ORDER BY num_rows = 0, first), sum(num_rows)
FROM parts GROUP BY pid, gap
"""


def compact(flight: Recording) -> None:
    """Publish one replacement directory per small stream, leaving raw core records alone."""
    try:
        with duckdb.connect(config={"threads": 2}) as db:
            _merge_streams(db, flight)
    except (duckdb.Error, OSError) as error:
        say(f"stream compaction failed, keeping the original files: {error}")


def _merge_streams(db: duckdb.DuckDBPyConnection, flight: Recording) -> None:
    for stream in ("telemetry", "clocks", "events", "readings", "captures", "replays"):
        if stream == "events" and flight.dropped.get(stream):
            continue
        folder = flight.path / stream
        files = list(folder.glob("*.parquet"))
        if len(files) <= 1:
            continue
        with tempfile.TemporaryDirectory(dir=flight.path) as temp:
            target = Path(temp) / stream
            target.mkdir()
            for file in folder.iterdir():
                if file.suffix != ".parquet":
                    (target / file.name).hardlink_to(file)
            for paths, count in db.execute(_RUNS, [[str(p) for p in files]]).fetchall():
                first = Path(paths[0])
                out = target / first.name
                if not count or len(paths) == 1:
                    out.hardlink_to(first)
                else:
                    db.execute(
                        "COPY (FROM read_parquet(?)) TO ? (FORMAT parquet, COMPRESSION zstd, PARQUET_VERSION V2, ROW_GROUP_SIZE 65536)",
                        [paths, str(out)],
                    )
            if flight.disk_mb and sum(p.stat().st_size for p in target.glob("*.parquet")) > sum(
                p.stat().st_size for p in files
            ):
                continue
            # Linux RENAME_EXCHANGE keeps the old or new set intact even on a crash.
            libc = ctypes.CDLL(None, use_errno=True)
            # Both paths are absolute, so the directory descriptors are ignored.
            exchange = 2
            if libc.renameat2(
                -1, os.fsencode(target.absolute()), -1, os.fsencode(folder.absolute()), exchange
            ):
                raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
