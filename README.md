# tt-pilot

Share one Tenstorrent card between people and coding agents, find out why a TTNN workload is slow, and compare its speed and output between edits. The worker keeps the card open between commands so you can test another idea without loading the model from scratch.

## Install

On Linux, install [uv](https://docs.astral.sh/uv/getting-started/installation/) and install tt-pilot once for all projects.

```sh
uv tool install --python 3.12 git+https://github.com/Stanley5249/tt-pilot
```

For `run` and `compare`, the first `python` on `PATH` needs your workload's TTNN and PyTorch. Run inside the project environment or prefix commands with `pixi run` or `uv run`.

Step times and outputs come from your benchmark. Device program times and `record` need TTNN with the flight recorder, such as [TT-Metal v0.83.0-conda.5](https://github.com/Stanley5249/tt-metal/releases/tag/v0.83.0-conda.5). You can inspect an existing recording without TTNN or a card.

## Try your own workload

Replace `bench.py` with your script. Use `ttnn.open_mesh_device` so the worker can reuse the mesh. Run again after saving an edit, then release the card.

```sh
tt-pilot run bench.py
tt-pilot stop
```

Use `tt-pilot run python bench.py` for a new process or a script that calls `ttnn.open_device`. It skips worker profiling.

`run` accepts any other command too, such as a training binary or `tt-smi -r`. If the card is busy, the command [waits for its turn](docs/usage.md#share-the-card). `tt-pilot status` shows who has the card.

Each `run`, `compare` or `record` saves a numbered flight. Find it with `tt-pilot log`. If it has device records, run `tt-pilot query latest health` to check for loss. [Local history](docs/usage.md#query-local-history) keeps SQL, results and comparison reports even after flights expire. They can contain private data.

## A Gemma 4 example

Does a deeper read buffer help decode? On a Wormhole N300d with TTNN 0.83.0+conda.5, we changed `DOWN_DEPTH` to 4 for a batch of four. We also ran an unchanged copy, `same`, to see how much equal code varies.

The [tt-models][models] project has the [decode benchmark][decode]. Run `pixi install` in tt-models and follow the [Gemma 4 download instructions][gemma] for the original BF16 checkpoint. Leave the server stopped so the benchmark can open the card.

```sh
pixi run tt-pilot compare --rounds 2 --try same \
    --try 'depth 4' 'feed_forward.py:("DOWN_DEPTH", "2" if self.apart else "1")=>("DOWN_DEPTH", "4")' \
    -- scripts/bench/decode.py --batches 4 --kind greedy
pixi run tt-pilot stop
```

Keep the original depth. All variants reported the same tokens. With the host feeding tokens, depth 4 added 0.316 ms per step. With the device feeding tokens back, it added 0.333 ms. The unchanged copy moved by up to 0.133 ms, so a change that small would need more runs.

On chip 0, `ff_compute` alone took 254 us longer per matched replay with depth 4. [Check both chips](docs/usage.md#which-programs-changed) before attributing the step change to a program.

## Where to go next

- [Report benchmark results](docs/usage.md#use-your-own-benchmark) and [compare edits](docs/usage.md#measure-an-edit-against-unchanged-code).
- [Record a server](docs/usage.md#record-a-server), [follow a slow request](docs/usage.md#follow-a-slow-request) or [inspect a hang](docs/usage.md#inspect-a-hang).
- [Query a flight](docs/usage.md#query), [compare flights](docs/usage.md#compare-two-flights) or [browse flights and timelines with `tt-pilot serve`](docs/perfetto.md).
- [Recover earlier SQL and reports](docs/usage.md#query-local-history) or [keep a flight](docs/usage.md#look-back-at-a-flight).
- [Instrument a workload](docs/usage.md#instrument-a-workload) or look up [Tenstorrent terms](https://github.com/Stanley5249/tt-skills/blob/main/skills/tenstorrent/references/glossary.md).
- [Change and test tt-pilot](CONTRIBUTING.md), review the [architecture](docs/architecture.md) or check [past experiments and decisions](docs/decisions.md).

## License

[MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.

[models]: https://github.com/Stanley5249/tt-models
[decode]: https://github.com/Stanley5249/tt-models/blob/main/scripts/bench/decode.py
[gemma]: https://github.com/Stanley5249/tt-models/blob/main/README.md#quick-start
