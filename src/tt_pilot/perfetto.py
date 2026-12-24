"""Turn a flight into a trace for Perfetto, and say how Perfetto shall open it."""

import hashlib
import json
import re
import struct
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote

import duckdb

from tt_pilot.evidence import SQL as EVIDENCE
from tt_pilot.evidence import open_evidence
from tt_pilot.recording import Recording

UI = "https://ui.perfetto.dev"
MOST = 4_000_000  # ops on cores. Perfetto needs half a minute and 4 GB for them
CHUNK = 2**24
SQL = Path(__file__).parent / "sql" / "perfetto"
EXPORTING = threading.Lock()  # an export may take 5 GB


@dataclass(frozen=True)
class Exported:
    """What the trace of a part holds."""

    tables: dict[str, str]
    """The queries that open as tabs, and their titles. Perfetto shows the last one."""
    view: tuple[int, int]
    """What the page shows first, in nanoseconds of the flight."""
    slowest: tuple[int, str] | None
    """When the slowest moment in the part starts, and its track."""
    left_out: int
    """How many ops on cores an overview leaves out."""


def trace(
    recording: Recording, from_s: float | None, to_s: float | None, home: str
) -> tuple[Path, Exported]:
    """Return the trace of a part, and make it if nobody asked for it before.

    home: the address of our own page in the browser, to which an overview links.
    """
    parts = [
        from_s,
        to_s,
        home,
        MOST,
        recording.ended_ns,
        EVIDENCE,
        *map(Path.read_text, SQL.glob("*.sql")),
    ]
    name = hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:12]
    file = recording.path / f"trace-{name}.pftrace.gz"
    about = file.with_suffix("").with_suffix(".about")
    with EXPORTING:
        if recording.ended_ns is None or not about.exists():
            db = open_evidence(recording)
            link = f"{home}/{recording.path.name}"
            exported = export(db, file, from_s=from_s, to_s=to_s, link=link)
            db.close()
            about.write_text(json.dumps(asdict(exported)), newline="\n")
    return file, Exported(**json.loads(about.read_text()))


def export(
    db: duckdb.DuckDBPyConnection,
    file: Path,
    *,
    from_s: float | None = None,
    to_s: float | None = None,
    link: str = "",
) -> Exported:
    """Write the part between two times, in seconds of the flight, as a compressed trace.

    A part with more than ``MOST`` ops on cores becomes an overview, whose steps link to their own parts.
    link: the page of the flight. Without it, the file fills Perfetto when somebody opens it on its own.
    """
    [(zero, last)] = (
        db.execute("""SELECT any_value(started_ns), max(coalesce(end_ns, start_ns)) FROM
        (SELECT start_ns, end_ns FROM timeline UNION ALL SELECT start_ns, end_ns FROM counters), run""").fetchall()
    )
    if last is None:
        raise LookupError("the flight has no events")
    start = zero + round((from_s or 0) * 1e9)
    end = last if to_s is None else zero + round(to_s * 1e9)
    [(ops, scopes)] = db.execute(
        "SELECT coalesce(sum(cores), 0)::BIGINT, count(scope) FROM ops WHERE end_ns >= $1 AND start_ns <= $2",
        [start, end],
    ).fetchall()
    slowest = db.execute(
        "SELECT start_ns, end_ns, track FROM moments WHERE start_ns >= $1 AND end_ns <= $2 LIMIT 1",
        [start, end],
    ).fetchone()
    view = start - zero, end - zero
    if slowest and from_s is None and to_s is None:
        # The whole flight opens at its slowest moment, with half its length on each side.
        margin = (slowest[1] - slowest[0]) // 2
        view = slowest[0] - margin - zero, slowest[1] + margin - zero
    [(requests,)] = db.execute(
        "SELECT count(*) FROM request_waits WHERE coalesce(end_ns, start_ns) >= $1 AND start_ns <= $2",
        [start, end],
    ).fetchall()
    [(replays,)] = db.execute(
        "SELECT count(*) FROM replays WHERE end_ns >= $1 AND start_ns <= $2", [start, end]
    ).fetchall()
    overview = ops > MOST
    # The rows have an order of their own. Without the limit, DuckDB takes most of the memory for a long server.
    db.execute("SET preserve_insertion_order = false; SET memory_limit = '5GB'")
    plain = file.with_suffix("")
    try:
        db.execute(
            f"CREATE OR REPLACE TEMP TABLE drawn AS FROM perfetto({start}, {end}, overview := {overview}, link := '{link.replace(chr(39), '')}')"
        )
        db.execute(f"COPY (FROM packets('drawn')) TO '{plain}' (FORMAT blob)")
        compress(plain, file)
    finally:
        plain.unlink(missing_ok=True)
    tables = {"host": "Host"}
    if ops:
        tables["cores_overview" if overview else "cores"] = "Tensix cores"
    if scopes:
        tables["layers"] = "Layers"
    if ops and not overview:
        tables["ops"] = "Ops"
    if replays:
        tables["replays"] = "Replays"
    if requests:
        tables |= {
            "engine_steps": "Engine steps",
            "waits": "Waits",
            "tokens": "Longest waits",
            "requests": "Requests",
        }
    return Exported(
        tables, view, (slowest[0] - zero, slowest[2]) if slowest else None, ops if overview else 0
    )


def compress(plain: Path, file: Path) -> None:
    """Write a gzip file on all processors, because DuckDB takes one and most of the time of an export."""
    size = plain.stat().st_size

    def part(at: int) -> bytes:
        with plain.open("rb") as source:
            source.seek(at)
            data = source.read(CHUNK)
        # Every part but the last ends at a whole byte and leaves the stream open, so together they are one stream.
        stream = zlib.compressobj(9, wbits=-zlib.MAX_WBITS)
        last = at + CHUNK >= size
        return stream.compress(data) + stream.flush(zlib.Z_FINISH if last else zlib.Z_SYNC_FLUSH)

    with file.open("wb") as out, ThreadPoolExecutor() as pool, plain.open("rb") as source:
        out.write(b"\x1f\x8b\x08\0\0\0\0\0\0\xff")  # gzip, deflate, no name or time
        for packed in pool.map(part, range(0, size, CHUNK)):
            out.write(packed)
        crc = 0
        while data := source.read(CHUNK):
            crc = zlib.crc32(data, crc)
        out.write(struct.pack("<II", crc, size % 2**32))


def address(exported: Exported) -> str:
    """Return the page of Perfetto with the commands that open the tables and all groups but the cores."""
    commands = [
        {
            "id": "dev.perfetto.RunQueryAndShowTab",
            "args": [(SQL / f"{name}.sql").read_text(encoding="utf-8"), title],
        }
        for name, title in exported.tables.items()
    ]
    commands.append(
        {
            "id": "dev.perfetto.ExpandTracksByRegex",
            "args": [r"^(flight|(engine|host process|chip) \d+)$"],
        }
    )
    options = f"visStart={max(0, exported.view[0])}&visEnd={exported.view[1]}&hideSidebar=true&hideStatusbar=true"
    if exported.slowest:
        # Perfetto selects the first slice that starts at this time, so its arrows show.
        at_ns, track = exported.slowest
        options += f"&ts={at_ns}"
        if track != "replays":
            pin = {"id": "dev.perfetto.PinTracksByRegex", "args": [f"^{re.escape(track)}"]}
            commands.append(pin)
    return f"{UI}/#!/?startupCommands={quote(json.dumps(commands), safe='')}&{options}"
