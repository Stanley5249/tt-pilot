"""Open a recording as a DuckDB database.

The files in ``sql`` fold the records once. The result of a finished recording stays beside the recording as one file, which
later questions open read-only. Its name covers the SQL and the recording, so a change of either builds a new one. Deleting
it is always safe.
"""

import hashlib
import os
import shutil
from importlib.resources import files
from pathlib import Path

import duckdb

from tt_pilot.recording import Recording

# Each file uses what the files before it created.
TOPICS = ("host", "ops", "costs", "serving", "registers", "health", "timeline", "columns")
SQL = "".join(files("tt_pilot").joinpath("sql", f"{topic}.sql").read_text() for topic in TOPICS)
# A recorder that cannot read registers writes no such stream.
READINGS = "CREATE VIEW register_rows AS FROM read_parquet('$RUN/readings/*.parquet');\n"
NO_READINGS = f"""CREATE VIEW register_rows AS SELECT 0::UINTEGER AS pid, 0::UINTEGER AS source, 0::UINTEGER AS first,
  0::UBIGINT AS before_ns, 0::UBIGINT AS after_ns, {", ".join(f"0::UINTEGER AS word{i}" for i in range(8))} WHERE false;
"""


def open_recording(name: str = "latest") -> duckdb.DuckDBPyConnection:
    """Open a recording by path, name, unique part of a name, or ``latest``."""
    return open_evidence(Recording.find(name))


def open_evidence(recording: Recording) -> duckdb.DuckDBPyConnection:
    """Open what ``recording`` holds, or holds so far."""
    if not (recording.path / "records").is_dir():
        raise LookupError(
            f"{recording.path.name} holds no device records: the command never opened a chip, or its TTNN has no flight recorder"
        )
    sql = (READINGS if recording.files("readings") else NO_READINGS) + SQL
    sql = sql.replace("$RUN", str(recording.path.resolve()))
    if recording.ended_ns is None:
        return _build(":memory:", sql)
    version = hashlib.sha256(f"{sql}{recording.ended_ns}{duckdb.__version__}".encode()).hexdigest()[
        :12
    ]
    file = recording.path / f"evidence-{version}.duckdb"
    if not file.exists():
        for old in recording.path.glob("evidence-*"):
            # DuckDB leaves a folder when somebody stops a build.
            shutil.rmtree(old) if old.is_dir() else old.unlink(missing_ok=True)
        temporary = file.with_suffix(f".{os.getpid()}")
        try:
            _build(str(temporary), sql).close()
            temporary.replace(file)
        finally:
            temporary.unlink(missing_ok=True)
    return duckdb.connect(str(file), read_only=True)


def _build(file: str, sql: str) -> duckdb.DuckDBPyConnection:
    db = duckdb.connect(file, config={"memory_limit": "4GB"})
    # DuckDB cannot estimate the rows of a fold, takes them for few, and would join millions of ops to the clock in
    # nested loops.
    db.execute("SET asof_loop_join_threshold = 0; SET preserve_insertion_order = false")
    db.execute(sql)
    return db


def open_window(recording: Recording, since: int, folder: Path) -> duckdb.DuckDBPyConnection:
    """Open what a recording holds since the wall-clock time ``since``, in ns, by way of links in ``folder``.

    A warm worker's recording grows with every command, so a question about the last few commands reads only the
    files that the collector wrote since then. Such a file may also hold older rows; the caller selects by time.
    """
    for stream in recording.path.iterdir():
        if not stream.is_dir() or stream.name == "spool":
            continue
        (folder / stream.name).mkdir()
        for file in stream.iterdir():
            recent = file.stat().st_mtime_ns >= since
            if file.suffix == ".jsonl" or file.name.endswith("-empty.parquet") or recent:
                (folder / stream.name / file.name).symlink_to(file)
    shutil.copy(recording.path / "run.json", folder / "run.json")
    return open_evidence(Recording.load(folder / "run.json"))
