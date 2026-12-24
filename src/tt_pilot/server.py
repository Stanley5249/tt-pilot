"""The local web page: the list of flights, and each flight in Perfetto.

Perfetto is a web page of its own. Ours holds it in a frame and hands it the trace, so nothing leaves this machine and any
forwarded port works. The first command that shows a link starts the server, which then stays in the background.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, override
from urllib.parse import parse_qs, urlsplit

import duckdb

from tt_pilot import client, hang, perfetto
from tt_pilot.cores import leave_step_core
from tt_pilot.recording import Recording, flights

PORT = 9002  # Perfetto itself asks port 9001 for a trace processor
ADDRESS = f"http://127.0.0.1:{PORT}"
IDLE = 12 * 3600  # seconds without a request after which the server ends
PACKAGE = Path(__file__).parent


def build() -> str:
    """Return what tells this version of the code from others, also between environments."""
    digest = hashlib.sha256()
    for file in sorted(PACKAGE.rglob("*")):
        if file.suffix in {".py", ".sql", ".html"}:
            digest.update(file.read_bytes())
    return digest.hexdigest()[:12]


def ensure() -> str:
    """Start the server unless one with this code runs, and return its address."""
    file = client.home() / "server"
    wanted = build()
    with contextlib.suppress(OSError, ValueError):
        pid, code = file.read_text().split()
        if client.alive(pid):
            if code == wanted:
                return ADDRESS
            os.kill(int(pid), signal.SIGTERM)
            while client.alive(pid):
                time.sleep(0.02)
    with (client.home() / "server.log").open("a") as log:
        process = subprocess.Popen(
            [sys.executable, "-P", "-m", "tt_pilot.server"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            cwd="/",
        )
    while process.poll() is None:
        with contextlib.suppress(OSError), urllib.request.urlopen(f"{ADDRESS}/build") as answer:  # noqa: S310
            if answer.read().decode() == wanted:
                file.write_text(f"{process.pid} {wanted}", newline="\n")
                return ADDRESS
        time.sleep(0.05)
    raise LookupError(
        f"the web page did not start, see {client.home() / 'server.log'}. Another program may use port {PORT}"
    )


def listed() -> Iterator[dict[str, Any]]:
    """Return what the list shows of each flight, the newest first."""
    for path in reversed(flights()):
        try:
            flight = Recording.load(path / "run.json")
        except (LookupError, FileNotFoundError):  # of another version, or it began just now
            continue
        yield {
            "flight": int(path.name),
            "started": flight.started_realtime_ns // 10**6,
            "started_ns": flight.started_ns,
            "seconds": (flight.ended_ns or time.monotonic_ns()) / 1e9 - flight.started_ns / 1e9,
            "directory": flight.directory,
            "project": Path(flight.directory).name,
            "command": flight.title,
            "title": flight.short_title,
            "note": flight.note,
            "status": flight.status,
            "result": flight.result,
            "moments": flight.moments,
            "recorded": flight.status == "running" or (path / "records").is_dir(),
            "hung": (path / "hang" / hang.REPORT).exists(),
        }


class Server(ThreadingHTTPServer):
    """Answer only this machine, and end when nobody asks any more."""

    daemon_threads = True

    def __init__(self, port: int = PORT) -> None:
        """Take the port."""
        super().__init__(("127.0.0.1", port), Handler)
        self.asked = time.monotonic()

    @override
    def service_actions(self) -> None:
        if time.monotonic() - self.asked > IDLE:
            threading.Thread(target=self.shutdown).start()
            self.asked = time.monotonic()


class Handler(BaseHTTPRequestHandler):
    """Serve the pages and the data of flights, and nothing else of the folder."""

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep the log for errors."""

    def do_GET(self) -> None:
        """Answer one request."""
        if isinstance(self.server, Server):
            self.server.asked = time.monotonic()
        url = urlsplit(self.path)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            try:
                self._answer(url.path, parse_qs(url.query))
            except (LookupError, ValueError, FileNotFoundError, duckdb.Error) as error:
                self._send(str(error).encode(), "text/plain", HTTPStatus.NOT_FOUND)

    def _answer(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/":
            self._send((PACKAGE / "web/list.html").read_bytes(), "text/html")
        elif path == "/build":
            self._send(build().encode(), "text/plain")
        elif path == "/flights":
            self._send(json.dumps(list(listed())).encode(), "application/json")
        elif match := re.fullmatch(r"/(\d+)(/[a-z0-9.-]*)?", path):
            self._flight(Recording.find(match[1]), match[2] or "", query)
        else:
            raise LookupError(f"no page {path}")

    def _flight(self, flight: Recording, what: str, query: dict[str, list[str]]) -> None:
        if not what:
            self._send((PACKAGE / "web/flight.html").read_bytes(), "text/html")
        elif what == "/hang":
            report = json.loads((flight.path / "hang" / hang.REPORT).read_text())
            self._send(report["summary"].encode(), "text/plain")
        elif what == "/timeline":
            begin, end = (
                float(query[name][0]) if name in query else None for name in ("from", "to")
            )
            home = f"http://{self.headers.get('Host', '')}"
            file, exported = perfetto.trace(flight, begin, end, home)
            answer = {
                "title": f"{flight.path.name} {flight.short_title}",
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


if __name__ == "__main__":
    leave_step_core()  # before DuckDB starts its threads
    with Server() as server:
        server.serve_forever()
