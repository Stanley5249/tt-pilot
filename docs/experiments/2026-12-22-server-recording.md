# Cost of recording a server

How much time and memory does `tt-pilot record` add to a long Gemma 4 server run?

## Setup

The server ran Gemma 4 26B-A4B on an N300 from [tt-models `c013738`](https://github.com/Stanley5249/tt-models/tree/c013738) with ttnn `0.83.0+conda.5`, vLLM `d865a269a` and tt-pilot 0.1.0. We ran it four times on 22 December 2026, in the order off, on, on, off. Each run started a new server. The recorded runs used level 1. To repeat the capture with the current CLI, prefix the command with `tt-pilot record --level 1 --`.

```bash
vllm serve google/gemma-4-26B-A4B-it --served-model-name gemma4 \
  --block-size 64 --max-num-seqs 16 --max-model-len 32768 \
  --max-num-batched-tokens 1024 --language-model-only \
  --enable-auto-tool-choice --reasoning-parser gemma4 \
  --tool-parser-plugin src/tt_models/models/gemma4/tool_parser.py \
  --tool-call-parser gemma4 \
  --default-chat-template-kwargs '{"enable_thinking": true}' \
  --shutdown-timeout 60 --enable-logging-iteration-details
```

The client was the runner's [agentic benchmark](https://github.com/Stanley5249/vllm-tenstorrent/blob/7c8b8f67bf97cf77f516480e375a02a9526d0f4c/scripts/bench_agentic.py). It sent 16 conversations of 8 turns, 4 at a time. Each turn asked for 128 tokens at temperature 0, so every run generated 16,384 tokens.

We sampled the resident memory of all processes in the command every 0.25 s. The sum counts shared pages more than once. Stop is the time from one Ctrl-C until the last process exited.

## Results

The table summarizes the [values from each run](2026-12-22-server-recording/runs.csv). We did not keep the logs and recordings.

| Recording | Serving time       | Peak memory of all processes | Stop         |
| --------- | ------------------ | ---------------------------- | ------------ |
| Off       | 138.23 s, 138.26 s | 5,067 MiB, 5,091 MiB         | 1.0 s, 0.5 s |
| Level 1   | 138.25 s, 138.53 s | 5,191 MiB, 5,124 MiB         | 5.4 s, 4.7 s |

Recording added 0.1% to the mean serving time. One recorded run took as long as the runs without recording, so two runs of each cannot tell this cost from zero.

The mean peak rose by about 80 MiB. Every run reached its peak before the server was ready. While serving, `tt-pilot` and its collector used up to 173 MiB.

After the server exited, `tt-pilot` folded the recording into DuckDB and used up to 4.0 GiB. That is part of the stop time, and it stayed below the peak of the server.

`health` reported no lost records in either recording. Each one took about 780 MB of Parquet.
