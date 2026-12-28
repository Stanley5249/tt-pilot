# tt-pilot

Share one Tenstorrent card between people and coding agents, and see what each workload did on it.

Every command on the card is a **flight**. A flight has a number, waits for its turn, and keeps the command, its output, its own measurements and what the chips recorded. The command line and the browser read a flight through the same SQL tables, and Perfetto draws it.

## Install

On Linux, install [uv](https://docs.astral.sh/uv/getting-started/installation/) and install tt-pilot once for all projects.

```sh
uv tool install --python 3.12 git+https://github.com/Stanley5249/tt-pilot
```

A workload runs in its own environment, so prefix the command with `pixi run` or `uv run`. To see what the chips do, use a TTNN with the flight recorder, such as [TT-Metal v0.83.0-conda.5](https://github.com/Stanley5249/tt-metal/releases/tag/v0.83.0-conda.5). Everything else works with any TTNN, and saved flights need neither TTNN nor a card.

## Use

```sh
pixi run tt-pilot run python bench.py    # waits for the card, and prints its number, such as 184
tt-pilot show 184                        # where it came from, and how it ended
tt-pilot perfetto 184                    # what the chips and the host did over time
tt-pilot query 184 "SELECT label, sum(own_us) AS us FROM trace_ops GROUP BY 1 ORDER BY 2 DESC"
tt-pilot serve                           # all flights in a browser
```

Did an edit help? This runs the script on copies of your sources, with the unchanged code before and after each round:

```sh
pixi run tt-pilot compare --rounds 3 --edit 'reader.cpp:kDepth = 1=>kDepth = 4' -- bench.py
```

A command can write `$TT_PILOT_FLIGHT/tables/loss.jsonl`. It becomes the table `loss`, beside the tables of tt-pilot.

What did an agent look at? Every question and its answer is a row of the table `history`:

```sh
tt-pilot query all "SELECT asked, flight, agent, sql, error FROM history ORDER BY asked DESC"
```

## Documentation

[Usage](docs/usage.md) | [Perfetto](docs/perfetto.md) | [Architecture](docs/architecture.md) | [Design decisions](docs/decisions.md) | [Contributing](CONTRIBUTING.md)

## License

[MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.
