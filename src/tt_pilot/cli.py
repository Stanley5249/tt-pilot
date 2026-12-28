"""The tt-pilot command."""

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections import deque
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb

from tt_pilot import client, detach, hang, turn
from tt_pilot import history as journal
from tt_pilot.compare import Comparison
from tt_pilot.compare import __doc__ as compare_help
from tt_pilot.decide import NOISE_PERCENT, Least
from tt_pilot.evidence import open_evidence, open_recording, rows_from
from tt_pilot.handover import hand_over
from tt_pilot.process import Process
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


def _statement(db: duckdb.DuckDBPyConnection | journal.Connection, query: str) -> str:
    """Complete a query without SELECT, which names a view or a macro."""
    try:
        db.extract_statements(query)
    except duckdb.ParserException:
        if not re.match(r"\w+", query):
            return query
        macros = db.execute(
            "SELECT function_name FROM duckdb_functions() WHERE NOT internal"
        ).fetchall()
        return f"FROM {query}()" if (query,) in macros else f"FROM {query}"
    return query


def fetch(db: duckdb.DuckDBPyConnection | journal.Connection, query: str) -> Rows:
    """Run a query and return plain rows. A query without SELECT names a view or a macro."""
    return rows_from(db.execute(_statement(db, query)))


def columns(db: duckdb.DuckDBPyConnection | journal.Connection, query: str) -> Rows:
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
    columns = []
    for name in names:
        values = [row.get(name) for row in shown]
        cells = [name, *("-" if v is None else str(v) for v in values)]
        width = max(map(len, cells))
        align = str.rjust if any(type(v) in (int, float) for v in values) else str.ljust
        columns.append([align(cell, width) for cell in cells] if name != names[-1] else cells)
    for line in zip(*columns, strict=True):
        print("  ".join(line).rstrip())
    if len(rows) > len(shown):
        print(f"... {len(rows) - len(shown)} more rows; use --rows 0 for all")


def _report(recording: Recording) -> None:
    """Say what a flight shows first and what is wrong with it. The command's own exit code matters more."""
    try:
        with open_evidence(recording) as db:
            for row in fetch(db, "health WHERE grade <> 'ok'"):
                client.say(f"{row['grade']}: {row['check']} = {row['value']}, {row['meaning']}")
    except (LookupError, duckdb.Error) as error:
        client.say(f"bad: {str(error).splitlines()[0]}")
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
    warm = argv[0] in {"-m", "-c"} or argv[0].endswith(".py")
    if not warm and not shutil.which(argv[0]):
        raise LookupError(f"no command {argv[0]}")
    with _flight("run", [*options, *argv], warm=warm) as flight:
        if not warm:
            client.stop()
            flight.exit_code = turn.command(argv, env, args.timeout)
        else:
            flight.exit_code = client.run(argv, args.timeout, env, flight=flight.path).code
    return flight.exit_code


@contextlib.contextmanager
def _flight(kind: str, argv: list[str], *, warm: bool = True) -> Generator[Recording]:
    """Record one command of the worker, or only the outcome of one with its own process."""
    if warm:
        client.python()  # a command outside the workload's environment is not a flight
    flight = Recording.create(
        kind,
        argv,
        level=client.record_level() if warm else 0,
        disk_mb=client.RECORD_DISK_MB if warm else 0,
    )
    detach.announce(flight)
    turn.interruptible()
    try:
        with turn.turn(flight):
            try:
                yield flight
            finally:
                if warm and (folder := client.recorder().get("folder")):
                    try:
                        hand_over(Path(folder), flight=flight.path)
                    except LookupError as error:
                        client.say(str(error))
                    flight.dropped = Recording.load(flight.path / "run.json").dropped
    except KeyboardInterrupt:
        flight.exit_code = 128 + signal.SIGINT
        raise
    finally:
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

    def one(env: dict[str, str], log: Path, limit: float) -> client.Ran:
        with log.open("wb") as file:
            fds = (stdin.fileno(), file.fileno(), file.fileno())
            return client.run(argv, limit, env, fds, flight.path)

    comparison = Comparison(
        args.tree.resolve(),
        one,
        least,
        args.timeout,
        args.trim_percent,
        variants=variants,
        tolerance=args.tolerance,
    )
    failed = False
    try:
        with _flight("compare", argv) as flight, Path(os.devnull).open("rb") as stdin:
            failed = True
            comparison.go(rounds)
            artifact = comparison.save(flight.path, argv, rounds)
            failed = any(t.error for t in (comparison.base, *comparison.tried))
            flight.exit_code = int(failed)
            rows, flight.result = comparison.results()
            journal.measurements(comparison, rows)
    finally:
        if failed:
            client.say(f"logs are in {comparison.folder}")
        else:
            comparison.close()
    client.say(f"benchmark reports in {artifact}")
    seconds = time.monotonic() - comparison.started
    beside = {
        tried.name: comparison.base_rounds(tried) for tried in comparison.tried if not tried.error
    }
    moved, withheld, note = _programs(flight, {} if comparison.base.error else beside)
    if args.json:
        report = {
            "flight": int(flight.path.name),
            "artifact": str(artifact),
            "variants": rows,
            "programs": moved,
            "withheld": withheld,
            "note": note,
        }
        print(json.dumps(report, default=str))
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
        client.say(note)
    if comparison.base.error:
        client.say(f"the base failed, {comparison.base.error}")
    return flight.exit_code


def _programs(recording: Recording, base_rounds: dict[str, range]) -> tuple[Rows, list[str], str]:
    """What changed per program in a comparison, what cannot be told, and a note about the recording."""
    if not base_rounds:
        return [], [], "no successful comparison for program times"
    path = recording.path
    if not recording.level:
        return [], [], f"no recording, so no program times: {client.RECORD}=0"
    if not (path / "definitions").is_dir():
        return [], [], "this TTNN has no flight recorder, so no program times"
    try:
        with open_evidence(recording) as db:
            moved, withheld = by_command(db, base_rounds)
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
        if args.command:
            raise LookupError("choose either --attach or a command")
        return _attach(args.attach, args)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise LookupError("give a command after --, or --attach FOLDER")
    recording = _create(command, args)
    detach.announce(recording)
    client.say(f"flight {recording.path.name}")
    turn.interruptible()
    try:
        with turn.turn(recording):
            client.stop()
            code = record(recording, command, args.buffer)
    except KeyboardInterrupt:
        recording.finish(128 + signal.SIGINT)
        raise
    if (report := recording.path / "hang" / hang.REPORT).exists():
        client.say(f"a program hung, see {report}")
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
        recording.collector = Process.current()
        recording.save()
    else:
        (recording.path / "spool").symlink_to(spool)
    turn.interruptible()
    detach.announce(recording)
    attach(recording, spool)
    _report(recording)
    return 0


def _query(args: argparse.Namespace) -> int:
    raw = sys.stdin.read() if args.query == "-" else args.query
    query = raw.strip() if raw else ""
    if args.flight == "history":
        recent = args.rows if not (query or args.columns or args.json) else 0
        with journal.open_history(recent=recent) as db:
            statement = (
                query
                or "SELECT id, started, kind, flight, sql, row_count, error FROM history ORDER BY id DESC"
            )
            if args.columns:
                statement = "DESCRIBE " + _statement(db, query or "history")
            show(fetch(db, statement), args)
        return 0
    journal.request(raw)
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


def _serve(args: argparse.Namespace) -> int:
    from tt_pilot import server

    path = ""
    if args.flight:
        flight = Recording.find(args.flight)
        if flight.path not in flights():
            raise LookupError(f"copy {flight.path} to {state() / 'flights'}/NUMBER to open it")
        path = f"/{flight.path.name}"
    server.check_range(args.begin, args.to)
    part = "&".join(
        f"{key}={value}"
        for key, value in (("from", args.begin), ("to", args.to))
        if value is not None
    )
    if part:
        if not path:
            raise LookupError("choose a flight for --from or --to")
        path += "?" + part
    server.serve(path)
    return 0


def _log(args: argparse.Namespace) -> int:
    if args.flight:
        flight = Recording.find(args.flight)
        output = flight.path / detach.OUTPUT
        if not output.exists():
            raise LookupError(f"flight {flight.path.name} wrote to the terminal that started it")
        ended = "" if flight.exit_code is None else f" with exit code {flight.exit_code}"
        client.say(f"{flight.status}{ended}, {output}")
        with output.open(errors="replace") as lines:
            sys.stdout.writelines(deque(lines, args.rows or None))
        return 0
    rows: Rows = []
    items, other = history()
    for flight in items:
        row = flight.listing()
        row["started"] = time.strftime("%m-%d %H:%M", time.localtime(row["started"] / 1000))
        row["seconds"] = round(row["seconds"], 1) if flight.ended_ns is not None else None
        if not args.json:
            del row["repository"], row["directory"]
            row["command"] = flight.short_title
        rows.append(row)
    show(rows, args)
    if other:
        client.say(f"{other} more flights are from another version")
    return 0


def _status(args: argparse.Namespace) -> int:
    rows = turn.status()
    if args.json:
        print(json.dumps(rows))
        return 0
    if rows:
        for row in rows:
            row["command"] = textwrap.shorten(str(row["command"]), 100, placeholder=" ...")
        show(rows, args)
    elif client.connect():
        client.say(
            "the card is free. A warm worker keeps it open and closes it for the next command"
        )
    else:
        client.say("the card is free")
    return 0


def _wait(args: argparse.Namespace) -> int:
    return turn.wait(Recording.find(args.flight))


def _stop(args: argparse.Namespace) -> int:
    if args.flight:
        turn.stop(Recording.find(args.flight))
    else:
        client.stop()
    return 0


# -- the command line --------------------------------------------------------------------------


def _least(text: str) -> Least:
    least = Least(text)
    if text != "off" and not 0 <= least.ms(1) < float("inf"):
        raise argparse.ArgumentTypeError("use a nonnegative threshold, e.g. 0.3% or 0.1ms")
    return least


def _seconds(text: str) -> float:
    seconds = float(text)
    if not 0 < seconds < float("inf"):
        raise argparse.ArgumentTypeError("use a positive number of seconds")
    return seconds


def _count(text: str) -> int:
    count = int(text)
    if count < 1:
        raise argparse.ArgumentTypeError("use a positive number")
    return count


def _nonnegative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("use zero or a positive integer")
    return value


def _noise(text: str) -> float:
    value = float(text)
    if not 0 <= value < float("inf"):
        raise argparse.ArgumentTypeError("use a finite, nonnegative percentage")
    return value


def _tolerance(text: str) -> float:
    error = float(text)
    if not 0 <= error < 1:
        raise argparse.ArgumentTypeError("use a relative error from 0 up to 1, e.g. 0.001")
    return error


GUIDE = """Share one Tenstorrent card, and find out why a workload on it is slow.

Every run, compare and record is a flight. It gets a number and waits for its turn on the card.

Run on the card
  run       run a script in a warm worker, or any other command
  compare   time edits against the current code
  record    run any command, such as a server, and record what the chips do

Follow a flight
  status    show who has the card and who waits for it
  log       list the flights, or show the output of a detached one
  wait      wait until a flight ends, and exit with its exit code
  stop      interrupt or cancel a flight; without a number, close the warm worker

Look into a recording
  query     ask one flight with SQL
  serve     browse flights, queries and timelines in a browser
  diff      compare two flights

`tt-pilot COMMAND --help` explains a command."""

RUN = """Run a command when its turn on the card comes.

  tt-pilot run bench.py            in the warm worker, which keeps the mesh and weights for the next run
  tt-pilot run -m package.bench    the same for a module, or for code with -c
  tt-pilot run python bench.py     in a new process, as for every command that is not a .py file
  tt-pilot run -d ./train job.toml in the background; then use log, wait and stop with its number
  tt-pilot run tt-smi -r           reset the card, but not under the job of someone else

Your command keeps the card until it ends, and the others wait. In a script with several steps, put `tt-pilot run` before each step instead of the
script, so that others can run in between."""


def _output(rows: int = 0) -> argparse.ArgumentParser:
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--json", action="store_true", help="print JSON")
    output.add_argument(
        "--rows",
        type=_nonnegative,
        default=rows,
        help=f"limit table rows (default: {rows or 'all'})",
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
    background = argparse.ArgumentParser(add_help=False)
    background.add_argument(
        "-d",
        "--detach",
        action="store_true",
        help="print the flight number and return; the flight outlives this shell",
    )

    sub = commands.add_parser(
        "run",
        usage="tt-pilot run [-d] [--timeout SECONDS] [--tree DIR] COMMAND ...",
        parents=[background],
        description=RUN,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub.add_argument(
        "--timeout",
        type=_seconds,
        metavar="SECONDS",
        help="interrupt the command after running this long; the wait for the card does not count",
    )
    sub.add_argument(
        "--tree",
        type=Path,
        metavar="DIR",
        help="import Python code from DIR/src, not the installed one",
    )
    sub.add_argument("-m", nargs=argparse.REMAINDER, metavar="MODULE", help="run a module")
    sub.add_argument("-c", nargs=argparse.REMAINDER, metavar="CODE", help="run code")
    sub.add_argument("argv", nargs=argparse.REMAINDER, metavar="COMMAND ...")
    sub.set_defaults(action=_run)

    sub = commands.add_parser(
        "compare",
        parents=[output, background],
        description=compare_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub.add_argument(
        "--tree",
        type=Path,
        default=Path(),
        help="the checkout whose code the variants change (default: this folder)",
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
        type=_noise,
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
        type=_count,
        help="rounds per variant (default: 1), or maximum with --least (default: 4)",
    )
    sub.add_argument(
        "--timeout",
        type=_seconds,
        help="seconds that a run may take (three times the base's and 45 more)",
    )
    sub.add_argument("argv", nargs=argparse.REMAINDER, help="-- SCRIPT ARGUMENTS")
    sub.set_defaults(action=_compare)

    sub = commands.add_parser(
        "record",
        parents=[background],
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
        type=_nonnegative,
        metavar="MB",
        default=DISK_MB,
        help="what it may use. At the limit the oldest op records go. 0 for no limit",
    )
    sub.add_argument(
        "--buffer", type=_count, metavar="MB", default=BUFFER_MB, help="shared memory per process"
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
        "log",
        parents=[_output(LOG_ROWS)],
        description="List the flights, the newest first, or print the state, exit code and last lines of a detached one.",
    )
    sub.add_argument("flight", nargs="?", help="number or latest, to show its output")
    sub.set_defaults(action=_log)

    sub = commands.add_parser("query", parents=[output], description="Ask one flight with SQL.")
    sub.add_argument("flight", help=FLIGHT_HELP + ", or history")
    sub.add_argument(
        "query",
        nargs="?",
        help="a view, a macro such as costs(per := 'label'), or SQL; - reads it from stdin, none lists the views, and help explains them",
    )
    sub.add_argument(
        "--columns", action="store_true", help="print what each column of the query means instead"
    )
    sub.set_defaults(action=_query)

    sub = commands.add_parser(
        "serve", description="Browse flights on localhost. Ctrl+C stops the server."
    )
    sub.add_argument("flight", nargs="?", help="number or latest. Omit to list flights")
    sub.add_argument(
        "--from", dest="begin", type=float, metavar="S", help="start the timeline at this second"
    )
    sub.add_argument("--to", type=float, metavar="S", help="end the timeline at this second")
    sub.set_defaults(action=_serve)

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

    sub = commands.add_parser(
        "status",
        parents=[output],
        description="Show who has the card and who waits for it. The seconds count from the start, or from the submission of a waiting flight. A process with `no turn` was started without tt-pilot.",
    )
    sub.set_defaults(action=_status)

    sub = commands.add_parser(
        "wait",
        description="Wait until a flight ends and exit with its exit code, at once if it ended already.",
    )
    sub.add_argument("flight", help="number or latest")
    sub.set_defaults(action=_wait)

    sub = commands.add_parser(
        "stop",
        description="Interrupt a flight so that it can close the card, or cancel one that still waits. Without a flight, close the idle warm worker.",
    )
    sub.add_argument(
        "flight",
        nargs="?",
        help="number or latest. Omit to close the warm worker after its command",
    )
    sub.set_defaults(action=_stop)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one command."""
    args = _parser().parse_args(argv)
    if getattr(args, "detach", False) and not detach.detached():
        return _submit(sys.argv[1:] if argv is None else argv)
    if args.action == _query and args.flight == "history":
        return _dispatch(args)
    with journal.command(
        sys.argv[1:] if argv is None else argv, getattr(args, "tree", None)
    ) as info:
        code = _dispatch(args)
        info["exit_code"] = code
        return code


def _submit(argv: list[str]) -> int:
    try:
        number = detach.submit(argv)
    except (LookupError, OSError, subprocess.CalledProcessError) as error:
        print(f"tt-pilot: {error}", file=sys.stderr)
        return 2
    print(number)
    client.say(f"use `tt-pilot log {number}`, `wait {number}` or `stop {number}`")
    return 0


def _dispatch(args: argparse.Namespace) -> int:
    try:
        return args.action(args)
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 128 + signal.SIGINT
    except (LookupError, EditError, OSError, duckdb.Error, sqlite3.Error) as error:
        journal.failure(error)
        print(f"tt-pilot: {error}", file=sys.stderr)
        detach.refused(error)
        return 2
