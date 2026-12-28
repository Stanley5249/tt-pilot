# Using tt-pilot

`tt-pilot COMMAND --help` explains the options. Use a flight number for N, such as 184 in these examples. You can also pass a copied flight's folder or `latest`, which can change when another agent submits work.

## Share the card

Commands that open the card queue in submission order. Comparing saved flights needs no card.

```sh
tt-pilot status                     # who has the card, and who waits
tt-pilot run -d ./train job.toml    # prints a number, such as 184, and outlives the shell
tt-pilot logs 184 -f                # what it prints
tt-pilot wait 184                   # exits with its exit code
tt-pilot stop 184                   # interrupts it, or takes it out of the queue
tt-pilot reset                      # resets a hung card between two flights
```

In a script with several steps, put `tt-pilot run` before each step, so that others can run in between. A script that runs as one flight keeps the card until it ends, and `tt-pilot` commands inside it share that turn.

`stop N` asks the process that has the card open to close it. It sends SIGTERM if that process handles SIGTERM, as vLLM does. Otherwise it sends SIGINT, because SIGTERM ends Python before it can close the card. A second `stop N` sends SIGTERM to the whole command.

The queue belongs to your account on this machine. A program that was started without tt-pilot has no turn. Flights wait until it closes the card, and `status` lists it as `no turn`. A direct `tt-smi -r` can break a running flight.

`-d` needs a systemd user session. It copies your environment to the service.

### Reuse the warm worker

A `.py` file, `-m MODULE` or `-c CODE` runs in the warm worker. Scripts that use `ttnn.open_mesh_device` can reuse the mesh and weights. To start a separate process, use `tt-pilot run python bench.py`. This stops the warm worker first. Use `tt-pilot stop` without a number to stop an idle worker.

## Inspect a flight

```sh
tt-pilot ls --project tt-models     # the newest flights
tt-pilot show 184                   # the summary of one flight
tt-pilot note 184 "reads wait for DRAM bank 3"
tt-pilot serve 184                  # the same in a browser, until Ctrl-C
```

For a recording, open [Timeline](perfetto.md) to inspect the hardware. In Data, select a row for full precision and related rows. Use the arrow keys to move between results.

### Review query history

Search History by SQL, agent or error. Expand an entry to inspect the saved result. Use All history to return to the flight behind each query. This query finds results that hit a row limit.

```sh
tt-pilot query all 'SELECT flight, "by", sql, row_count FROM queries WHERE more'
```

History saves queries submitted through `tt-pilot query N` and the web SQL form, with the returned rows or error. It skips queries that reference `queries` itself. Automatic page queries, queries against `all` and direct DuckDB calls leave no entry. Check the command, revision and output alongside History.

### Folders of flights

Flights stay in `~/.local/state/tt-pilot/flights`. Review request text, paths, environment and query results before sharing [flight files](architecture.md#flight-files).

## Compare edits

### Use your own benchmark

Time each step in milliseconds, and append one JSON line per case after the timing.

```python
if path := os.getenv("TT_PILOT_REPORT"):
    with open(path, "a", encoding="utf-8") as report:
        print(json.dumps({"name": "4 users", "ms": step_ms, "output": tokens}), file=report)
```

All variants must take the same steps on the same inputs. If the outputs diverge, replay fixed tokens, because other tokens can take other experts and other times. A benchmark that runs outside a comparison fills the table `steps` of its flight.

### Measure an edit against unchanged code

```sh
tt-pilot compare --rounds 3 --edit same \
    --grid 'reader.cpp:kDepth = 3=>kDepth = {}' 2 4 -- bench.py
```

An edit is `FILE:OLD=>NEW`, a patch file or another checkout. FILE is the end of one path in `src`, and OLD occurs in it once. `--edit both reader.patch routes.patch` puts two edits into one variant. The variants are copies, so you can go on editing while they run.

The first run of the base only warms the worker. The base then runs before and after each round.

1. Read `failures` and `output` first. `same` covers only what the benchmark reported, and `unchecked` means that it reported nothing to compare. `output_error` in the table `changes` is the largest relative difference between two numbers of the outputs.
2. Compare `change_ms` with `base_spread_ms`, the distance between the fastest and the slowest run of the base, and with the variant `same`. More `--rounds` show more of the spread. The time of the host is noisy. `program_changes` has the time on the card, where runs of the same code differ much less.
3. `median_change_ms` compares step by step. When it differs from `change_ms`, a few slow steps make the change. Look at them in `steps`.

tt-pilot gives no verdict. Every sample, edit and log stays in the flight, in the tables `steps`, `variants` and `trials` and behind `tt-pilot logs N --trial T`.

### Identify which device programs changed

`program_changes` splits the change of a replay into device programs, with the idle time before each. It needs the flight recorder. Compare both chips, and do not add them, because they work at the same time. If `clock_pct` falls while the cycles stay, [check power and clock](#read-chip-registers). `health` names variants that it had to leave out because they replayed other traces than the base.

Put a [span](#name-parts-of-a-model) named `tt-pilot.phase` around submissions to keep prefill and decode apart.

### Compare existing flights

```sh
tt-pilot compare 41,43 42,44 --chip 1 --by label
```

No two runs of a server take the same steps. Give several starts per side, and trust a change only when it is larger than `spread_us`, the distance between flights of one side.

## Record

The warm worker requests recording when TTNN supports it. For other commands, choose a recording level explicitly.

```sh
tt-pilot run --record 1 vllm serve MODEL
```

You can query the flight while it runs. Level 1 keeps every op on every core. Level 2 adds waits and [marks](#look-inside-a-kernel) inside kernels, and its instructions can [change the timing](decisions.md#make-kernel-wait-timing-optional). `--record 0` measures without the recorder. Keep the level equal between runs that you compare. The [overhead](decisions.md#record-commands-when-ttnn-supports-it) depends on the model.

Records have no default disk cap. Set `--disk-mb` to discard older records during capture. If the recorder leaves too little DRAM for a KV cache, use a shorter maximum sequence length.

## Query flight data

```sh
tt-pilot query 184                                 # every question that a flight can answer
tt-pilot query 184 health                          # a table, a view or a macro by its name
tt-pilot query 184 "costs(per := 'label')" -n 10
tt-pilot query 184 costs --columns                 # what each column means
tt-pilot query 184 "help WHERE name = 'limits'"    # how to read an answer
tt-pilot query all "SELECT flight, seconds, note FROM flights WHERE project = 'shuai'"
```

`all` has the table `flights`, and your own tables of all flights with a column `flight`. Use `--json` for a program. In Python, `tt_pilot.database.open_flight("184")` returns a DuckDB connection.

### Add your own measurements

A command can write Parquet, JSON lines or CSV to `$TT_PILOT_FLIGHT/tables`. For files that exist already, use `add`. It links to them and copies nothing.

```sh
tt-pilot add 132 ~/experiments/pilot/rounds
tt-pilot query 132 - <<'SQL'
SELECT u.optimizer_step, u.step_ms, count(DISTINCT r.replay) AS replays, sum(r.ns) / 1e6 AS chip_ms
FROM updates u
JOIN events e ON e.name = 'shuai.learn' AND e.a = u.round_id AND e.b = u.optimizer_step
LEFT JOIN replays r ON r.chip = 0 AND r.start_ns BETWEEN e.start_ns AND e.end_ns
GROUP BY ALL ORDER BY 1
SQL
```

- `loss.parquet` becomes the table `loss`. In a folder, files with the same name are parts of one table, such as `000001/updates.parquet` and `000002/updates.parquet`. A file with a number for a name takes the name of its folder.
- A name that tt-pilot uses itself gets the prefix `workload_`.
- To join by time, write `time.monotonic_ns()` to columns such as `start_ns` and `end_ns`. To join by work, use `replay`, `engine_step`, `request` or a [host event](#host-events).
- The browser relates rows through equal column names, also between two tables of your own.

### Check for missing records

`health` says what is missing, how exact the clock is and what recording cost. Unknown values are NULL and never zero. Busy replays lose more core records, so use all timed replays for durations and `costs()` for ops. `coverage` counts the losses per chip, and `unread` lists the times without records.

### Find a slow replay

```sh
tt-pilot query 184 "slow_replays()"
tt-pilot query 184 traces
```

See whether the delay was inside the replay, in ops after it, or between two submissions. The next replay can queue while this one runs, so do not add the queue time. To compare times between chips, or with the host, add the [clock errors](architecture.md#host-and-device-clocks) of both events. If they are closer than that, their order is unknown.

### Find what limits an op

```sh
tt-pilot query 184 "limits(per := 'label')"
tt-pilot query 184 "trace_ops() ORDER BY idle_before_us DESC"
```

Check the measured shares behind `limited_by`. Engines can work in the same cycle, and the unpacker can appear busy while waiting for registers. A missing wait at level 1 tells you nothing about its length. Even at level 2, rounding can turn a short wait into zero. Compare the last core to finish with the others using `op_cores` and the call number.

Treat possible savings as overlapping estimates. Fusion can change the cost of neighboring ops. A new schedule can beat the best observed read rate.

If gaps grow after a small edit, compile the code without executing it. Larger binaries can stop consecutive programs from fitting together in the kernel ring in L1. If the gap persists, try a smaller `worker_l1_size` to leave more room for dispatch.

### Follow a slow request

For a server that writes [request events](#host-events), start with `requests` and `first_token`. In the browser, choose the slow request and go on to `request_steps`, `replays` and `ops`. A step serves several requests, so count its time once.

The time to first token starts when the scheduler gets the request. Measure the latency of a client at the client. `startup` splits a slow start into its parts.

### Read chip registers

```sh
TT_METAL_FLIGHT_RECORDER_READ=firmware=100,dram=100,eth=100 tt-pilot run bench.py    # intervals in ms
tt-pilot query 184 conditions
tt-pilot query 184 traffic
```

See whether the power stays at its limit while the clock falls. A cool N300 can still [reach its power limit](decisions.md#measure-clock-speed-with-the-cycle-counter). A reading covers a whole interval and cannot assign bytes to one op. [Shorter intervals](decisions.md#read-registers-from-the-host) slow the benchmark down.

## When the card hangs

With dispatch timeouts in TTNN, a wait without progress for some seconds ends the program. The flight is then `hung`, and `show` says which kernels waited where. Its folder `hang` has the report and the raw output of tt-triage. `TT_PILOT_HANG` sets the seconds for the warm worker, and `TT_METAL_OPERATION_TIMEOUT_SECONDS` for other commands. The first report may download the packages of tt-triage.

`tt-pilot hang` writes such a report for a program that is still stuck. Use it only when you are ready to end that program, because [some checks halt cores](https://github.com/tenstorrent/tt-metal/blob/v0.83.0/tools/triage/tt-triage.md#scripts-that-change-device-state).

The table `stuck` has a row per core and processor. Compare the waiting line with the counts of the circular buffers. If a consumer waits after eight pushes and eight pops, find out why the producer sent no ninth page. A chip that does not answer is missing from the report, and the report says so.

## Instrument a workload

### Look inside a kernel

One op can hide a whole pipeline, such as a program that reads weights, multiplies, exchanges results with the other chip and normalizes them. Place up to ten marks in its kernels and use `--record 2`.

```cpp
{
    FLIGHT_SPAN(0);  // adds the time until the end of this block
    while (*busy != 0);
}
FLIGHT_POINT(1);  // keeps the time since the op began
```

The kernels of a core share the ten numbers, so give each place its own. `tt-pilot query 184 "marks(per := 'scope')"` prints the least, the mean and the most of the cores that set each mark. At level 1 the marks compile to nothing. Remove them before building with TTNN versions that lack the recorder macros. Marks hold sums and last moments. For the order of events inside a kernel, use TT-Metal's marker profiler with Tracy.

### Name parts of a model

A `scope` event groups the ops enqueued inside it, also in every later replay of a trace captured there. `costs(per := 'scope')` then ranks layers. Scopes can be nested.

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
| `tt-pilot.command` | span |  | JSON with arguments, exit code, variant and round |
| `tt-pilot.phase` | span |  | phase name |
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
