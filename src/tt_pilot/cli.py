"""The tt-pilot command."""

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb

from tt_pilot import client, hang, perfetto, server
from tt_pilot.compare import Comparison
from tt_pilot.compare import __doc__ as compare_help
from tt_pilot.decide import NOISE_PERCENT, Least
from tt_pilot.evidence import open_evidence, open_recording
from tt_pilot.handover import hand_over
from tt_pilot.programs import by_command
from tt_pilot.programs import compare as compare_recordings
from tt_pilot.record import BUFFER_MB, attach, record
from tt_pilot.recording import Recording, flights, history, state
from tt_pilot.variants import EditError, Variant, grid

DISK_MB = 4096  # five minutes of a busy server
FAIR = 95  # percent of the records below which averages may mislead
LOG_ROWS = 20
type Rows = list[dict[str, Any]]

LIST = """
SELECT if(len(parameters) > 0, name || '(' || array_to_string(parameters, ', ') || ')', name) AS name, question FROM help"""
FLIGHT_HELP = "number, latest, or the path of a copied flight"


# -- output ------------------------------------------------------------------------------------


def _statement(db: duckdb.DuckDBPyConnection, query: str) -> str:
    """Complete a query without SELECT, which names a view or a macro."""
    first = re.match(r"\w+", query)
    if first and first[0].upper() not in {
        "SELECT",
        "FROM",
        "WITH",
        "DESCRIBE",
        "SUMMARIZE",
        "COPY",
    }:
        macros = db.execute(
            "SELECT function_name FROM duckdb_functions() WHERE NOT internal"
        ).fetchall()
        return f"FROM {query}()" if (query,) in macros else f"FROM {query}"
    return query


def fetch(db: duckdb.DuckDBPyConnection, query: str) -> Rows:
    """Run a query and return plain rows. A query without SELECT names a view or a macro."""
    cursor = db.execute(_statement(db, query))
    names = [column[0] for column in cursor.description or ()]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def columns(db: duckdb.DuckDBPyConnection, query: str) -> Rows:
    """Say what each column of a query means, without running it."""
    meanings = dict(db.execute("SELECT name, meaning FROM columns").fetchall())
    described = db.execute(f"DESCRIBE {_statement(db, query)}").fetchall()
    return [
        {"column": name, "type": kind, "meaning": meanings.get(name)}
        for name, kind, *_ in described
    ]


def show(rows: Rows, args: argparse.Namespace) -> None:
    """Print rows as JSON, or as aligned columns with numbers to the right without clipping values."""
    if args.json:
        print(json.dumps(rows, default=str))
        return
    shown = rows[: args.rows or None]
    names = list(dict.fromkeys(name for row in shown for name in row))
    if not names:
        print("no rows")
        return
    lines = [names, *(["-" if row.get(n) is None else str(row[n]) for n in names] for row in shown)]
    widths = [max(len(line[i]) for line in lines) for i in range(len(names))]
    numeric = [
        any(
            isinstance(row.get(n), (int, float)) and not isinstance(row.get(n), bool)
            for row in shown
        )
        for n in names
    ]
    for line in lines:
        cells = [
            cell.rjust(width) if right else cell.ljust(width)
            for cell, width, right in zip(line, widths, numeric, strict=True)
        ]
        cells[-1] = line[-1]  # nothing follows it
        print("  ".join(cells).rstrip())
    if len(rows) > len(shown):
        print(f"... {len(rows) - len(shown)} more rows; use --rows 0 for all")


def _report(recording: Recording) -> None:
    """Say what a flight shows first and what is wrong with it. The command's own exit code matters more."""
    try:
        for row in fetch(open_evidence(recording), "health WHERE grade <> 'ok'"):
            print(
                f"tt-pilot: {row['grade']}: {row['check']} = {row['value']}, {row['meaning']}",
                file=sys.stderr,
            )
    except (LookupError, duckdb.Error) as error:
        print(f"tt-pilot: bad: {str(error).splitlines()[0]}", file=sys.stderr)
    slowest = f", slowest: {recording.headline}" if recording.headline else ""
    client.say(f"flight {recording.path.name}, {recording.size() / 2**20:.1f} MB{slowest}")


# -- commands ----------------------------------------------------------------------------------


def _run(args: argparse.Namespace) -> int:
    argv = args.argv[args.argv[:1] == ["--"] :]
    if args.m or args.c:
        # argparse gives the words after a `--` to `argv`, but they belong to the module or the code.
        rest = ["--", *argv] if args.argv else []
        argv = ["-m", *args.m, *rest] if args.m else ["-c", *args.c, *rest]
    if not argv:
        raise LookupError("nothing to run")
    env = {}
    if args.tree:  # as compare does for each variant
        path = [str(args.tree.resolve() / "src"), os.environ.get("PYTHONPATH", "")]
        env["PYTHONPATH"] = os.pathsep.join(filter(None, path))
    options = ["--tree", str(args.tree.resolve())] if args.tree else []
    if args.fresh:
        client.stop()
        options.append("--fresh")
    with _flight("run", [*options, *argv], fresh=args.fresh) as flight:
        if args.fresh:
            flight.exit_code = _fresh(argv, env)
        else:
            flight.exit_code = client.run(argv, args.timeout, env, flight=flight.path).code
    return flight.exit_code


def _fresh(argv: list[str], env: dict[str, str]) -> int:
    """Keep stdin in the foreground process group. The terminal also sends Ctrl-C to the child."""
    with subprocess.Popen([client.python(), *argv], env=os.environ | env) as child:  # noqa: S603
        before = signal.signal(signal.SIGTERM, lambda number, _: child.send_signal(number))
        interrupt = signal.signal(signal.SIGINT, lambda *_: None)
        try:
            code = child.wait()
            return code if code >= 0 else 128 - code
        finally:
            signal.signal(signal.SIGTERM, before)
            signal.signal(signal.SIGINT, interrupt)


@contextlib.contextmanager
def _flight(kind: str, argv: list[str], *, fresh: bool = False) -> Generator[Recording]:
    """Record one command, including an unprofiled fresh process."""
    client.python()  # a command outside the workload's environment is not a flight
    flight = Recording.create(
        kind,
        argv,
        level=0 if fresh else client.record_level(),
        disk_mb=0 if fresh else client.RECORD_DISK_MB,
    )
    try:
        yield flight
    finally:
        if not fresh and (folder := client.recorder().get("folder")):
            try:
                hand_over(Path(folder), flight=flight.path)
            except LookupError as error:
                client.say(str(error))
            flight.dropped = Recording.load(flight.path / "run.json").dropped
        flight.finish(1 if flight.exit_code is None else flight.exit_code)
        client.say(f"flight {flight.path.name}")


def _compare(args: argparse.Namespace) -> int:
    argv = args.argv[args.argv[:1] == ["--"] :]
    if not argv:
        raise LookupError("nothing to run: give -- SCRIPT ARGUMENTS")
    least = replace(args.least, noise_percent=args.noise_percent)
    rounds = least.rounds(args.rounds)
    variants = [Variant(name, tuple(edits)) for name, *edits in args.tries]
    variants += [v for edit, *values in args.grid for v in grid(edit, values)]
    folder = os.open(os.devnull, os.O_RDONLY)

    def one(env: dict[str, str], log: Path, limit: float) -> client.Ran:
        with log.open("wb") as file:
            return client.run(
                argv,
                limit,
                env,
                (folder, file.fileno(), file.fileno()),
                flight.path,
            )

    comparison = Comparison(
        args.tree.resolve(),
        one,
        least,
        args.timeout,
        args.trim_percent,
        tolerance=args.tolerance,
    )
    with _flight("compare", argv) as flight:
        try:
            comparison.go(variants, rounds)
        finally:
            os.close(folder)
        artifact = comparison.save(flight.path, argv, rounds)
        flight.exit_code = int(any(t.error for t in (comparison.base, *comparison.tried)))
        rows = comparison.rows()
        flight.result = _summary(rows)
    print(f"tt-pilot: benchmark reports in {artifact}", file=sys.stderr, flush=True)
    seconds = time.monotonic() - comparison.started
    beside = {
        tried.name: comparison.base_rounds(tried) for tried in comparison.tried if not tried.error
    }
    moved, withheld, note = _programs(flight.path, {} if comparison.base.error else beside)
    if args.json:
        print(
            json.dumps(
                {
                    "flight": int(flight.path.name),
                    "artifact": str(artifact),
                    "variants": rows,
                    "programs": moved,
                    "withheld": withheld,
                    "note": note,
                },
                default=str,
            )
        )
    else:
        print(
            f"Benchmark summary (all steps in mean, --trim-percent {args.trim_percent} per tail for change):"
        )
        show(rows, args)
        if any(row.get("output") == "unchecked" for row in rows):
            print("Nothing says whether the output is the same: the benchmark reports no `output`.")
        print(
            f"{len(comparison.history)} runs in {seconds:.0f} s. Stopping: {least.options()} --rounds {rounds}"
        )
        if moved:
            print("\nDevice time per replay and program label:")
            show(moved, args)
        if withheld:
            print("\nProgram times that could not be compared:", *withheld, sep="\n  ")
        print(f"tt-pilot: {note}", file=sys.stderr)
    if comparison.base.error:
        print(f"tt-pilot: the base failed, {comparison.base.error}", file=sys.stderr)
        return 1
    if any(tried.error for tried in comparison.tried):
        print(f"tt-pilot: logs are in {comparison.folder}", file=sys.stderr)
        return 1
    comparison.close()
    return 0


def _summary(rows: Rows) -> str:
    """The change of each variant, for the list of flights."""
    changes = []
    for row in rows:
        if (ms := row.get("change_ms")) is None:
            continue
        pct = row["change_pct"]
        relative = f" ({pct:+.1f}%)" if pct is not None else ""
        check = "" if row["output"] == "same" else f" [{row['output']}]"
        changes.append(f"{row['variant']} {row['case']}".rstrip() + f" {ms:+g} ms{relative}{check}")
    changes += [f"{row['variant']} failed" for row in rows if row.get("status") == "failed"]
    return ", ".join(changes)


def _programs(path: Path, base_rounds: dict[str, range]) -> tuple[Rows, list[str], str]:
    """What changed per program in a comparison, what cannot be told, and a note about the recording."""
    if not base_rounds:
        return [], [], "no successful comparison for program times"
    recording = Recording.load(path / "run.json")
    if not recording.level:
        return [], [], f"no recording, so no program times: {client.RECORD}=0"
    if not (path / "definitions").is_dir():
        return [], [], "this TTNN has no flight recorder, so no program times"
    try:
        db = open_evidence(recording)
        moved, withheld = by_command(db, base_rounds)
        db.close()
    except (LookupError, duckdb.Error) as error:
        return [], [], f"no program times: {str(error).splitlines()[0]}"
    note = f"program times are in flight {path.name}"
    if lost := ", ".join(f"{n} {stream}" for stream, n in recording.dropped.items()):
        note += f". The disk limit removed {lost}, the oldest first, so it may lack early runs. Check the benchmark reports separately"
    return moved, withheld, note


def _diff(args: argparse.Namespace) -> int:
    base, new = (
        [open_recording(name) for name in side.split(",")] for side in (args.base, args.new)
    )
    show(compare_recordings(base, new, chip=args.chip, by=args.by), args)
    return 0


def _record(args: argparse.Namespace) -> int:
    if args.attach:
        return _attach(args.attach, args)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise LookupError("give a command after --, or --attach FOLDER")
    if worker := client.status():
        what = "after its command" if worker["running"] else "first"
        client.say(f"the card is open for `tt-pilot run`, so close it {what}")
        client.stop()
    recording = _create(command, args)
    print(f"tt-pilot: flight {recording.path.name}", file=sys.stderr, flush=True)
    code = record(recording, command, args.buffer)
    if (report := recording.path / "hang" / hang.REPORT).exists():
        print(f"tt-pilot: a program hung, see {report}", file=sys.stderr)
        print(json.loads(report.read_text())["summary"], file=sys.stderr)
    _report(recording)
    return code


def _hang(args: argparse.Namespace) -> int:
    print(hang.write(args.folder))
    return 0


def _create(command: list[str], args: argparse.Namespace) -> Recording:
    return Recording.create("record", command, note=args.note, level=args.level, disk_mb=args.disk)


def _attach(folder: Path, args: argparse.Namespace) -> int:
    previous = Recording.load(folder / "run.json") if (folder / "run.json").is_file() else None
    if previous and previous.status != "collector died":
        raise LookupError(f"{folder} is {previous.status}, only a dead collector can be replaced")
    spool = (folder / "spool" if previous else folder).resolve()
    if not any(spool.glob("[0-9]*/definitions.jsonl")):
        raise LookupError(f"{spool} holds no flight recorder files")
    recording = previous or _create(["attach", str(spool)], args)
    if previous:
        recording.collector_pid = os.getpid()
        recording.save()
    else:
        (recording.path / "spool").symlink_to(spool)
    attach(recording, spool)
    _report(recording)
    return 0


def _query(args: argparse.Namespace) -> int:
    query = sys.stdin.read().strip() if args.query == "-" else args.query
    db = open_recording(args.flight)
    if args.columns:
        show(columns(db, query or "columns"), args)
        return 0
    show(fetch(db, query or LIST), args)
    lost = "SELECT chip, lost_pct FROM coverage WHERE lost_pct > ? ORDER BY chip"
    for chip, pct in db.execute(lost, [100 - FAIR]).fetchall() if query else ():
        print(
            f"tt-pilot: chip {chip} lost {pct}% of its op records, most of them at busy moments, so averages may mislead",
            file=sys.stderr,
        )
    return 0


def _perfetto(args: argparse.Namespace) -> int:
    flight = Recording.find(args.flight)
    if flight.path not in flights():
        raise LookupError(f"copy {flight.path} to {state() / 'flights'}/NUMBER to open it")
    begin, end = getattr(args, "from"), args.to
    if args.save:
        trace = perfetto.export(open_evidence(flight), args.save, from_s=begin, to_s=end)
        name = args.save.name.removesuffix(".zst").removesuffix(".pftrace")
        page = args.save.with_name(f"{name}.html")
        page.write_text(perfetto.opener(trace), encoding="utf-8", newline="\n")
        print(f"{args.save}, {args.save.stat().st_size / 1e6:.1f} MB")
        print(f"{page} opens Perfetto with the tables. Then drop the trace on that page")
        _tell_overview(trace)
        return 0
    # Made here, so that its errors and its wait are in the terminal.
    _, trace = perfetto.trace(flight, begin, end, server.ADDRESS)
    part = "&".join(
        f"{name}={at:g}" for name, at in (("from", begin), ("to", end)) if at is not None
    )
    print(f"{server.ensure()}/{flight.path.name}{'?' * bool(part)}{part}")
    _tell_overview(trace)
    return 0


def _tell_overview(trace: perfetto.Exported) -> None:
    if trace.left_out:
        client.say(
            f"this is an overview, because Perfetto opens {trace.left_out / 1e6:.0f} million ops on cores too slowly. "
            "Pick a shorter time with --from and --to to see each op"
        )


def _log(args: argparse.Namespace) -> int:
    rows: Rows = []
    items, other = history()
    for flight in items:
        rows.append(
            {
                "flight": int(flight.path.name),
                "started": time.strftime(
                    "%m-%d %H:%M", time.localtime(flight.started_realtime_ns / 1e9)
                ),
                "project": flight.project,
                **(
                    {"repository": flight.repository, "directory": flight.directory}
                    if args.json
                    else {}
                ),
                "seconds": round((flight.ended_ns - flight.started_ns) / 1e9, 1)
                if flight.ended_ns is not None
                else None,
                "status": flight.status,
                "slowest": flight.headline,
                "note": flight.note,
                "command": flight.title if args.json else flight.short_title,
            }
        )
    show(rows, args)
    if other:
        client.say(f"{other} more flights are from another version")
    if not args.json:
        client.say(f"see them at {server.ensure()}")
    return 0


def _stop(_args: argparse.Namespace) -> int:
    client.stop()
    return 0


# -- the command line --------------------------------------------------------------------------


def _least(text: str) -> Least:
    least = Least(text)
    if text != "off" and not 0 <= least.ms(1) < float("inf"):
        raise argparse.ArgumentTypeError("use a nonnegative threshold, e.g. 0.3% or 0.1ms")
    return least


def _tolerance(text: str) -> float:
    error = float(text)
    if not 0 <= error < 1:
        raise argparse.ArgumentTypeError("use a relative error from 0 up to 1, e.g. 0.001")
    return error


GUIDE = """Find out why a Tenstorrent workload is slow, and time what you change.

Use the card
  run       run a script, a module or code with the card kept open
  compare   time edits against the current code
  record    record any command, such as a server
  stop      close the card

Look back
  log       list the flights and their slowest moments
  query     ask one flight with SQL
  perfetto  open one flight on a timeline
  diff      compare two flights

Each run, compare and record is a flight with a number. `tt-pilot COMMAND --help` explains a command."""


def _output(rows: int = 0) -> argparse.ArgumentParser:
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--json", action="store_true", help="print JSON")
    output.add_argument(
        "--rows", type=int, default=rows, help=f"limit table rows (default: {rows or 'all'})"
    )
    return output


def _parser() -> argparse.ArgumentParser:  # noqa: PLR0915, one place for the whole command line
    parser = argparse.ArgumentParser(
        prog="tt-pilot",
        usage="tt-pilot COMMAND ...",
        description=GUIDE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
    )
    parser.add_argument("-h", "--help", action="help", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(
        required=True, metavar="COMMAND", prog="tt-pilot", help=argparse.SUPPRESS
    )
    output = _output()

    sub = commands.add_parser(
        "run", description="Run a script, a module or code with the card kept open."
    )
    sub.add_argument("--timeout", type=float, help="seconds until the command is interrupted")
    sub.add_argument("--fresh", action="store_true", help="use a new process, as plain python does")
    sub.add_argument("--tree", type=Path, help="a checkout whose src comes first on the path")
    sub.add_argument("-m", nargs=argparse.REMAINDER, metavar="MODULE", help="run a module")
    sub.add_argument("-c", nargs=argparse.REMAINDER, metavar="CODE", help="run code")
    sub.add_argument("argv", nargs=argparse.REMAINDER, metavar="SCRIPT ...")
    sub.set_defaults(action=_run)

    sub = commands.add_parser(
        "compare",
        parents=[output],
        description=compare_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub.add_argument(
        "--tree", type=Path, default=Path(), help="the checkout to change (this folder)"
    )
    sub.add_argument(
        "--try",
        dest="tries",
        nargs="+",
        action="append",
        default=[],
        metavar=("NAME", "EDIT"),
        help="a variant. An edit is FILE:OLD=>NEW, a patch file or another checkout",
    )
    sub.add_argument(
        "--grid",
        nargs="+",
        action="append",
        default=[],
        metavar=("EDIT", "VALUE"),
        help="a variant per value, which replaces {} in the edit",
    )
    sub.add_argument(
        "--least",
        type=_least,
        default=Least("off"),
        help="enable adaptive stopping, e.g. 0.3%% or 0.1ms (default: off)",
    )
    sub.add_argument(
        "--noise-percent",
        type=float,
        default=NOISE_PERCENT,
        metavar="N",
        help=f"with --least: how much two runs of the same code usually differ (default: {NOISE_PERCENT})",
    )
    sub.add_argument(
        "--trim-percent",
        type=int,
        choices=range(50),
        default=0,
        metavar="0-49",
        help="percent to omit at each end of benchmark step differences (default: 0)",
    )
    sub.add_argument(
        "--tolerance",
        type=_tolerance,
        default=0.0,
        metavar="ERROR",
        help="call an output close if no floating-point number is further off, e.g. 0.001 (default: 0)",
    )
    sub.add_argument(
        "--rounds",
        type=int,
        help="rounds per variant (default: 1), or maximum with --least (default: 4)",
    )
    sub.add_argument(
        "--timeout",
        type=float,
        help="seconds that a run may take (three times the base's and 45 more)",
    )
    sub.add_argument("argv", nargs=argparse.REMAINDER, help="-- SCRIPT ARGUMENTS")
    sub.set_defaults(action=_compare)

    sub = commands.add_parser(
        "record",
        description="Record any command, such as a server. It needs a TTNN with the flight recorder.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    sub.add_argument("--note", default="", help="what you changed, and what you expect")
    sub.add_argument(
        "--level",
        type=int,
        choices=(1, 2),
        default=1,
        help="2 also times what data movement kernels wait for, and the marks in your kernels",
    )
    sub.add_argument(
        "--disk",
        type=int,
        metavar="MB",
        default=DISK_MB,
        help="what it may use. At the limit the oldest op records go. 0 for no limit",
    )
    sub.add_argument(
        "--buffer", type=int, metavar="MB", default=BUFFER_MB, help="shared memory per process"
    )
    sub.add_argument(
        "--attach",
        type=Path,
        metavar="FOLDER",
        help="collect from a process that already records or died: its TT_METAL_FLIGHT_RECORDER, or the folder of a flight whose collector died",
    )
    sub.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    sub.set_defaults(action=_record)

    sub = commands.add_parser(
        "log", parents=[_output(LOG_ROWS)], description="List the flights, the newest first."
    )
    sub.set_defaults(action=_log)

    sub = commands.add_parser("query", parents=[output], description="Ask one flight with SQL.")
    sub.add_argument("flight", help=FLIGHT_HELP)
    sub.add_argument(
        "query",
        nargs="?",
        help="a view, a macro such as costs(per := 'label'), or SQL; - reads it from stdin, none lists the views, and help explains them",
    )
    sub.add_argument(
        "--columns", action="store_true", help="print what each column of the query means instead"
    )
    sub.set_defaults(action=_query)

    sub = commands.add_parser("perfetto", description="Open one flight on a timeline.")
    sub.add_argument("flight", nargs="?", default="latest", help=FLIGHT_HELP)
    sub.add_argument(
        "--from", type=float, metavar="S", help="start, in seconds after the start of the flight"
    )
    sub.add_argument("--to", type=float, metavar="S", help="end, in seconds of the flight")
    sub.add_argument(
        "--save",
        type=Path,
        metavar="FILE",
        help="write a .pftrace.zst file and an .html page to send, instead",
    )
    sub.set_defaults(action=_perfetto)

    sub = commands.add_parser(
        "diff", parents=[output], description="Compare the replays of two flights."
    )
    sub.add_argument("base", help="number of a flight, or several with commas")
    sub.add_argument("new", help="number of a flight, or several with commas")
    sub.add_argument("--chip", type=int, default=0, help="the chip (default: 0)")
    sub.add_argument(
        "--by", choices=("op", "label", "scope"), default="op", help="what a row is (default: op)"
    )
    sub.set_defaults(action=_diff)

    sub = commands.add_parser(
        "hang", description="Say where a program hangs, while its process still runs."
    )
    sub.add_argument("folder", type=Path, help="where the report goes")
    sub.set_defaults(action=_hang)

    sub = commands.add_parser("stop", description="Close the card.")
    sub.set_defaults(action=_stop)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one command."""
    args = _parser().parse_args(argv)
    try:
        return args.action(args)
    except BrokenPipeError:
        return 0
    except (LookupError, EditError, OSError, duckdb.Error) as error:
        print(f"tt-pilot: {error}", file=sys.stderr)
        return 2
