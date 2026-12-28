"""Time many changes of a source tree with one command.

The benchmark is any script that appends JSON lines to the file that $TT_PILOT_REPORT names:

    {"name": "4 users", "ms": [31.2, 31.4, ...], "output": [...]}

`ms` has the time of every step. All variants must take the same steps on the same inputs. `output` is what the
steps computed, such as tokens, and the table says whether a variant computed the same. Without it, the output counts
as unchecked. `name` tells several lines of one script apart.
"""

import json
import math
import os
import shutil
import statistics
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Self

from tt_pilot import decide
from tt_pilot.client import LATE, Ran
from tt_pilot.variants import EditError, Variant, make, snapshot
from tt_pilot.worker import ROUND, VARIANT

# environment, log and time limit in seconds -> how the command ended
type Run = Callable[[dict[str, str], Path, float], Ran]


# A variant that takes much longer than the base hangs. It may compile every kernel and load the weights again.
FIRST_LIMIT, SPARE, FACTOR = 600.0, 45.0, 3.0


def largest_error(output: Any, base: Any) -> float:
    """The largest relative difference between the numbers of two outputs.

    Infinite if anything else differs, such as a string, a length or a NaN.
    """
    if isinstance(output, list) and isinstance(base, list) and len(output) == len(base):
        return max(map(largest_error, output, base), default=0.0)
    if isinstance(output, dict) and isinstance(base, dict) and output.keys() == base.keys():
        return max((largest_error(output[key], base[key]) for key in base), default=0.0)
    if isinstance(output, bool) or isinstance(base, bool):
        return 0.0 if output is base else math.inf
    if output == base:
        return 0.0
    if not (isinstance(output, float) or isinstance(base, float)):
        return math.inf
    try:
        error = abs(output - base) / max(abs(output), abs(base))
    except (TypeError, ZeroDivisionError, OverflowError):
        error = math.inf
    return error if math.isfinite(error) else math.inf


@dataclass
class Case:
    """The runs of one line of the report."""

    ms: list[list[float]] = field(default_factory=list)
    output: Any = None

    def against(self, base: Self, tolerance: float = 0.0) -> str:
        """Whether the steps computed what those of the base did. Nothing can be said without both outputs.

        tolerance: the largest relative error of a floating-point number that still counts as close.
        """
        if self.output is None or base.output is None:
            return "unchecked"
        error = largest_error(self.output, base.output)
        if error == 0:
            return "same"
        return "close" if error <= tolerance else "different"


@dataclass
class Tried:
    """A variant with its results."""

    name: str
    folder: Path
    diff: str
    cases: dict[str, Case] = field(default_factory=dict)
    error: str = ""
    rounds: int = 0  # runs so far; the worker's recording names each run by variant and round


def _cases(text: str) -> dict[str, tuple[list[float], Any]]:
    """Index one run's step times and output by the benchmark's case name."""
    cases = {}
    for number, line in enumerate(text.splitlines(), 1):
        try:
            case = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError(f"the report has a broken line {number}") from error
        if not (isinstance(case, dict) and isinstance(case.get("name", ""), str)):
            raise TypeError(f"invalid case on line {number}")
        name = case.get("name", "")
        if name in cases:
            raise ValueError(f"duplicate case {name!r} on line {number}")
        times = case.get("ms")
        if (
            not isinstance(times, list)
            or not times
            or not all(type(t) in (int, float) and 0 <= t < math.inf for t in times)
        ):
            raise ValueError(
                f"expected a nonempty array of nonnegative step times in ms on line {number}"
            )
        cases[name] = times, case.get("output")
    if not cases:
        raise ValueError("the report has no cases")
    return cases


class Comparison:
    """Bracket each round of variants with base runs."""

    def __init__(  # noqa: PLR0913 - one place gives every option of the command line
        self,
        root: Path,
        run: Run,
        least: decide.Least,
        limit: float | None = None,
        trim_percent: int = 0,
        *,
        variants: Sequence[Variant] = (),
        tolerance: float = 0.0,
    ) -> None:
        """Copy the sources of the base and of every variant, so that an edit that does not fit fails before any run.

        root: the base checkout. least: the smallest change that matters.
        limit: seconds that a run may take. Without it, the base's run decides.
        tolerance: see `Case.against`.
        """
        names = ["base", *(v.name for v in variants)]
        if not all(names) or len(set(names)) < len(names):
            raise EditError(f"every variant needs a name of its own, and not base: {names[1:]}")
        self.tolerance = tolerance
        self.trim_percent = trim_percent
        self.run, self.least = run, least
        self.tried: list[Tried] = []
        self.history: list[dict[str, Any]] = []
        self.fixed, self.limit = limit, limit or FIRST_LIMIT
        self.folder = Path(tempfile.mkdtemp(prefix="tt-pilot-"))
        try:
            self.base = Tried("base", snapshot(root, self.folder / "0"), "")
            for index, variant in enumerate(variants, 1):
                folder = self.folder / str(index)
                self.tried.append(
                    Tried(variant.name, folder, make(variant, self.base.folder, folder))
                )
        except BaseException:
            self.close()
            raise

    def go(self, rounds: int) -> None:
        """Run the base before and after the variants of every round."""
        # The first run compiles and loads. On Qwen4, its steps then took 1% longer too.
        self.started = time.monotonic()
        self._measure(self.base)
        self.base.cases.clear()
        if not self.base.error:
            began = time.monotonic()
            self._measure(self.base)
            self.limit = self.fixed or SPARE + FACTOR * (time.monotonic() - began)
        for number in range(rounds):
            # A failed base run leaves the variants nothing to compare with, so stop.
            waiting = [t for t in self.tried if not number or self.unclear(t)]
            if self.base.error or not waiting:
                break
            # The other way round each time, so that a slow drift cannot favor a place in the line.
            for tried in waiting[:: -1 if number % 2 else 1]:
                self._measure(tried)
            self._measure(self.base)

    def _measure(self, tried: Tried) -> None:
        """Run one version and say at once what came out."""
        self._read(tried)
        self.history[-1]["error"] = tried.error or None
        times = ", ".join(
            f"{name} {sum(case.ms[-1]) / len(case.ms[-1]):.3f} ms".strip()
            for name, case in tried.cases.items()
        )
        if any(self._output(tried, name) == "different" for name in tried.cases):
            times += ", OUTPUT DIFFERS"
        seconds = time.monotonic() - self.started
        print(
            f"{seconds:4.0f} s  {tried.name}: {'; '.join(filter(None, [times, tried.error]))}",
            file=sys.stderr,
            flush=True,
        )

    def _output(self, tried: Tried, name: str) -> str:
        return tried.cases[name].against(self.base.cases[name], self.tolerance)

    def _read(self, tried: Tried) -> None:
        report, log = tried.folder / "report", tried.folder / "log"
        report.unlink(missing_ok=True)
        path = f"{tried.folder / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"
        env = {"PYTHONPATH": path, "TT_PILOT_REPORT": str(report), VARIANT: tried.name}
        began = time.monotonic()
        ran = self.run(env | {ROUND: str(tried.rounds)}, log, self.limit)
        elapsed = round(time.monotonic() - began, 3)
        worker = asdict(ran)
        code = worker.pop("code")
        tried.rounds += 1

        if code == LATE:
            tried.error = f"no end after {self.limit:.0f} s, so it may hang"
        elif code:
            tried.error = f"exit code {code}: {ran.problem or _reason(log)}"
        elif not report.exists():
            tried.error = "the benchmark wrote nothing to the file that TT_PILOT_REPORT names"
        # Keep the original JSON lines, including partial output from a failed run.
        data = report.read_bytes() if report.exists() else b""
        try:
            text = data.decode()
        except UnicodeDecodeError as error:
            tried.error = tried.error or f"invalid UTF-8 in the report at byte {error.start}"
            text = data.decode(errors="replace")
        self.history.append(
            {
                "variant": tried.name,
                "round": tried.rounds - 1,
                "warmup": tried is self.base and tried.rounds == 1,
                "timeout_s": self.limit,
                "exit_code": code,
                "elapsed_s": elapsed,
                "worker": worker,
                "report_jsonl": text,
            }
        )
        try:
            cases = _cases(text)
        except (ValueError, TypeError) as error:
            tried.error = tried.error or str(error)
            return
        steps = {name: len(times) for name, (times, _) in cases.items()}
        wanted = {name: len(case.ms[0]) for name, case in self.base.cases.items()}
        if tried.error:  # the cases before the failure still count
            wanted = {name: n for name, n in wanted.items() if name in steps}
        if self.base.cases and steps != wanted:
            tried.error = tried.error or f"reported the steps {steps} and not {wanted} as the base"
            return
        for name, (times, output) in cases.items():
            case = tried.cases.setdefault(name, Case())
            if not tried.error and case.ms and largest_error(case.output, output) != 0:
                tried.error = "two runs of this version gave different outputs"
            case.ms.append(times)
            case.output = output

    # -- results -----------------------------------------------------------------------

    @staticmethod
    def base_rounds(tried: Tried) -> range:
        """The runs of the base around the variant's own. Run 0 compiles and loads, so nothing is compared with it."""
        return range(1, tried.rounds + 2)

    def changes(self, tried: Tried) -> dict[str, decide.Change]:
        """The change of every case, against the base runs around the variant's own runs."""
        # The base's cases start with its run 1.
        beside = len(self.base_rounds(tried))
        return {
            name: decide.change(
                base.ms[:beside], tried.cases[name].ms, self.trim_percent, self.least.noise_percent
            )
            for name, base in self.base.cases.items()
            if name in tried.cases
        }

    @staticmethod
    def _times(case: Case) -> dict[str, float]:
        """All runs of a case have the same step count."""
        means = list(map(statistics.fmean, case.ms))
        return {
            "mean_ms": round(statistics.fmean(means), 3),
            "fastest_run_ms": round(min(means), 3),
            "slowest_run_ms": round(max(means), 3),
        }

    def unclear(self, tried: Tried) -> bool:
        """Whether another round could settle it."""
        return not tried.error and (
            not self.least.adaptive
            or any(
                change.crosses(self.least.ms(change.base_ms))
                for change in self.changes(tried).values()
            )
        )

    def save(self, folder: Path, argv: list[str], rounds: int) -> Path:
        """Save the reports outside the temporary source copies before device analysis."""
        reasons = {}
        for tried in self.tried:
            if tried.error:
                reason = "failed"
            elif self.base.error:
                reason = "base failed"
            elif tried.rounds >= rounds:
                reason = "round limit"
            else:
                reason = "threshold reached"
            reasons[tried.name] = reason
        data = {
            "command": argv,
            "least": self.least.text,
            "max_rounds": rounds,
            "trim_percent": self.trim_percent,
            "tolerance": self.tolerance,
            "noise_percent": self.least.noise_percent if self.least.adaptive else None,
            "diffs": {tried.name: tried.diff for tried in self.tried},
            "runs": self.history,
            "stopped": reasons,
        }
        file = folder / "reports.json"
        file.write_text(json.dumps(data), newline="\n")
        return file

    def results(self) -> tuple[list[dict[str, Any]], str]:
        """Build the table and flight summary from the same measurements."""
        summary = []
        out: list[dict[str, Any]] = []
        for name, case in self.base.cases.items():
            row = {"variant": "base", "case": name} | self._times(case)
            out.append(row | {"runs": len(case.ms), "note": self.base.error})
        for tried in self.tried:
            if tried.error:
                summary.append(f"{tried.name} failed")
                out.append({"variant": tried.name, "status": "failed", "note": tried.error})
            for name, change in self.changes(tried).items():
                row: dict[str, Any] = {"variant": tried.name, "case": name}
                row |= self._times(tried.cases[name])
                row["change_ms"] = round(change.ms, 3)
                detail = f"{tried.name} {name}".rstrip() + f" {row['change_ms']:+g} ms"
                if change.base_ms:
                    row["change_pct"] = round(100 * change.ms / change.base_ms, 1)
                    detail += f" ({row['change_pct']:+.1f}%)"
                if self.least.adaptive:
                    row["margin_ms"] = round(change.margin, 3)
                output = self._output(tried, name)
                row |= {"output": output, "runs": len(tried.cases[name].ms)}
                summary.append(detail if output == "same" else f"{detail} [{output}]")
                if output in ("close", "different"):
                    error = largest_error(tried.cases[name].output, self.base.cases[name].output)
                    row["output_error"] = float(f"{error:.2g}") if math.isfinite(error) else None
                out.append(row | {"note": "" if tried.diff else "no difference from the base"})
        return out, ", ".join(summary)

    def close(self) -> None:
        """Delete the copies."""
        shutil.rmtree(self.folder)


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
