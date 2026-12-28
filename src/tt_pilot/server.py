"""Show flights in a browser: the same tables and questions as `tt-pilot query`, and the timeline in Perfetto."""

import contextlib
import json
import math
import mimetypes
import socket
import textwrap
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import duckdb
import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import QueryParams
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from tt_pilot import card, compare, database, perfetto
from tt_pilot.cores import leave_step_core
from tt_pilot.flight import Flight, locked

ROWS = 500
VERSION = "tt-pilot 0.3"
OUTPUT_BYTES = 200_000
WEB = Path(__file__).parent / "web"


def serve(path: str, port: int) -> None:
    """Serve until Ctrl-C. A server that already runs on the port serves the page as well."""
    address = f"http://127.0.0.1:{port}"
    print(f"{address}{path}", flush=True)  # noqa: T201
    with (
        contextlib.suppress(OSError),
        urllib.request.urlopen(f"{address}/api/version", timeout=1) as other,  # noqa: S310
    ):
        if other.read() == VERSION.encode():
            card.say("another `tt-pilot serve` answers there already")
            return
    leave_step_core()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    with socket.socket() as sock, contextlib.suppress(KeyboardInterrupt):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        uvicorn.Server(config).run(sockets=[sock])


def _json(value: object) -> Response:
    # Browsers have no number for NaN or infinity, and round integers above 2^53, such as program hashes.
    text = json.dumps(_plain(value), default=str)
    return Response(text, media_type="application/json", headers={"Cache-Control": "no-store"})


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return str(value) if isinstance(value, int) and abs(value) > 2**53 else value


def _about(flight: Flight) -> dict[str, Any]:
    keys = (
        "command",
        "directory",
        "commit",
        "dirty",
        "parent",
        "level",
        "exit_code",
        "expired",
        "started_ns",
        "ended_ns",
        "environment",
    )
    more = {key: getattr(flight, key) for key in keys}
    return (
        flight.summary()
        | more
        | {
            "title": flight.title,
            "hang": flight.hang,
            "path": str(flight.path),
            "recorded": flight.recorded,
        }
    )


def _flights(_: Request) -> Response:
    flights = [flight.summary() | {"recorded": flight.recorded} for flight in Flight.all()]
    return _json({"card": card.status(), "flights": flights})


async def _note(request: Request) -> Response:
    _refuse_others(request)
    flight = Flight.find(request.path_params["flight"])
    if flight.active:
        raise LookupError("write the note when the flight ended")
    note = (await request.body()).decode()
    with locked(flight.path):
        flight.revise(note=note)
    return _json(_about(flight))


def _refuse_others(request: Request) -> None:
    """Refuse a request that a page of another site makes. Even one whose answer it cannot read would leave a question."""
    if request.headers.get("sec-fetch-site", "none") not in {"none", "same-origin"}:
        raise LookupError("only the page of tt-pilot may ask")


def _flight(request: Request) -> Response:
    _refuse_others(request)
    name, what = request.path_params["flight"], request.path_params.get("what", "")
    flight = None if name == "all" else Flight.find(name)
    query = request.query_params
    if what == "tables":
        return _json(database.catalog(flight))
    if what == "query":
        return _json(
            database.ask(flight, query["sql"], limit=ROWS, readonly=True, keep="keep" in query)
        )
    if not flight:
        raise LookupError("choose a flight")
    if what == "output":
        return PlainTextResponse(_output(flight, query.get("trial")))
    answers = {
        "": lambda: _about(flight),
        "summary": lambda: database.summary(flight),
        "compare": lambda: _compare(flight, query),
        "timeline": lambda: _timeline(flight, query, str(request.base_url).rstrip("/")),
    }
    return _json(answers[what]())


def _compare(flight: Flight, query: QueryParams) -> list[dict[str, Any]]:
    base = [Flight.find(number) for number in query["base"].split(",")]
    chip, by = int(query.get("chip", "0")), query.get("by", "op")
    return compare.flights(base, [flight], chip=chip, by=by)


def _output(flight: Flight, trial: str | None) -> str:
    file = flight.path / "trials" / f"{int(trial)}.log" if trial else flight.output
    if not file.exists():
        return ""
    with file.open("rb") as log:
        log.seek(max(0, file.stat().st_size - OUTPUT_BYTES))
        return log.read().decode(errors="replace")


def _timeline(flight: Flight, query: QueryParams, server: str) -> dict[str, Any]:
    begin, end = (float(query[key]) if query.get(key) else None for key in ("from", "to"))
    if any(t is not None and not 0 <= t < math.inf for t in (begin, end)) or (
        end is not None and end <= (begin or 0)
    ):
        raise LookupError("a timeline needs seconds of the flight, and its end after its start")
    file, exported = perfetto.trace(flight, begin, end, server)
    note = textwrap.shorten(flight.note or flight.title, 64, placeholder="...")
    return {
        "left_out": exported.left_out,
        "title": f"{flight.number} {note}",
        "address": perfetto.address(exported, "/perfetto"),
        "trace": f"/api/{flight.number}/trace/{file.name}",
    }


def _trace(request: Request) -> Response:
    file = Flight.find(request.path_params["flight"]).path / request.path_params["file"]
    if not (file.name.startswith("trace-") and file.is_file()):
        raise LookupError("no such timeline")
    return FileResponse(file, media_type="application/zstd")


def _perfetto(request: Request) -> Response:
    name = request.path_params["path"] or "index.html"
    # Read an exact archive member. No extraction or writable cache is needed.
    with zipfile.ZipFile(WEB / "perfetto-ui.zip") as archive:
        try:
            data = archive.read(name)
        except KeyError:
            return Response(status_code=404)
    # The upstream build also loads analytics. Keep the viewer and its workers local.
    policy = (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' blob:; "
        "style-src 'self' 'unsafe-inline'; worker-src 'self' blob:; img-src 'self' data: blob:; "
        "font-src 'self' data:; connect-src 'self' blob: data:; object-src 'none'"
    )
    kind = mimetypes.guess_type(name)[0]
    return Response(data, media_type=kind, headers={"Content-Security-Policy": policy})


def _version(_: Request) -> Response:
    return PlainTextResponse(VERSION)


def _page(request: Request) -> Response:
    name = "timeline.html" if request.url.path.endswith("/timeline") else "index.html"
    return FileResponse(WEB / name, headers={"Cache-Control": "no-cache"})


def _problem(_: Request, error: Exception) -> Response:
    return PlainTextResponse(str(error), status_code=400)


app = Starlette(
    routes=[
        Route("/api/version", _version),
        Route("/api/flights", _flights),
        Route("/api/{flight}/note", _note, methods=["PUT"]),
        Route("/api/{flight}/trace/{file}", _trace),
        Route("/api/{flight}", _flight),
        Route("/api/{flight}/{what}", _flight),
        Mount("/static", StaticFiles(directory=WEB)),
        Route("/perfetto/{path:path}", _perfetto),
        Route("/{flight:int}/timeline", _page),
        Route("/{flight}", _page),
        Route("/", _page),
    ],
    # Another site could point its name at this address and read the answers.
    middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])],
    exception_handlers=dict.fromkeys((LookupError, ValueError, OSError, duckdb.Error), _problem),
)
