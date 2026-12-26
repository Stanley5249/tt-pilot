"""Estimate changes and, when the caller asks for it, say which ones need more runs."""

import math
import statistics
from dataclasses import dataclass

NOISE_PERCENT = 0.1  # of a step, between two runs of the same code in a warm process
WEIGHT = 4  # how many runs the usual spread counts for
SURE = 2.6  # standard errors, about 99%
UNUSUAL = (
    2  # times the usual variance, from which on only the runs themselves say how much they vary
)
# The same 99% by the number of runs beyond the first of each side, for a spread that those runs only estimate.
T99 = (63.66, 9.92, 5.84, 4.60, 4.03, 3.71, 3.50, 3.36, 3.25, 3.17)


@dataclass(frozen=True)
class Least:
    """The smallest change that matters, such as `0.3%` of a step or `0.1ms`."""

    text: str
    noise_percent: float = NOISE_PERCENT
    """How much two runs of the same code usually differ."""

    @property
    def adaptive(self) -> bool:
        """Whether the caller asked to stop early."""
        return self.text != "off"

    def options(self) -> str:
        """The command line options that apply, so a reader knows what the margin assumed."""
        noise = f" --noise-percent {self.noise_percent}" if self.adaptive else ""
        return f"--least {self.text}{noise}"

    def rounds(self, limit: int | None) -> int:
        """Repeat only when the caller requests more rounds or a stopping threshold."""
        if limit is None:
            return 4 if self.adaptive else 1
        if limit < 1:
            raise LookupError("--rounds must be positive")
        return limit

    def ms(self, step: float) -> float:
        """The same in ms, for a step that takes `step` ms."""
        if self.text.endswith("ms"):
            return float(self.text.removesuffix("ms"))
        return float(self.text.removesuffix("%")) / 100 * step


@dataclass(frozen=True)
class Change:
    """How a variant's time differs from the base, in the unit of the times, which is ms for steps."""

    ms: float
    margin: float
    base_ms: float

    def crosses(self, least: float) -> bool:
        """Does the interval touch either threshold for another round?"""
        return abs(self.ms) - self.margin <= least <= abs(self.ms) + self.margin


def differences(base: list[list[float]], runs: list[list[float]]) -> list[list[float]]:
    """For every run, the time of each step minus the base's usual time of the same step."""
    usual = [statistics.median(step) for step in zip(*base, strict=True)]
    return [[a - b for a, b in zip(run, usual, strict=True)] for run in runs]


def change(
    base: list[list[float]],
    runs: list[list[float]],
    trim_percent: int = 0,
    noise_percent: float = NOISE_PERCENT,
) -> Change:
    """Compare runs that computed the same steps. The margin assumes `noise_percent` until the runs show more."""
    steps = differences(base, runs)
    zero, moved = (
        [_trimmed(run, trim_percent) for run in side] for side in (differences(base, base), steps)
    )
    base_ms = statistics.mean(statistics.mean(run) for run in base)
    usual = noise_percent / 100 * base_ms
    squares = sum((x - statistics.mean(xs)) ** 2 for xs in (zero, moved) for x in xs)
    freedom = len(zero) + len(moved) - 2
    variance, sure = (WEIGHT * usual**2 + squares) / (WEIGHT + freedom), SURE
    if freedom:
        seen = squares / freedom
        variance = max(variance, seen)
        if seen > UNUSUAL * usual**2:  # on a noisy host, the usual spread says nothing
            sure = T99[min(freedom, len(T99)) - 1]
    margin = sure * math.sqrt(variance * (1 / len(zero) + 1 / len(moved)))
    if len(runs) == 1:
        # A change of the code moves most steps alike. Time that only some steps lost can also be another process on
        # the host, and only a second run tells the two apart.
        margin += abs(moved[0] - statistics.median(steps[0]))
    return Change(statistics.mean(moved) - statistics.mean(zero), margin, base_ms)


def _trimmed(values: list[float], percent: int) -> float:
    """Drop the requested share of differences at each end."""
    cut = len(values) * percent // 100
    if not cut:
        return statistics.mean(values)
    return statistics.mean(sorted(values)[cut : len(values) - cut])
