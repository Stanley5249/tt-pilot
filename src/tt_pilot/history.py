"""Keep local evidence after a flight expires."""

import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import zlib
from collections.abc import Generator
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from functools import lru_cache, partial
from importlib.metadata import PackageNotFoundError, version
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self
from uuid import uuid4

import duckdb
from duckdb.func import SPECIAL

from tt_pilot.recording import Recording, state

if TYPE_CHECKING:
    from tt_pilot.compare import Comparison

_current = ContextVar[dict[str, Any] | None]("command", default=None)
_log = logging.getLogger(__name__)


def _context(argv: list[str], tree: Path | None = None) -> dict[str, Any]:
    info = {
        "command_id": uuid4().hex,
        "argv": argv,
        "cwd": str(Path.cwd()),
        "pid": os.getpid(),
        "duckdb_version": duckdb.__version__,
        "started": time.time_ns(),
    }
    if os.environ.get("CODEX_THREAD_ID"):
        info["agent"] = "Codex"
    elif os.environ.get("CLAUDECODE") == "1":
        info["agent"] = "Claude Code"
    with suppress(PackageNotFoundError):  # A source checkout can lack package metadata.
        info["pilot_version"] = version("tt-pilot")
    try:
        git = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
            cwd=tree,
        )
        project, revision = git.stdout.splitlines()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],  # noqa: S607
            capture_output=True,
            check=False,
            cwd=tree,
            env=os.environ | {"GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, ValueError, subprocess.CalledProcessError):
        return info
    return info | {
        "project": project,
        "revision": revision,
        "dirty": bool(status.stdout) if not status.returncode else None,
    }


@contextmanager
def _database() -> Generator[sqlite3.Connection]:
    folder = state() / "history"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "history.sqlite", timeout=15)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, metadata TEXT, payload BLOB)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS batches(event INTEGER, batch INTEGER, rows BLOB, PRIMARY KEY(event,batch)) WITHOUT ROWID"
        )
        yield db


def _json(value: object) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def _save(event: dict[str, Any], result: object = None) -> int | None:
    try:
        payload = None if result is None else zlib.compress(_json(result).encode(), 1)
        with _database() as db:
            return db.execute(
                "INSERT INTO events(metadata,payload) VALUES (?,?)", (_json(event), payload)
            ).lastrowid
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as error:
        _log.warning("Could not save tt-pilot history: %s", error)
        return None


@contextmanager
def command(argv: list[str], tree: Path | None = None) -> Generator[dict[str, Any]]:
    """Group the queries and flights of one invocation."""
    info = _context(argv, tree) | {"source": "CLI"}
    token = _current.set(info)
    try:
        yield info
    finally:
        _current.reset(token)
        _save(info | {"kind": "command", "finished": time.time_ns()})


@contextmanager
def browser(action: str, flight: Recording, view: str | None) -> Generator[None]:
    """Group the SQL of an HTTP request independently of the server launcher."""
    token = _current.set(
        {
            "source": "Browser",
            "command_id": uuid4().hex,
            "argv": [action],
            "request": view,
            "flight": str(flight.path.resolve()),
            "flight_started": flight.started_realtime_ns,
        }
    )
    try:
        yield
    finally:
        _current.reset(token)


def finished(flight: Recording) -> None:
    """Keep the benchmark samples and edits even when the flight has no device data."""
    info = _current.get()
    if info is None or flight.kind == "worker":
        return
    report = flight.path / "reports.json"
    try:
        rows = info.pop("measurements", None)
        _save(
            info
            | {
                "kind": "flight",
                "measurements": rows,
                "flight_started": flight.started_realtime_ns,
                "flight": str(flight.path.resolve()),
                "run": json.loads((flight.path / "run.json").read_text()),
            },
            json.loads(report.read_text()) if report.exists() else None,
        )
    except (OSError, ValueError) as error:
        _log.warning("Could not save flight history: %s", error)


def open_history(*, recent: int = 0) -> duckdb.DuckDBPyConnection:
    """Read the index in bounded batches, inflating only requested results."""

    def payload(event_id: int) -> str | None:
        with _database() as index:
            row = index.execute("SELECT payload FROM events WHERE id=?", (event_id,)).fetchone()
            if row and row[0]:
                return zlib.decompress(row[0]).decode()
            parts = [
                zlib.decompress(part).decode()[1:-1]
                for (part,) in index.execute(
                    "SELECT rows FROM batches WHERE event=? ORDER BY batch", (event_id,)
                )
            ]
            return "[" + ",".join(filter(None, parts)) + "]" if parts else None

    with _database() as index:
        last = index.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]

    @lru_cache(maxsize=4)
    def page(start: int) -> dict[int, str]:
        with _database() as index:
            return dict(
                index.execute(
                    "SELECT id,metadata FROM events WHERE id>=? AND id<?", (start, start + 512)
                )
            )

    def metadata(event_id: int) -> str | None:
        return page(event_id // 512 * 512).get(event_id)

    # The journal only appends. DuckDB can filter IDs before loading any JSON.
    first = max(1, last - recent + 1) if recent > 0 else 1
    db = duckdb.connect()
    db.create_function("payload", payload, ["BIGINT"], "VARCHAR", null_handling=SPECIAL)
    db.create_function("event_metadata", metadata, ["BIGINT"], "JSON", null_handling=SPECIAL)
    db.execute(
        f"CREATE VIEW events AS SELECT id, event_metadata(id) AS meta FROM range({first},{last + 1}) AS t(id)"
    )
    db.execute(files("tt_pilot").joinpath("sql/history.sql").read_text())
    return db


class Connection:
    """Record submitted SQL without executing lazy relations or consuming unread rows."""

    def __init__(self, db: duckdb.DuckDBPyConnection, recording: Recording | None = None) -> None:
        """Wrap a DuckDB connection, including one opened outside tt-pilot."""
        self.db = db
        self.recording = recording
        self.info = (_current.get() or (_context(sys.argv) | {"source": "Python"})).copy()
        if recording:
            self.info = self.info | {
                "flight": str(recording.path.resolve()),
                "flight_started": recording.started_realtime_ns,
                "flight_project": recording.repository or None,
                "flight_directory": recording.directory,
            }
        self._result = _Result(None)

    def __enter__(self) -> Self:
        """Use this connection until the block ends."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close the underlying connection."""
        self.db.close()

    def __getattr__(self, name: str) -> Any:
        """Leave fetching and configuration to DuckDB."""
        if name in {
            "table",
            "view",
            "read_parquet",
            "from_parquet",
            "read_csv",
            "from_csv_auto",
            "read_json",
            "table_function",
        }:
            return partial(self._source, name)
        return getattr(self.db, name)

    def _source(self, name: str, *args: object, **kwargs: object) -> "Relation":
        params = {"args": args, "kwargs": kwargs}
        with self.submission(None, params, name) as event:
            relation = getattr(self.db, name)(*args, **kwargs)
            event["sql"] = relation.sql_query()
            event["kind"] = "relation"
        return Relation(self, relation, event)

    def cursor(self) -> "Connection":
        """Open another cursor on the same flight."""
        child = Connection(self.db.cursor(), self.recording)
        child.info = self.info
        return child

    duplicate = cursor

    @contextmanager
    def submission(
        self, query: str | duckdb.Statement | None, parameters: object, method: str
    ) -> Generator[dict[str, Any]]:
        """Record success or failure of a single DuckDB operation."""
        event = self.info | {
            "kind": "query",
            "sql": query.query if isinstance(query, duckdb.Statement) else query,
            "parameters": parameters,
            "method": method,
            "started": time.time_ns(),
        }
        start = time.perf_counter_ns()
        try:
            yield event
        except BaseException as error:
            event["error"] = f"{type(error).__name__}: {error}"
            raise
        finally:
            event["elapsed_ns"] = time.perf_counter_ns() - start
            event["id"] = _save(event, event.pop("rows", None))

    def sql(
        self, query: str | duckdb.Statement, alias: str = "", params: object = None
    ) -> "Relation | None":
        """Keep the original SQL and let DuckDB defer execution until requested."""
        with self.submission(query, params, "sql") as event:
            relation = self.db.sql(query, alias=alias, params=params)
            if relation is None:
                return None
            event["kind"] = "relation"
        return Relation(self, relation, event)

    query = from_query = sql

    def execute(self, query: str | duckdb.Statement, parameters: object = None) -> Self:
        """Execute once with native DuckDB cursor semantics."""
        return self._execute(query, parameters, "execute")

    def executemany(self, query: str | duckdb.Statement, parameters: object = None) -> Self:
        """Keep the parameters and the rows fetched from the last statement."""
        return self._execute(query, parameters, "executemany")

    def _execute(self, query: str | duckdb.Statement, parameters: object, method: str) -> Self:
        self._result = _Result(None)
        with self.submission(query, parameters, method) as event:
            getattr(self.db, method)(query, parameters)
            event["columns"] = _columns(self.db)
        self._result = _Result(event["id"])
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return and save all remaining rows."""
        return self._result.fetch(self.db.fetchall)

    def fetchone(self) -> tuple[Any, ...] | None:
        """Return and save only the next row."""
        return self._result.fetch(self.db.fetchone, one=True)

    def fetchmany(self, size: int = 1) -> list[tuple[Any, ...]]:
        """Return and save up to size rows."""
        return self._result.fetch(partial(self.db.fetchmany, size), size=size)


def _columns(source: duckdb.DuckDBPyConnection | duckdb.DuckDBPyRelation) -> list[tuple[str, str]]:
    return [(col[0], str(col[1])) for col in source.description or ()]


class _Result:
    """Keep batches separate so a partial read never copies earlier rows."""

    def __init__(self, event_id: int | None) -> None:
        self.event_id = event_id
        self.count = 0
        self.elapsed = 0

    def fetch(self, read: Any, *, one: bool = False, size: int | None = None) -> Any:
        start = time.perf_counter_ns()
        try:
            value = read()
        except BaseException as error:
            self._record([], complete=False, error=f"{type(error).__name__}: {error}")
            raise
        self.elapsed += time.perf_counter_ns() - start
        rows: list[Any] = ([] if value is None else [value]) if one else value
        complete = value is None if one else size is None or len(rows) < size
        self._record(rows, complete=complete)
        return value

    def _record(self, rows: list[Any], *, complete: bool, error: str | None = None) -> None:
        if self.event_id is None:
            return
        try:
            with _database() as db:
                if rows or not self.count:
                    db.execute(
                        "INSERT INTO batches VALUES (?,?,?)",
                        (self.event_id, self.count, zlib.compress(_json(rows).encode(), 1)),
                    )
                self.count += len(rows)
                db.execute(
                    """UPDATE events SET metadata=json_set(metadata,
                    '$.row_count',?, '$.fully_read',json(?), '$.fetch_ns',?, '$.error',?)
                    WHERE id=?""",
                    (self.count, _json(complete), self.elapsed, error, self.event_id),
                )
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as exc:
            _log.warning("Could not save tt-pilot result: %s", exc)
            self.event_id = None
        if complete or error:
            self.event_id = None


class Relation:
    """Track the final SQL after lazy transformations, without scanning the source."""

    def __init__(
        self, connection: Connection, relation: duckdb.DuckDBPyRelation, source: dict[str, Any]
    ) -> None:
        """Share the original submission across transformations."""
        self._connection = connection
        self.native = relation
        self._source = source

    def __getattr__(self, name: str) -> Any:
        """Keep chained DuckDB transformations lazy."""
        attr = getattr(self.native, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            args = tuple(arg.native if isinstance(arg, Relation) else arg for arg in args)
            started = time.time_ns()
            try:
                result = attr(*args, **kwargs)
            except duckdb.Error as error:
                _save(
                    self._connection.info
                    | {
                        "kind": "query",
                        "parent_id": self._source["id"],
                        "method": name,
                        "sql": self.native.sql_query(),
                        "started": started,
                        "parameters": {"args": args, "kwargs": kwargs},
                        "elapsed_ns": time.time_ns() - started,
                        "error": str(error),
                    }
                )
                raise
            if isinstance(result, duckdb.DuckDBPyRelation):
                return Relation(self._connection, result, self._source)
            return result

        return call

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Execute only the final plan and record the rows it actually returned."""
        with self._connection.submission(
            self.native.sql_query(), self._source["parameters"], "fetchall"
        ) as event:
            event["parent_id"] = self._source["id"]
            rows = self.native.fetchall()
            event["columns"] = _columns(self.native)
            event["fully_read"] = True
            event["row_count"] = len(rows)
            event["rows"] = rows
        return rows


def measurements(comparison: "Comparison", rows: list[dict[str, Any]]) -> None:
    """Link the summary to the samples of this compare command."""
    if info := _current.get():
        details: dict[tuple[str, str | None], dict[str, Any]] = {}
        for tried in comparison.tried:
            for case, change in comparison.changes(tried).items():
                details[tried.name, case] = {
                    "base_ms": change.base_ms,
                    "change_ms": change.ms,
                    "margin_ms": change.margin if comparison.least.adaptive else None,
                    "base_rounds": list(comparison.base_rounds(tried)),
                    "failure": comparison.base.error or tried.error or None,
                }
        info["measurements"] = [
            row | details.get((row["variant"], row.get("case")), {}) for row in rows
        ]


def request(raw: str | None) -> None:
    """Preserve the input before expanding a view name or stripping stdin."""
    if info := _current.get():
        info["request"] = raw


def failure(error: Exception) -> None:
    """Include failures before DuckDB opens a flight."""
    if info := _current.get():
        info["error"] = str(error)
