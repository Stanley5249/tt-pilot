# tt-pilot agent rules

Use the [`tenstorrent` skill](https://github.com/Stanley5249/tt-skills/blob/main/skills/tenstorrent/SKILL.md) for hardware access, recovery and how to read device performance.

## Where knowledge belongs

- Cover the first steps in the [README](README.md), and workflows, event names and metric limits in [Usage](docs/usage.md). Readers must be able to finish a task without the skill.
- Read [Design](docs/design.md) before changing the worker, collection or the views. State the rules any implementation must keep.
- Keep tradeoffs and failures in [Decisions](docs/decisions.md) while they affect future choices. Drop obsolete advice.
- `COMMENT ON` in the [SQL files](src/tt_pilot/sql) is the only description of a table, view or macro. Its first line is the question that it answers, and the other lines say how to read the answer. Give one only to what a reader would query, because it adds a line to `help`. A helper gets a `--` comment. [`columns.sql`](src/tt_pilot/sql/columns.sql) defines each column once for all views, so a column with another meaning needs [another name](docs/decisions.md#name-a-table-after-its-rows). Link to `help` or `--columns` from the docs instead of repeating a column or threshold.
- The stream format belongs to tt-metal's `stream.hpp` and `hostdev/flight_recorder.h`. Give a field a new name when its meaning changes.

## Constraints

- Only [`worker.py`](src/tt_pilot/worker.py) and what it runs may import ttnn or torch. It runs in [the workload's Python](docs/design.md#which-python-runs-what), so it may import no other package. Keep ttnn and torch out of the dependencies.
- `hang.py` runs while a program hangs, and imports only the standard library.
- Keep decoding and per-recording metrics in SQL. Follow the [collection and comparison boundaries](docs/design.md#how-does-a-recording-explain-a-change).
- Keep a heuristic off by default, or show its result as a [label beside the measured numbers](docs/decisions.md#label-a-heuristic-and-keep-the-numbers-beside-it).
- Answer questions about one recording with a query over the views, so a reader can repeat it with `tt-pilot query`.
- Keep unknown values NULL. DuckDB's `greatest` and `least` skip NULL, so guard them with a `CASE`.
- During `0.x`, remove obsolete fallbacks when replacing commands, configuration or saved formats.
- Test a rule with the synthetic streams in [`conftest.py`](tests/conftest.py), which needs no device.

## Common mistakes

- A recording can contain request ids, environment variables and paths. Look through it before sharing.
- tt-metal reads the recorder's variables when a command opens the mesh, from the environment of that command. `client.run` must add them after it knows the worker.
- DuckDB gives `&`, `|`, `<<` and `>>` the same precedence, so `a >> 5 & 31` needs no parentheses but `a | b << 4` does.
- Replays with lost records are not `complete`, and busy replays lose more. Take replay times from all replays and op costs from `costs()`.
- `os.kill` with the pid of a process that never started can signal ourselves. Keep such a pid at 0 and check it first.
