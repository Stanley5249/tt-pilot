"""Write flight recorder files as tt-metal does, without a device."""

import json
import pwd
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from duckdb import DuckDBPyConnection as Connection

from tt_pilot import card
from tt_pilot.collect import DATA_OFFSET, HEADER, Collector
from tt_pilot.database import open_flights
from tt_pilot.flight import FLIGHT, TURN, Flight

PID = 4242
CHIP = "opening:1 chip:1"
EVENT = "start_ns:8 end_ns:8 args:4*8 thread:4 name:4 text:4 reserved:4"
COLUMNS = {
    "records": f"index:4 stretch:4 replay:4 {CHIP} x:1 y:1 program:4 start_hi:4 start_lo:4 "
    "cycles:2 flags:2 fpu:2 sfpu:2 unpacker:2 packer:2 noc_read:2 noc_write:2 brisc:3*2 ncrisc:3*2 mark:10*2",
    "replays": f"begin:8 end:8 replay:4 records:4 {CHIP}",
    "clocks": f"before_ns:8 after_ns:8 cycles:8 {CHIP}",
    "telemetry": "time_ns:8 composed:8 read:8 overwritten:8 invalid:8 read_ns:8 busy_cycles:8 opening:4 chip:4",
    "events": EVENT,
    "captures": EVENT,
    "readings": "before_ns:8 after_ns:8 source:4 first:4 opening:4 chip:4 word:8*4",
}


@dataclass(frozen=True)
class Op:
    """One op on one chip. One cycle is one nanosecond, and cycle 0 is host time 0."""

    program: int
    start: int
    cycles: int
    cores: int = 2
    replay: int = 1
    chip: int = 0
    segment: int = 0
    compute: bool = True
    fpu: int = 0
    sfpu: int = 0
    unpacker: int = 0
    packer: int = 0
    brisc: Sequence[int] = (0, 0, 0)
    ncrisc: Sequence[int] = (0, 0, 0)
    marks: Sequence[int] = (0,) * 10


@dataclass
class Process:
    """The files of one recorded process, which a test writes row by row."""

    path: Path
    capacity: int = 1024
    """Rows that fit in one file."""
    written: dict[str, int] = field(default_factory=dict)
    names: dict[str, int] = field(default_factory=dict)
    indexes: Counter[tuple[int, int]] = field(default_factory=Counter)
    """Records that each core of each chip wrote."""

    def row(self, stream: str, /, **values: object) -> None:
        """Append one row, and finish the file when this one fills it."""
        kinds = [
            (name, f"<u{size.rpartition('*')[2]}", (int(size.rpartition("*")[0] or 1),))
            for name, size in (column.split(":") for column in COLUMNS[stream].split())
        ]
        row = np.zeros(1, kinds)
        for name, value in values.items():
            row[name] = value
        number = self.written.get(stream, 0)
        self.written[stream] = number + 1
        first = number - number % self.capacity
        count = number + 1 - first
        self.path.mkdir(exist_ok=True)
        path = self.path / f"{stream}.{first // self.capacity:06}"
        old = path.read_bytes()[DATA_OFFSET:] if count > 1 else b""
        header = HEADER.pack(b"TTSTREAM", row.itemsize, first, count, count == self.capacity)
        path.write_bytes(
            (header + COLUMNS[stream].encode()).ljust(DATA_OFFSET, b"\0") + old + row.tobytes()
        )

    def define(self, **line: object) -> None:
        self.path.mkdir(exist_ok=True)
        with (self.path / "definitions.jsonl").open("a") as file:
            file.write(json.dumps(line) + "\n")

    def string(self, text: str) -> int:
        """Return the number of a text, as the recorder does."""
        if text not in self.names:
            self.names[text] = len(self.names)
            self.define(kind="string", id=self.names[text], text=text)
        return self.names[text]

    def event(  # noqa: PLR0913 - a test names only what matters to it
        self,
        name: str,
        start: int,
        end: int = 0,
        args: Sequence[int] = (),
        text: str = "",
        *,
        stream: str = "events",
    ) -> None:
        self.row(
            stream, start_ns=start, end_ns=end or start, args=[*args, 0, 0, 0, 0][:4], thread=1,
            name=self.string(name), text=self.string(text),
        )  # fmt: skip

    def open_chip(self, chip: int = 0, slow_from: int = 100_000_000, slow: float = 1) -> None:
        """Open a chip. From ``slow_from`` on, each cycle takes ``slow`` ns instead of one."""
        self.define(kind="chip", time_ns=0, opening=0, chip=chip, cores=64, aiclk_mhz=1000)
        for cycles in sorted({1_000, slow_from // 2, slow_from, 100_000_000}):
            ns = cycles + round((slow - 1) * max(0, cycles - slow_from))
            self.row("clocks", before_ns=ns - 1, after_ns=ns + 1, cycles=cycles, chip=chip)

    def capture(
        self, program: int, name: str, trace: int | None = 0, at: int = 0, cores: int = 1
    ) -> None:
        """Define a program, and say that the host captured it in a trace or sent it on its own."""
        self.define(
            kind="op", program=program, name=name, cores=cores, inputs="in", outputs=f"out {program}", attributes="",
            kernels=[["a/reader.cpp", "DM"], ["a/compute.cpp", "HiFi2"]],
        )  # fmt: skip
        start = at or program
        self.event(
            "op",
            start,
            start + 1,
            (program, program, 0 if trace is None else trace + 1, 0),
            stream="captures",
        )

    def ops(self, ops: Sequence[Op]) -> None:
        """Write what each core recorded, one row per core and op."""
        for op in ops:
            t = max(op.cycles.bit_length() - 16, 0)
            for core in range(op.cores):
                index = self.indexes[op.chip, core]
                self.indexes[op.chip, core] += 1
                self.row(
                    "records", index=index, replay=op.replay, chip=op.chip, stretch=op.segment, x=core, program=op.program,
                    start_hi=op.start >> 32, start_lo=op.start & 0xFFFFFFFF, cycles=op.cycles >> t,
                    flags=(0x1F if op.compute else 0x3) | t << 5, fpu=op.fpu >> t, sfpu=op.sfpu >> t,
                    unpacker=op.unpacker >> t, packer=op.packer >> t, brisc=[v >> t for v in op.brisc],
                    ncrisc=[v >> t for v in op.ncrisc], mark=[v >> t for v in op.marks],
                )  # fmt: skip

    def replay(
        self,
        ops: Sequence[Op],
        *,
        records: int | None = None,
        read: bool = True,
        sent: bool = True,
        trace: int = 0,
    ) -> None:
        """Replay a trace that ran ``ops``."""
        first = ops[0]
        begin = min(op.start for op in ops)
        if sent:
            self.event("trace.submit", begin - 499, args=(first.replay,))
            self.event("trace.replay", begin - 500, begin - 498, (trace,))
        if read:
            self.ops(ops)
        self.row(
            "replays", begin=begin, end=max(op.start + op.cycles for op in ops), replay=first.replay, chip=first.chip,
            records=sum(op.cores for op in ops) if records is None else records,
        )  # fmt: skip

    def source(self, number: int, kind: str, words: Sequence[str], period: int, **at: int) -> None:
        """Say that the host reads a block of registers of chip 0 every ``period`` ns."""
        if number == 0:
            self.define(kind="reading", opening=0, chip=0, group=kind, period_ns=period)
        self.define(
            kind="source", id=number, opening=0, chip=0, group=kind, x=0, y=0, address=0, words=list(words), **at
        )  # fmt: skip

    def read_block(self, number: int, at: int, values: Sequence[int], took: int = 100) -> None:
        """Read a block of registers once, as the recorder writes it: eight words a row."""
        for first in range(0, len(values), 8):
            part = [*values[first : first + 8], *[0] * 8][:8]
            self.row("readings", before_ns=at, after_ns=at + took, source=number, first=first, word=part)  # fmt: skip


def account(folder: Path) -> Callable[[int], pwd.struct_passwd]:
    """Return a user database whose accounts live in a folder."""
    return lambda uid: pwd.struct_passwd(("me", "x", uid, uid, "", str(folder), ""))


@pytest.fixture(autouse=True)
def own_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests away from the flights, the queue and the worker of this machine."""
    monkeypatch.setattr(pwd, "getpwuid", account(tmp_path))
    monkeypatch.setattr(card, "DRIVER", tmp_path / "cards")
    monkeypatch.setattr("tt_pilot.collect.READ_SECONDS", 0)
    for name in (
        FLIGHT,
        TURN,
        "TT_PILOT_REPORT",
        "CLAUDECODE",
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def child_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the card and the queue of this machine from child processes too. They would wait for whoever uses it."""
    folder = tmp_path / "site"
    folder.mkdir()
    code = "import pwd\nfrom pathlib import Path\nfrom tt_pilot import card\n"
    code += (
        f"pwd.getpwuid = lambda u: pwd.struct_passwd(('', '', u, u, '', {str(tmp_path)!r}, ''))\n"
    )
    code += f"card.DRIVER = Path({str(tmp_path / 'cards')!r})\n"
    (folder / "sitecustomize.py").write_text(code)
    monkeypatch.setenv("PYTHONPATH", str(folder))


@pytest.fixture
def process(tmp_path: Path) -> Process:
    return empty_process(tmp_path)


def empty_process(tmp_path: Path, folder: Path | None = None) -> Process:
    """Return a process that has written one empty file of each stream."""
    process = Process(folder or tmp_path / "spool" / str(PID))
    process.path.mkdir(parents=True)
    process.string("")
    for stream in COLUMNS:
        process.row(stream)
        path = process.path / f"{stream}.000000"
        data = path.read_bytes()[:DATA_OFFSET]
        path.write_bytes(
            HEADER.pack(b"TTSTREAM", HEADER.unpack_from(data)[1], 0, 0, 0) + data[HEADER.size :]
        )
        process.written[stream] = 0
    return process


def new_flight(disk_mb: int = 0) -> Flight:
    """Begin a flight at host time 0, as the rows of a test do."""
    flight = Flight.create(["test"], record="waits", disk_mb=disk_mb)
    flight.started_ns = 0
    flight.save()
    return flight


# Host memory samples must use the synthetic clock, even after weeks of uptime.
@patch("time.monotonic_ns", new=lambda: 2_000_000_000)
def collect(process: Process) -> Flight:
    """Turn what a process wrote into a finished flight."""
    flight = new_flight()
    with Collector(flight) as collector:
        collector.follow(process.path.parent)
    flight.finish(0)
    return flight


def workload(process: Process, *steps: Sequence[Op]) -> None:
    """Record a trace whose replays ran ``steps``."""
    process.open_chip()
    for program in sorted({op.program for step in steps for op in step}):
        process.capture(program, f"Op{program}DeviceOperation")
    for step in steps:
        process.replay(step)


def ask(process: Process, query: str) -> list[tuple[object, ...]]:
    """Finish the recording and answer one query."""
    db = open_flights([collect(process)])
    try:
        return rows(db, query)
    finally:
        db.close()


def rows(db: Connection, query: str) -> list[tuple[object, ...]]:
    return db.execute(query).fetchall()
