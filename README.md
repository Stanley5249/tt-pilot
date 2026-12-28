# tt-pilot

Share one Tenstorrent card between people and coding agents. Each `run` creates a flight. The flight waits for the card and keeps the command, output, workload measurements and device recording together. The CLI and web interface query the same data.

## Install

On Linux, install [uv](https://docs.astral.sh/uv/getting-started/installation/) and install tt-pilot once for all projects.

```sh
uv tool install --python 3.12 git+https://github.com/Stanley5249/tt-pilot
```

Python scripts run in the environment of your workload, so prefix the command with `pixi run` or `uv run`. To see what the chips do, use a TTNN with the flight recorder, such as [TT-Metal v0.83.0-conda.5](https://github.com/Stanley5249/tt-metal/releases/tag/v0.83.0-conda.5). Everything else works with any TTNN, and saved flights need neither TTNN nor a card.

## Run and inspect a benchmark

Run your benchmark in its project environment. Replace `184` with the flight number printed by `run`. Other jobs can change which flight `latest` selects.

```sh
pixi run tt-pilot run bench.py
tt-pilot query 184 health     # check recording coverage
tt-pilot serve 184            # choose Timeline for Perfetto, then Ctrl-C to stop serving
tt-pilot query 184 queries    # review saved queries and results
tt-pilot stop                 # stop the idle warm worker
```

`run` takes any other command too, such as `python bench.py`, a training binary or a server. If the card is busy, the command waits for its turn. `tt-pilot status` shows who has the card.

## Investigate a change

[Compare edits](docs/usage.md#compare-edits) against repeated runs of unchanged code. Check outputs and run variation before attributing a speedup to an edit.

[Write your own measurements](docs/usage.md#add-your-own-measurements) to `$TT_PILOT_FLIGHT/tables/`. Join them to recorded work in SQL. Use [History](docs/usage.md#review-query-history) to see what an agent queried and what it received.

## Documentation

[Usage](docs/usage.md) | [Perfetto](docs/perfetto.md) | [Architecture](docs/architecture.md) | [Design decisions](docs/decisions.md) | [Contributing](CONTRIBUTING.md)

## License

[MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.
