"""A flight as a DuckDB database, and all flights as another one.

The files in ``sql`` turn what the flight recorder saw into tables. The result for a finished flight stays in its folder as
a cache whose name covers the SQL and the flight, so a change of either builds a new one. Deleting it is always safe.

Every file in the ``tables`` of a flight is a table as well. So a command can bring its own measurements, and
SQL joins them to ours through the columns that both have, such as a time, ``replay`` or ``request``.
"""

import hashlib
import os
import re
import time
from collections.abc import Iterable
from importlib.resources import files
from pathlib import Path
from typing import Any

import duckdb

from tt_pilot.collect import recover
from tt_pilot.flight import RECORDED, Flight, home, locked

# Each file uses what the files before it created.
TOPICS = (
    "help",
    "host",
    "ops",
    "costs",
    "serving",
    "registers",
    "compare",
    "health",
    "timeline",
    "summary",
    "protobuf",
    "columns",
)
SQL = "".join(files("tt_pilot").joinpath("sql", f"{topic}.sql").read_text() for topic in TOPICS)
READERS = {
    ".parquet": "read_parquet({}, union_by_name = true, filename = true)",
    ".jsonl": "read_ndjson({}, union_by_name = true, filename = true, ignore_errors = true)",
    ".csv": "read_csv({}, union_by_name = true, filename = true)",
}
COMPARED = ("variants", "trials", "report")  # files of a comparison, which compare.sql reads
QUERY_FIELDS = {
    "asked_realtime_ns": "BIGINT",
    "by": "VARCHAR",
    "sql": "VARCHAR",
    "ms": "DOUBLE",
    "row_count": "BIGINT",
    "more": "BOOLEAN",
    "error": "VARCHAR",
    "columns": "VARCHAR[]",
    "types": "VARCHAR[]",
    "rows": "JSON",
    "command_id": "VARCHAR",
    "parameters": "JSON",
}
# Which file made each table, for a reader who wants them in groups.
TOPIC = {
    name: topic
    for topic in TOPICS
    for name in re.findall(
        r"^COMMENT ON [A-Z ]+ (\w+) IS",
        files("tt_pilot").joinpath("sql", f"{topic}.sql").read_text(),
        re.MULTILINE,
    )
}


FROM_FLIGHT = (
    "regexp_extract(filename, '.*/flights/(\\d+)/', 1)::INTEGER AS flight, * EXCLUDE (filename)"
)


def _columns(kinds: str) -> str:
    return ", ".join(f'NULL::{k.split(":")[1]} AS "{k.split(":")[0]}"' for k in kinds.split())


# The streams of a flight that recorded nothing, so that every question has an answer in every flight.
_CHIP = "pid:UINTEGER opening:UINTEGER chip:UINTEGER"
_EVENT = "pid:UINTEGER start_ns:UBIGINT end_ns:UBIGINT args0:UBIGINT args1:UBIGINT args2:UBIGINT args3:UBIGINT thread:UINTEGER name:UINTEGER text:UINTEGER"
EMPTY = {
    "records": f"{_CHIP} index:UINTEGER stretch:UINTEGER replay:UINTEGER x:UTINYINT y:UTINYINT program:UINTEGER start_hi:UINTEGER start_lo:UINTEGER "
    + " ".join(
        f"{name}:USMALLINT"
        for name in [
            "cycles",
            "flags",
            "fpu",
            "sfpu",
            "unpacker",
            "packer",
            "noc_read",
            "noc_write",
        ]
    ),
    "replays": f"{_CHIP} begin:UBIGINT end:UBIGINT replay:UINTEGER records:UINTEGER",
    "clocks": f"{_CHIP} before_ns:UBIGINT after_ns:UBIGINT cycles:UBIGINT",
    "telemetry": f"{_CHIP} time_ns:UBIGINT composed:UBIGINT read:UBIGINT overwritten:UBIGINT invalid:UBIGINT read_ns:UBIGINT busy_cycles:UBIGINT",
    "events": _EVENT,
    "captures": _EVENT,
    "readings": f"{_CHIP} before_ns:UBIGINT after_ns:UBIGINT source:UINTEGER first:UINTEGER "
    + " ".join(f"word{i}:UINTEGER" for i in range(8)),
}


def _quoted(paths: Iterable[Path]) -> str:
    names = ("'" + str(path).replace("'", "''") + "'" for path in paths)
    return f"[{', '.join(names)}]"


def _bound(flight: Flight) -> str:
    """Put the files of a flight into the SQL. DuckDB reads no empty list, so a missing stream becomes no rows."""

    def stream(found: re.Match[str]) -> str:
        name = found[1]
        if any((flight.path / name).glob("*.parquet")):
            return f"read_parquet({_quoted([flight.path / name / '*.parquet'])})"
        return f"(SELECT {_columns(EMPTY[name])} WHERE false)"

    def lines(found: re.Match[str]) -> str:
        return _quoted(sorted(flight.path.glob(found[1])) or [Path(os.devnull)])

    sql = re.sub(r"\$STREAM\((\w+)\)", stream, SQL)
    parquet = [f for name in RECORDED for f in flight.files(name)]
    counted = (
        f"parquet_file_metadata({_quoted(parquet)})"
        if parquet
        else "(SELECT '' AS file_name, 0 AS num_rows WHERE false)"
    )
    return (
        re.sub(r"\$LINES\(([^)]+)\)", lines, sql)
        .replace("$COUNTED", counted)
        .replace("$FLIGHT", _quoted([flight.file]))
    )


def open_flight(name: str | Flight = "latest") -> duckdb.DuckDBPyConnection:
    """Open a flight by its number, by the path of a copy, or as ``latest``. It may still run."""
    flight = Flight.find(name) if isinstance(name, str) else name
    with locked(flight.path):
        recover(flight)
        db = open_locked(flight)
    _queries(db, [flight.path])
    tables = _workload([flight.path])
    known = {row[0] for row in db.execute("SELECT name FROM help").fetchall()}
    for table, paths in tables.items():
        if table not in COMPARED:
            _view(db, f"workload_{table}" if table in known else table, paths)
    return db


def open_locked(flight: Flight) -> duckdb.DuckDBPyConnection:
    """Open what tt-pilot itself knows about a flight that the caller locked."""
    sql = _bound(flight)
    if flight.ended_ns is None:
        return _build(sql)
    version = hashlib.sha256(f"{sql}{flight.ended_ns}{duckdb.__version__}".encode()).hexdigest()
    file = flight.path / f"cache-{version[:12]}.duckdb"
    if not file.exists():
        for old in flight.path.glob("cache-*"):
            old.unlink()
        temporary = file.with_suffix(f".{os.getpid()}")
        try:
            with _build(sql, str(temporary)) as db:
                moments = _rows(db.execute("FROM moments"))
            temporary.replace(file)
            if not flight.expired:  # else the records that tell are gone, and what we know stays
                flight.revise(moments=moments)
        finally:
            temporary.unlink(missing_ok=True)
    # DuckDB shares one instance between connections to a file, and so what a question from the browser may not do. An
    # instance for each question keeps them apart.
    db = _connect()
    db.execute(
        f"ATTACH '{str(file).replace(chr(39), chr(39) * 2)}' AS flight (READ_ONLY); USE flight"
    )
    return db


def _build(sql: str, file: str = ":memory:") -> duckdb.DuckDBPyConnection:
    db = _connect(file)
    db.execute("SET memory_limit = '4GB'; SET preserve_insertion_order = false")
    db.execute(sql)
    return db


def _connect(file: str = ":memory:") -> duckdb.DuckDBPyConnection:
    # DuckDB cannot estimate the rows of a fold or of a part, takes them for few, and would join thousands of ops to the
    # clock in nested loops.
    return duckdb.connect(file, config={"asof_loop_join_threshold": 0})


def _workload(flights: Iterable[Path]) -> dict[str, list[Path]]:
    """Return the files of every table that commands wrote.

    A file names its table. Files of one name in several folders are parts of one table, and so are files with numbers for
    names, which take the name of their folder.
    """
    found: dict[str, list[Path]] = {}
    for flight in flights:
        for entry in sorted((flight / "tables").glob("[!.]*")):
            for file in sorted(entry.rglob("*")) if entry.is_dir() else [entry]:
                if file.suffix in READERS and not file.name.startswith("."):
                    name = file.parent.name if file.name[0].isdecimal() else file.stem
                    found.setdefault(name, []).append(file)
    return found


def _queries(
    db: duckdb.DuckDBPyConnection, flights: list[Path], extra: str = "* EXCLUDE (filename)"
) -> None:
    paths = [
        file
        for path in flights
        for file in (path / "queries.jsonl", path / "imported.jsonl")
        if file.exists()
    ]
    if paths:
        source = f"read_ndjson({_quoted(paths)}, filename=true, columns={QUERY_FIELDS}, maximum_object_size=268435456)"
    else:
        empty = ", ".join(f'NULL::{kind} AS "{name}"' for name, kind in QUERY_FIELDS.items())
        source = f"(SELECT NULL::VARCHAR AS filename, {empty} WHERE false)"
    db.execute(f"CREATE TEMP VIEW queries AS SELECT {extra} FROM {source}")
    db.execute(
        "COMMENT ON VIEW queries IS 'What did people and agents ask?\nrows holds the returned rows. more means the result was limited.'"
    )


def _view(
    db: duckdb.DuckDBPyConnection, name: str, paths: list[Path], extra: str = "* EXCLUDE (filename)"
) -> None:
    """Show files as a table that stays theirs: nothing is copied, and a new row is there at the next question."""
    paths = [path for path in paths if path.exists() and path.stat().st_size]
    if not paths:
        return
    quoted = '"' + name.replace('"', '""') + '"'
    reader = READERS[paths[0].suffix].format(
        _quoted(p for p in paths if p.suffix == paths[0].suffix)
    )
    try:
        db.execute(f"CREATE TEMP VIEW {quoted} AS SELECT {extra} FROM {reader}")
        comment = f"What did the command measure? From {'/'.join(paths[0].parts[-2:])}"
    except duckdb.Error as error:  # such as a Parquet file that is not complete yet
        problem = str(error).splitlines()[0].replace("'", "''")
        db.execute(f"CREATE TEMP VIEW {quoted} AS SELECT '{problem}' AS problem")
        comment = f"Why can nobody read {name}?"
    db.execute(f"COMMENT ON VIEW {quoted} IS '{comment.replace(chr(39), chr(39) * 2)}'")


def open_all() -> duckdb.DuckDBPyConnection:
    """Open what is known about all flights, and the tables of all commands with the flight of each row."""
    db = duckdb.connect()
    for name in ("help", "flights"):
        db.execute(files("tt_pilot").joinpath("sql", f"{name}.sql").read_text())
    names = [name for name, *_ in db.execute("DESCRIBE flights").fetchall()]
    for flight in Flight.all():
        row = vars(flight) | flight.summary()
        db.execute(
            f"INSERT INTO flights VALUES ({', '.join('?' * len(names))})", [row[n] for n in names]
        )
    folders = Flight.folders()
    _queries(db, folders, FROM_FLIGHT)
    for name, paths in _workload(folders).items():
        _view(
            db, f"workload_{name}" if name in ("flights", "queries") else name, paths, FROM_FLIGHT
        )
    return db


SUMMARY = {
    "facts": "facts",
    "changes": 'SELECT variant, "case", base_ms, ms, change_ms, change_pct, base_slowest_run_ms - base_fastest_run_ms AS base_spread_ms, output, runs FROM changes',
    "failures": "SELECT trial, variant, error FROM trials WHERE error <> ''",
    "program_changes": "SELECT variant, phase, trace_number, chip, program, base_us, new_us, change_us, base_slowest_run_us - base_fastest_run_us AS base_spread_us, clock_pct FROM program_changes QUALIFY row_number() OVER (PARTITION BY variant ORDER BY program <> 'replay', abs(change_us) DESC) <= 6 ORDER BY variant, program <> 'replay', abs(change_us) DESC",
    "costs": "SELECT what, ops, us + idle_before_us AS us, pct, limited_by, over_least_us FROM costs(per := 'label') WHERE us > 0 LIMIT 8",
    "health": "SELECT * FROM health WHERE grade <> 'ok' AND \"check\" <> 'exit_code'",
    "moments": "SELECT what, track, at_s, ms, usual_ms, chip, replay FROM moments LIMIT 5",
    "tables": "SELECT name FROM help WHERE question LIKE 'What did the command measure?%'",
    "queries": 'SELECT "by", sql, row_count, ms FROM queries ORDER BY asked_realtime_ns DESC LIMIT 5',
}
"""What to know first about a flight. `tt-pilot show` and the browser both start with it."""


def summary(flight: Flight) -> dict[str, list[dict[str, Any]]]:
    """Return the parts of the summary that have rows."""
    with open_flight(flight) as db:
        found = {title: _rows(db.execute(complete(db, sql))) for title, sql in SUMMARY.items()}
    return {title: rows for title, rows in found.items() if rows}


# -- questions ---------------------------------------------------------------------------------


def complete(db: duckdb.DuckDBPyConnection, query: str) -> str:
    """Turn the name of a table, or a macro with its arguments, into SQL. Leave SQL alone."""
    try:
        db.extract_statements(query)
    except duckdb.ParserException:
        if not (match := re.match(r"\w+", query)):
            return query
        name, rest = match.group(), query[match.end() :]
        macro = "SELECT 1 FROM duckdb_functions() WHERE function_type = 'table_macro' AND NOT internal AND lower(function_name) = lower(?) LIMIT 1"
        if not rest.lstrip().startswith("(") and db.execute(macro, [name]).fetchall():
            return f"FROM {name}(){rest}"
        return f"FROM {query}"
    return query


def _rows(cursor: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    names = unique(column[0] for column in cursor.description or ())
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def unique(names: Iterable[str]) -> list[str]:
    """Number the names that repeat, because an object cannot hold two values under one name."""
    found: list[str] = []
    for name in names:
        number, new = 0, name
        while new in found:
            number += 1
            new = f"{name}_{number}"
        found.append(new)
    return found


def meanings(db: duckdb.DuckDBPyConnection, sql: str) -> dict[str, str]:
    """Return what each column that tt-pilot defines means. A name means the same in every table of tt-pilot.

    A table of a command can use the same name for something else, so its columns are left out when the SQL names it.
    """
    if not db.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = 'columns'").fetchall():
        return {}
    known: dict[str, str] = dict(db.execute("SELECT name, meaning FROM columns").fetchall())
    theirs = "SELECT table_name, column_name FROM duckdb_columns() WHERE database_name = 'temp' AND NOT internal"
    for table, name in db.execute(theirs).fetchall():
        if table != "queries" and re.search(rf"\b{re.escape(table)}\b", sql):
            known.pop(name, None)
    return known


def ask(
    flight: Flight | None,
    query: str,
    *,
    limit: int | None = None,
    readonly: bool = False,
    keep: bool = True,
) -> dict[str, Any]:
    """Answer one question about a flight, or about all flights. A flight remembers its questions.

    keep: remember it in queries.jsonl.
    limit: the most rows to return. ``more`` says whether there are others.
    readonly: accept only a query that changes nothing and reads no file outside the flight, such as from a web page.
    """
    with open_all() if flight is None else open_flight(flight) as db:
        sql = complete(db, query.strip() or "FROM help")
        if readonly:
            statements = db.extract_statements(sql)
            if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
                raise LookupError(
                    "the browser takes a single SELECT. Use `tt-pilot query` for others"
                )
            ours = [
                home() / "flights",
                *(p.resolve() for p in (home() / "flights").glob("*/tables/*") if p.is_symlink()),
            ]
            if flight:
                ours.append(flight.path)
            db.execute(
                f"SET allowed_directories = {_quoted(p if p.is_dir() else p.parent for p in ours)}"
            )
            db.execute("SET enable_external_access = false")
        begin = time.perf_counter()
        answer: dict[str, Any] = {}
        try:
            cursor = db.execute(sql)
            described = cursor.description or []
            rows = cursor.fetchall() if limit is None else cursor.fetchmany(limit + 1)
            shown = rows[:limit]
            answer = {
                "columns": unique(column[0] for column in described),
                "types": [str(column[1]) for column in described],
                "rows": shown,
                "more": len(rows) > len(shown),
            }
        except duckdb.Error as error:
            answer = {"error": str(error)}
            raise
        finally:
            answer["ms"] = round((time.perf_counter() - begin) * 1e3, 1)
            if (
                flight
                and keep
                and query.strip()
                and not re.search(r"\bqueries\b", sql, re.IGNORECASE)
            ):
                rows = answer.get("rows", [])
                flight.remember(query.strip(), **answer, row_count=len(rows))
        known = meanings(db, sql)
        return answer | {"sql": sql, "meanings": [known.get(name) for name in answer["columns"]]}


def describe(flight: Flight | None, query: str) -> dict[str, Any]:
    """Say what each column of a query means, without running it."""
    with open_all() if flight is None else open_flight(flight) as db:
        sql = f"DESCRIBE {complete(db, query)}"
        if len(db.extract_statements(sql)) != 1:
            raise LookupError("--columns takes a single query")
        known = meanings(db, sql)
        rows = [(n, k, known.get(n)) for n, k, *_ in db.execute(sql).fetchall()]
        return {"columns": ["column", "type", "meaning"], "rows": rows, "more": False}


def catalog(flight: Flight | None) -> list[dict[str, Any]]:
    """Return every table and macro with its question, its columns, and whether it has rows."""
    with open_all() if flight is None else open_flight(flight) as db:
        found = _rows(db.execute("SELECT * FROM help"))
        columns: dict[str, list[str]] = {}
        for table, name in db.execute(
            "SELECT table_name, column_name FROM duckdb_columns() ORDER BY column_index"
        ).fetchall():
            columns.setdefault(table, []).append(name)
        for item in found:
            name = item["name"]
            asked = {"queries": "asked", "flights": "flights"}
            item["topic"] = asked.get(name) or (TOPIC.get(name) if flight else None) or "command"
            item["columns"] = columns.get(name, [])
            item["empty"] = (
                not item["parameters"]
                and not db.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchall()
            )
        return found
