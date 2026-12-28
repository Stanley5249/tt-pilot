"""Open a recording as a DuckDB database.

The files in ``sql`` fold the records once. The result of a finished recording stays beside the recording as one file, which
later questions open read-only. Its name covers the SQL and the recording, so a change of either builds a new one. Deleting
it is always safe.
"""

import hashlib
import os
import shutil
from importlib.resources import files
from typing import Any

import duckdb

from tt_pilot.history import Connection
from tt_pilot.recording import Recording, locked

# Each file uses what the files before it created.
TOPICS = (
    "host",
    "ops",
    "costs",
    "serving",
    "registers",
    "health",
    "timeline",
    "protobuf",
    "columns",
)
SQL = "".join(files("tt_pilot").joinpath("sql", f"{topic}.sql").read_text() for topic in TOPICS)
# A recorder that cannot read registers writes no such stream.
READINGS = "CREATE VIEW register_rows AS FROM read_parquet('$RUN/readings/*.parquet');\n"
NO_READINGS = f"""CREATE VIEW register_rows AS SELECT 0::UINTEGER AS pid, 0::UINTEGER AS source, 0::UINTEGER AS first,
  0::UBIGINT AS before_ns, 0::UBIGINT AS after_ns, {", ".join(f"0::UINTEGER AS word{i}" for i in range(8))} WHERE false;
"""


def rows_from(cursor: duckdb.DuckDBPyConnection | Connection) -> list[dict[str, Any]]:
    """Return the result with each value under its column name."""
    # JSON objects cannot preserve two values under the same key.
    names: list[str] = []
    used: set[str] = set()
    for column in cursor.description or ():
        name = column[0]
        suffix = 0
        while name in used:
            suffix += 1
            name = f"{column[0]}_{suffix}"
        names.append(name)
        used.add(name)
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def open_recording(name: str = "latest") -> Connection:
    """Open a flight by number, path or ``latest``."""
    return open_evidence(Recording.find(name))


def open_evidence(recording: Recording) -> Connection:
    """Open what ``recording`` holds, or holds so far."""
    with locked(recording.path):
        db = open_locked(recording)
        recording.accessed()
        return db


def open_locked(recording: Recording) -> Connection:
    """Track SQL submitted against the locked flight."""
    return Connection(_open(recording), recording)


def _open(recording: Recording) -> duckdb.DuckDBPyConnection:
    """Open the database while the caller owns the flight directory lock."""
    name = f"flight {recording.path.name}"
    if not (recording.path / "records").is_dir():
        if recording.kind != "record" and recording.status in {"waiting", "running"}:
            raise LookupError(f"{name} still runs, and its records come at the end")
        raise LookupError(
            f"{name} holds no device records: the command never opened a chip, or its TTNN has no flight recorder"
        )
    sql = (READINGS if recording.files("readings") else NO_READINGS) + SQL
    sql = sql.replace("$RUN", str(recording.path.resolve()).replace("'", "''"))
    if recording.ended_ns is None:
        return _build(":memory:", sql)
    version = hashlib.sha256(f"{sql}{recording.ended_ns}{duckdb.__version__}".encode()).hexdigest()[
        :12
    ]
    file = recording.path / f"cache-{version}.duckdb"
    if not file.exists():
        for old in recording.path.glob("cache-*"):
            # DuckDB leaves a folder when somebody stops a build.
            shutil.rmtree(old) if old.is_dir() else old.unlink(missing_ok=True)
        temporary = file.with_suffix(f".{os.getpid()}")
        try:
            with _build(str(temporary), sql) as db:
                recording.moments = rows_from(db.execute("FROM moments"))
            temporary.replace(file)
            recording.save()
        finally:
            temporary.unlink(missing_ok=True)
    return _connect(str(file), read_only=True)


def _build(file: str, sql: str) -> duckdb.DuckDBPyConnection:
    db = _connect(file)
    db.execute("SET memory_limit = '4GB'; SET preserve_insertion_order = false")
    db.execute(sql)
    return db


def _connect(file: str, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    # DuckDB cannot estimate the rows of a fold or of a part, takes them for few, and would join thousands of ops to the
    # clock in nested loops.
    return duckdb.connect(file, read_only=read_only, config={"asof_loop_join_threshold": 0})
