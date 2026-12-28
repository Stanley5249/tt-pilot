"""What people and agents did with tt-pilot, and what they saw.

A command that makes a flight is a flight. Every other command, and every query from the browser, is a line in the
``history.jsonl`` of the flight that it is about, or of the account when it is about none or several. A line is what
happened: who asked, what, the answer that they got, and how long it took. Nobody guesses why they asked.
"""

import json
import time
from pathlib import Path

import duckdb

from tt_pilot.flight import Flight, caller, home, locked

FIELDS = {
    "asked_realtime_ns": "BIGINT",
    "agent": "VARCHAR",
    "by": "VARCHAR",
    "session": "VARCHAR",
    "command": "VARCHAR",
    "arguments": "VARCHAR[]",
    "directory": "VARCHAR",
    "flights": "INTEGER[]",
    "sql": "VARCHAR",
    "ms": "DOUBLE",
    "row_count": "BIGINT",
    "more": "BOOLEAN",
    "error": "VARCHAR",
    "columns": "VARCHAR[]",
    "types": "VARCHAR[]",
    "rows": "JSON",
    "output": "VARCHAR",
    "parameters": "JSON",
}


def remember(flights: list[Flight], **entry: object) -> None:
    """Add one line. Whoever reads the flight next sees it."""
    agent, session = caller()
    line = {
        "asked_realtime_ns": time.time_ns(),
        "agent": agent,
        "session": session,
        "directory": str(Path.cwd()),
        "flights": [flight.number for flight in flights],
    } | entry
    folder = flights[0].path if len(flights) == 1 else home()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked(folder), (folder / "history.jsonl").open("a", newline="\n") as file:
        file.write(json.dumps(line, default=str) + "\n")


def attach(db: duckdb.DuckDBPyConnection, flights: list[Flight], *, everything: bool) -> None:
    """Create the table `history` with the lines about some flights, or with all lines."""
    # Before 0.4, each flight had its queries alone, and those of 0.2 came in a file of their own.
    names = ("history.jsonl", "queries.jsonl", "imported.jsonl")
    files = [file for f in flights for name in names if (file := f.path / name).exists()]
    if (shared := home() / "history.jsonl").exists():
        files.append(shared)
    empty = ", ".join(f'NULL::{kind} AS "{name}"' for name, kind in FIELDS.items())
    source = f"(SELECT NULL AS filename, {empty} WHERE false)"
    if files:
        paths = [str(file) for file in files]
        longest = 2**20  # DuckDB takes several times this size for each of its threads
        for file in files:
            with file.open("rb") as lines:
                longest = max(longest, *map(len, lines), 0)
        source = f"read_ndjson({paths!r}, filename = true, columns = {FIELDS}, maximum_object_size = {longest})"
    numbers = [flight.number for flight in flights]
    db.execute(f"""CREATE TEMP VIEW history AS
SELECT * REPLACE (if(flight IS NOT NULL AND len(coalesce(flights, [])) = 0, [flight], flights) AS flights) FROM (SELECT coalesce(try_cast(regexp_extract(filename, '/flights/(\\d+)/[^/]*$', 1) AS INTEGER), if(len(flights) = 1, flights[1], NULL)) AS flight,
  make_timestamp(asked_realtime_ns // 1000 + {time.localtime().tm_gmtoff * 10**6}) AS asked, coalesce(command, 'query') AS command,
  coalesce(agent, "by") AS agent, * EXCLUDE (filename, command, agent, "by", output), output AS printed FROM {source})
{"" if everything else f"WHERE list_has_any(list_prepend(flight, flights), {numbers!r}::INTEGER[])"}""")
