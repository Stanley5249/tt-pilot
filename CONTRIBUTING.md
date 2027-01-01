# Contributing

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then the global tools with `pixi global install just bun actionlint shellcheck zizmor tombi`. `uv run` installs Ruff, pyrefly and pytest.

## Check a change

Run `just fix` and `just ci` before committing. Commit `uv.lock` with any manifest change.

Run `just test` for the unit tests without a card or TTNN. Tests of the interpreter skip without TTNN, so also run them with the Python of a workload. In the folder of a Pixi project, with `TT_PILOT` as the path of this checkout:

```sh
pixi run env PYTHONPATH="$TT_PILOT/src:$TT_PILOT/.venv/lib/python3.12/site-packages" \
    python -m pytest -c "$TT_PILOT/pyproject.toml" "$TT_PILOT/tests/test_runner.py"
```

To try a change from a separate worktree, run `uv sync` there. From the workload's directory, use `pixi run "$TT_PILOT/.venv/bin/tt-pilot" run python bench.py` with `TT_PILOT` set to the worktree's absolute path. This keeps the workload's Python and leaves the shared installation alone.

## Change the web interface

The [Svelte app](web/) is built into [src/tt_pilot/web](src/tt_pilot/web), and the result is committed. Run `bun install` once. After a change, run `bun run svelte-check --fail-on-warnings`, `bun test` and `bun run build`, then `uv run tt-pilot serve N` on a real flight. `bun run dev` reloads the page on each change and takes its data from a `tt-pilot serve` on port 9002. Use Impeccable to review the workflow.

- Make Perfetto easy to open. In five seconds a reader should know what they can inspect. Keep charts secondary and copy quiet. Prefer mature tables and plots to custom controls.
- Follow a query in History to its result and flight. Open the timeline, return, and check the selection, scroll position and URL. Keep full precision available and unknowns distinct from zero.
- Try every interaction in the affected workflow with real data. Scroll large results, use the keyboard, resize, switch views during loading and try an empty flight and a failed query. Check both themes for clipped controls, layout shifts and lost context.
- Treat flight text as untrusted, including in table formatters. Restrict browser SQL to read-only queries on flight data.

To update Perfetto, replace [perfetto-ui.zip](src/tt_pilot/web/perfetto-ui.zip) with the unmodified [release archive](https://github.com/google/perfetto/releases) and update the [license](src/tt_pilot/web/perfetto-LICENSE) from the same tag. For v60.0 the SHA-256 is `394469790515812bf18f7aab2fa155dff529336e812a498d43257e13e9ed7469`. Keep the content security policy, because the upstream build loads analytics.

## Change a query

Try a filter or group on a real recording before adding a view. Keep a shared view when a common question is hard to answer correctly, such as matching replays across trials.

Define measurements once in [SQL](src/tt_pilot/sql) for both interfaces. Follow the [naming rules](docs/decisions.md#name-a-table-after-its-rows). Define columns in [columns.sql](src/tt_pilot/sql/columns.sql). Use `COMMENT ON` for public entries, and say what one row is on its first line. Use `--` for helpers. A table for one serving engine or project belongs into [sql/serving](src/tt_pilot/sql/serving) or into the `tables/` of its flights.

Test the result with [synthetic streams](tests/conftest.py) and `uv run pytest tests/test_database.py`. Include missing records. DuckDB skips NULL in `greatest` and `least`, so guard them with `CASE`. Parenthesize bit operations such as `a | (b << 4)` because shifts and bitwise operators share precedence.

## Test on hardware

After a worker change, run a benchmark with the workload's TTNN. Check that `compare` reports both speed and output without a flight recorder, then release the card with `tt-pilot stop`.

For recorder or collector changes, use a TTNN development build with the flight recorder and check these with a traced benchmark:

1. `tt-pilot compare` with a variant that is known to be slower shows the measured change and names the op.
2. `tt-pilot query N coverage` shows no loss for the test flight N.
3. A kernel that waits for a page too many ends with a report of the waiting line, and the next command works.

After queue changes, stop your detached flight with `tt-pilot stop N` and check that the next flight opens the card without a reset. After stopping the idle worker, check for processes and shared memory left by your test. Other flights may still own resources.
