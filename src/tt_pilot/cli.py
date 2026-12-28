"""The tt-pilot command."""

import argparse
import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from collections import deque
from collections.abc import Generator
from pathlib import Path
from typing import Any

import duckdb

from tt_pilot import card, compare, database, hang, warm
from tt_pilot.card import say
from tt_pilot.collect import Collector
from tt_pilot.flight import FLIGHT, Flight, locked
from tt_pilot.process import Process

ADOPT = "TT_PILOT_ADOPT"
"""The number of the flight that a detached process carries out."""
ROWS = 50
START_SECONDS = 20
RENAMED = {
    "record": "run --record 1",
    "log": "ls` for the list, or `logs N",
    "diff": "compare",
}
type Rows = list[dict[str, Any]]


# -- output ------------------------------------------------------------------------------------


def _cell(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.3f}" if abs(value) >= 0.001 or value == 0 else f"{value:.2g}"  # noqa: PLR2004
    return "-" if value is None else str(value)


def _table(rows: Rows, args: argparse.Namespace, *, more: bool = False) -> None:
    """Print rows as JSON, or as aligned columns with numbers to the right."""
    if args.json:
        print(json.dumps(rows, default=str))
        return
    if not rows:
        print("no rows")
        return
    names = list(rows[0])
    columns = []
    for name in names:
        values = [row[name] for row in rows]
        cells = [name, *map(_cell, values)]
        width = max(map(len, cells))
        align = str.rjust if any(type(v) in (int, float) for v in values) else str.ljust
        columns.append([align(cell, width) for cell in cells] if name != names[-1] else cells)
    for line in zip(*columns, strict=True):
        print("  ".join(line).rstrip())
    if more:
        print(f"... more than {len(rows)} rows. Use -n 0 for all, or LIMIT and ORDER BY")


def _answer(flight: Flight | None, query: str, args: argparse.Namespace) -> None:
    found = database.ask(flight, query, limit=None if args.json else args.n or None)
    _table(
        [dict(zip(found["columns"], r, strict=True)) for r in found["rows"]],
        args,
        more=found["more"],
    )


# -- commands that take the card ---------------------------------------------------------------


def _new_flight(args: argparse.Namespace, level: int) -> Flight:
    """Take a number, or carry out the flight that `--detach` gave to us."""
    if number := os.environ.pop(ADOPT, ""):
        flight = Flight.find(number)
        flight.process = Process.current()
        flight.save()
        args.detach = False
        return flight
    typed = args.typed[: len(args.typed) - len(args.argv)]
    for option, words in (("-d", 1), ("--detach", 1), ("--note", 2)):  # they are about the flight
        while option in typed:
            at = typed.index(option)
            del typed[at : at + words]
    return Flight.create(
        [*typed, *args.argv], note=args.note, level=level, disk_mb=args.disk_mb if level else 0
    )


def _detach(flight: Flight, args: argparse.Namespace) -> int:
    """Let a user service carry out a flight, because it outlives this shell and the agent in it."""
    # systemd rejects names that a shell may export, such as those of functions.
    names = [name for name in os.environ if name.isidentifier() and name != FLIGHT]
    service = [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        f"--unit=tt-pilot-{flight.number}-{flight.submitted_realtime_ns}",
        f"--working-directory={Path.cwd()}",
        "--property=KillSignal=SIGINT",
        # A warm worker outlives the command that started it, and killing it would leave the card open.
        "--property=KillMode=process",
        f"--property=StandardOutput=append:{flight.output}",
        f"--property=StandardError=append:{flight.output}",
        *(f"--setenv={name}" for name in names),
        f"--setenv={ADOPT}={flight.number}",
    ]
    flight.output.touch()
    ours = flight.process
    try:
        subprocess.run([*service, sys.executable, "-P", "-m", "tt_pilot", *args.typed], check=True)  # noqa: S603
        end = time.monotonic() + START_SECONDS
        while Flight.load(flight.path).process == ours:
            if time.monotonic() > end:
                raise TimeoutError(f"see {flight.output}")
            time.sleep(0.05)
    except (LookupError, OSError, subprocess.CalledProcessError) as error:
        flight.result = f"could not detach: {error}"
        flight.finish(2)
        raise LookupError(flight.result) from error
    print(flight.number)
    say(f"use `tt-pilot logs {flight.number}`, `wait {flight.number}` or `stop {flight.number}`")
    return 0


@contextlib.contextmanager
def _in_turn(flight: Flight) -> Generator[Collector]:
    """Record during the turn on the card, and say afterwards how to look at the flight."""
    try:
        with card.turn(flight), Collector(flight) as collector:
            yield collector
    finally:
        say(f"flight {flight.number} {flight.state} after {flight.seconds:.1f} s")


def _command(args: argparse.Namespace) -> list[str]:
    """Return what `run` shall run. A script, a module or code goes to the warm card."""
    for flag, words in (("-m", args.m), ("-c", args.c)):
        if words is not None:
            if not words:
                raise LookupError(f"{flag} needs an argument")
            # argparse leaves the separator and everything after it in argv.
            args.argv = [flag, *words, *args.argv]
    argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not argv:
        raise LookupError("nothing to run")
    if _is_warm(argv):
        warm.python()
    elif not shutil.which(argv[0]):
        raise LookupError(f"no command {argv[0]}")
    return argv


def _is_warm(argv: list[str]) -> bool:
    return argv[0] in {"-m", "-c"} or argv[0].endswith(".py")


def _run(args: argparse.Namespace) -> int:
    argv = _command(args)
    if args.tree and not (args.tree / "src").is_dir():
        raise LookupError(f"no source directory at {args.tree / 'src'}")
    env = {"PYTHONPATH": compare.pythonpath(args.tree.resolve())} if args.tree else {}
    flight = _new_flight(args, int(_is_warm(argv)) if args.record is None else args.record)
    if args.detach:
        return _detach(flight, args)
    with _in_turn(flight) as collector:
        env |= compare.report(flight)
        if _is_warm(argv):
            with card.output(flight) as (out, err):
                flight.exit_code = warm.run(collector, argv, args.timeout, env, (0, out, err)).code
        else:
            warm.stop()
            flight.exit_code = card.command(collector, argv, env, args.timeout)
            if flight.exit_code and flight.hang:
                say(flight.hang)
    return flight.exit_code


def _compare(args: argparse.Namespace) -> int:
    sides = args.argv
    if sides and not (args.edits or args.grid) and "--" not in args.typed:
        if len(sides) != 2:  # noqa: PLR2004, a base and what it is compared with
            raise LookupError("give two flights, or edits and `-- SCRIPT`")
        base, new = ([Flight.find(name) for name in side.split(",")] for side in sides)
        _table(compare.flights(base, new, chip=args.chip, by=args.by), args)
        return 0
    argv = sides[1:] if sides[:1] == ["--"] else sides
    if not argv:
        raise LookupError("nothing to run: give `-- SCRIPT ARGUMENTS`, or two flights")
    warm.python()
    variants = [compare.Variant(name, tuple(edits)) for name, *edits in args.edits]
    variants += [v for edit, *values in args.grid for v in compare.grid(edit, values)]
    flight = _new_flight(args, 1 if args.record is None else args.record)
    if not (flight.tables / "variants.jsonl").exists():  # else `--detach` did it
        try:
            compare.prepare(flight, args.tree.resolve(), variants)
        except (LookupError, OSError):
            shutil.rmtree(flight.path)
            raise
    if args.detach:
        return _detach(flight, args)
    try:
        with _in_turn(flight) as collector:
            worked = compare.go(collector, argv, args.rounds, args.timeout)
            flight.exit_code = int(not worked)
    finally:
        shutil.rmtree(flight.path / "sources", ignore_errors=True)
    with database.open_flight(flight) as db:
        moved = db.execute(
            'SELECT variant, "case", change_ms, change_pct, output FROM changes'
        ).fetchall()
    result = ", ".join(
        f"{' '.join(filter(None, [v, c]))} {ms:+.3f} ms{'' if pct is None else f' ({pct:+.1f}%)'} {out}"
        for v, c, ms, pct, out in moved
    )
    with locked(flight.path):
        flight.revise(result=result)
    _show(args, flight)
    return flight.exit_code or 0


# -- commands that look at flights -------------------------------------------------------------


def _show(args: argparse.Namespace, flight: Flight | None = None) -> int:
    flight = flight or Flight.find(args.flight)
    questions = database.summary(flight)
    if args.json:
        about = flight.summary() | {
            "directory": flight.directory,
            "commit": flight.commit,
            "path": str(flight.path),
        }
        print(json.dumps(about | questions, default=str))
        return 0
    where = " ".join(
        filter(None, [flight.branch, flight.commit, "with edits" if flight.dirty else ""])
    )
    code = f" with exit code {flight.exit_code}" if flight.exit_code else ""
    seconds = flight.summary()["seconds"]
    lasted = "" if seconds is None else f"  {seconds} s"
    print(f"flight {flight.number}  {flight.state}{code}{lasted}\n{shlex.join(flight.command)}")
    print(
        f"in {flight.directory}{f' ({where})' if where else ''}{f' by {flight.by}' if flight.by else ''}"
    )
    for label, text in (
        ("note", flight.note),
        ("result", flight.result if "changes" not in questions else ""),
    ):
        if text:
            print(f"{label}: {text}")
    if flight.expired:
        print("Its device records expired. The rest stays.")
    if flight.state == "hung":
        print(f"\nwhere it hung\n{flight.hang}")
    for title, rows in questions.items():
        print(f"\n{title}")
        _table(rows, args)
    print(f"\n{flight.path}")
    return 0


def _ls(args: argparse.Namespace) -> int:
    rows = [f.summary() for f in Flight.all() if args.project in ("", f.project)]
    shown = rows[: None if args.json else args.n or None]
    if not args.json:
        for row in shown:
            row["submitted"] = time.strftime("%m-%d %H:%M", time.localtime(row["submitted"]))
            row["command"] = textwrap.shorten(row["command"], 90, placeholder=" ...")
            row["result"] = textwrap.shorten(
                row.pop("note") or row["result"], 60, placeholder=" ..."
            )
            row["command"] = row.pop("command")
    _table(shown, args, more=len(rows) > len(shown))
    return 0


def _status(args: argparse.Namespace) -> int:
    rows = card.status()
    if rows or args.json:
        for row in rows if not args.json else []:
            row["command"] = textwrap.shorten(str(row["command"]), 100, placeholder=" ...")
        _table(rows, args)
    else:
        held = (
            " A warm worker keeps the mesh open and makes room for any command"
            if card.worker()
            else ""
        )
        say(f"the card is free.{held}")
    return 0


def _logs(args: argparse.Namespace) -> int:
    flight = Flight.find(args.flight)
    file = flight.output if args.trial is None else flight.path / "trials" / f"{args.trial}.log"
    if not file.exists():
        trials = sorted((flight.path / "trials").glob("*.log"), key=lambda f: int(f.stem))
        hint = (
            f"Use --trial 1 to {len(trials)}" if trials else "It printed to a terminal, or nothing"
        )
        raise LookupError(f"flight {flight.number} has no such output. {hint}")
    with file.open(errors="replace") as lines:
        sys.stdout.writelines(deque(lines, args.n) if args.n else lines)
        while args.follow:
            ended = not Flight.load(flight.path).active
            sys.stdout.writelines(lines)
            sys.stdout.flush()
            if ended:
                break
            time.sleep(card.POLL_SECONDS)
    return 0


def _wait(args: argparse.Namespace) -> int:
    return card.wait(Flight.find(args.flight))


def _stop(args: argparse.Namespace) -> int:
    if args.flight:
        card.stop(Flight.find(args.flight))
    elif now := card.holder():
        raise LookupError(f"flight {Path(now).name} has the card. Name it to stop it")
    else:
        warm.stop()
    return 0


def _reset(args: argparse.Namespace) -> int:
    flight = _new_flight(args, 0)
    with _in_turn(flight):
        warm.stop()
        warm.reset()
        flight.exit_code = 0
    return 0


def _note(args: argparse.Namespace) -> int:
    flight = Flight.find(args.flight)
    if flight.active:
        raise LookupError(f"flight {flight.number} is {flight.state}. Write the note when it ended")
    with locked(flight.path):
        flight.revise(note=" ".join(args.text))
    return 0


def _add(args: argparse.Namespace) -> int:
    flight = Flight.find(args.flight)
    flight.tables.mkdir(exist_ok=True)
    for path in args.path:
        target = path.resolve(strict=True)
        if target.is_file() and target.suffix not in database.READERS:
            raise LookupError(f"{path} is no folder or file of {', '.join(database.READERS)}")
        (flight.tables / target.name).symlink_to(target)
    with database.open_flight(flight) as db:
        found = db.execute(database.SUMMARY["tables"]).fetchall()
    say(f"flight {flight.number} now has the tables {', '.join(name for (name,) in found)}")
    return 0


def _query(args: argparse.Namespace) -> int:
    query = sys.stdin.read() if args.query == "-" else args.query
    flight = None if args.flight == "all" else Flight.find(args.flight)
    if args.columns:
        found = database.describe(flight, query or "columns")
        _table([dict(zip(found["columns"], r, strict=True)) for r in found["rows"]], args)
        return 0
    _answer(flight, query or "SELECT name, question FROM help", args)
    if flight and query:
        with database.open_flight(flight) as db:
            for chip, lost in db.execute(
                "SELECT chip, lost_pct FROM coverage WHERE lost_pct > 5"
            ).fetchall():
                say(
                    f"chip {chip} lost {lost}% of its op records, most of them at busy moments, so averages may mislead"
                )
    return 0


def _serve(args: argparse.Namespace) -> int:
    from tt_pilot import server

    server.serve(f"/{Flight.find(args.flight).number}" if args.flight else "/", args.port)
    return 0


def _hang(args: argparse.Namespace) -> int:
    print(hang.write(args.folder or Path(card.holder() or card.run_folder()) / "hang"))
    return 0


# -- the command line --------------------------------------------------------------------------


def _seconds(text: str) -> float:
    if not 0 < (seconds := float(text)) < float("inf"):
        raise argparse.ArgumentTypeError("use a positive number of seconds")
    return seconds


def _count(text: str) -> int:
    if (count := int(text)) < 0:
        raise argparse.ArgumentTypeError("use zero or a positive number")
    return count


GUIDE = """Share one Tenstorrent card, and find out why a workload on it is slow.

Everything that runs on the card is a flight. A flight has a number, waits for its turn, and keeps what it did.

Fly
  run COMMAND         run a script on the warm card, or any other command
  compare -- SCRIPT   time edits against the unchanged code; or compare two flights

Follow
  status              who has the card, and who waits
  ls                  the flights, newest first
  show [N]            one flight: where it came from, what it found, what is wrong with it
  logs [N]            what it printed
  wait N              wait for its end, and exit with its exit code
  stop N              interrupt it, or take it out of the queue; without N, close the warm card
  reset               reset a hung card, but not under the job of someone else

Investigate
  query N [SQL]       ask one flight, or `all` of them; without SQL, list the questions
  serve [N]           the same in a browser, with the timeline
  note N TEXT         write down what you found
  add N FILE          put your own Parquet, JSON lines or CSV beside the records of a flight
  hang                say where the program on the card hangs, while it still does

N is a number, `latest`, or the folder of a copied flight. `tt-pilot COMMAND --help` explains more."""

RUN = """Run a command when its turn on the card comes.

  tt-pilot run bench.py              on the warm card, which keeps the mesh and weights for the next run
  tt-pilot run -m package.bench      the same for a module, or for code with -c
  tt-pilot run python bench.py       in a new process, like every command that is not a .py file
  tt-pilot run -d ./train job.toml   in the background; prints a number for logs, wait and stop
  tt-pilot run --record 1 vllm serve MODEL     record what the chips do

The command finds a folder in $TT_PILOT_FLIGHT. What it writes to tables/NAME.parquet, .jsonl or .csv there becomes the
table NAME of the flight. The card is its until it ends, so in a script with several steps, put `tt-pilot run` before each
step and let others run in between."""

COMPARE = """Time edits of a source tree against the unchanged code, or compare two flights.

  tt-pilot compare --edit deep 'reader.cpp:kDepth = 1=>kDepth = 4' -- bench.py
  tt-pilot compare --grid 'reader.cpp:kDepth = 1=>kDepth = {}' 2 4 --rounds 3 -- bench.py
  tt-pilot compare 41 42                  two flights
  tt-pilot compare 41,43 42,44            several per side, which shows how far equal runs are apart

An edit is FILE:OLD=>NEW, a patch file or another checkout. A variant without an edit shows how much equal code varies.
The variants are copies of TREE/src, so you can go on editing. The base runs before and after each round. The benchmark
appends lines such as {"name": "4 users", "ms": [31.2, 31.4], "output": [1, 2]} to $TT_PILOT_REPORT."""


def _parser() -> argparse.ArgumentParser:  # noqa: PLR0915
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="tt-pilot",
        usage="tt-pilot COMMAND ...",
        description=GUIDE,
        formatter_class=raw,
        add_help=False,
    )
    parser.add_argument("-h", "--help", action="help", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(
        required=True, metavar="COMMAND", prog="tt-pilot", help=argparse.SUPPRESS
    )

    def options(*texts: tuple[Any, ...], **more: Any) -> argparse.ArgumentParser:
        found = argparse.ArgumentParser(add_help=False)
        for names, about in texts:
            found.add_argument(*names, **about)
        found.set_defaults(**more)
        return found

    output = options((["--json"], {"action": "store_true", "help": "print all rows as JSON"}))
    rows = options(
        (
            ["-n"],
            {
                "type": _count,
                "default": ROWS,
                "metavar": "ROWS",
                "help": f"rows to print, 0 for all (default: {ROWS})",
            },
        )
    )
    which = {"metavar": "N", "help": "number, latest, or the folder of a copy"}
    one = options((["flight"], which))
    any_one = options((["flight"], which | {"nargs": "?", "default": "latest"}))
    fly = options(
        (
            ["-d", "--detach"],
            {
                "action": "store_true",
                "help": "print the number and return; the flight outlives this shell",
            },
        ),
        (
            ["--note"],
            {"default": "", "metavar": "TEXT", "help": "what you changed, and what you expect"},
        ),
        (
            ["--disk-mb"],
            {
                "type": _count,
                "default": 0,
                "help": "discard the oldest records above this many MiB (default: unlimited)",
            },
        ),
        (
            ["--record"],
            {
                "type": int,
                "choices": (0, 1, 2),
                "help": "what the flight recorder keeps: 0 nothing, 1 every op, 2 also waits and marks of kernels (default: 1 on the warm card, else 0)",
            },
        ),
    )

    def command(
        name: str, action: Any, about: str, *parents: argparse.ArgumentParser, **more: Any
    ) -> argparse.ArgumentParser:
        sub = commands.add_parser(
            name, parents=parents, description=about, formatter_class=raw, **more
        )
        sub.set_defaults(action=action)
        return sub

    sub = command("run", _run, RUN, fly, usage="tt-pilot run [OPTIONS] COMMAND ...")
    sub.add_argument(
        "--timeout",
        type=_seconds,
        metavar="SECONDS",
        help="interrupt it after this time on the card",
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

    sub = command(
        "compare",
        _compare,
        COMPARE,
        fly,
        output,
        usage="tt-pilot compare [OPTIONS] -- SCRIPT ...\n       tt-pilot compare BASE NEW",
    )
    sub.add_argument(
        "--edit",
        dest="edits",
        nargs="+",
        action="append",
        default=[],
        metavar=("NAME", "EDIT"),
        help="a variant with its edits, or without any",
    )
    sub.add_argument(
        "--grid",
        nargs="+",
        action="append",
        default=[],
        metavar=("EDIT", "VALUE"),
        help="a variant per value, which replaces {} in the edit",
    )
    sub.add_argument("--rounds", type=_count, default=1, help="runs per variant (default: 1)")
    sub.add_argument(
        "--timeout",
        type=_seconds,
        metavar="SECONDS",
        help="limit of one run (default: three times the base and 45 more)",
    )
    sub.add_argument(
        "--tree",
        type=Path,
        default=Path(),
        metavar="DIR",
        help="the checkout to change (default: this folder)",
    )
    sub.add_argument("--chip", type=int, default=0, help="for two flights: the chip (default: 0)")
    sub.add_argument(
        "--by",
        choices=("op", "label", "scope"),
        default="op",
        help="for two flights: what a row is (default: op)",
    )
    sub.add_argument("argv", nargs="*", metavar="-- SCRIPT ... | BASE NEW")

    command(
        "status",
        _status,
        "Show who has the card and who waits. The seconds count from the start, or from the submission of a waiting flight.\nA process with `no turn` was started without tt-pilot.",
        output,
    )
    sub = command("ls", _ls, "List the flights, newest first.", output, rows)
    sub.add_argument(
        "--project", default="", metavar="NAME", help="only flights of this repository"
    )
    command(
        "show",
        _show,
        "Show one flight, or else the latest: where it came from, what it found, and what is wrong with it.",
        any_one,
        output,
    )
    sub = command(
        "logs",
        _logs,
        "Print what a flight printed, or else the latest one. A command that had a terminal has no copy.",
        any_one,
    )
    sub.add_argument("-n", type=_count, default=0, metavar="LINES", help="only the last lines")
    sub.add_argument("-f", "--follow", action="store_true", help="go on until it ends")
    sub.add_argument("--trial", type=int, metavar="T", help="one run of a comparison")
    command("wait", _wait, "Wait until a flight ends, and exit with its exit code.", one)
    sub = command(
        "stop",
        _stop,
        "Interrupt a flight so that it can close the card, or take it out of the queue. A second `stop` sends SIGTERM to the command.\nWithout a flight, close the warm card.",
    )
    sub.add_argument("flight", nargs="?", metavar="N", help="number or latest")
    command(
        "reset", _reset, "Reset the card when its turn comes, and check that all chips answer."
    ).set_defaults(argv=[], note="", detach=False)
    sub = command(
        "note", _note, "Write down what you found. `ls`, `show` and the browser show it.", one
    )
    sub.add_argument("text", nargs="+", metavar="TEXT")
    sub = command(
        "add",
        _add,
        "Put your own measurements beside the records of a flight. The files stay where they are, and FILE.parquet, .jsonl or\n.csv becomes the table FILE. A folder can hold several tables, and parts of a table in numbered files or subfolders.",
        one,
    )
    sub.add_argument("path", nargs="+", type=Path, metavar="FILE")
    sub = command(
        "query",
        _query,
        "Ask a flight with SQL. It remembers the question for the next reader.",
        output,
        rows,
    )
    sub.add_argument("flight", metavar="N", help="number, latest, the folder of a copy, or all")
    sub.add_argument(
        "query",
        nargs="?",
        metavar="SQL",
        help="SQL, or just a table or a macro such as \"costs(per := 'label')\"; - reads it from stdin; none lists the questions",
    )
    sub.add_argument(
        "--columns", action="store_true", help="explain the columns of the query instead"
    )
    sub = command("serve", _serve, "Browse flights on localhost until Ctrl-C.")
    sub.add_argument("flight", nargs="?", metavar="N", help="number or latest")
    sub.add_argument("--port", type=int, default=9002)
    sub = command(
        "hang",
        _hang,
        "Say where the program on the card hangs, while its process still runs. Some checks halt cores, so use it only when you\nare ready to end the program.",
    )
    sub.add_argument(
        "folder",
        nargs="?",
        type=Path,
        help="where the report goes (default: the flight with the card)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one command."""
    typed = sys.argv[1:] if argv is None else argv
    if typed[:1] and (new := RENAMED.get(typed[0])):
        print(f"tt-pilot: `{typed[0]}` is now `{new}`", file=sys.stderr)
        return 2
    args = _parser().parse_args(typed or ["--help"])
    args.typed = list(typed)
    try:
        return args.action(args)
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 128 + signal.SIGINT
    except (LookupError, OSError, duckdb.Error) as error:
        print(f"tt-pilot: {error}", file=sys.stderr)
        return 2
