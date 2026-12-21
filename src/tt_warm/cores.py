"""Keep one CPU core free for the steps of a benchmark.

The thread that runs the steps shares this core with TTNN's reader, and the two keep it busy. Any other thread that
lands there takes 1 to 3 ms from a step.
"""

import os
from pathlib import Path


def step_core(cores: set[int]) -> int:
    """The core for the steps: the fastest, because some processors have two kinds."""
    return max(sorted(cores), key=_speed)


def leave_step_core() -> None:
    """Keep this thread, and the threads that it starts later, off the core for the steps."""
    cores = os.sched_getaffinity(0)
    if others := cores - {step_core(cores)}:
        os.sched_setaffinity(0, others)


def _speed(core: int) -> int:
    try:
        return int(Path(f"/sys/devices/system/cpu/cpu{core}/cpufreq/cpuinfo_max_freq").read_text())
    except (OSError, ValueError):
        return 0
