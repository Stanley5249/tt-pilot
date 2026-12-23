# tt-pilot

Find out why a TTNN workload is slow, and compare its speed and output between edits. The worker keeps the card open between commands so you can test another idea without loading the model from scratch.

## A Gemma 4 example

Does a deeper read buffer help decode? On a Wormhole N300d with TTNN 0.83.0+conda.5, we changed `DOWN_DEPTH` to 4 for a batch of four. We also ran an unchanged copy, `same`, to see how much equal code varies.

The [tt-models][models] project includes tt-pilot and the [decode benchmark][decode]. Run `pixi install` there and follow the [Gemma 4 download instructions][gemma] for the original BF16 checkpoint. Leave the server stopped so the benchmark can open the card.

```sh
pixi run tt-pilot compare --rounds 2 --try same \
    --try 'depth 4' 'feed_forward.py:("DOWN_DEPTH", "2" if self.apart else "1")=>("DOWN_DEPTH", "4")' \
    -- scripts/bench/decode.py --batches 4 --kind greedy
pixi run tt-pilot stop
```

```text
variant  case              mean_ms  fastest_run_ms  slowest_run_ms  runs  note                         change_ms  output
base     greedy 4 fed       14.002          13.967          14.054     3                                       -  -
base     greedy 4 chained   13.825          13.753          13.922     3                                       -  -
same     greedy 4 fed       13.997          13.965          14.029     2  no difference from the base     -0.005  same
same     greedy 4 chained   13.958          13.885          14.031     2  no difference from the base      0.133  same
depth 4  greedy 4 fed       14.317          14.227          14.408     2                                   0.316  same
depth 4  greedy 4 chained   14.159          14.129          14.188     2                                   0.333  same
```

Keep the original depth. All variants produced the same tokens, but each step took about 0.3 ms longer with depth 4. The unchanged copy moved by up to 0.13 ms, so do not trust a change of that size from two runs. In `fed` the host supplies the next token. In `chained` the device feeds it back.

The [program times](docs/usage.md#which-programs-changed) of the same runs show where the time went. Equal code differed by less than 1 us per step on the device, and `ff_compute` took 254 us longer on chip 0 with depth 4.

The eight runs took 63 seconds, including the first one, which loads the model and warms up the worker. The table excludes that run. `compare` saves the [original benchmark reports](docs/usage.md#read-the-measurements) and leaves the performance decision to you.

## Install

On Linux with Python 3.12 or 3.13, add the [release wheel][release] to the same environment as your workload, TTNN and PyTorch. The CLI starts the worker with its own Python interpreter. Run `pixi run tt-pilot` from your project or use `uv run tt-pilot` in a uv project.

For Pixi, add one dependency to your project's `pyproject.toml`.

```toml
[tool.pixi.pypi-dependencies]
tt-pilot = { url = "https://github.com/Stanley5249/tt-pilot/releases/download/v0.2.0/tt_pilot-0.2.0-py3-none-any.whl" }
```

Run `pixi install` and check `pixi run tt-pilot --help`. Commit the manifest and lockfile together. The wheel includes dependencies for [timeout diagnostics](docs/usage.md#what-to-trust). Keep any version pins your TTNN build needs for tt-triage.

[models]: https://github.com/Stanley5249/tt-models
[decode]: https://github.com/Stanley5249/tt-models/blob/main/scripts/bench/decode.py
[gemma]: https://github.com/Stanley5249/tt-models/blob/main/README.md#quick-start
[release]: https://github.com/Stanley5249/tt-pilot/releases/tag/v0.2.0

## Try your own workload

Run these commands from your project, replacing the example paths and edit with yours. The benchmark and model sources come from your project.

```sh
pixi run tt-pilot run bench.py
pixi run tt-pilot compare --grid 'reader.cpp:kDepth = 3=>kDepth = {}' 2 4 5 -- bench.py
pixi run tt-pilot stop
```

1. Use `run` to check that the script works. Open the card with `ttnn.open_mesh_device`. Each command imports your project again and reuses the mesh, cached weights and unchanged kernels when possible. Run the command again after saving an edit. Use `run --fresh` for a new process.
2. Have the benchmark [report step times and outputs](docs/usage.md#use-your-own-benchmark). Keep the inputs fixed. Without an output, the table says `unchecked`.
3. Use `compare` to try edits in separate copies of `src`. The example replaces `kDepth = 3` in `reader.cpp` with each value in turn. Your files stay unchanged. Check the timings and the reported output before accepting a speedup.
4. Use `log` to list what you ran. Each command is a [flight](docs/usage.md#look-back-at-a-flight) with a number. `tt-pilot perfetto 42` opens the timeline of flight 42 at its slowest moment, and `tt-pilot query 42` answers questions about it.
5. Use `stop` to release the card. The worker also exits after 15 minutes of inactivity.

## Device profiling

Step times and outputs come from the benchmark. Identifying [which programs changed](docs/usage.md#which-programs-changed) and capturing a run with [record](docs/usage.md#record) require a TTNN build with the flight recorder, such as [TT-Metal v0.83.0-conda.5][recorder]. You can open an existing flight without it.

[recorder]: https://github.com/Stanley5249/tt-metal/releases/tag/v0.83.0-conda.5

## Learn more

- [Usage](docs/usage.md) covers every command, the recorder's options and how to read the numbers.
- [Timeline in Perfetto](docs/perfetto.md) follows a slow request from the engine to the Tensix cores.
- The [Tenstorrent glossary](https://github.com/Stanley5249/tt-skills/blob/main/skills/tenstorrent/references/glossary.md) explains tokens, traces and replays. [Words of tt-pilot](docs/usage.md#words-of-tt-pilot) adds what the benchmark and recorder count.
- [Design](docs/design.md) shows how the parts fit and the rules a change must keep.
- [Decisions](docs/decisions.md) explains tradeoffs and what we dropped.
- [Contributing](CONTRIBUTING.md) lists the checks.

## License

[MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.
