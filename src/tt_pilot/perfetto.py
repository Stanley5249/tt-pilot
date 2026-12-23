"""Turn a flight into a trace for Perfetto, and say how Perfetto shall open it."""

import hashlib
import json
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote

import duckdb

from tt_pilot.evidence import SQL as EVIDENCE
from tt_pilot.evidence import open_evidence
from tt_pilot.recording import Recording

UI = "https://ui.perfetto.dev"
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
    file = recording.path / f"trace-{name}.json.gz"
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
    # The whole flight opens at its slowest moment, with as much time around it.
    slowest = db.execute(
        """SELECT start_ns - (end_ns - start_ns) // 2 - $3, end_ns + (end_ns - start_ns) // 2 - $3 FROM moments
        WHERE end_ns >= $1 AND start_ns <= $2 ORDER BY ms DESC LIMIT 1""",
        [start, end, zero],
    ).fetchone()
    whole = from_s is None and to_s is None
    view = slowest if whole and slowest else (start - zero, end - zero)
    [(requests,)] = db.execute(
        "SELECT count(*) FROM token_times WHERE coalesce(end_ns, start_ns) >= $1 AND start_ns <= $2",
        [start, end],
    ).fetchall()
    overview = ops > MOST
    # The rows have an order of their own. Without the limit, DuckDB takes most of the memory for a long server.
    db.execute("SET preserve_insertion_order = false; SET memory_limit = '5GB'")
    db.execute(
        f"COPY (FROM perfetto({start}, {end}, overview := {overview}, link := '{link.replace(chr(39), '')}')) TO '{file}' (FORMAT json, ARRAY true, COMPRESSION gzip)"
    )
    tables = (
        {"cores_overview": "Tensix cores"}
        if overview
        else {"cores": "Tensix cores", "ops": "Ops"}
        if ops
        else {}
    )
    if scopes:
        tables["layers"] = "Layers"
    tables["host"] = "Host"
    if requests:
        tables |= {
            "steps": "Engine steps",
            "waits": "Waits",
            "tokens": "Longest waits",
            "requests": "Requests",
        }
    return Exported(tables, view, ops if overview else 0)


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
            "args": [r"^(engine|host process|chip) \d+( \d+)?$"],
        }
    )
    view = f"&visStart={max(0, exported.view[0])}&visEnd={exported.view[1]}"
    return f"{UI}/#!/?startupCommands={quote(json.dumps(commands), safe='')}{view}"
