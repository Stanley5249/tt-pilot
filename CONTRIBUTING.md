# Contributing

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then the global tools with `pixi global install just bun actionlint shellcheck zizmor tombi`. `uv run` installs Ruff, pyrefly and pytest.

## Checks

Run `just fix` and `just ci` before committing. Commit `uv.lock` with any manifest change.

The unit tests need neither a card nor TTNN. Tests of the runner skip without TTNN, so also run `pytest` in the environment of a workload.

## Check the whole path

Unit tests cannot show what a card does. After a worker change, run a benchmark with the workload's TTNN. Check that `compare` reports both speed and output without a flight recorder, then release the card with `tt-pilot stop`.

For recorder or collector changes, use a TTNN development build with the flight recorder and check these with a traced benchmark:

1. `tt-pilot compare` with a variant that is known to be slower shows the measured change and names the program.
2. `tt-pilot query latest health` shows no loss and no invalid records.
3. A kernel that waits for a page too many ends with a report of the waiting line, and the next command works.
4. After `tt-pilot stop`, no process and no `/dev/shm/tt-pilot-*` folder is left.

## Versions in CI

Workflows name actions by version tag, not by commit hash, so updates stay readable. `.github/zizmor.yml` allows that.
