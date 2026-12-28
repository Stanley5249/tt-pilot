"""Flights as a DuckDB database. The same tables answer for one flight, for several and for all of them.

Every table has a column ``flight``. There are four kinds:

    flights, history     what ran, and what was asked
    sql/flight.sql       what the flight recorder saw. The result stays in the folder of a flight as a cache whose name covers
                         the SQL, so a change of either builds a new one. Deleting it is always safe.
    tables/              what the command wrote itself: NAME.parquet, .jsonl or .csv is the table NAME, and so is the query
                         in NAME.sql, which can relate the others to ours
    sql/serving/         the same kind of queries, for every flight. They know vLLM, and nothing else here does.
"""

import contextlib
import hashlib
import os
import re
import time
from collections.abc import Iterable
from importlib.resources import files
from pathlib import Path
from typing import Any

import duckdb

from tt_pilot import history
from tt_pilot.collect import recover
from tt_pilot.flight import RECORDED, Flight, home, locked

SOURCES = files("tt_pilot").joinpath("sql")
RECORDING = SOURCES.joinpath("flight.sql").read_text()
SERVING = {
    file.name.removesuffix(".sql"): file.read_text()
    for file in SOURCES.joinpath("serving").iterdir()
}
MEANINGS = SOURCES.joinpath("columns.sql").read_text()
COMMENTS = re.findall(r"^COMMENT ON [A-Z ]+ (\w+) IS\n'((?:[^']|'')*)'", RECORDING, re.MULTILINE)
ABOUT = {
    "flights": "One command on the card: where it came from and how it ended. source_diff is how the checkout differed from the commit.",
    "history": "One question to tt-pilot or other command about flights, and the answer: rows of a query, or the output of a command.",
} | {name: text.replace("''", "'") for name, text in COMMENTS}
"""The tables of tt-pilot itself, and what a row of each one is."""
READERS = {
    ".parquet": "read_parquet({}, union_by_name = true, filename = true)",
    ".jsonl": "read_ndjson({}, union_by_name = true, filename = true, ignore_errors = true)",
    ".csv": "read_csv({}, union_by_name = true, filename = true)",
}


def _columns(kinds: str) -> str:
    return ", ".join(f'NULL::{k.split(":")[1]} AS "{k.split(":")[0]}"' for k in kinds.split())


# The streams of a flight that recorded nothing, so that every question has an answer in every flight.
_CHIP = "pid:UINTEGER opening:UINTEGER chip:UINTEGER"
_EVENT = "pid:UINTEGER start_ns:UBIGINT end_ns:UBIGINT args0:UBIGINT args1:UBIGINT args2:UBIGINT args3:UBIGINT thread:UINTEGER name:UINTEGER text:UINTEGER"
_COUNTS = "cycles flags fpu sfpu unpacker packer noc_read noc_write"
EMPTY = {
    "records": f"{_CHIP} index:UINTEGER stretch:UINTEGER replay:UINTEGER x:UTINYINT y:UTINYINT program:UINTEGER start_hi:UINTEGER start_lo:UINTEGER "
    + " ".join(f"{name}:USMALLINT" for name in _COUNTS.split()),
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


# -- the recording of one flight ---------------------------------------------------------------


def _bound(flight: Flight) -> str:
    """Put the files of a flight into the SQL. DuckDB reads no empty list, so a missing stream becomes no rows."""

    def stream(found: re.Match[str]) -> str:
        name = found[1]
        if any((flight.path / name).glob("*.parquet")):
            return f"read_parquet({_quoted([flight.path / name / '*.parquet'])})"
        return f"(SELECT {_columns(EMPTY[name])} WHERE false)"

    def lines(found: re.Match[str]) -> str:
        return _quoted(sorted(flight.path.glob(found[1])) or [Path(os.devnull)])

    parquet = [f for name in RECORDED for f in flight.files(name)]
    counted = (
        f"parquet_file_metadata({_quoted(parquet)})"
        if parquet
        else "(SELECT '' AS file_name, 0 AS num_rows WHERE false)"
    )
    sql = re.sub(r"\$STREAM\((\w+)\)", stream, RECORDING)
    sql = re.sub(r"\$LINES\(([^)]+)\)", lines, sql)
    return sql.replace("$COUNTED", counted).replace("$FLIGHT", _quoted([flight.file]))


def _attach(db: duckdb.DuckDBPyConnection, flight: Flight, name: str) -> None:
    """Attach the recording of a flight. One that still runs changes, so its tables are built for this reader alone."""
    with locked(flight.path):
        recover(flight)
        sql = _bound(flight)
        final = not flight.active
        version = hashlib.sha256(f"{sql}{flight.ended_ns}{duckdb.__version__}".encode()).hexdigest()
        file = flight.path / f"cache-{version[:12]}.duckdb"
        temporary = file.with_suffix(f".{os.getpid()}")
        if not final or not file.exists():
            try:
                with _connect(str(temporary)) as build:
                    build.execute("SET memory_limit = '4GB'; SET preserve_insertion_order = false")
                    build.execute(sql)
                if final:
                    for old in set(flight.path.glob("cache-*")) - {temporary}:
                        old.unlink()
                    temporary.replace(file)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        now = file if final else temporary
        db.execute(f"ATTACH {_quoted([now])[1:-1]} AS {name} (READ_ONLY)")
        temporary.unlink(
            missing_ok=True
        )  # a table that nobody else needs lives on in our open file


def _connect(file: str = ":memory:") -> duckdb.DuckDBPyConnection:
    # DuckDB cannot estimate the rows of a fold or of a part, takes them for few, and would join thousands of ops to the
    # clock in nested loops.
    return duckdb.connect(file, config={"asof_loop_join_threshold": 0})


# -- all tables --------------------------------------------------------------------------------


def open_flights(names: str | list[Flight] = "latest", sql: str = "") -> duckdb.DuckDBPyConnection:
    """Open flights by number, as ``latest``, by the path of a copy, several with commas between them, or as ``all``.

    sql: what the caller will ask. For ``all``, the recordings are only opened when it names one of their tables.
    """
    flights = Flight.select(names) if isinstance(names, str) else names
    everything = names == "all"
    db = _connect()
    _flights(db, flights)
    history.attach(db, flights, everything=everything)
    if everything:
        ours = re.findall(r"\w+", sql)
        recorded = (
            [f for f in flights if f.recorded]
            if {*ABOUT, *SERVING} & {*ours} - {"flights", "history"}
            else []
        )
    else:
        recorded = flights
    for index, flight in enumerate(recorded):
        _attach(db, flight, f"flight_{index}")
    for table, _ in COMMENTS if recorded else ():
        parts = (
            f"SELECT {flight.number}::INTEGER AS flight, * FROM flight_{index}.{table}"
            for index, flight in enumerate(recorded)
        )
        db.execute(f"CREATE TEMP VIEW {table} AS {' UNION ALL BY NAME '.join(parts)}")
    for table, text in ABOUT.items():
        if recorded or table in {"flights", "history"}:
            _comment(db, table, text)
    _workload(db, flights, SERVING if recorded else {})
    return db


def _flights(db: duckdb.DuckDBPyConnection, flights: list[Flight]) -> None:
    kinds = "INTEGER VARCHAR TIMESTAMP DOUBLE VARCHAR VARCHAR VARCHAR BOOLEAN VARCHAR VARCHAR VARCHAR VARCHAR VARCHAR VARCHAR INTEGER VARCHAR INTEGER VARCHAR INTEGER VARCHAR BIGINT BIGINT JSON VARCHAR"
    names = list(Flight(Path("0"), process=None).row())
    columns = ", ".join(f'"{n}" {k}' for n, k in zip(names, kinds.split(), strict=True))
    db.execute(f"CREATE TEMP TABLE every_flight ({columns})")
    if flights:
        marks = ", ".join("?" * len(names))
        db.executemany(
            f"INSERT INTO every_flight VALUES ({marks})", [[*f.row().values()] for f in flights]
        )
    diffs = _quoted(f for flight in flights if (f := flight.path / "source.diff").exists())
    source = f"read_text({diffs})" if diffs != "[]" else "(SELECT '' AS filename, '' AS content)"
    db.execute(
        f"CREATE TEMP VIEW flights AS SELECT f.*, d.content AS source_diff FROM every_flight f LEFT JOIN {source} d ON d.filename = f.path || '/source.diff'"
    )


def _files(flights: Iterable[Flight]) -> dict[str, list[Path]]:
    """Return the files of every table that commands wrote.

    A file names its table. Files of one name in several folders are parts of one table, and so are files with numbers for
    names, which take the name of their folder.
    """
    found: dict[str, list[Path]] = {}
    for flight in flights:
        for entry in sorted(flight.tables.glob("[!.]*")):
            for file in sorted(entry.rglob("*")) if entry.is_dir() else [entry]:
                if file.suffix in {*READERS, ".sql"} and not file.name.startswith("."):
                    name = file.parent.name if file.name[0].isdecimal() else file.stem
                    found.setdefault(name, []).append(file)
    return found


def _workload(
    db: duckdb.DuckDBPyConnection, flights: list[Flight], queries: dict[str, str]
) -> None:
    """Show the files of commands as tables that stay theirs: nothing is copied, and a new row is there at the next question."""
    queries = dict(queries)
    for name, found in _files(flights).items():
        table = f"workload_{name}" if name in ABOUT or name in SERVING else name
        paths = [path for path in found if path.exists() and path.stat().st_size]
        if not paths:
            continue
        if paths[-1].suffix == ".sql":
            queries[table] = paths[-1].read_text()
            continue
        same = [p for p in paths if p.suffix == paths[0].suffix]
        number = (
            "regexp_extract(filename, '/flights/(\\d+)/', 1)"
            if len(flights) != 1
            else f"{flights[0].number}"
        )
        sql = f"SELECT try_cast({number} AS INTEGER) AS flight, * EXCLUDE (filename) FROM {READERS[same[0].suffix].format(_quoted(same))}"
        try:
            db.execute(f"CREATE TEMP VIEW {_name(table)} AS {sql}")
            _comment(db, table, f"From {'/'.join(paths[0].parts[-2:])}, which the command wrote.")
        except duckdb.Error as error:  # such as a Parquet file that is not complete yet
            _broken(db, table, error)
    # A query may use another one, so go on for as long as one of them works.
    problems: dict[str, duckdb.Error] = {}
    while queries:
        for table, sql in list(queries.items()):
            try:
                db.execute(f"CREATE TEMP VIEW {_name(table)} AS {sql}")
            except duckdb.Error as error:
                problems[table] = error
                continue
            about = re.match(r"(?:--.*\n)*", sql)
            _comment(
                db,
                table,
                re.sub(r"^-- ?", "", about[0] if about else "", flags=re.MULTILINE).strip(),
            )
            del queries[table]
            break
        else:
            break
    for table in queries:
        _broken(db, table, problems[table])


def _broken(db: duckdb.DuckDBPyConnection, table: str, error: duckdb.Error) -> None:
    """Say in the table itself why it has no rows, so that it breaks no other question."""
    problem = str(error).splitlines()[0].replace("'", "''")
    db.execute(f"CREATE TEMP VIEW {_name(table)} AS SELECT '{problem}' AS problem")
    _comment(db, table, f"Cannot be read: {problem}")


def _name(table: str) -> str:
    return '"' + table.replace('"', '""') + '"'


def _comment(db: duckdb.DuckDBPyConnection, table: str, text: str) -> None:
    db.execute(f"COMMENT ON VIEW {_name(table)} IS '{text.replace(chr(39), chr(39) * 2)}'")


# -- questions ---------------------------------------------------------------------------------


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


def ask(
    names: str | list[Flight],
    query: str,
    *,
    limit: int | None = None,
    browser: bool = False,
    keep: bool = True,
) -> dict[str, Any]:
    """Answer one question in SQL, or with the name of a table, and remember it with the answer.

    limit: the most rows to return. ``more`` says whether there are others.
    keep: write it to the history. The page leaves out what it asks by itself.
    browser: accept only a query that changes nothing and reads no file outside the flights.
    """
    flights = Flight.select(names) if isinstance(names, str) else names
    query = query.strip()
    about = [] if names == "all" else flights
    answer: dict[str, Any] = {}
    begin = time.perf_counter()
    try:
        with open_flights("all" if names == "all" else flights, query) as db:
            try:
                db.extract_statements(query)
            except duckdb.ParserException:
                with contextlib.suppress(duckdb.ParserException):
                    db.extract_statements(f"FROM {query}")
                    query = f"FROM {query}"
            if browser:
                _confine(db, query, flights)
            begin = time.perf_counter()
            try:
                cursor = db.execute(query)
            except duckdb.CatalogException as error:
                raise _missing(db, error) from None
            described = cursor.description or []
            rows = cursor.fetchall() if limit is None else cursor.fetchmany(limit + 1)
            answer = {
                "columns": unique(column[0] for column in described),
                "types": [str(column[1]) for column in described],
                "rows": rows[:limit],
                "row_count": len(rows[:limit]),
                "more": limit is not None and len(rows) > limit,
            }
            return answer
    except (duckdb.Error, LookupError) as error:
        answer = {"error": str(error)}
        raise
    finally:
        answer["ms"] = round((time.perf_counter() - begin) * 1e3, 1)
        who = {"agent": "Browser", "session": ""} if browser else {}
        if keep:
            history.remember(about, command="query", sql=query, **answer, **who)


def _missing(db: duckdb.DuckDBPyConnection, error: duckdb.Error) -> Exception:
    """Name the tables that exist, because DuckDB suggests one of its own choice."""
    if not (found := re.match(r"Catalog Error: Table with name (\S+) does not exist", str(error))):
        return error
    views = db.execute("SELECT view_name FROM duckdb_views() WHERE temporary AND NOT internal")
    names = sorted({*ABOUT, *SERVING, *(name for (name,) in views.fetchall())})
    return LookupError(f"no table {found[1]}, but {', '.join(names)}")


def _confine(db: duckdb.DuckDBPyConnection, query: str, flights: list[Flight]) -> None:
    statements = db.extract_statements(query)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise LookupError("the browser takes a single SELECT. Use `tt-pilot query` for others")
    ours = {home(), *(f.path for f in flights)}
    for flight in flights:
        ours |= {link.resolve() for link in flight.tables.glob("*") if link.is_symlink()}
    folders = _quoted(p if p.is_dir() else p.parent for p in ours)
    db.execute(f"SET allowed_directories = {folders}")
    db.execute("SET enable_external_access = false")


def tables(names: str | list[Flight]) -> list[dict[str, Any]]:
    """Return every table with what a row of it is, its columns with their meanings, and whether it has rows."""
    with open_flights(names, " ".join(ABOUT)) as db:
        db.execute(MEANINGS)
        found = db.execute("""SELECT table_name, any_value(v.comment), list({name: column_name, type: data_type, meaning: meaning} ORDER BY column_index)
FROM duckdb_columns() c JOIN duckdb_views() v ON v.view_name = c.table_name AND NOT v.internal LEFT JOIN meanings m ON m.name = column_name
WHERE NOT c.internal AND c.database_name = 'temp' AND v.database_name = 'temp' GROUP BY table_name""").fetchall()
        order = [*ABOUT]
        rows = []
        for name, about, columns in found:
            source = "tt-pilot" if name in ABOUT else "serving" if name in SERVING else "workload"
            # A workload can use a name of ours for something else.
            known = [c | {"meaning": None} for c in columns] if source == "workload" else columns
            empty = not db.execute(f"SELECT 1 FROM {_name(name)} LIMIT 1").fetchall()
            rows.append(
                {"name": name, "about": about, "source": source, "empty": empty, "columns": known}
            )
        rank = {"workload": -1, "serving": len(order)}
        return sorted(
            rows, key=lambda t: (rank.get(t["source"], 0) or order.index(t["name"]), t["name"])
        )
