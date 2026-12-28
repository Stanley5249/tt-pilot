# Agent instructions

Use the [tenstorrent skill](https://github.com/Stanley5249/tt-skills/blob/main/skills/tenstorrent/SKILL.md) for hardware access, recovery and device performance. Keep [workflows](docs/usage.md) usable without the skill. Review a flight for private data before sharing it.

Follow the [browser rules](CONTRIBUTING.md#change-the-browser) when changing the page.

Before changing the worker, collection or views, read the [architecture](docs/architecture.md) and state which constraints the change must preserve. Follow the [contribution guide](CONTRIBUTING.md#change-a-query) for SQL and synthetic tests.

- Keep [worker imports](docs/architecture.md#which-python-runs-what) compatible with the workload's Python. Only `worker.py` and what it runs may import TTNN or PyTorch. Keep `hang.py` on the standard library.
- Follow the [collection and comparison boundaries](docs/architecture.md#how-does-a-recording-explain-a-change). Keep unknown values NULL. Guard DuckDB's `greatest` and `least` with `CASE` because they skip NULL.
- Keep [heuristics](docs/decisions.md#label-a-heuristic-and-keep-the-numbers-beside-it) optional or show the label beside its measurements.
- Treat TT-Metal's `stream.hpp` and `hostdev/flight_recorder.h` as the stream specification. Rename a field when its meaning changes. DuckDB gives `&`, `|`, `<<` and `>>` equal precedence, so write `a | (b << 4)`.
- Save a process as a [`Process`](src/tt_pilot/process.py) and signal it with `Process.signal`. A bare PID can belong to another program by then. Use `os.kill` or `os.killpg` only for a child that we have not reaped yet.
- During `0.x`, remove obsolete fallbacks when replacing commands, configuration or saved formats.
