# Contributing

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then the global tools with `pixi global install just bun actionlint shellcheck zizmor tombi`. `uv run` installs Ruff, pyrefly and pytest.

## Check a change

Run `just fix` and `just ci` before committing. Commit `uv.lock` with any manifest change.

Run `just test` for the unit tests without a card or TTNN. Tests of the interpreter skip without TTNN, so also run them with the Python of a workload. In the folder of a Pixi project, with `TT_PILOT` as the path of this checkout:

```sh
pixi run env PYTHONPATH="$TT_PILOT/src:$TT_PILOT/.venv/lib/python3.12/site-packages" \
    python -m pytest -c "$TT_PILOT/pyproject.toml" "$TT_PILOT/tests/test_runner.py"
```

To try a change on a workload, install the checkout with `uv tool install --python 3.12 --editable .`. The `tt-pilot` command then always runs its files.

## Change the flight browser

Run `bun install` and `bun run --bun playwright install chromium --only-shell` before the first `just check`. Follow the [UI guide](docs/ui.md) and rebuild with `just build` after frontend changes. Run `uv run tt-pilot serve` to check the pages. `just lint` includes Stylelint through Bun.

## Change a query

Read the [architecture](docs/architecture.md) before changing collection, the worker or the views. Test a measurement with the [synthetic streams](tests/conftest.py). Use `uv run pytest tests/test_evidence.py` for recording queries and `uv run pytest tests/test_history.py` for saved results.

Keep each question about one recording reproducible with `tt-pilot query`. Try a filter or group before adding a view. In the [SQL files](src/tt_pilot/sql), use `COMMENT ON` only for entries readers should see in `help`. Put the question on the first line and how to read the answer below it. Give helpers a `--` comment.

Define a column once in [columns.sql](src/tt_pilot/sql/columns.sql). A different meaning needs a [different name](docs/decisions.md#name-a-table-after-its-rows). Point readers to `help` and `--columns` for definitions and thresholds. Keep workflows and [host events](docs/usage.md#host-events) in Usage. Record [decisions](docs/decisions.md) while their evidence still affects a choice.

## Choose what to test

Keep a test if it catches a plausible mistake that other tests miss. Before merging or deleting tests, break the rule and check that another test catches it.

- Test what a user or another module sees, such as the answer of a query. A test that repeats a literal of the code or counts internal calls fails on every refactoring and finds no mistake.
- Stay on this machine. A test that installs a package or opens a website fails when the network is slow. Replace the outside program where we call it, and leave the real one to [the whole path](#check-the-whole-path).
- Read our output with the program that people use, such as Perfetto's engine for a trace, instead of a parser of our own.
- Give cases that differ only in their input one parametrized test.

Aim for at most half as many lines in `tests` as in the Python and SQL of `src`. Above that, look for tests to merge or delete before you add more. This is a reason to look, not a check in CI, because a hard limit would also stop useful tests.

## Check the whole path

Unit tests cannot show what a card does. After a worker change, run a benchmark with the workload's TTNN. Check that `compare` reports both speed and output without a flight recorder, then release the card with `tt-pilot stop`.

For recorder or collector changes, use a TTNN development build with the flight recorder and check these with a traced benchmark:

1. `tt-pilot compare` with a variant that is known to be slower shows the measured change and names the program.
2. `tt-pilot query latest health` shows no loss and no invalid records.
3. A kernel that waits for a page too many ends with a report of the waiting line, and the next command works.
4. After a change to turns, `tt-pilot stop` on a detached flight closes the card, and the next flight opens it without a reset.
5. After `tt-pilot stop`, no process and no `/dev/shm/tt-pilot-*` folder is left.

## Versions in CI

Workflows pin actions by version tag so updates stay readable. [The zizmor policy](.github/zizmor.yml) allows those tags.
