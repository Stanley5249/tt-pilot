"""Turn a flight into a trace for Perfetto, and say how Perfetto shall open it."""

import hashlib
import json
import os
import re
import tempfile
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote

import duckdb

from tt_pilot.database import SQL as TABLES
from tt_pilot.database import open_locked
from tt_pilot.flight import Flight, locked

MOST = 4_000_000  # ops on cores. Perfetto needs half a minute and 4 GB for them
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
    flight: Flight, from_s: float | None, to_s: float | None, home: str
) -> tuple[Path, Exported]:
    """Return the trace of a part, and make it if nobody asked for it before.

    home: the address of our own page in the browser, to which an overview links.
    """
    link = f"{home}/{flight.number}/timeline"
    parts = [
        from_s,
        to_s,
        link,
        MOST,
        flight.ended_ns,
        TABLES,
        *map(Path.read_text, sorted(SQL.glob("*.sql"))),
    ]
    name = hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:12]
    file = flight.path / f"trace-{name}.pftrace.zst"
    about = file.with_suffix("").with_suffix(".about")
    with EXPORTING, locked(flight.path):
        if flight.ended_ns is None or not (about.exists() and file.exists()):
            with (
                tempfile.TemporaryDirectory(dir=flight.path) as folder,
                open_locked(flight) as db,
            ):
                output = Path(folder) / file.name
                metadata = Path(folder) / about.name
                exported = export(db, output, from_s=from_s, to_s=to_s, link=link)
                metadata.write_text(json.dumps(asdict(exported)), newline="\n")
                output.replace(file)
                metadata.replace(about)
        os.utime(flight.path)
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
        (SELECT start_ns, end_ns FROM timeline UNION ALL SELECT start_ns, end_ns FROM counters), flight""").fetchall()
    )
    if last is None:
        raise LookupError("the flight has no events")
    start = zero + round((from_s or 0) * 1e9)
    end = last if to_s is None else zero + round(to_s * 1e9)
    [(ops, scopes, requests, replays)] = db.execute(
        """SELECT coalesce(sum(cores), 0)::BIGINT, count(scope),
            EXISTS (FROM request_waits WHERE coalesce(end_ns, start_ns) >= $1 AND start_ns <= $2),
            EXISTS (FROM replays WHERE end_ns >= $1 AND start_ns <= $2)
        FROM ops WHERE end_ns >= $1 AND start_ns <= $2""",
        [start, end],
    ).fetchall()
    view = start - zero, end - zero
    slowest = None
    if from_s is None and to_s is None:
        # Selecting a moment would recenter a window the caller requested.
        slowest = db.execute(
            "SELECT start_ns, end_ns, track FROM moments WHERE start_ns >= $1 AND end_ns <= $2 LIMIT 1",
            [start, end],
        ).fetchone()
    if slowest:
        # The whole flight opens at its slowest moment, with half its length on each side.
        margin = (slowest[1] - slowest[0]) // 2
        view = slowest[0] - margin - zero, slowest[1] + margin - zero
    overview = ops > MOST
    # The rows have an order of their own. Without the limit, DuckDB takes most of the memory for a long server.
    db.execute("SET preserve_insertion_order = false; SET memory_limit = '5GB'")
    db.execute(
        "CREATE OR REPLACE TEMP TABLE drawn AS FROM perfetto(?, ?, overview := ?, link := ?)",
        [start, end, overview, link],
    )
    db.execute("COPY (FROM packets('drawn')) TO ? (FORMAT blob, COMPRESSION zstd)", [str(file)])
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


def address(exported: Exported, ui: str) -> str:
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
    return f"{ui}/#!/?startupCommands={quote(json.dumps(commands), safe='')}&{options}"
