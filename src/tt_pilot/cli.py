"""The tt-pilot command."""

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from collections import deque
from collections.abc import Generator
from pathlib import Path
from typing import Any, TextIO, cast

import duckdb

from tt_pilot import card, compare, database, hang, history, warm
from tt_pilot.card import say
from tt_pilot.collect import Collector
from tt_pilot.flight import FLIGHT, RECORD, TURN, Flight
from tt_pilot.process import Process

ADOPT = "TT_PILOT_ADOPT"
"""The number of the flight that a detached process carries out."""
ROWS = 50
WIDTH = 100  # of a cell; --json has all of it
START_SECONDS = 20
LOST_PERCENT = 5
type Rows = list[dict[str, Any]]


# -- output ------------------------------------------------------------------------------------


def _cell(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.3f}" if abs(value) >= 0.001 or value == 0 else f"{value:.2g}"  # noqa: PLR2004
    text = "-" if value is None else " ".join(str(value).split())
    return text if len(text) <= WIDTH else f"{text[: WIDTH - 3]}..."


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


def _rows(found: dict[str, Any]) -> Rows:
    return [dict(zip(found["columns"], row, strict=True)) for row in found["rows"]]


class _Copy:
    """Print, and keep what was printed for the history."""

    def __init__(self, out: TextIO) -> None:
        self.out = out
        self.text: list[str] = []

    def write(self, text: str) -> int:
        self.text.append(text)
        return self.out.write(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.out, name)


# -- commands that take the card ---------------------------------------------------------------


def _new_flight(args: argparse.Namespace, record: str) -> Flight:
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
    return Flight.create([*typed, *args.argv], note=args.note, record=record, disk_mb=args.disk_mb)


def _detach(flight: Flight, args: argparse.Namespace) -> int:
    """Let a user service carry out a flight, because it outlives this shell and the agent in it."""
    # systemd rejects names that a shell may export, such as those of functions.
    names = [name for name in os.environ if name.isidentifier() and name not in {FLIGHT, TURN}]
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
        why = f": {flight.result}" if flight.state in {"failed", "hung"} and flight.result else ""
        say(f"flight {flight.number} {flight.state} after {flight.seconds:.1f} s{why}")


def _run(args: argparse.Namespace) -> int:
    argv = args.argv = args.argv[args.argv[:1] == ["--"] :]
    if not argv:
        raise LookupError("nothing to run")
    if args.tree and not (args.tree / "src").is_dir():
        raise LookupError(f"no source directory at {args.tree / 'src'}")
    script = warm.script(argv)
    if script[:1] == argv[:1]:  # it names no program that can run it
        argv = ["python", *argv]
    if not shutil.which(argv[0]):
        raise LookupError(f"no command {argv[0]}")
    env = {"PYTHONPATH": compare.pythonpath(args.tree.resolve())} if args.tree else {}
    keeps = bool(script) and not args.cold and warm.fits()
    flight = _new_flight(args, args.record or ("ops" if keeps else "off"))
    if args.detach:
        return _detach(flight, args)
    with _in_turn(flight) as collector:
        env |= compare.report(flight)
        if keeps:
            with card.output(flight) as (out, err):
                done = warm.run(collector, script, args.timeout, env, (0, out, err))
            flight.exit_code = done.code
        else:
            warm.stop()
            flight.exit_code = card.command(collector, argv, env, args.timeout)
            if flight.exit_code and flight.hang:
                say(flight.hang)
    return flight.exit_code


def _compare_flights(args: argparse.Namespace) -> int:
    if len(args.argv) != 2:  # noqa: PLR2004, a base and what it is compared with
        raise LookupError("give two flights, or `--edit EDIT -- SCRIPT`")
    base, new = (Flight.select(side) for side in args.argv)
    found = compare.compare({compare.BASE: base, args.argv[1]: new}, args.by)
    rows = _rows(found)
    _table(rows[: args.n], args)
    say(f"from {args.argv[0]} to {args.argv[1]}")
    if silent := [str(f.number) for f in (*base, *new) if not f.recorded]:
        say(f"no recording of the chips in {', '.join(silent)}")
    for name in ("command", "record"):  # else the numbers may only say that the work differed
        if len(kinds := {str(flight.row()[name]) for flight in (*base, *new)}) > 1:
            say(f"the flights differ in {name}: {' | '.join(sorted(map(_cell, kinds)))}")
    return 0


def _compare(args: argparse.Namespace) -> int:
    if not args.edits and "--" not in args.typed:
        return _compare_flights(args)
    if not (argv := warm.script(args.argv)):
        raise LookupError("give a script after `--`, such as `-- bench.py` or `-- python -m bench`")
    if not args.edits:
        raise LookupError("nothing to compare with: give at least one --edit")
    if not warm.fits():
        raise LookupError("the first python on PATH has no TTNN, so activate the environment first")
    flight = _new_flight(args, args.record or "ops")
    if not (flight.tables / "variants.jsonl").exists():  # else `--detach` did it
        try:
            compare.prepare(flight, args.tree.resolve(), compare.named(args.edits))
        except (LookupError, OSError):
            shutil.rmtree(flight.path)
            raise
    if args.detach:
        return _detach(flight, args)
    try:
        with card.turn(flight):
            flight.exit_code = int(not compare.go(flight, argv, args.rounds, args.timeout))
            rows = _rows(compare.compare(compare.trials(flight), args.by))
            flight.result = "; ".join(x for x in (*compare.broken(flight), _verdict(rows)) if x)
    finally:
        shutil.rmtree(flight.path / "sources", ignore_errors=True)
    _table(rows[: args.n], args)
    say(
        f"flight {flight.number} {flight.state}. `tt-pilot ls --parent {flight.number}` has the runs"
    )
    return flight.exit_code or 0


def _verdict(rows: Rows) -> str:
    """Say in one line what each variant changed. Without a report, the replay has to do."""
    kinds = {row["kind"] for row in rows}
    best = [row for row in rows if row["kind"] == ("report" if "report" in kinds else "trace")]
    return "; ".join(
        f"{row['variant']}{' ' + row['name'] if row['name'] else ''}: {row['change_us'] / 1e3:+.3f} ms"
        + (f" ({row['change_pct']:+.1f}%)" if row["change_pct"] is not None else "")
        + (f", spread {row['spread_us'] / 1e3:.3f} ms" if row["spread_us"] is not None else "")
        + (f", output {row['output']}" if row["output"] else "")
        for row in best
        if row["change_us"] is not None
    )


# -- commands that look at flights -------------------------------------------------------------


def _show(args: argparse.Namespace) -> int:
    flight = Flight.find(args.flight)
    row = flight.row()
    found = database.tables([flight])
    with database.open_flights([flight]) as db:
        cursor = db.execute(
            "SELECT source, chip, written, lost, lost_pct, removed, partial_ops, error FROM coverage WHERE lost + removed + coalesce(partial_ops, 0) > 0 OR error IS NOT NULL"
        )
        columns = [column[0] for column in cursor.description or []]
        lost = [dict(zip(columns, values, strict=True)) for values in cursor.fetchall()]
    tables = [table["name"] for table in found if not table["empty"]]
    if args.json:
        print(json.dumps(row | {"hang": flight.hang, "tables": tables, "lost": lost}, default=str))
        return 0
    # Flights before 0.4 kept no difference.
    kept = (flight.path / "source.diff").exists()
    edits = f"with edits{', see source_diff in the table flights' if kept else ''}"
    row["commit"] = f"{flight.commit} {edits if flight.dirty else ''}".strip()
    row["worker"] = ", ".join(f"{k} {v}" for k, v in flight.worker.items() if v not in (None, []))
    left_out = {"flight", "title", "dirty", "session", "started_ns", "ended_ns", "project"}
    inside = [str(f.number) for f in reversed(Flight.all()) if f.parent == flight.number]
    row |= {"flights": ", ".join(inside), "tables": ", ".join(tables)}
    for name, value in ({"flight": flight.number} | row).items():
        if value not in (None, "") and (name == "flight" or name not in left_out):
            print(f"{name:<10} {value}")
    if flight.state == "hung":
        print(f"\n{flight.hang}")
    elif flight.state == "failed" and not flight.output.exists():
        print("\nno output was kept, so nothing here says why it failed")
    elif flight.state == "failed":
        with flight.output.open(errors="replace") as lines:
            print("\nlast output\n" + "".join(deque(lines, 10)).rstrip())
    if lost:
        print("\nincomplete")
        _table(lost, args)
    return 0


def _ls(args: argparse.Namespace) -> int:
    parent = Flight.find(args.parent).number if args.parent else None
    flights = [f for f in Flight.all() if f.parent == parent and args.project in ("", f.project)]
    rows = []
    for flight in flights[: args.n]:
        row = flight.row()
        if args.json:
            rows.append(row)
            continue
        shown = {name: row[name] for name in ("flight", "state", "submitted", "seconds")}
        shown["submitted"] = f"{row['submitted']:%m-%d %H:%M}"
        if parent:
            shown |= {"variant": row["variant"], "round": row["round"], "result": row["result"]}
        else:
            about = textwrap.shorten(row["note"] or row["result"], 60, placeholder=" ...")
            shown |= {"project": row["project"], "agent": row["agent"], "about": about}
            shown["title"] = row["title"]
        rows.append(shown)
    _table(rows, args, more=len(flights) > len(rows))
    return 0


def _status(args: argparse.Namespace) -> int:
    rows = card.status()
    if rows or args.json:
        _table(rows, args)
    else:
        held = ". A warm worker keeps the mesh open, and closes it for any other program"
        print(f"the card is free{held if warm.resident() else ''}")
    return 0


def _logs(args: argparse.Namespace) -> int:
    flight = Flight.find(args.flight)
    while args.follow and not flight.output.exists() and Flight.load(flight.path).active:
        time.sleep(card.POLL_SECONDS)
    if not flight.output.exists():
        # Before 0.4, a comparison kept the output of its runs in a folder.
        old = "" if not (runs := flight.path / "trials").is_dir() else f". Its runs are in {runs}"
        raise LookupError(
            f"flight {flight.number} has no output. Before 0.4, a command on a terminal left none{old}"
        )
    with flight.output.open(errors="replace") as lines:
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
    flight = _new_flight(args, "off")
    with _in_turn(flight):
        if not warm.stop():
            warm.reset()
        flight.exit_code = 0
    return 0


def _note(args: argparse.Namespace) -> int:
    flight = Flight.find(args.flight)
    if flight.active:
        raise LookupError(f"flight {flight.number} is {flight.state}. Write the note when it ended")
    text = " ".join(args.text)
    flight.revise(note="; ".join(x for x in (flight.note, text) if x) if text else "")
    print(flight.note)
    return 0


def _query(args: argparse.Namespace) -> int:
    query = sys.stdin.read() if args.query == "-" else args.query
    flights = Flight.select(args.flight)
    found = database.ask(
        "all" if args.flight == "all" else flights,
        query,
        limit=args.n,
    )
    _table(_rows(found), args, more=found["more"])
    if args.flight != "all" and any(flight.recorded for flight in flights):
        with database.open_flights(flights) as db:
            lost = f"SELECT flight, chip, lost_pct FROM coverage WHERE lost_pct > {LOST_PERCENT}"
            for number, chip, percent in db.execute(lost).fetchall():
                say(
                    f"flight {number} lost {percent}% of the records of chip {chip}, most of them at busy moments, so means may mislead"
                )
    return 0


def _tables(args: argparse.Namespace) -> int:
    flights = Flight.select(args.flight)
    found = database.tables(args.flight)
    if args.name:
        chosen = [table for table in found if table["name"] == args.name]
        if not chosen:
            raise LookupError(
                f"no table {args.name}. There are: {', '.join(t['name'] for t in found)}"
            )
        if args.json:
            print(json.dumps(chosen[0]))
            return 0
        print(f"{chosen[0]['about']}\n")
        _table(
            [{**column, "meaning": column["meaning"] or ""} for column in chosen[0]["columns"]],
            args,
        )
        return 0
    if args.json:
        print(json.dumps(found))
        return 0
    for table in found:
        if not table["empty"]:
            print(f"{table['name']:<14} {(table['about'].splitlines() or [''])[0]}")
    if empty := [table["name"] for table in found if table["empty"]]:
        print(f"\nempty: {', '.join(empty)}")
    if len(flights) == 1 and not flights[0].recorded:
        print(f"Flight {flights[0].number} has no recording of the chips.")
    return 0


def _perfetto(args: argparse.Namespace) -> int:
    from tt_pilot import perfetto

    flight = Flight.find(args.flight)
    if args.output:
        found = perfetto.trace(flight, args.begin, args.end)
        shutil.copyfile(found, args.output)
        if "without-cores" in found.name:
            say(
                "the part has too many ops for tracks of single cores. Choose a shorter one with --from and --to"
            )
        print(args.output)
        return 0
    part = "&".join(
        f"{k}={v:g}" for k, v in (("from", args.begin), ("to", args.end)) if v is not None
    )
    return _open(f"/{flight.number}/perfetto{'?' if part else ''}{part}", args.port)


def _serve(args: argparse.Namespace) -> int:
    return _open(f"/{Flight.find(args.flight).number}" if args.flight else "/", args.port)


def _open(path: str, port: int) -> int:
    from tt_pilot import server

    server.serve(path, port)
    return 0


def _hang(args: argparse.Namespace) -> int:
    print(hang.write(args.folder or Path(card.holder() or card.run_folder()) / "hang"))
    return 0


# -- the command line --------------------------------------------------------------------------


def _seconds(text: str) -> float:
    if not 0 < (seconds := float(text)) < float("inf"):
        raise argparse.ArgumentTypeError("use a positive number of seconds")
    return seconds


def _moment(text: str) -> float:
    if not 0 <= (seconds := float(text)) < float("inf"):
        raise argparse.ArgumentTypeError("use seconds since the start of the flight")
    return seconds


def _count(text: str) -> int:
    if (count := int(text)) < 0:
        raise argparse.ArgumentTypeError("use zero or a positive number")
    return count


GUIDE = """Share one Tenstorrent card, and find out what a workload does on it.

A flight is one command on the card. It has a number, waits for its turn, and keeps what the command and the chips did.

Run
  run COMMAND         run any command when its turn comes
  compare             time edits against the unchanged code, or compare flights
  status              who has the card, and who waits
  wait N              wait for the end, and exit with the exit code of the command
  stop [N]            interrupt a flight, or take it out of the queue; without N, close the warm card
  reset               reset a hung card when its turn comes
  hang                say where the program on the card hangs, while it still does

Look
  ls                  the flights, newest first
  show [N]            one flight: its command, its source, how it ended, which tables it has
  logs [N]            what it printed
  perfetto [N]        the timeline of the chips and the host
  tables [N] [NAME]   the tables of a flight, or the columns of one table
  query N SQL         ask one flight, several as in 41,42, or `all`
  note N TEXT         write down what you found
  serve [N]           all of this in a browser

N is a number, the folder of a copied flight, or `latest`: your newest one. `tt-pilot COMMAND --help` explains more."""

RUN = """Run a command when its turn on the card comes.

  tt-pilot run python bench.py       a Python with TTNN runs it in the warm worker, which keeps the mesh and the weights
  tt-pilot run bench.py              the same
  tt-pilot run -d ./train job.toml   in the background; prints a number for logs, wait and stop
  tt-pilot run --record waits vllm serve MODEL

The command finds a folder in $TT_PILOT_FLIGHT. A file tables/NAME.parquet, .jsonl or .csv there is the table NAME of the
flight, and so is the query in tables/NAME.sql. With a column start_ns in nanoseconds of the monotonic clock, its rows are
in Perfetto too. The card belongs to the command until it ends, so give each step of a script a run of its own."""

COMPARE = """Time edits of a source tree against the unchanged code, or compare flights.

  tt-pilot compare --edit 'reader.cpp:kDepth = 1=>kDepth = 4' -- bench.py
  tt-pilot compare --edit fast.patch --edit ../other-checkout --rounds 3 -- python -m bench
  tt-pilot compare 41 42
  tt-pilot compare 41,43 42,44            several per side show how far equal runs are apart

An edit is FILE:OLD=>NEW, a patch file or another checkout. Each --edit is a variant, and can have several edits. The
variants are copies of TREE/src, so you can go on editing. Each run is a flight, and the base runs before and after every
round. The benchmark appends lines such as {"name": "4 users", "ms": [31.2, 31.4], "output": [1, 2]} to $TT_PILOT_REPORT."""

QUERY = """Ask flights with DuckDB SQL, or with just the name of a table. `tables N` lists the tables.

  tt-pilot query latest "SELECT label, sum(own_us) FROM trace_ops WHERE trace = 0 GROUP BY 1 ORDER BY 2 DESC"
  tt-pilot query 41,42 "SELECT flight, avg(ns) / 1e6 AS ms FROM replays GROUP BY 1"
  tt-pilot query all "SELECT flight, sql FROM history WHERE error IS NOT NULL"

Every table has a column flight. SQL can read other files too, as in FROM 'results/*.parquet'. The question and its answer go
to the table history."""


def _parser() -> argparse.ArgumentParser:  # noqa: PLR0915 - a list of options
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

    def command(name: str, action: Any, about: str, **more: Any) -> Any:
        sub = commands.add_parser(name, description=about, formatter_class=raw, **more)
        sub.set_defaults(action=action)
        return sub.add_argument

    def flight(add: Any, *, optional: bool = True) -> None:
        about = (
            "number, latest (default), or the folder of a copy" if optional else "number or latest"
        )
        more = {"nargs": "?", "default": "latest"} if optional else {}
        add("flight", metavar="N", help=about, **more)

    def fly(add: Any) -> None:
        add(
            "-d",
            "--detach",
            action="store_true",
            help="print the number and return; the flight outlives this shell",
        )
        add("--note", default="", metavar="TEXT", help="what you changed, and what you expect")
        add(
            "--timeout",
            type=_seconds,
            metavar="SECONDS",
            help="interrupt a run after this time on the card",
        )
        add(
            "--record",
            choices=RECORD,
            help="what the flight recorder keeps: nothing, every op, or also what kernels wait for (default: ops for Python, else off)",
        )
        add(
            "--disk-mb",
            type=_count,
            default=0,
            metavar="MB",
            help="discard the oldest records above this size (default: unlimited)",
        )

    def rows(add: Any) -> None:
        add("--json", action="store_true", help="print JSON, with full texts")
        add(
            "-n",
            type=_count,
            metavar="ROWS",
            help=f"rows to print, 0 for all (default: {ROWS}, or all as JSON)",
        )

    add = command("run", _run, RUN, usage="tt-pilot run [OPTIONS] COMMAND ...")
    fly(add)
    add(
        "--cold",
        action="store_true",
        help="start a new process, as for a server whose child processes open the card",
    )
    add(
        "--tree",
        type=Path,
        metavar="DIR",
        help="import Python code from DIR/src, not the installed one",
    )
    add("argv", nargs=argparse.REMAINDER, metavar="COMMAND ...")

    usage = (
        "tt-pilot compare [OPTIONS] --edit EDIT ... -- SCRIPT ...\n       tt-pilot compare BASE NEW"
    )
    add = command("compare", _compare, COMPARE, usage=usage)
    fly(add)
    rows(add)
    add(
        "--edit",
        dest="edits",
        nargs="+",
        action="append",
        default=[],
        metavar="EDIT",
        help="a variant",
    )
    add("--rounds", type=_count, default=1, help="runs per variant (default: 1)")
    add(
        "--tree",
        type=Path,
        default=Path(),
        metavar="DIR",
        help="the checkout to change (default: this folder)",
    )
    add(
        "--by", choices=compare.PARTS, default="label", help="what tells ops apart (default: label)"
    )
    add("argv", nargs="*", metavar="-- SCRIPT ... | BASE NEW")

    about = "Show who has the card and who waits. The seconds count from the start, or from the submission of a waiting flight.\nA process with `no turn` was started without tt-pilot."
    command("status", _status, about)("--json", action="store_true", help="print JSON")
    add = command(
        "ls", _ls, "List the flights, newest first. The runs of a comparison are under --parent."
    )
    rows(add)
    add("--project", default="", metavar="NAME", help="only flights of this project")
    add("--parent", metavar="N", help="the flights that this one started")
    add = command("show", _show, "Show one flight.")
    flight(add)
    add("--json", action="store_true", help="print JSON")
    add = command("logs", _logs, "Print what a flight printed.")
    flight(add)
    add("-n", type=_count, default=0, metavar="LINES", help="only the last lines")
    add("-f", "--follow", action="store_true", help="go on until it ends")
    flight(
        command("wait", _wait, "Wait until a flight ends, and exit with its exit code."),
        optional=False,
    )
    about = "Interrupt a flight so that it can close the card, or take it out of the queue. A second `stop` sends SIGTERM to the command.\nWithout a flight, close the warm card."
    command("stop", _stop, about)("flight", nargs="?", metavar="N", help="number or latest")
    command("reset", _reset, "Reset the card when its turn comes, and check that all chips answer.")
    commands.choices["reset"].set_defaults(argv=[], note="", detach=False, disk_mb=0)
    add = command(
        "note",
        _note,
        "Add what you found to the note of a flight. `ls`, `show` and the browser show it. An empty TEXT clears the note.",
    )
    flight(add, optional=False)
    add("text", nargs="+", metavar="TEXT")
    add = command("query", _query, QUERY)
    rows(add)
    add(
        "flight",
        metavar="N",
        help="number, latest, the folder of a copy, several with commas, or all",
    )
    add("query", metavar="SQL", help="SQL or the name of a table; - reads it from stdin")
    add = command(
        "tables",
        _tables,
        "List the tables of a flight with what a row is, or explain the columns of one table.",
    )
    flight(add)
    add("name", nargs="?", metavar="NAME", help="explain this table")
    add("--json", action="store_true", help="print JSON")
    add = command(
        "perfetto",
        _perfetto,
        "Open the timeline of a flight in Perfetto, which comes with tt-pilot, or write it to a file.",
    )
    flight(add)
    add(
        "--from", dest="begin", type=_moment, metavar="S", help="begin at this second of the flight"
    )
    add("--to", dest="end", type=_moment, metavar="S", help="end at this second")
    add(
        "-o",
        "--output",
        type=Path,
        metavar="FILE",
        help="write a trace for ui.perfetto.dev and do not serve it",
    )
    add("--port", type=int, default=9002)
    add = command("serve", _serve, "Browse flights on localhost until Ctrl-C.")
    add("flight", nargs="?", metavar="N", help="number or latest")
    add("--port", type=int, default=9002)
    about = "Say where the program on the card hangs, while its process still runs. Some checks halt cores, so use it only when you\nare ready to end the program."
    command("hang", _hang, about)(
        "folder",
        nargs="?",
        type=Path,
        help="where the report goes (default: the flight with the card)",
    )
    return parser


FLIES = {"run", "reset"}  # the flight itself is the history


def main(argv: list[str] | None = None) -> int:
    """Run one command, and remember it unless it makes a flight, which is a memory of its own."""
    typed = list(sys.argv[1:] if argv is None else argv)
    began, copy = time.perf_counter(), _Copy(sys.stdout)
    args = argparse.Namespace()
    error = ""
    try:
        with contextlib.redirect_stdout(cast("TextIO", copy)):
            _parser().parse_args(typed or ["--help"], args)
            args.typed = typed
            if "json" in args and "n" in args:
                args.n = (ROWS if args.n is None and not args.json else args.n) or None
            return args.action(args)
    except SystemExit as end:  # of argparse, which printed the problem
        error = "wrong arguments" if end.code else ""
        raise
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        error = "interrupted"
        return 128 + signal.SIGINT
    except (LookupError, OSError, duckdb.Error) as problem:
        error = str(problem)
        print(f"tt-pilot: {error}", file=sys.stderr)
        return 2
    finally:
        # A query remembers itself with its rows, and so does one from the browser.
        name = typed[0] if typed else "help"
        silent = {*FLIES, "query"} | ({"compare"} if "--" in typed else set())
        if error == "wrong arguments" or name not in silent:
            history.remember(
                _about(args),
                command=name,
                arguments=typed[1:],
                error=error or None,
                # What `logs` shows is in the flight already.
                output=None if name == "logs" else "".join(copy.text) or None,
                ms=round((time.perf_counter() - began) * 1e3, 1),
            )


def _about(args: argparse.Namespace) -> list[Flight]:
    """Return the flights that a command named."""
    names = (
        getattr(args, "flight", None)
        or getattr(args, "parent", None)
        or ",".join(getattr(args, "argv", []))
    )
    with contextlib.suppress(LookupError):
        return Flight.select(names) if names and names != "all" else []
    return []
