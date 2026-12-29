# Using tt-pilot

`tt-pilot COMMAND --help` explains the options. N is the number of a flight, the folder of a copied one, or `latest`. It looks in your agent session first, then this repository, then the whole account. Use the flight number to stop a job.

## Share the card

Jobs take turns on the card in submission order. Reading flights needs no turn.

```sh
tt-pilot status                     # who has the card, and who waits
tt-pilot run -d ./train job.toml    # prints a number, such as 184, and outlives the shell
tt-pilot logs 184 -f                # what it prints
tt-pilot wait 184                   # exits with its exit code
tt-pilot stop 184                   # interrupts it, or takes it out of the queue
tt-pilot reset                      # resets a hung card when its turn comes
```

In a script with several steps, put `tt-pilot run` before each step, so that others can run in between. A script that runs as one flight keeps the card until it ends. A `tt-pilot run` inside it is a flight of its own that shares the turn, with the outer flight as its `parent`.

`stop N` asks the process that has the card open to close it. It sends SIGTERM if that process handles SIGTERM, as vLLM does. Otherwise it sends SIGINT, because SIGTERM ends Python before it can close the card. A second `stop N` sends SIGTERM to the whole command.

The queue belongs to your account on this machine. A program that was started without tt-pilot has no turn. Flights wait until it closes the card, and `status` lists it as `no turn`. A direct `tt-smi -r` can break a running flight.

`-d` needs a systemd user session. It copies your environment to the service.

### The warm worker

When the `python` on your `PATH` has TTNN, `run python bench.py`, `run bench.py`, `run python -m bench` and `run python -c CODE` use one worker process that stays open. Scripts that call `ttnn.open_mesh_device` reuse the mesh, the weights and the compiled kernels. In our check a small script took 33 s the first time, 5 s the second time and 8 s in a new process.

Use `--cold` for a script that starts processes of its own on the card, such as a server. Every other command starts cold too. A cold run closes the worker first. The worker closes the card after 15 minutes without work, and `tt-pilot stop` closes it now.

## Inspect a flight

```sh
tt-pilot ls --project tt-models     # the newest flights
tt-pilot show 184                   # one flight: source, end, inner flights and tables
tt-pilot perfetto 184               # the timeline
tt-pilot note 184 "reads wait for DRAM bank 3"
tt-pilot serve                      # all of it in a browser, until Ctrl-C
```

A flight is `waiting`, `running`, `done`, `failed` or `hung`. It is `stopped` when Ctrl-C or `tt-pilot stop` ended it, and `lost` when tt-pilot itself was killed before the end.

`note` adds to what others wrote, and an empty text clears it. If the checkout differed from its commit, the flight keeps the difference of the tracked files as `source_diff`.

In the browser, the Overview of a recorded flight ranks its traces. Choose one to see its ops. Its command, commit, variables and source changes are in Details. Each list has a link to its SQL. Choose an op to see its single executions in Tables, and there a row to show that moment in Perfetto. The address holds the query and the chart, so you can send it or go back to it.

### Folders of flights

Flights stay in `~/.local/state/tt-pilot/flights` until you delete them. They hold paths, output, request texts, source changes and answers of queries. Of the environment, only variables such as `TT_*` and `VLLM_*` are kept, without names that contain KEY, TOKEN, SECRET or PASSWORD. Read a [folder](architecture.md#flight-files) before you share it.

## Query

```sh
tt-pilot tables 184                 # the tables, and what a row of each one is
tt-pilot tables 184 trace_ops       # the meaning of its columns
tt-pilot query 184 coverage         # a whole table
tt-pilot query 41,42 "SELECT flight, avg(ns) / 1e6 AS ms FROM replays GROUP BY 1"
tt-pilot query all "SELECT flight, seconds, note FROM flights WHERE project = 'shuai'"
```

Every table has a column `flight`, so the same SQL answers for one flight, some or all. `all` reads only the tables that the SQL names. The first question to a large recording builds a cache, and later ones reuse it. Tables stop after 50 rows, and `-n 0` prints all. `--json` is for a program and has all rows, unless `-n` sets a limit.

In Python, `tt_pilot.database.open_flights("41,42")` returns a DuckDB connection with these tables.

### Review what was asked

A command that uses the card is a flight. Every other command, except `logs`, is a row of `history` with what it printed. So is every query that somebody makes in the browser. Failed commands are there too.

```sh
tt-pilot query 184 "SELECT asked, agent, sql, row_count, more FROM history ORDER BY asked"
tt-pilot query all "SELECT agent, count(*) FROM history WHERE error IS NOT NULL GROUP BY 1"
```

`more` says that the reader saw only the first rows. `agent` and `session` come from environment variables that the coding agent sets. They are NULL for a person, or for an agent that tt-pilot does not know. History says what somebody asked, and never why.

### Add your own measurements

A command writes files into `$TT_PILOT_FLIGHT/tables`. You can also copy or link files there later.

- `loss.parquet`, `loss.jsonl` or `loss.csv` is the table `loss`. In folders, files with the same name are parts of one table, such as `000001/updates.parquet` and `000002/updates.parquet`. A file with a number for a name takes the name of its folder.
- `training.sql` is one SELECT and becomes the table `training`. It can join your tables with ours.
- With a column `start_ns` in nanoseconds of the monotonic clock, such as from `time.monotonic_ns()`, the rows are in Perfetto too. With `end_ns` a row is a slice, `track` is its line and `name` its text. Without `end_ns`, every column of numbers is a counter.
- A name that tt-pilot uses itself gets the prefix `workload_`.
- tt-pilot adds the column `flight`, so leave it out of your files.

This `training.sql` relates the updates of a training run to the work of the chips:

```sql
SELECT u.flight, u.optimizer_step, u.policy_loss, e.start_ns, e.end_ns, sum(r.ns) / 1e6 AS chip_ms
FROM updates u
JOIN events e ON e.flight = u.flight AND e.name = 'shuai.learn' AND e.a = u.round_id AND e.b = u.optimizer_step
LEFT JOIN replays r ON r.flight = u.flight AND r.chip = 0 AND r.start_ns BETWEEN e.start_ns AND e.end_ns
GROUP BY ALL
```

## Compare

### Write a benchmark

Time each step in milliseconds, and append one JSON line per case after the timing.

```python
if path := os.getenv("TT_PILOT_REPORT"):
    with open(path, "a", encoding="utf-8") as report:
        print(json.dumps({"name": "4 users", "ms": step_ms, "output": tokens}), file=report)
```

`ms` is a list. All variants must take the same steps on the same inputs. If the outputs diverge, replay fixed tokens, because other tokens can take other experts and other times. The lines are the table `report`, also when the benchmark runs outside a comparison.

### Compare edits

```sh
tt-pilot compare --rounds 3 \
    --edit 'reader.cpp:kDepth = 3=>kDepth = 2' \
    --edit 'reader.cpp:kDepth = 3=>kDepth = 4' -- bench.py
```

An edit is `FILE:OLD=>NEW`, a patch file or another checkout. FILE is the end of one path in `src`, and OLD occurs in it once. Each `--edit` is a variant, and `--edit reader.patch routes.patch` puts two edits into one. The variants are copies, so you can go on editing while they run.

The first run of the base only warms the worker. The base then runs before and after each round, and the order of the variants alternates. Each run is a flight with this comparison as its `parent`, so everything that works on a flight works on a run:

```sh
tt-pilot ls --parent 184
tt-pilot logs 187
tt-pilot query 186,187 "SELECT flight, list_avg(ms) FROM report"
```

A variant that fails does not run again. The other variants go on, and the comparison exits with 1.

### Compare flights

```sh
tt-pilot compare 41 42
tt-pilot compare 41,43 42,44 --by scope
```

No two runs of a server take the same steps, so give several flights per side.

### Read the result

A row is a case of the benchmark, the busiest trace, or an op of that trace on the first chip.

1. Look at `output`. `same` covers only what the benchmark reported. NULL means that a run reported nothing to compare. `base varies` means that the unchanged code already gives different outputs.
2. Compare `change_us` with `spread_us`, the distance between the fastest and the slowest run of one side. It is NULL with a single run. More `--rounds` show more of it.
3. Look at the ops. The time on the chip varies much less between runs than the time of the host.

tt-pilot gives no verdict. When a mean hides a few slow steps, read the lists `ms` in `report`.

## Record

`--record` says what the flight recorder keeps. Python commands record `ops` if their TTNN can, and other commands record nothing.

| `--record` | Keeps                                                                             |
| ---------- | --------------------------------------------------------------------------------- |
| `off`      | nothing                                                                           |
| `ops`      | every op on every core, every replay and the calls of the host                    |
| `waits`    | the same, and what the kernels wait for, with your [marks](#look-inside-a-kernel) |

`waits` adds instructions to kernels, which can [change the timing](decisions.md#make-kernel-wait-timing-optional). Compare only runs that recorded the same. The [overhead](decisions.md#record-commands-when-ttnn-supports-it) depends on the model. You can query a flight while it runs.

There is no limit on the disk space unless you set one. `--disk-mb` discards the oldest records above it, and `coverage` counts them. If the recorder leaves too little DRAM for a KV cache, use a shorter maximum sequence length.

## Study the hardware

### Check for missing records

`coverage` says for each chip what was lost, how exact the clock is and how much time recording took. `unread` lists the times without records. Unknown values are NULL and never zero. Busy replays lose more records, so take durations from `replays` and ops from `trace_ops`.

### Rank the ops

```sql
SELECT label, sum(own_us) AS own_us, sum(idle_before_us) AS idle_us, sum(fpu_share * own_us) / sum(own_us) AS fpu_share
FROM trace_ops WHERE chip = 0 AND trace = 0 GROUP BY 1 ORDER BY 2 DESC
```

The sum of `own_us + idle_before_us` over a trace is the time of one replay. Traces replay a different number of times, so multiply by `samples` before you add several.

Compare the shares. Engines can work in the same cycle, and the unpacker looks busy while it waits for registers. `buffer_share` and `sync_share` are NULL unless the flight recorded `waits`. A small `even` means that some cores finish long before the last one.

If `idle_before_us` grows after a small edit, the kernels may no longer fit beside each other in the kernel ring in L1. `trace.launch` in `events` has the bytes that the dispatcher sends for each op. Try a smaller `worker_l1_size` to leave more room.

### Find waits for the host

```sql
SELECT chip, trace, count(*) AS replays, avg(ns) / 1e6 AS ms, avg(wait_for_host_ns) / 1e6 AS wait_ms, max(period_ns) / 1e6 AS slowest_ms
FROM replays GROUP BY ALL ORDER BY 1, 2
```

The next replay can queue while this one runs, so do not add `queued_ns`. To compare times between chips, or with the host, add the [clock errors](architecture.md#host-and-device-clocks) of both. If two events are closer than that, their order is unknown.

### Follow a slow request

A server that writes [request events](#host-events) fills `requests`, `request_waits`, `tokens`, `engine_steps` and `step_work`. Sort `requests` by `ttft_ms`, then read the `request_waits` of the slowest one. A step serves several requests, so count its time once.

The time to first token starts when the scheduler gets the request. Measure the latency of a client at the client.

### Read chip registers

```sh
TT_METAL_FLIGHT_RECORDER_READ=firmware=100,dram=100,eth=100 tt-pilot run bench.py    # intervals in ms
tt-pilot query latest firmware
```

`firmware` then has power and clock, `flows` has the bytes of DRAM and Ethernet tiles, and `counters` has both over time. A cool N300 can still [reach its power limit](decisions.md#measure-clock-speed-with-the-cycle-counter). A reading covers a whole interval and cannot assign bytes to one op. [Shorter intervals](decisions.md#read-registers-from-the-host) slow the benchmark down.

## When the card hangs

With dispatch timeouts in TTNN, a wait without progress for some seconds ends the program. The flight is then `hung`, and `show` says which kernels waited where. Its folder `hang` has the report and the raw output of tt-triage. `TT_PILOT_HANG` sets the seconds for the warm worker, and `TT_METAL_OPERATION_TIMEOUT_SECONDS` for other commands. The first report may download the packages of tt-triage.

`tt-pilot hang` writes such a report for a program that is still stuck. Use it only when you are ready to end that program, because [some checks halt cores](https://github.com/tenstorrent/tt-metal/blob/v0.83.0/tools/triage/tt-triage.md#scripts-that-change-device-state).

The table `stuck` has a row per core and processor. Compare the waiting line with the counts of the circular buffers. If a consumer waits after eight pushes and eight pops, find out why the producer sent no ninth page. A chip that does not answer is missing from the report, and the report says so.

## Instrument a workload

### Look inside a kernel

One op can hide a whole pipeline, such as a program that reads weights, multiplies, exchanges results with the other chip and normalizes them. Place up to ten marks in its kernels and use `--record waits`.

```cpp
{
    FLIGHT_SPAN(0);  // adds the time until the end of this block
    while (*busy != 0);
}
FLIGHT_POINT(1);  // keeps the time since the op began
```

The kernels of a core share the ten numbers, so give each place its own. The column `marks` of the table `cores` has them in cycles, with mark 0 at `marks[1]`. Without `waits` the marks compile to nothing. Remove them before building with TTNN versions that lack the recorder macros. Marks hold sums and last moments. For the order of events inside a kernel, use TT-Metal's marker profiler with Tracy.

### Name parts of a model

A `scope` event groups the ops enqueued inside it, also in every later replay of a trace captured there. `GROUP BY scope` on `trace_ops` then ranks layers. Scopes can be nested.

```python
if (recorder := getattr(ttnn._ttnn, "flight_recorder", None)) and recorder.enabled():
    began = recorder.now_ns()
    ...  # enqueue or capture the ops of layer 3
    recorder.span("scope", began, recorder.now_ns(), text="layer 3")
```

tt-models has this as a [context manager](https://github.com/Stanley5249/tt-models/blob/main/src/tt_models/common/timeline.py) to copy.

A process without TTNN, such as a load generator, can append JSON lines to `<pid>/events.jsonl` under `TT_METAL_FLIGHT_RECORDER`. Use `time.monotonic_ns()` for the times.

```json
{
  "name": "agent.turn",
  "thread": 0,
  "start_ns": 1,
  "end_ns": 2,
  "args": [0, 512],
  "text": "agent0-turn0"
}
```

## Host events

Every event has a name, a thread, a start time, up to four numbers `a` to `d` and a text field. The `events` table holds them all except `op`, which is in `calls`.

| Name | Kind | a, b, c, d | Text |
| --- | --- | --- | --- |
| `op` | span | runtime id, program number, trace id + 1, 1 on a program cache hit |  |
| `op.build` | span |  |  |
| `trace.begin`, `trace.end`, `trace.release` | instant | trace id |  |
| `trace.replay` | span | trace id, blocking |  |
| `trace.submit` | instant | replay number |  |
| `trace.launch` | instant | runtime id, bytes of kernels that the dispatcher sends for it |  |
| `queue.write`, `queue.read` | span | queue, bytes, blocking |  |
| `queue.finish` | span | queue |  |
| `scope` | span |  | name |
| `tt-pilot.command` | span |  | JSON with the arguments and the exit code of a run on the warm worker |
| `process` | instant | process, resident bytes, CPU time in ns, free host bytes |  |

`requests`, `tokens` and `engine_steps` read these events of a serving engine. Any server can write them:

| Name | Kind | a, b, c, d | Text |
| --- | --- | --- | --- |
| `worker.load_model`, `worker.warmup` | span |  |  |
| `scheduler.schedule` | span | running requests, waiting requests, KV usage in parts per million, step + 1 or 0 when unknown |  |
| `scheduler.update` | span |  |  |
| `runner.execute`, `runner.sample` | span | step |  |
| `model.execute` | span | step, decode rows, prefill rows, prefill tokens | `slot:start-end` per row, with `d` after a decode row |
| `runner.read_tokens` | span | step whose tokens it waits for |  |
| `request.arrived` | instant | prompt tokens | request id |
| `request.scheduled` | instant | slot, prompt tokens, computed tokens, known tokens | request id |
| `request.preempted`, `request.released` | instant |  | request id |
