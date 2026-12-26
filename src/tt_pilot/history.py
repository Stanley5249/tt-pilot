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
from functools import partial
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
        yield db


def _json(value: object) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def _save(event: dict[str, Any], result: object = None) -> None:
    try:
        payload = None if result is None else zlib.compress(_json(result).encode(), 1)
        with _database() as db:
            db.execute("INSERT INTO events(metadata,payload) VALUES (?,?)", (_json(event), payload))
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as error:
        _log.warning("Could not save tt-pilot history: %s", error)


@contextmanager
def command(argv: list[str], tree: Path | None = None) -> Generator[dict[str, Any]]:
    """Group the queries and flights of one invocation."""
    info = _context(argv, tree)
    token = _current.set(info)
    try:
        yield info
    finally:
        _current.reset(token)
        _save(info | {"kind": "command", "finished": time.time_ns()})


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


def open_history() -> duckdb.DuckDBPyConnection:
    """Read a snapshot of the index. Inflate only requested results."""

    def payload(event_id: int) -> str | None:
        with _database() as db:
            row = db.execute("SELECT payload FROM events WHERE id=?", (event_id,)).fetchone()
        return zlib.decompress(row[0]).decode() if row and row[0] else None

    with _database() as index:
        entries = [
            f'{{"id":{i},"meta":{meta}}}'
            for i, meta in index.execute("SELECT id,metadata FROM events")
        ]
    db = duckdb.connect()
    db.create_function("payload", payload, ["BIGINT"], "VARCHAR", null_handling=SPECIAL)
    db.execute(
        "CREATE TABLE events AS SELECT (value->>'id')::BIGINT id, value->'meta' AS meta FROM json_each(?)",
        ["[" + ",".join(entries) + "]"],
    )
    db.execute(files("tt_pilot").joinpath("sql/history.sql").read_text())
    return db


class Connection:
    """Record each submitted SQL statement once, including rows the caller never fetches."""

    def __init__(self, db: duckdb.DuckDBPyConnection, recording: Recording | None = None) -> None:
        """Wrap a DuckDB connection, including one opened outside tt-pilot."""
        self.db = db
        self.recording = recording
        self.info = (_current.get() or _context(sys.argv)).copy()
        if recording:
            self.info = self.info | {
                "flight": str(recording.path.resolve()),
                "flight_started": recording.started_realtime_ns,
                "flight_project": recording.repository or None,
                "flight_directory": recording.directory,
            }
        self.batch: list[tuple[Any, ...]] | None = None
        self.held: duckdb.DuckDBPyRelation | None = None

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

    def _source(self, name: str, *args: object, **kwargs: object) -> duckdb.DuckDBPyRelation:
        with self._query(None, {"args": args, "kwargs": kwargs}, name) as event:
            self.db.complete()
            relation = getattr(self.db, name)(*args, **kwargs)
            event["sql"] = relation.sql_query()
            return self._hold(relation, event)

    def cursor(self) -> "Connection":
        """Open another cursor on the same flight."""
        child = Connection(self.db.cursor(), self.recording)
        child.info = self.info
        return child

    duplicate = cursor

    @contextmanager
    def _query(
        self, query: str | duckdb.Statement | None, parameters: object, method: str
    ) -> Generator[dict[str, Any]]:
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
            rows = event.pop("rows", None)
            if rows is not None:
                event["row_count"] = len(rows)
            _save(event, rows)

    def sql(
        self, query: str | duckdb.Statement, alias: str = "", params: object = None
    ) -> duckdb.DuckDBPyRelation | None:
        """Return a relation over exactly the rows saved in history."""
        return self._submit(query, alias, params, "sql")

    def _submit(
        self, query: str | duckdb.Statement, alias: str, params: object, method: str
    ) -> duckdb.DuckDBPyRelation | None:
        with self._query(query, params, method) as event:
            self.db.complete()
            relation = self.db.sql(query, alias=alias, params=params)
            if relation is None:
                return None
            held = self._hold(relation, event)
            if method == "execute":
                self.db.execute(held.sql_query())
            return held

    @staticmethod
    def _hold(relation: duckdb.DuckDBPyRelation, event: dict[str, Any]) -> duckdb.DuckDBPyRelation:
        held = relation.materialize()
        event["columns"] = [(col[0], str(col[1])) for col in held.description]
        event["rows"] = held.fetchall()
        return held

    query = from_query = sql

    def execute(self, query: str | duckdb.Statement, parameters: object = None) -> Self:
        """Leave the saved result available through DuckDB's fetch methods."""
        self.batch = None
        self.held = self._submit(query, "", parameters, "execute")
        return self

    def executemany(self, query: str | duckdb.Statement, parameters: object = None) -> Self:
        """Keep the batch and its final result together."""
        with self._query(query, parameters, "executemany") as event:
            self.db.complete()
            self.batch = None
            self.db.executemany(query, parameters)
            event["columns"] = [(col[0], str(col[1])) for col in self.db.description or ()]
            self.batch = self.db.fetchall()
            event["rows"] = self.batch
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return all remaining rows."""
        if self.batch is None:
            return self.db.fetchall()
        rows = self.batch
        self.batch = []
        return rows

    def fetchone(self) -> tuple[Any, ...] | None:
        """Return the next row."""
        if self.batch is None:
            return self.db.fetchone()
        return self.batch.pop(0) if self.batch else None

    def fetchmany(self, size: int = 1) -> list[tuple[Any, ...]]:
        """Return up to size rows."""
        if self.batch is None:
            return self.db.fetchmany(size)
        rows, self.batch = self.batch[:size], self.batch[size:]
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
