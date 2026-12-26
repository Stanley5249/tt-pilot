"""Browse local flights and pass traces to Perfetto through the browser."""

import contextlib
import json
import math
import os
import re
import shutil
import textwrap
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, override
from urllib.parse import parse_qs, urlsplit

import duckdb

from tt_pilot import hang, perfetto
from tt_pilot.cores import leave_step_core
from tt_pilot.evidence import open_evidence, rows_from
from tt_pilot.recording import Recording, history

PORT = 9002  # Perfetto itself asks port 9001 for a trace processor
ADDRESS = f"http://127.0.0.1:{PORT}"
PAGE_ROWS = 500
PACKAGE = Path(__file__).parent


def check_range(begin: float | None, end: float | None) -> None:
    """Reject a range that cannot select a part of the timeline."""
    if any(t is not None and (not math.isfinite(t) or t < 0) for t in (begin, end)):
        raise LookupError("use nonnegative seconds for --from and --to")
    if end is not None and end <= (begin or 0):
        raise LookupError("--to must be later than the start")


def serve(path: str) -> None:
    """Keep the page available until Ctrl+C."""
    leave_step_core()
    with Server() as server, contextlib.suppress(KeyboardInterrupt):
        print(f"{ADDRESS}{path}", flush=True)  # noqa: T201
        server.serve_forever()


def summary(flight: Recording) -> dict[str, Any]:
    """Return the same flight details on the list and its own page."""
    row = flight.listing()
    return row | {
        "started_ns": flight.started_ns,
        "title": flight.short_title,
        "result": flight.result,
        "moments": flight.moments,
        "recorded": row["status"] == "running" or (flight.path / "records").is_dir(),
        "hung": (flight.path / "hang" / hang.REPORT).exists(),
    }


class Server(ThreadingHTTPServer):
    """Listen on loopback."""

    daemon_threads = True

    def __init__(self, port: int = PORT) -> None:
        """Take the port."""
        super().__init__(("127.0.0.1", port), Handler)


class Handler(BaseHTTPRequestHandler):
    """Serve the pages and the data of flights, and nothing else of the folder."""

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep the log for errors."""

    def do_GET(self) -> None:
        """Answer one request."""
        url = urlsplit(self.path)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            try:
                self._answer(url.path, parse_qs(url.query, keep_blank_values=True))
            except (LookupError, ValueError, FileNotFoundError, duckdb.Error) as error:
                self._send(str(error).encode(), "text/plain", HTTPStatus.NOT_FOUND)

    def _answer(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/":
            self._send((PACKAGE / "web/list.html").read_bytes(), "text/html")
        elif path == "/style.css":
            self._send((PACKAGE / "web/style.css").read_bytes(), "text/css")
        elif path == "/flights":
            self._send(json.dumps([summary(f) for f in history()[0]]).encode(), "application/json")
        elif match := re.fullmatch(r"/(\d+)(/[a-z0-9.-]*)?", path):
            self._flight(Recording.find(match[1]), match[2] or "", query)
        else:
            raise LookupError(f"no page {path}")

    def _flight(self, flight: Recording, what: str, query: dict[str, list[str]]) -> None:
        if not what:
            page = "flight" if query.keys() & {"from", "to", "timeline"} else "overview"
            self._send((PACKAGE / f"web/{page}.html").read_bytes(), "text/html")
        elif what == "/summary":
            self._send(json.dumps(summary(flight)).encode(), "application/json")
        elif what == "/query":
            with open_evidence(flight) as db:
                catalog = rows_from(
                    db.execute(
                        "FROM help WHERE len(parameters) = 0 OR name IN ('slow_replays', 'costs', 'bounds', 'limits', 'marks', 'trace_ops') ORDER BY name"
                    )
                )
                name = query.get("view", ["moments"])[0]
                permitted = {item["name"]: item["parameters"] for item in catalog}
                if name not in permitted or not re.fullmatch("[a-z0-9_]+", name):
                    raise LookupError(f"unknown view {name}")
                meanings = dict(db.execute("SELECT name, meaning FROM columns").fetchall())
                suffix = "()" if permitted[name] else ""
                cursor = db.execute(f'FROM "{name}"{suffix} LIMIT {PAGE_ROWS + 1}')
                names = [column[0] for column in cursor.description or ()]
                data = cursor.fetchall()
                result = {
                    "catalog": catalog,
                    "columns": names,
                    "meanings": [meanings.get(n) for n in names],
                    "rows": data[:PAGE_ROWS],
                    "more": len(data) > PAGE_ROWS,
                    "started": flight.started_ns,
                    "headline": flight.headline,
                }
            self._send(json.dumps(result, default=str).encode(), "application/json")
        elif what == "/hang":
            report = json.loads((flight.path / "hang" / hang.REPORT).read_text())
            self._send(report["summary"].encode(), "text/plain")
        elif what in {"/timeline", "/download"}:
            begin, end = (
                float(query[name][0]) if name in query else None for name in ("from", "to")
            )
            check_range(begin, end)
            home = f"http://{self.headers.get('Host', '')}"
            file, exported = perfetto.trace(flight, begin, end, home if what == "/timeline" else "")
            label = (flight.note or "").strip() or flight.short_title
            answer = {
                "left_out": exported.left_out,
                "opener": perfetto.opener(exported) if what == "/download" else None,
                "title": f"{flight.path.name} {textwrap.shorten(label, width=64, placeholder='...')}",
                "address": perfetto.address(exported),
                "trace": f"/{flight.path.name}/{file.name}",
            }
            self._send(json.dumps(answer).encode(), "application/json")
        elif re.fullmatch(r"/trace-[0-9a-f]+\.pftrace\.zst", what):
            with (flight.path / what[1:]).open("rb") as file:
                self._head("application/zstd", os.fstat(file.fileno()).st_size)
                shutil.copyfileobj(file, self.wfile, 1 << 20)
        else:
            raise LookupError(f"no page {what}")

    def _send(self, data: bytes, kind: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._head(kind, len(data), status)
        self.wfile.write(data)

    def _head(self, kind: str, size: int, status: HTTPStatus = HTTPStatus.OK) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind if "/zstd" in kind else f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
