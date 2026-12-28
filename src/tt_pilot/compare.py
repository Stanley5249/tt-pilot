"""Time edits of a source tree against the unchanged code, and compare any flights with each other.

A trial of a comparison is an ordinary flight with a ``variant``, so everything that works on a flight works on a trial, and
a comparison of edits is a comparison of flights. The benchmark can be any script. When it appends JSON lines to the file that
$TT_PILOT_REPORT names, they are the table ``report``:

    {"name": "4 users", "ms": [31.2, 31.4, ...], "output": [...]}

`ms` has the time of every step. All variants must take the same steps on the same inputs. `output` is what the steps
computed, such as tokens, and the result says whether a variant computed the same. `name` tells several lines apart.
"""

import json
import math
import os
import re
import shutil
import statistics
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tt_pilot import card, warm
from tt_pilot.card import LATE, say
from tt_pilot.collect import Collector
from tt_pilot.database import SOURCES, open_flights
from tt_pilot.flight import Flight, reason

REPORT = "TT_PILOT_REPORT"
BASE = "base"
PARTS = ("label", "outputs", "scope")  # the columns of trace_ops that can tell ops apart
# A variant that takes much longer than the base hangs. It may compile every kernel and load the weights again.
FIRST_LIMIT, SPARE, FACTOR = 600.0, 45.0, 3.0
SQL = SOURCES.joinpath("compare.sql").read_text()


def pythonpath(root: Path) -> str:
    """Import this tree before packages on the workload's search path."""
    return os.pathsep.join(filter(None, (str(root / "src"), os.environ.get("PYTHONPATH"))))


@dataclass(frozen=True)
class Variant:
    """A name, and the edits that make it from the base: `FILE:OLD=>NEW`, a patch file or another checkout."""

    name: str
    edits: tuple[str, ...] = ()


def named(groups: list[list[str]]) -> list[Variant]:
    """Name each variant after what its edits put in, because that is what tells the variants apart."""
    found: dict[str, Variant] = {}
    for edits in groups:
        texts = [edit.partition("=>")[2].strip() or Path(edit).stem or "deleted" for edit in edits]
        text = short = re.sub(r"\s+", " ", ", ".join(texts))[:60]
        number = 1
        while short in {*found, BASE}:
            number += 1
            short = f"{text} ({number})"
        found[short] = Variant(short, tuple(edits))
    return list(found.values())


def make(variant: Variant, base: Path, target: Path) -> str:
    """Apply edits to a copy of the benchmark's base snapshot and return the diff."""
    edits = variant.edits
    # os.path treats a long inline edit as a non-path even on Python 3.12.
    if edits and os.path.isdir(edits[0]):  # noqa: PTH112
        snapshot(Path(edits[0]), target)
        edits = edits[1:]
    else:
        snapshot(base, target)
    for edit in edits:
        if os.path.isfile(edit):  # noqa: PTH113
            done = _git("apply", "--whitespace=nowarn", str(Path(edit).resolve()), folder=target)
            if done.returncode:
                raise LookupError(f"{edit}: {done.stderr.strip()}")
        elif os.path.isdir(edit):  # noqa: PTH112
            raise LookupError(f"put checkout {edit} first so it cannot discard earlier edits")
        else:
            _replace(edit, target)
    command = ("diff", "--no-index", "--no-color", "--no-prefix", str(base / "src"))
    diff = _git(*command, str(target / "src"), folder=target)
    if diff.returncode not in (0, 1):
        raise LookupError(diff.stderr.strip())
    found = diff.stdout
    # Git drops the leading slash of a path. Without the folders, the paths start with `src`.
    for path in (target, base):
        found = found.replace(f"{path}/".removeprefix("/"), "")
    return found


# The tools come from the base. A variant that held its own copy would run that old copy, which may lack options.
TOOLS = ("tt_pilot",)


def snapshot(root: Path, target: Path) -> Path:
    """Freeze the workload sources without the tools or stale bytecode."""
    # Old bytecode could win against a source that changed within the same second.
    old = shutil.ignore_patterns("__pycache__", *TOOLS)
    shutil.copytree(root / "src", target / "src", ignore=old)
    return target


def _git(*args: str, folder: Path) -> subprocess.CompletedProcess[str]:
    # Without the ceiling, git would take the folder for a part of a repository around it, and skip the patch.
    env = {"GIT_CEILING_DIRECTORIES": str(folder.parent), "PATH": "/usr/bin:/bin"}
    command = ["git", *args]
    return subprocess.run(  # noqa: S603
        command, cwd=folder, env=env, capture_output=True, text=True, check=False
    )


def _replace(edit: str, target: Path) -> None:
    """Replace a text that occurs once in a file."""
    end, colon, change = edit.partition(":")
    old, arrow, new = change.partition("=>")
    if not (colon and arrow and old):
        raise LookupError(f"{edit!r} is no FILE:OLD=>NEW, patch file or checkout")
    files = [p for p in (target / "src").rglob("*") if p.is_file() and f"/{p}".endswith(f"/{end}")]
    if len(files) != 1:
        raise LookupError(f"{edit}: {len(files)} files end with {end}")
    text = files[0].read_text()
    if (count := text.count(old)) != 1:
        raise LookupError(f"{edit}: {end} has {old!r} {count} times")
    files[0].write_text(text.replace(old, new), newline="\n")


# -- trials ------------------------------------------------------------------------------------


def report(flight: Flight) -> dict[str, str]:
    """Return the variable that tells a benchmark where its measurements go."""
    return {REPORT: str(flight.tables / "report.jsonl")}


def prepare(flight: Flight, root: Path, variants: list[Variant]) -> None:
    """Copy the sources of every variant into the flight, so that later edits of the checkout cannot reach a run."""
    if not (root / "src").is_dir():
        raise LookupError(f"no source directory at {root / 'src'}")
    sources = flight.path / "sources"
    base = snapshot(root, sources / "0")
    lines: list[dict[str, Any]] = [{"variant": BASE, "edits": [], "diff": ""}]
    for number, variant in enumerate(variants, 1):
        diff = make(variant, base, sources / str(number))
        lines.append({"variant": variant.name, "edits": variant.edits, "diff": diff})
    text = "".join(json.dumps(line) + "\n" for line in lines)
    (flight.tables / "variants.jsonl").write_text(text, newline="\n")


def _case(line: str) -> tuple[str, list[float]]:
    case = json.loads(line)
    name, times = case.get("name", ""), case["ms"]
    if not isinstance(name, str) or not times:
        raise ValueError(line)
    if not all(type(t) in (int, float) and 0 <= t < math.inf for t in times):
        raise ValueError(line)
    return name, times


def steps_of(file: Path) -> dict[str, list[float]]:
    """Return the times of every case of a report. Raise `LookupError` when it is no report."""
    if not file.exists():
        raise LookupError(f"the benchmark wrote nothing to {REPORT}")
    cases: dict[str, list[float]] = {}
    for number, line in enumerate(file.read_text(errors="replace").splitlines(), 1):
        try:
            name, times = _case(line)
        except (ValueError, KeyError, TypeError, AttributeError):
            wanted = '{"name": ..., "ms": [...]}'
            raise LookupError(f"line {number} of the report is not {wanted}") from None
        if name in cases:
            raise LookupError(f"the report has two cases {name!r}")
        cases[name] = times
    if not cases:
        raise LookupError("the report is empty")
    return cases


def go(parent: Flight, argv: list[str], rounds: int, limit: float | None) -> bool:
    """Run every variant ``rounds`` times, between runs of the base. Return whether all of them worked."""
    lines = (parent.tables / "variants.jsonl").read_text().splitlines()
    names = [json.loads(line)["variant"] for line in lines]
    ran = dict.fromkeys(names, 0)
    failed: set[str] = set()
    wanted: dict[str, int] = {}  # steps of each case of the base

    def run(name: str) -> float:
        trial = Flight.create(
            argv, parent=parent.number, variant=name, round=ran[name], record=parent.record
        )
        ran[name] += 1
        source = parent.path / "sources" / str(names.index(name))
        env = {"PYTHONPATH": pythonpath(source)} | report(trial)
        with card.turn(trial), Collector(trial) as collector:
            cases, error = _trial(collector, argv, env, limit or FIRST_LIMIT)
            steps = {case: len(times) for case, times in cases.items()}
            if not wanted:
                wanted.update(steps)
            elif steps != wanted and not error:
                error = f"reported the steps {steps} and not {wanted} as the base"
            if error:
                failed.add(name)
                trial.exit_code = trial.exit_code or 1
            times = ", ".join(
                f"{c} {statistics.fmean(ms):.3f} ms".strip() for c, ms in cases.items()
            )
            trial.result = error or times
        number = f"round {trial.round}" if trial.round or name != BASE else "warmup"
        say(f"flight {trial.number}  {name}  {number}  {trial.seconds:.1f} s  {trial.result}")
        return trial.seconds

    # The first run compiles and loads. On Qwen4, its steps then took 1% longer too.
    run(BASE)
    if not failed:
        limit = limit or SPARE + FACTOR * run(BASE)
    for number in range(rounds):
        # The other way round each time, so that a slow drift cannot favor a place in the line.
        for name in names[:0:-1] if number % 2 else names[1:]:
            if not failed & {name, BASE}:
                run(name)
        # A failed run of the base leaves the variants nothing to compare with.
        if BASE not in failed:
            run(BASE)
    return not failed


def _trial(
    collector: Collector, argv: list[str], env: dict[str, str], limit: float
) -> tuple[dict[str, list[float]], str]:
    """Run the benchmark once. Return the times that it reported, and what went wrong."""
    flight = collector.flight
    with flight.output.open("wb") as file, Path(os.devnull).open("rb") as stdin:
        done = warm.run(collector, argv, limit, env, (stdin.fileno(), file.fileno(), file.fileno()))
    flight.exit_code = done.code
    error = ""
    if done.code == LATE:
        error = f"no end after {limit:.0f} s, so it may hang"
    elif done.code:
        error = f"exit code {done.code}: {reason(flight.output)}"
    try:
        return steps_of(Path(env[REPORT])), error
    except LookupError as problem:
        return {}, error or str(problem)


# -- the comparison ----------------------------------------------------------------------------


def compare(sides: dict[str, list[Flight]], by: str = "label") -> dict[str, Any]:
    """Compare the flights of each side with those of the first one. Return the columns and the rows.

    A row is a case of the report, the replay of the busiest trace, or a group of its ops. `spread_us` is how far apart the
    flights of one side are, so a smaller change says nothing. What the flights cannot tell is None.
    """
    flights = [flight for side in sides.values() for flight in side]
    with open_flights(flights) as db:
        if not db.execute("SELECT 1 FROM duckdb_views() WHERE view_name = 'report'").fetchall():
            db.execute(
                "CREATE TEMP VIEW report AS SELECT 0 AS flight, '' AS name, [0.0] AS ms WHERE false"
            )
        db.execute("CREATE TEMP TABLE sides (flight INTEGER, variant VARCHAR, place INTEGER)")
        rows = [[f.number, name, i] for i, (name, side) in enumerate(sides.items()) for f in side]
        db.executemany("INSERT INTO sides VALUES (?, ?, ?)", rows)
        found = db.execute(SQL.replace("$BY", by))
        return {"columns": [c[0] for c in found.description or []], "rows": found.fetchall()}


def broken(parent: Flight) -> list[str]:
    """Say why each run failed that did."""
    trials = [f for f in reversed(Flight.all()) if f.parent == parent.number]
    return [f"{f.variant} failed: {f.result}" for f in trials if f.state == "failed"]


def trials(parent: Flight) -> dict[str, list[Flight]]:
    """Return the trials of a comparison by variant, without those that failed and the one that warmed the card."""
    found: dict[str, list[Flight]] = {BASE: []}
    for flight in reversed(Flight.all()):
        ours = flight.parent == parent.number and flight.variant and flight.state == "done"
        if ours and (flight.variant, flight.round) != (BASE, 0):
            found.setdefault(flight.variant, []).append(flight)
    return found
