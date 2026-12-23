"""Show the timeline of a recording in Perfetto.

Perfetto is a web page. It reads a trace itself only from port 9001 of the browser's machine, so our own page holds
Perfetto in a frame and hands it the trace. That works through any port. The trace stays between this server and the browser.
"""

import html
import json
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override
from urllib.parse import quote

import duckdb

UI = "https://ui.perfetto.dev"
PORT = 9001
TRACE = "trace.json.gz"
MOST = 4_000_000  # ops on cores. Perfetto needs half a minute and 4 GB for them
SQL = Path(__file__).parent / "sql" / "perfetto"
PAGE = """<!doctype html>
<meta charset="utf-8">
<title>{title}</title>
<style>body {{ margin: 0 }} iframe {{ display: block; border: 0; width: 100vw; height: 100vh }}</style>
<iframe></iframe>
<script>
const ui = "{ui}";
const frame = document.querySelector("iframe");
const trace = fetch("{trace}").then((answer) => answer.arrayBuffer());
let ping;
frame.onload = () => {{ ping = setInterval(() => frame.contentWindow.postMessage("PING", ui), 100); }};
addEventListener("message", async function ready(event) {{
  if (event.source !== frame.contentWindow || event.data !== "PONG") return;
  removeEventListener("message", ready);
  clearInterval(ping);
  const buffer = await trace;
  frame.contentWindow.postMessage({{ perfetto: {{ buffer, title: document.title }} }}, ui, [buffer]);
}});
frame.src = "{address}";
</script>
"""


@dataclass(frozen=True)
class Exported:
    """What the trace of a part holds."""

    tables: dict[str, str]
    """The queries that open as tabs, and their titles. Perfetto shows the last one."""
    view: tuple[int, int] | None
    """The time of the requests in nanoseconds of the trace, to skip the startup."""
    left_out: int
    """How many ops on cores an overview leaves out."""


def export(
    db: duckdb.DuckDBPyConnection,
    file: Path,
    *,
    from_s: float | None = None,
    to_s: float | None = None,
) -> Exported:
    """Write the part between two times, in seconds after the first event, as a compressed trace.

    A part with more than ``MOST`` ops on cores becomes an overview.
    """
    [(first, last)] = db.execute("""SELECT min(start_ns), max(coalesce(end_ns, start_ns)) FROM
        (SELECT start_ns, end_ns FROM timeline UNION ALL SELECT start_ns, end_ns FROM counters)""").fetchall()
    if first is None:
        raise LookupError("the recording has no events")
    start = first if from_s is None else first + round(from_s * 1e9)
    end = last if to_s is None else first + round(to_s * 1e9)
    [(ops, scopes)] = db.execute(
        "SELECT coalesce(sum(cores), 0)::BIGINT, count(scope) FROM ops WHERE end_ns >= $1 AND start_ns <= $2",
        [start, end],
    ).fetchall()
    view = db.execute(
        "SELECT greatest($1::BIGINT, min(start_ns)) - $3, least($2::BIGINT, max(end_ns)) - $3 FROM token_times WHERE coalesce(end_ns, start_ns) >= $1 AND start_ns <= $2 HAVING count(*) > 0",
        [start, end, first],
    ).fetchone()
    overview = ops > MOST
    db.execute(
        f"COPY (FROM perfetto({start}, {end}, overview := {overview})) TO '{file}' (FORMAT json, ARRAY true, COMPRESSION gzip)"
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
    if view:
        tables |= {
            "steps": "Engine steps",
            "waits": "Waits",
            "tokens": "Longest waits",
            "requests": "Requests",
        }
    return Exported(tables, view, ops if overview else 0)


def address(trace: Exported) -> str:
    """Return the page of Perfetto with the commands that open the tables and all groups but the cores."""
    commands = [
        {
            "id": "dev.perfetto.RunQueryAndShowTab",
            "args": [(SQL / f"{name}.sql").read_text(encoding="utf-8"), title],
        }
        for name, title in trace.tables.items()
    ]
    commands.append(
        {
            "id": "dev.perfetto.ExpandTracksByRegex",
            "args": [r"^(engine|host process|chip) \d+( \d+)?$"],
        }
    )
    view = f"&visStart={trace.view[0]}&visEnd={trace.view[1]}" if trace.view else ""
    return f"{UI}/#!/?startupCommands={quote(json.dumps(commands), safe='')}{view}"


class _Handler(SimpleHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep the terminal for the link."""


def server(folder: Path, title: str, trace: Exported, port: int = PORT) -> ThreadingHTTPServer:
    """Offer a page that opens the trace of a folder."""
    page = PAGE.format(title=html.escape(title), ui=UI, trace=TRACE, address=address(trace))
    (folder / "index.html").write_text(page, encoding="utf-8", newline="\n")
    return ThreadingHTTPServer(("127.0.0.1", port), partial(_Handler, directory=folder))
