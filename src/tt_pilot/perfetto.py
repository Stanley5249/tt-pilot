"""Show the timeline of a recording in Perfetto.

Perfetto is a web page. It reads a trace itself only from port 9001 of the browser's machine, so our own page holds
Perfetto in a frame and hands it the trace. That works through any port. The trace stays between this server and the browser.
"""

import html
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import duckdb

UI = "https://ui.perfetto.dev"
PORT = 9001
TRACE = "trace.json.gz"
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
frame.src = ui;
</script>
"""


def export(
    db: duckdb.DuckDBPyConnection,
    file: Path,
    *,
    from_s: float | None = None,
    to_s: float | None = None,
    cores: bool = False,
) -> None:
    """Write the part between two times, in seconds after the first event, as a compressed trace."""
    [(first, last)] = db.execute("""SELECT min(start_ns), max(coalesce(end_ns, start_ns)) FROM
        (SELECT start_ns, end_ns FROM timeline UNION ALL SELECT start_ns, end_ns FROM counters)""").fetchall()
    if first is None:
        raise LookupError("the recording has no events")
    start = first if from_s is None else first + round(from_s * 1e9)
    end = last if to_s is None else first + round(to_s * 1e9)
    db.execute(
        f"COPY (FROM perfetto({start}, {end}, with_cores := {cores})) TO '{file}' (FORMAT json, ARRAY true, COMPRESSION gzip)"
    )


class _Handler(SimpleHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep the terminal for the link."""


def server(folder: Path, title: str, port: int = PORT) -> ThreadingHTTPServer:
    """Offer a page that opens the trace of a folder."""
    page = PAGE.format(title=html.escape(title), ui=UI, trace=TRACE)
    (folder / "index.html").write_text(page, encoding="utf-8", newline="\n")
    return ThreadingHTTPServer(("127.0.0.1", port), partial(_Handler, directory=folder))
