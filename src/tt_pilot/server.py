"""Browse local flights and pass traces to Perfetto through the browser."""

import contextlib
import json
import math
import mimetypes
import re
import sqlite3
import textwrap
import zipfile
from pathlib import Path
from typing import Any

import duckdb
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from tt_pilot import hang, perfetto
from tt_pilot.cores import leave_step_core
from tt_pilot.evidence import open_evidence, rows_from
from tt_pilot.history import browser, open_history
from tt_pilot.recording import Recording, history

PORT = 9002  # Perfetto itself asks port 9001 for a trace processor
ADDRESS = f"http://127.0.0.1:{PORT}"
PAGE_ROWS = 500
WEB = Path(__file__).parent / "web"


def check_range(begin: float | None, end: float | None) -> None:
    """Reject a range that cannot select a part of the timeline."""
    if any(t is not None and (not math.isfinite(t) or t < 0) for t in (begin, end)):
        raise LookupError("use nonnegative seconds for --from and --to")
    if end is not None and end <= (begin or 0):
        raise LookupError("--to must be later than the start")


def serve(path: str) -> None:
    """Keep the page available until Ctrl+C."""
    leave_step_core()
    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, workers=1, log_level="warning")
    with config.bind_socket() as sock, contextlib.suppress(KeyboardInterrupt):
        print(f"{ADDRESS}{path}", flush=True)  # noqa: T201
        uvicorn.Server(config).run(sockets=[sock])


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


def _page(_: Request) -> FileResponse:
    return FileResponse(WEB / "app/index.html", headers={"Cache-Control": "no-store"})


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
    return Response(
        data, media_type=mimetypes.guess_type(name)[0], headers={"Content-Security-Policy": policy}
    )


def _result(request: Request) -> Response:
    with open_history() as db:
        row = db.execute(
            "SELECT result_columns, result(id), fully_read FROM history WHERE id = ? AND kind = 'query'",
            [request.path_params["event"]],
        ).fetchone()
    if not row or not row[1]:
        return PlainTextResponse("No saved result.", status_code=404)
    data = json.loads(row[1])
    return JSONResponse(
        {
            "columns": [pair[0] for pair in json.loads(row[0] or "[]")],
            "rows": data[:PAGE_ROWS],
            "more": len(data) > PAGE_ROWS or not row[2],
        },
        headers={"Cache-Control": "no-store"},
    )


def _activity(_: Request) -> JSONResponse:
    with open_history(recent=PAGE_ROWS) as db:
        events = rows_from(
            db.execute("""
            SELECT id, command_id, (meta->>'started')::BIGINT // 1000000 AS started, kind, agent, source,
                CASE WHEN source IN ('CLI','Browser') OR kind='command' THEN argv->>0
                     WHEN ends_with(argv->>0, '/server.py') THEN 'server' END AS action,
                regexp_extract(flight, '[^/]+$') AS flight,
                request, sql, row_count, error, exit_code, round(elapsed_ms, 2) AS elapsed_ms
            FROM history ORDER BY id DESC
        """)
        )
    return JSONResponse(events, headers={"Cache-Control": "no-store"})


def _flights(_: Request) -> JSONResponse:
    return JSONResponse([summary(f) for f in history()[0]], headers={"Cache-Control": "no-store"})


def _query(flight: Recording, name: str) -> Response:
    with open_evidence(flight) as db:
        overview = name == "overview"
        if overview:
            name = (
                "first_token"
                if db.execute(
                    "SELECT 1 FROM tokens JOIN request_life USING (pid, request) WHERE ready_ns IS NOT NULL AND arrived_ns IS NOT NULL LIMIT 1"
                ).fetchone()
                else "moments"
            )
        catalog = rows_from(
            db.execute(
                "FROM help WHERE len(parameters) = 0 OR name IN ('slow_replays', 'costs', 'bounds', 'limits', 'marks', 'trace_ops') ORDER BY name"
            )
        )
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
            "view": name,
            "warnings": rows_from(db.execute("FROM health WHERE grade <> 'ok'"))
            if overview
            else [],
            "columns": names,
            "meanings": [meanings.get(n) for n in names],
            "rows": data[:PAGE_ROWS],
            "more": len(data) > PAGE_ROWS,
            "started": flight.started_ns,
            "headline": flight.headline,
        }
    return Response(json.dumps(result, default=str), media_type="application/json")


def _flight(request: Request) -> Response:
    flight = Recording.find(str(request.path_params["number"]))
    what = request.path_params.get("action", "")
    query = request.query_params
    if not what:
        timeline = query.keys() & {"from", "to", "timeline"}
        return FileResponse(WEB / "flight.html") if timeline else _page(request)
    if what == "summary":
        return JSONResponse(summary(flight))
    if what == "query":
        name = query.get("view", "moments")
        with browser(what, flight, name):
            return _query(flight, name)
    if what == "hang":
        report = json.loads((flight.path / "hang" / hang.REPORT).read_text())
        return PlainTextResponse(report["summary"])
    if what in {"timeline", "download"}:
        begin, end = (float(query[name]) if name in query else None for name in ("from", "to"))
        check_range(begin, end)
        home = str(request.base_url).rstrip("/") if what == "timeline" else ""
        with browser(what, flight, None):
            file, exported = perfetto.trace(flight, begin, end, home)
        label = (flight.note or "").strip() or flight.short_title
        answer = {
            "left_out": exported.left_out,
            "opener": perfetto.opener(exported) if what == "download" else None,
            "title": f"{flight.path.name} {textwrap.shorten(label, width=64, placeholder='...')}",
            "address": perfetto.address(exported, "/perfetto"),
            "trace": f"/{flight.path.name}/{file.name}",
        }
        return JSONResponse(answer)
    if re.fullmatch(r"trace-[0-9a-f]+\.pftrace\.zst", what):
        file = flight.path / what
        if file.is_file():
            return FileResponse(file, media_type="application/zstd")
    raise LookupError("no such flight resource")


def _local(request: Request) -> Response:
    try:
        response = _flight(request)
    except (LookupError, ValueError, FileNotFoundError, duckdb.Error, sqlite3.Error) as error:
        return PlainTextResponse(str(error), status_code=404)
    response.headers["Cache-Control"] = "no-store"
    return response


app = Starlette(
    routes=[
        Route("/", _page),
        Route("/history", _page),
        Mount("/assets", StaticFiles(directory=WEB / "app/assets")),
        Route("/perfetto/{path:path}", _perfetto),
        Route("/activity/{event:int}", _result),
        Route("/activity", _activity),
        Route("/flights", _flights),
        Route("/{number:int}", _local),
        Route("/{number:int}/{action}", _local),
    ]
)
