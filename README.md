# tt-pilot

Share one Tenstorrent card between people and coding agents, and find out why a workload on it is slow.

Everything that runs on the card is a **flight**. A flight has a number, waits for its turn, and keeps what it did: the command, its output, your measurements and what the chips recorded. The command line and the browser ask flights the same questions in SQL.

## Install

On Linux, install [uv](https://docs.astral.sh/uv/getting-started/installation/) and install tt-pilot once for all projects.

```sh
uv tool install --python 3.12 git+https://github.com/Stanley5249/tt-pilot
```

Python scripts run in the environment of your workload, so prefix the command with `pixi run` or `uv run`. To see what the chips do, use a TTNN with the flight recorder, such as [TT-Metal v0.83.0-conda.5](https://github.com/Stanley5249/tt-metal/releases/tag/v0.83.0-conda.5). Everything else works with any TTNN, and saved flights need neither TTNN nor a card.

## First flight

```sh
pixi run tt-pilot run bench.py    # on the warm card: the next run reuses the mesh and the weights
tt-pilot show latest              # where it came from, what it found, what is wrong with it
tt-pilot query latest costs       # which op takes the most time
tt-pilot serve latest             # the same in a browser, with a timeline
tt-pilot stop                     # close the warm card
```

`run` takes any other command too, such as `python bench.py`, a training binary or `tt-smi -r`. If the card is busy, the command waits for its turn. `tt-pilot status` shows who has the card.

## Did my edit help?

```sh
pixi run tt-pilot compare --rounds 2 --edit same \
    --edit 'depth 4' 'prefetch_reader.cpp:DEPTH = 2;=>DEPTH = 4;' -- bench.py
```

tt-pilot runs copies of your sources between runs of the unchanged code. The result has the change of a step, the spread of the unchanged runs, whether the outputs are the same, and which device programs account for the change. The variant `same` has no edit, so it shows how much equal code varies.

## Your own measurements

A command finds the folder of its flight in `$TT_PILOT_FLIGHT`. What it writes to `tables/loss.parquet` there becomes the table `loss`, beside ours. `tt-pilot add 42 rounds/` does the same with files that exist already. SQL joins them through the columns that both have.

## Next

- [Usage](docs/usage.md) has a section for each task.
- [The timeline](docs/perfetto.md) explains the tracks and arrows in Perfetto.
- [Architecture](docs/architecture.md) and [decisions](docs/decisions.md) say how it works and why.
- [Contributing](CONTRIBUTING.md) covers tests and queries.

## License

[MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.
