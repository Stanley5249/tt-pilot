"""Time edits of a source tree against the unchanged code, on the same warm worker.

The benchmark is any script that appends JSON lines to the file that $TT_PILOT_REPORT names:

    {"name": "4 users", "ms": [31.2, 31.4, ...], "output": [...]}

`ms` has the time of every step. All variants must take the same steps on the same inputs. `output` is what the steps
computed, such as tokens, and the result says whether a variant computed the same. `name` tells several lines apart.

A comparison is a flight like any other. It adds the tables `variants`, `trials` and `steps`, and the views `changes` and
`program_changes` compare them. Nothing is trimmed or left out on the way there.
"""

import json
import math
import os
import shutil
import statistics
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tt_pilot import database, warm
from tt_pilot.card import LATE, say
from tt_pilot.collect import Collector
from tt_pilot.flight import Flight

REPORT = "TT_PILOT_REPORT"
# A variant that takes much longer than the base hangs. It may compile every kernel and load the weights again.
FIRST_LIMIT, SPARE, FACTOR = 600.0, 45.0, 3.0


def pythonpath(root: Path) -> str:
    """Import this tree before packages on the workload's search path."""
    return os.pathsep.join(filter(None, (str(root / "src"), os.environ.get("PYTHONPATH"))))


@dataclass(frozen=True)
class Variant:
    """A name, and the edits that make it from the base: `FILE:OLD=>NEW`, a patch file or another checkout."""

    name: str
    edits: tuple[str, ...] = ()


def grid(edit: str, values: list[str]) -> list[Variant]:
    """One variant per value, which takes the place of `{}` in the edit."""
    if not values:
        raise LookupError("--grid needs at least one value after the edit")
    if "{}" not in edit:
        raise LookupError(f"{edit!r} has no {{}} for the values")
    new = edit.partition("=>")[2]
    return [Variant(new.replace("{}", v), (edit.replace("{}", v),)) for v in values]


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


# -- one comparison ----------------------------------------------------------------------------


def report(flight: Flight, trial: int = 0) -> dict[str, str]:
    """Return the variable that tells a benchmark where its measurements go."""
    folder = flight.tables / "report"
    folder.mkdir(exist_ok=True)
    return {REPORT: str(folder / f"{trial}.jsonl")}


def prepare(flight: Flight, root: Path, variants: list[Variant]) -> None:
    """Copy the sources of every variant into the flight, so that later edits of the checkout cannot reach a run."""
    if not (root / "src").is_dir():
        raise LookupError(f"no source directory at {root / 'src'}")
    names = ["base", *(v.name for v in variants)]
    if not all(names) or len(set(names)) < len(names):
        raise LookupError(f"every variant needs a name of its own, and not base: {names[1:]}")
    sources = flight.path / "sources"
    base = snapshot(root, sources / "0")
    lines: list[dict[str, Any]] = [{"variant": "base", "edits": [], "diff": ""}]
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


def go(collector: Collector, argv: list[str], rounds: int, limit: float | None) -> bool:
    """Run every variant ``rounds`` times, between runs of the base. Return whether all of them worked."""
    flight = collector.flight
    lines = (flight.tables / "variants.jsonl").read_text().splitlines()
    names = [json.loads(line)["variant"] for line in lines]
    (flight.path / "trials").mkdir()
    ran = dict.fromkeys(names, 0)
    failed: set[str] = set()
    wanted: dict[str, int] = {}  # steps of each case of the base
    begin = time.monotonic()

    def run(name: str) -> None:
        trial = sum(ran.values()) + 1
        warmup, number = trial == 1, ran[name]
        ran[name] += 1
        source = flight.path / "sources" / str(names.index(name))
        env = {"PYTHONPATH": pythonpath(source), warm.VARIANT: name, warm.ROUND: str(number)}
        start_ns = time.monotonic_ns()
        done, cases, error = _trial(collector, argv, trial, env, limit or FIRST_LIMIT)
        steps = {case: len(times) for case, times in cases.items()}
        if name == "base" and not wanted:
            wanted.update(steps)
        elif steps != wanted and not warmup:
            error = error or f"reported the steps {steps} and not {wanted} as the base"
        if error:
            failed.add(name)
        line = {"trial": trial, "variant": name, "round": number, "warmup": warmup}
        line |= {"start_ns": start_ns, "end_ns": time.monotonic_ns(), "error": error} | asdict(done)
        with (flight.tables / "trials.jsonl").open("a", newline="\n") as file:
            file.write(json.dumps(line) + "\n")
        times = ", ".join(
            f"{case} {statistics.fmean(ms):.3f} ms".strip() for case, ms in cases.items()
        )
        what = "warmup" if warmup else f"round {number + (name != 'base')}"
        say(f"{time.monotonic() - begin:4.0f} s  {name} {what}: {error or times}")

    # The first run compiles and loads. On Qwen4, its steps then took 1% longer too.
    run("base")
    if not failed:
        began = time.monotonic()
        run("base")
        limit = limit or SPARE + FACTOR * (time.monotonic() - began)
    for number in range(rounds):
        # The other way round each time, so that a slow drift cannot favor a place in the line.
        for name in names[:0:-1] if number % 2 else names[1:]:
            if not failed & {name, "base"}:
                run(name)
        # A failed run of the base leaves the variants nothing to compare with.
        if "base" not in failed:
            run("base")
    return not failed


def _trial(
    collector: Collector, argv: list[str], trial: int, env: dict[str, str], limit: float
) -> tuple[warm.Ran, dict[str, list[float]], str]:
    """Run the benchmark once. Return how it ended, the times that it reported, and what went wrong."""
    flight = collector.flight
    env |= report(flight, trial)
    log = flight.path / "trials" / f"{trial}.log"
    with log.open("wb") as file, Path(os.devnull).open("rb") as stdin:
        files = (stdin.fileno(), file.fileno(), file.fileno())
        done = warm.run(collector, argv, limit, env, files)
    error = ""
    if done.code == LATE:
        error = f"no end after {limit:.0f} s, so it may hang"
    elif done.code:
        error = f"exit code {done.code}: {done.problem or _reason(log)}"
    try:
        return done, steps_of(Path(env[REPORT])), error
    except LookupError as problem:
        return done, {}, error or str(problem)


# -- two flights -------------------------------------------------------------------------------

# An absent op is unknown unless a complete replay proves it did not run.
MEASURE = """
WITH chosen AS (FROM replays WHERE chip = $1 AND trace = busiest($1, NULL))
SELECT 'replay', avg(ns) / 1e3 FROM chosen
UNION ALL SELECT what, us + idle_before_us FROM costs(on_chip := $1, per := $2)
UNION ALL
SELECT DISTINCT group_name($2, p.label, p.outputs, x.scope, c.call), NULL
FROM calls c JOIN programs p USING (pid, program) LEFT JOIN scopes x USING (pid, call)
WHERE c.trace = busiest($1, NULL) AND c.call NOT IN (SELECT call FROM trace_ops(on_chip := $1))
  AND NOT EXISTS (FROM chosen WHERE complete)"""


def flights(base: list[Flight], new: list[Flight], *, chip: int, by: str) -> list[dict[str, Any]]:
    """Compare the replays of the busiest trace, and then their parts, the largest difference first.

    No two runs of a server take the same steps, so this is no verdict. With several flights on a side, `spread_us` is how
    far apart those of one side are. What the flights cannot tell is None.
    """

    def measure(flight: Flight) -> dict[str, float | None]:
        with database.open_flight(flight) as db:
            found = dict(db.execute(MEASURE, [chip, by]).fetchall())
        if found["replay"] is None:
            raise LookupError(f"flight {flight.number} has no timed replay on chip {chip}")
        return found

    sides = [[measure(flight) for flight in side] for side in (base, new)]
    rows: list[dict[str, Any]] = []
    for name in dict.fromkeys(name for side in sides for found in side for name in found):
        # An op that did not run took no time.
        times = [
            [us for found in side if (us := found.get(name, 0.0)) is not None] for side in sides
        ]
        before, after = (statistics.fmean(side) if side else None for side in times)
        change = None if before is None or after is None else round(after - before, 6)
        spread = max((max(side) - min(side) for side in times if len(side) > 1), default=None)
        percent = 100 * change / before if before and change is not None else None
        rows.append(
            {
                "name": name,
                "base_us": before,
                "new_us": after,
                "change_us": change,
                "change_pct": percent,
                "spread_us": spread,
            }
        )
    return sorted(rows, key=lambda row: (row["name"] != "replay", -abs(row["change_us"] or 0)))


def _reason(log: Path) -> str:
    """The line of a log that says why a run failed."""
    lines = [x.strip() for x in log.read_text(errors="replace").splitlines() if x.strip()]
    for i, line in enumerate(lines):
        if "error:" in line:  # of the compiler
            return line[:300]
        if "| critical |" in line:  # of TTNN, before a hang can hide the exception
            return line.split("|")[-1].strip()[:300]
        if line == "info:" and lines[i + 1 :]:  # of TT_FATAL
            return lines[i + 1][:300]
    found = [x for x in lines if "Error" in x or x.startswith(("tt-pilot:", "Timeout ("))]
    return (found or lines or ["no output"])[-1][:300]
