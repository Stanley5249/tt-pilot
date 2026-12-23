"""Keep a Tenstorrent card open between the runs of Python scripts. See docs/usage.md."""

import sys
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager

PHASE = "tt-pilot.phase"


class CorruptError(RuntimeError):
    """The results of a command are wrong, because it changed weights on the device."""


@contextmanager
def _span(event: str, name: str) -> Generator[None]:
    ttnn = getattr(sys.modules.get("ttnn"), "_ttnn", None)
    recorder = getattr(ttnn, "flight_recorder", None)
    if recorder is None or not recorder.enabled():
        yield
        return
    began = recorder.now_ns()
    try:
        yield
    finally:
        recorder.span(event, began, recorder.now_ns(), text=name)


def phase(name: str) -> AbstractContextManager[None]:
    """Name a part of a benchmark, so that `tt-pilot compare` shows its traces under that name."""
    return _span(PHASE, name)


def scope(name: str) -> AbstractContextManager[None]:
    """Name the ops enqueued or captured here, such as a layer. Scopes can be nested."""
    return _span("scope", name)
