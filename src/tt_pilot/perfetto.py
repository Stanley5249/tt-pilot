"""Turn a flight into a trace for Perfetto."""

import hashlib
import json
import re
import tempfile
import threading
from pathlib import Path

import duckdb

from tt_pilot.database import ABOUT, RECORDING, SOURCES, open_flights
from tt_pilot.flight import Flight, locked

MOST = 4_000_000  # slices of cores. Perfetto needs half a minute and 4 GB for them
SQL = SOURCES.joinpath("perfetto.sql").read_text()
EXPORTING = threading.Lock()  # an export may take 5 GB
KEYS = {"flight", "start_ns", "end_ns", "name", "track"}
NUMBER = re.compile(r"DOUBLE|FLOAT|DECIMAL.*|U?(HUGE|BIG|SMALL|TINY)?INT(EGER)?")


def trace(flight: Flight, from_s: float | None = None, to_s: float | None = None) -> Path:
    """Return the trace of a part, and make it unless a finished flight has it already.

    A part with more than ``MOST`` slices of cores leaves out the tracks of the cores. The name of its file says so.
    """
    if (from_s or 0) < 0 or (to_s is not None and to_s <= (from_s or 0)):
        raise LookupError("a part needs an end after its start, in seconds of the flight")
    tables = sorted((str(f), f.stat().st_mtime_ns) for f in flight.tables.rglob("*") if f.is_file())
    parts = [from_s, to_s, MOST, flight.ended_ns, flight.note, RECORDING, SQL, tables]
    name = f"trace-{hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:12]}"
    with EXPORTING:
        found = next(flight.path.glob(f"{name}*.pftrace.zst"), None)
        if found and not flight.active:
            return found
        with (
            open_flights([flight]) as db,
            tempfile.TemporaryDirectory(dir=flight.path) as folder,
        ):
            output = Path(folder) / "trace"
            whole = export(db, output, from_s, to_s)
            with locked(flight.path):
                return output.replace(
                    flight.path / f"{name}{'' if whole else '-without-cores'}.pftrace.zst"
                )


def export(
    db: duckdb.DuckDBPyConnection,
    file: Path,
    from_s: float | None = None,
    to_s: float | None = None,
) -> bool:
    """Write the part between two times, in seconds of the flight. Return whether it has the tracks of the cores."""
    slices, values = _workload(db)
    db.execute(SQL.replace("$SLICES", slices).replace("$VALUES", values))
    [(zero, last)] = db.execute("""SELECT any_value(started_ns), max(end_ns) FROM (
  SELECT max(coalesce(end_ns, start_ns)) AS end_ns FROM timeline UNION ALL SELECT max(coalesce(end_ns, start_ns)) FROM counters), flights""").fetchall()
    if last is None:
        raise LookupError("nothing in this flight has a time, so there is no timeline")
    start = zero + round((from_s or 0) * 1e9)
    end = last if to_s is None else zero + round(to_s * 1e9)
    [(cores,)] = db.execute(
        "SELECT coalesce(sum(cores), 0) FROM ops WHERE end_ns >= $1 AND start_ns <= $2",
        [start, end],
    ).fetchall()
    # The rows have an order of their own. Without the limit, DuckDB takes most of the memory for a long server.
    db.execute("SET preserve_insertion_order = false; SET memory_limit = '5GB'")
    db.execute("CREATE TEMP TABLE drawn AS FROM perfetto(?, ?, ?)", [start, end, cores <= MOST])
    db.execute("COPY (FROM packets('drawn')) TO ? (FORMAT blob, COMPRESSION zstd)", [str(file)])
    return cores <= MOST


def _workload(db: duckdb.DuckDBPyConnection) -> tuple[str, str]:
    """Draw every table that has a column ``start_ns``. With ``end_ns`` a row is a slice, and else each number is a counter.

    ``name`` is the text of the slice and ``track`` its line. Everything else becomes the details.
    """
    columns: dict[str, dict[str, str]] = {}
    for table, column, kind in db.execute(
        "SELECT table_name, column_name, data_type FROM duckdb_columns() WHERE database_name = 'temp' AND NOT internal ORDER BY column_index"
    ).fetchall():
        columns.setdefault(table, {})[column] = kind
    slices = ""
    values = ["SELECT NULL AS owner, NULL AS name, NULL AS start_ns, NULL AS value WHERE false"]
    for table, kinds in columns.items():
        if table in ABOUT or "start_ns" not in kinds:
            continue
        text, source = table.replace("'", "''"), '"' + table.replace('"', '""') + '"'
        if "end_ns" in kinds:
            name = f"coalesce(name::VARCHAR, '{text}')" if "name" in kinds else f"'{text}'"
            track = f"coalesce(track::VARCHAR, '{text}')" if "track" in kinds else f"'{text}'"
            slices += f"UNION ALL SELECT '{text}', {track}, {name}, start_ns::BIGINT, end_ns::BIGINT, to_json(t) FROM {source} t WHERE start_ns IS NOT NULL\n"
            continue
        numbers = [c for c, kind in kinds.items() if c not in KEYS and NUMBER.fullmatch(kind)]
        for column in numbers:
            label = column.replace("'", "''")
            quoted = '"' + column.replace('"', '""') + '"'
            values.append(
                f"SELECT '{text}', '{label}', start_ns::BIGINT, {quoted}::DOUBLE FROM {source} WHERE {quoted} IS NOT NULL"
            )
    return slices, " UNION ALL ".join(values)


def address(ui: str) -> str:
    """Return the page of Perfetto that opens all groups but the cores."""
    from urllib.parse import quote

    commands = [
        {"id": "dev.perfetto.ExpandTracksByRegex", "args": [r"^(?!.*Tensix cores$).*$"]},
    ]
    return f"{ui}/#!/?startupCommands={quote(json.dumps(commands), safe='')}&hideSidebar=true&hideStatusbar=true"
