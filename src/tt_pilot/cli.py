"""The tt-pilot command: run, compare, record, query, perfetto and stop."""

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb

from tt_pilot import client, hang, perfetto
from tt_pilot.compare import Comparison
from tt_pilot.compare import __doc__ as compare_help
from tt_pilot.decide import NOISE_PERCENT, Least
from tt_pilot.evidence import open_evidence, open_recording, open_window
from tt_pilot.programs import by_command
from tt_pilot.programs import compare as compare_recordings
from tt_pilot.record import BUFFER_MB, attach, flush, record
from tt_pilot.recording import Recording, recordings_root
from tt_pilot.variants import EditError, Variant, grid
from tt_pilot.worker import COMPARISON

DISK_MB = 4096  # five minutes of a busy server
FAIR = 95  # percent of the records below which averages may mislead
type Rows = list[dict[str, Any]]

LIST = """
SELECT if(len(parameters) > 0, name || '(' || array_to_string(parameters, ', ') || ')', name) AS name, question FROM help"""
RECORDING_HELP = "path, name, part of a name, or latest"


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
    """Say what each column of a query means, without running it. A view that the query names decides first."""
    meanings = dict(
        db.execute(
            "SELECT name, meaning FROM columns WHERE view IS NULL OR list_contains(?, view) ORDER BY view NULLS FIRST",
            [re.findall(r"\w+", query)],
        ).fetchall()
    )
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
    """Say where a recording is and what is wrong with it. The command's own exit code matters more."""
    print(f"tt-pilot: {recording.path} ({recording.size() / 2**20:.1f} MB)", file=sys.stderr)
    try:
        for row in fetch(open_evidence(recording), "health WHERE level <> 'ok'"):
            print(
                f"tt-pilot: {row['level']}: {row['check']} = {row['value']}, {row['meaning']}",
                file=sys.stderr,
            )
    except (LookupError, duckdb.Error) as error:
        print(f"tt-pilot: bad: {str(error).splitlines()[0]}", file=sys.stderr)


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
    if args.fresh:
        client.stop()
        os.environ.update(env)
        os.execv(sys.executable, [sys.executable, *argv])  # noqa: S606
    return client.run(argv, args.timeout, env).code


def _compare(args: argparse.Namespace) -> int:
    if args.recordings:
        return _compare_recordings(args)
    argv = args.argv[args.argv[:1] == ["--"] :]
    if not argv:
        raise LookupError("nothing to run: give -- SCRIPT ARGUMENTS, or --recordings BASE NEW")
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
                env | {COMPARISON: str(since_ns)},
                (folder, file.fileno(), file.fileno()),
            )

    since, since_ns = time.time_ns(), time.monotonic_ns()
    comparison = Comparison(
        args.tree.resolve(),
        one,
        least,
        args.timeout,
        args.trim_percent,
        tolerance=args.tolerance,
    )
    try:
        comparison.go(variants, rounds)
    finally:
        os.close(folder)
    artifact = comparison.save(argv, rounds)
    print(f"tt-pilot: benchmark reports in {artifact}", file=sys.stderr, flush=True)
    rows = comparison.rows()
    seconds = time.monotonic() - comparison.started
    beside = {
        tried.name: comparison.base_rounds(tried) for tried in comparison.tried if not tried.error
    }
    moved, withheld, note = _programs(since, since_ns, {} if comparison.base.error else beside)
    if args.json:
        print(
            json.dumps(
                {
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
            print("\nDevice time per step and program label:")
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


def _programs(
    since: int, since_ns: int, base_rounds: dict[str, range]
) -> tuple[Rows, list[str], str]:
    """What changed per program in the commands since then, what cannot be told, and a note about the recording."""
    if not base_rounds:
        return [], [], "no successful comparison for program times"
    found = client.recorder()
    if not found:
        return [], [], f"no recording, so no program times: {client.RECORD}=0"
    recording = Recording.load(Path(found["recording"]) / "run.json")
    time.sleep(0.5)  # the recorder reads the chips every 50 ms, and chip 1 through Ethernet
    try:
        flush(recording)
        recording = Recording.load(recording.path / "run.json")
        if not (recording.path / "definitions").is_dir():
            return [], [], "this TTNN has no flight recorder, so no program times"
        with tempfile.TemporaryDirectory() as folder:
            # A second of margin for the clocks of files and of the host.
            db = open_window(recording, since - 10**9, Path(folder))
            moved, withheld = by_command(db, since_ns, base_rounds)
            db.close()
    except (LookupError, duckdb.Error) as error:
        return [], [], f"no program times: {str(error).splitlines()[0]}"
    note = f"program times are in {recording.path}"
    if lost := ", ".join(f"{n} {stream}" for stream, n in recording.dropped.items()):
        note += f". The disk limit removed {lost}, the oldest first, so it may lack early runs. Check the benchmark reports separately"
    return moved, withheld, note


def _compare_recordings(args: argparse.Namespace) -> int:
    base, new = ([open_recording(name) for name in side.split(",")] for side in args.recordings)
    show(compare_recordings(base, new, chip=args.chip, by=args.by), args)
    return 0


def _create(command: list[str], args: argparse.Namespace) -> Recording:
    return Recording.create(
        command, name=args.name, note=args.note, level=args.level, disk_mb=args.disk
    )


def _record(args: argparse.Namespace) -> int:
    if args.attach:
        return _attach(args.attach, args)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise LookupError("give a command after --, or --attach FOLDER")
    recording = _create(command, args)
    print(f"tt-pilot: recording {recording.path}", file=sys.stderr, flush=True)
    code = record(recording, command, args.buffer)
    if (report := recording.path / "hang" / hang.REPORT).exists():
        print(f"tt-pilot: a program hung, see {report}", file=sys.stderr)
        print(json.loads(report.read_text())["summary"], file=sys.stderr)
    _report(recording)
    return code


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
    if args.recording is None:
        return _list(args)
    query = sys.stdin.read().strip() if args.query == "-" else args.query
    db = open_recording(args.recording)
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
    recording = Recording.find(args.recording)
    with tempfile.TemporaryDirectory() as folder:
        db = open_evidence(recording)
        trace = perfetto.export(
            db, Path(folder) / perfetto.TRACE, from_s=getattr(args, "from"), to_s=args.to
        )
        db.close()
        with perfetto.server(Path(folder), recording.path.name, trace) as server:
            print(f"http://127.0.0.1:{perfetto.PORT}", flush=True)
            if trace.left_out:
                print(
                    f"tt-pilot: this is an overview, because Perfetto opens {trace.left_out / 1e6:.0f} million ops on cores too slowly. "
                    "Pick a shorter time with --from and --to to see each op",
                    file=sys.stderr,
                )
            print("tt-pilot: press Ctrl-C when the page has loaded", file=sys.stderr, flush=True)
            with contextlib.suppress(KeyboardInterrupt):
                server.serve_forever()
    return 0


def _list(args: argparse.Namespace) -> int:
    rows: Rows = []
    other = 0
    for file in sorted(recordings_root().glob("*/run.json")):
        try:
            recording = Recording.load(file)
        except LookupError:
            other += 1
            continue
        rows.append(
            {
                "recording": recording.path.name,
                "status": recording.status,
                "seconds": round((recording.ended_ns - recording.started_ns) / 1e9, 1)
                if recording.ended_ns
                else None,
                "mb": round(recording.size() / 2**20, 1),
                "note": recording.note,
                "command": " ".join(recording.command),
            }
        )
    show(rows, args)
    if other:
        print(f"{other} more recordings are from another version", file=sys.stderr)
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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tt-pilot",
        description="Compare the speed and output of Tenstorrent workloads between edits.",
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--json", action="store_true", help="print JSON")
    output.add_argument("--rows", type=int, default=0, help="limit table rows (default: all)")

    sub = commands.add_parser("run", help="run a Python script, -m MODULE or -c CODE on the card")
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
        help="time changes of a source tree, or compare two recordings",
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
    sub.add_argument(
        "--recordings",
        nargs=2,
        metavar=("BASE", "NEW"),
        help="compare two recordings instead, or two groups separated by commas",
    )
    sub.add_argument("--chip", type=int, default=0, help="with --recordings: the chip")
    sub.add_argument(
        "--by",
        choices=("op", "label", "scope"),
        default="op",
        help="with --recordings: what a row is",
    )
    sub.add_argument("argv", nargs=argparse.REMAINDER, help="-- SCRIPT ARGUMENTS")
    sub.set_defaults(action=_compare)

    sub = commands.add_parser(
        "record",
        help="record a command (requires TTNN with the flight recorder)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    sub.add_argument("--name", default="", help="suffix of the recording's folder")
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
        help="collect from a process that already records or died: its TT_METAL_FLIGHT_RECORDER, or a recording whose collector died",
    )
    sub.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    sub.set_defaults(action=_record)

    sub = commands.add_parser("query", parents=[output], help="query existing flight recorder data")
    sub.add_argument("recording", nargs="?", help=RECORDING_HELP)
    sub.add_argument(
        "query",
        nargs="?",
        help="a view, a macro such as costs(per := 'label'), or SQL; - reads it from stdin, none lists the views, and help explains them",
    )
    sub.add_argument(
        "--columns", action="store_true", help="print what each column of the query means instead"
    )
    sub.set_defaults(action=_query)

    sub = commands.add_parser("perfetto", help="open the timeline of a recording in Perfetto")
    sub.add_argument("recording", nargs="?", default="latest", help=RECORDING_HELP)
    sub.add_argument(
        "--from", type=float, metavar="S", help="start, in seconds after the first event"
    )
    sub.add_argument("--to", type=float, metavar="S", help="end, in seconds after the first event")
    sub.set_defaults(action=_perfetto)

    sub = commands.add_parser("stop", help="close the card")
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
