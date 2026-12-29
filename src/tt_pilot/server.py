"""Show flights in a browser: the tables and questions of `tt-pilot query`, and the timeline in Perfetto."""

import contextlib
import errno
import json
import math
import mimetypes
import socket
import urllib.request
import zipfile
from importlib.metadata import version
from pathlib import Path
from typing import Any, override

import duckdb
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from tt_pilot import card, compare, database, perfetto, warm
from tt_pilot.cores import leave_step_core
from tt_pilot.flight import Flight

ROWS = 5000
VERSION = f"tt-pilot {version('tt-pilot')}"
OUTPUT_BYTES = 1_000_000
WEB = Path(__file__).parent / "web"
# Perfetto reads the colors when it starts, and would show a banner about cookies that this copy never sets.
PERFETTO = """<!doctype html>
<title>Perfetto</title>
<script>
  const settings = JSON.parse(localStorage.getItem("perfettoSettings") ?? "{}");
  settings.theme = localStorage.getItem("theme") ?? "light";
  localStorage.setItem("perfettoSettings", JSON.stringify(settings));
  localStorage.setItem("cookieAck", "true");
  location.replace($ADDRESS);
</script>
"""


def serve(path: str, port: int) -> None:
    """Serve until Ctrl-C. A server that already runs on the port serves the page as well."""
    address = f"http://127.0.0.1:{port}"
    link = f"{address}{path}"
    with (
        contextlib.suppress(OSError),
        urllib.request.urlopen(f"{address}/api/version", timeout=1) as other,  # noqa: S310
    ):
        if other.read() == VERSION.encode():
            print(link, flush=True)  # noqa: T201 - the link to open
            card.say("another `tt-pilot serve` answers there already")
            return
    leave_step_core()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    with socket.socket() as sock, contextlib.suppress(KeyboardInterrupt):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            problem = f"another program or an old `tt-pilot serve` uses port {port}. Stop it, or choose another --port"
            raise LookupError(problem) from None
        print(link, flush=True)  # noqa: T201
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


def _select(request: Request) -> str | list[Flight]:
    """Return the flights that the address names. A page of another site would leave questions, so refuse it."""
    if request.headers.get("sec-fetch-site", "none") not in {"none", "same-origin"}:
        raise LookupError("only the page of tt-pilot may ask")
    names = request.path_params["flights"]
    return names if names == "all" else Flight.select(names)


def _one(request: Request) -> Flight:
    flights = _select(request)
    if isinstance(flights, str) or len(flights) != 1:
        raise LookupError("choose one flight")
    return flights[0]


def _flights(_: Request) -> Response:
    rows = [flight.row() | {"recorded": flight.recorded} for flight in Flight.all()]
    return _json({"card": card.status(), "warm": warm.resident() is not None, "flights": rows})


def _flight(request: Request) -> Response:
    flight = _one(request)
    diff = flight.path / "source.diff"
    about = {"hang": flight.hang, "recorded": flight.recorded}
    about |= {"environment": flight.environment, "output": flight.output.exists()}
    about |= {"source_diff": diff.read_text(errors="replace") if diff.exists() else ""}
    about |= {"trials": [trial.row() for trial in flight.trials()]}
    return _json(flight.row() | about)


async def _note(request: Request) -> Response:
    flight = _one(request)
    if flight.active:
        raise LookupError("write the note when the flight ended")
    flight.revise(note=(await request.body()).decode())
    return _json({"note": flight.note})


def _tables(request: Request) -> Response:
    return _json(database.tables(_select(request)))


def _query(request: Request) -> Response:
    return _json(
        database.ask(
            _select(request),
            request.query_params["sql"],
            limit=ROWS,
            browser=True,
            keep="unasked" not in request.query_params,
        )
    )


def _compare(request: Request) -> Response:
    """Compare the runs of a comparison, or other flights with the first one."""
    by = request.query_params.get("by", "label")
    if by not in compare.PARTS:
        raise LookupError(f"compare by {', '.join(compare.PARTS)}")
    base, *others = Flight.select(request.path_params["flights"])
    sides = {compare.BASE: [base]} | {str(flight.number): [flight] for flight in others}
    found = compare.compare(sides if others else compare.trials(base), by)
    return _json([dict(zip(found["columns"], row, strict=True)) for row in found["rows"]])


def _history(request: Request) -> Response:
    """Return what was asked and answered, without a new line about this very question."""
    with database.open_flights(_select(request), "history") as db:
        found = db.execute("FROM history ORDER BY asked DESC")
        names = [column[0] for column in found.description or []]
        rows = [dict(zip(names, row, strict=True)) for row in found.fetchall()]
    # The whole answer comes when somebody looks at it.
    full = request.query_params.get("asked")
    if full:
        return _json(next(row for row in rows if str(row["asked_realtime_ns"]) == full))
    return _json([{k: v for k, v in row.items() if k not in {"rows", "printed"}} for row in rows])


def _output(request: Request) -> Response:
    file = _one(request).output
    if not file.exists():
        return PlainTextResponse("")
    with file.open("rb") as log:
        log.seek(max(0, (size := file.stat().st_size) - OUTPUT_BYTES))
        text = log.read().decode(errors="replace")
    return PlainTextResponse(text, headers={"X-Left-Out": str(max(0, size - OUTPUT_BYTES))})


def _timeline(request: Request) -> Response:
    """Go to Perfetto, which asks for the trace itself and shows its progress."""
    address = perfetto.address(_one(request), request.query_params, str(request.base_url))
    return HTMLResponse(PERFETTO.replace("$ADDRESS", json.dumps(address)))


def _trace(request: Request) -> Response:
    flight, query = _one(request), request.query_params
    begin, end = (float(query[key]) if query.get(key) else None for key in ("from", "to"))
    return FileResponse(
        perfetto.trace(flight, begin, end, str(request.base_url)), media_type="application/zstd"
    )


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


def _nothing(_: Request) -> Response:
    return Response(status_code=404)


class _Assets(StaticFiles):
    """Files whose names stay the same in every version, so a browser has to ask whether they changed."""

    @override
    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _page(_: Request) -> Response:
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})


def _problem(_: Request, error: Exception) -> Response:
    return PlainTextResponse(str(error), status_code=400)


app = Starlette(
    routes=[
        Route("/api/version", _version),
        Route("/api/flights", _flights),
        Route("/api/{flights}", _flight),
        Route("/api/{flights}/note", _note, methods=["PUT"]),
        Route("/api/{flights}/tables", _tables),
        Route("/api/{flights}/query", _query),
        Route("/api/{flights}/compare", _compare),
        Route("/api/{flights}/history", _history),
        Route("/api/{flights}/output", _output),
        Route("/api/{flights}/perfetto/{name}", _trace),
        Route("/api/{path:path}", _nothing),
        Mount("/assets", _Assets(directory=WEB / "assets", check_dir=False)),
        Route("/perfetto/{path:path}", _perfetto),
        Route("/{flights}/perfetto", _timeline),
        Route("/{path:path}", _page),
    ],
    # Another site could point its name at this address and read the answers.
    middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])],
    exception_handlers=dict.fromkeys((LookupError, ValueError, OSError, duckdb.Error), _problem),
)
