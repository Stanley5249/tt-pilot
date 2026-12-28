# Usage

Start with [installation and a first run](../README.md#install). Use `tt-pilot COMMAND --help` for options. For example, `tt-pilot compare --help` lists the stopping rules. For saved evidence, [open a flight](#look-back-at-a-flight) or [query local history](#query-local-history).

The examples use a project with `bench.py` and a reader kernel in `src`. Substitute your paths and edits.

## Share the card

Every `run`, `compare` and `record` waits for its turn in the order of submission. A comparison keeps its turn until all its rounds end. The flight number identifies the job.

```sh
tt-pilot status                          # who has the card and who waits
tt-pilot run -d ./train job.toml         # prints a number, such as 184, and outlives the shell
tt-pilot log 184                         # the last lines of its output
tt-pilot wait 184                        # exits with its exit code
tt-pilot stop 184                        # interrupts it, or takes it out of the queue
tt-pilot run tt-smi -r                   # resets the card between two jobs
```

In a script with several steps, put `tt-pilot run` before each step. Other jobs can then run in between. A script that runs as one flight keeps the card until its last step, and `tt-pilot` commands inside it share that turn.

`stop` looks for the process that has the card open. It sends SIGTERM if that process, or a parent running the same program, handles it, as vLLM does. Otherwise it sends SIGINT, because SIGTERM ends Python before it can close the card. A second `stop` sends SIGTERM to the whole command, for `run` and `record` alike. Pressing Ctrl-C again only repeats the first request.

The queue belongs to your account on this machine, whatever the shell sets for `HOME` or `XDG_RUNTIME_DIR`. Other accounts, including root, have queues of their own. A flight only sees their programs once they open the card, as it does for programs without a turn.

A program started without tt-pilot has no turn. Flights wait until it closes the card, and `status` lists it as `no turn`. It can still take the card between two flights, and a direct `tt-smi -r` can break a running flight.

`run -d` needs a systemd user session. It copies your environment to the service.

## Compare changes

### Use your own benchmark

Time one step at a time in milliseconds. Include the wait for the device if you want completion time. After timing, append one JSON line per case. Here `step_ms` and `tokens` are lists from the benchmark.

```python
import json
import os

if path := os.getenv("TT_PILOT_REPORT"):
    with open(path, "a", encoding="utf-8") as report:
        print(json.dumps({"name": "4 users", "ms": step_ms, "output": tokens}), file=report)
```

Give each case a unique name and use the same inputs and step count across variants. For autoregressive decode, check that the generated tokens match. If they diverge, replay fixed tokens before comparing speeds because different tokens can route to different experts.

### Measure an edit against unchanged code

Run the benchmark once to check the script, then compare two buffer depths with an unchanged variant called `same`.

```sh
tt-pilot run bench.py
tt-pilot compare --rounds 3 --try same \
    --grid 'reader.cpp:kDepth = 3=>kDepth = {}' 2 4 -- bench.py
tt-pilot stop
```

Each variant gets a copy of `src`. The file suffix must identify one file and the old text must occur once. To try several changes together, put them under one name, as in `--try both reader.patch routes.patch`.

The first base run warms the worker. Each measured round runs between two base measurements. Adjacent rounds share a base run. A fast base can make several edits look slower together.

### Read the measurements

1. Check failures and output first. `same` covers only reported values. Matching tokens can hide different logits. `close` uses the requested floating-point tolerance. Compare token IDs as integers. Apply your own quality test to changed results. With `unchecked`, the benchmark supplied no output to compare on at least one side.
2. Compare the change in step time with the spread of run means and the unchanged variant. Negative changes mean shorter steps. If the control moves as much as the edit, repeat the comparison. For startup costs, alternate versions with `tt-pilot run python bench.py`.
3. Inspect the slow steps. Trimming step differences changes the estimate and adaptive stopping, but leaves the means, raw samples and device times intact. To stop early around a threshold, try `--least 0.3%`. The [margin](decisions.md#how-host-noise-affects-adaptive-stopping) depends on the assumed noise and observed variation. Repeated checks can mistake noise for a gain.

The summary points to `reports.json`. Check the edits, run order and errors before using the samples. Set `path` to the printed path.

```python
import json
from pathlib import Path

comparison = json.loads(Path(path).read_text())
for run in comparison["runs"]:
    if run["error"]:
        print(run["variant"], run["error"])
        continue
    for line in run["report_jsonl"].splitlines():
        case = json.loads(line)
        print(run["variant"], run["round"], run["warmup"], case["ms"])
```

### Which programs changed

With [recorder support](../README.md#install), `compare` also compares traced programs. Each row combines occurrences of a program label per matched complete replay on one chip. It includes the preceding idle gaps and counts overlapping time once. Compare both chips. One chip can slow down and leave the other waiting in a different program. Adding chip times double counts parallel work and misses host work.

Check the clock change before blaming the kernel. If cycles stay steady while time grows, [check power and clock rate](#read-the-chips-registers). A missing comparison leaves the change unknown. Check `withheld` in JSON for missing complete replays or a changed trace order. Use fewer variants if earlier runs fell outside the recording budget.

Use a [span](#name-parts-of-a-model) named `tt-pilot.phase` around submissions to separate prefill and decode. The comparison numbers traces by first use within each phase.

## Record a server

Use the workload's environment and a [recorder build](../README.md#install). Replace `MODEL` with the model you serve.

```sh
tt-pilot record -- vllm serve MODEL
```

Send requests as usual. [Query the flight](#query) from another terminal while it runs. Each live query rebuilds the analysis in memory. Ctrl-C and [`stop`](#share-the-card) let the command close the card. Collection continues until the command exits. If the recorder leaves too little device memory for the KV cache, try a shorter maximum sequence length.

Keep recording settings equal across runs. On two-chip cards, avoid early recorder builds that share UMD buffers with host queues. Reading chip 1 crashed an Inkling 2 Mini server on one such build. The reader shares bandwidth with the workload on a two-chip N300. [Overhead varies by model](decisions.md#record-commands-when-ttnn-supports-it). The [server experiment](experiments/2026-12-22-server-recording.md) separates serving time, memory and shutdown cost.

For a warm worker, set `TT_PILOT_RECORD=0` to time without recording or `TT_PILOT_RECORD=2` to investigate waits. For a standalone command, use `tt-pilot record --level 2 -- python bench.py`. Extra instructions can [change dispatch timing](decisions.md#instrument-waits-on-request). Confirm a gain with the instrumentation removed.

If a collector died, use `tt-pilot record --attach FOLDER` on the flight with its intact `spool` link. For a process already recording on its own, use its `TT_METAL_FLIGHT_RECORDER` directory. Only one collector can own the directory.

## Look back at a flight

Each `run`, `compare` or `record` gets a flight number shared across projects. Use `tt-pilot log` to find a flight with device records. Replace `latest` with its number to keep inspecting it after the next run. Use [history](#query-local-history) for earlier SQL and benchmark reports.

Run `tt-pilot serve` and open the printed URL to browse flights. Use `tt-pilot serve latest` to open the newest flight. Choose **Open Perfetto** for the [timeline](perfetto.md). Ctrl+C stops the server.

The overview shows the request that waited longest for its first token. Run `tt-pilot query latest first_token` to see the same measurements. Queue and prefill time repeat on each chip row. The top operation label covers work in the associated steps, which can also serve other requests. Without a timed first token, the overview shows `moments`. Choose **Queries** for the full catalog or **History** to inspect saved SQL and results.

Under **Query**, choose a view or a macro with default arguments. The page shows up to 500 rows, column meanings and the command for the full result. Bars compare values in each column among the rows shown. Choose **Open** beside an interval to see it in Perfetto.

Flights live under `$XDG_STATE_HOME/tt-pilot/flights` or `~/.local/state/tt-pilot/flights`. Starting another flight can remove older inactive flights under the [expiry rule](../src/tt_pilot/recording.py). To keep one, copy its [folder](architecture.md#layout-of-a-flight) and query it by path, for example `tt-pilot query ./saved-flight health`. Omit rebuildable `cache-*` and `trace-*` files. Review request IDs, paths and environment variables before sharing.

## Query

```sh
tt-pilot query latest health
tt-pilot query latest
tt-pilot query latest "help WHERE name = 'costs'"
tt-pilot query latest costs --columns
tt-pilot query latest "columns WHERE meaning ILIKE '%semaphore%'"
```

Start with recording health, then list the questions. Use `help` for assumptions and `--columns` for units. Use SQL `LIMIT` to bound large results because [history saves the full query result](#what-python-records). A flight without device records can still have benchmark reports.

### Check for missing work

```sh
tt-pilot query latest coverage
tt-pilot query latest unread
tt-pilot query latest traces
```

Busy replays lose more core records. Restricting replay times to complete replays can make the workload look faster. Use all timed replays for duration and `costs()` for op estimates. Check how many replays have times. If SQL inferred the replay size, it can miss a constant tail of extra work.

A blank interval can contain lost work. Check `core_records` for missing prefixes and `run` for files dropped at the disk limit. Raise the disk budget for a longer window. More disk cannot recover records overwritten on the chip.

### Find a slow replay

Compare the start-to-start period with execution on the same chip. Other work can run before the next submission. The next replay can queue while this one runs, so adding the queue time can count the same time twice. Use `tt-pilot query latest replays --columns` to check the timing boundaries.

```sh
tt-pilot query latest "slow_replays()"
tt-pilot query latest - <<'SQL'
WITH slow AS (
    SELECT session, chip, replay FROM slow_replays()
    ORDER BY replay_extra_ms DESC NULLS LAST LIMIT 1
), measured AS (
    SELECT *, median(own_ns) OVER (PARTITION BY session, chip, call) AS usual_ns
    FROM ops WHERE trace IS NOT NULL
)
SELECT label, scope, own_ns - usual_ns AS extra_ns, idle_before_ns
FROM measured JOIN slow USING (session, chip, replay)
ORDER BY extra_ns DESC NULLS LAST LIMIT 10
SQL
```

Check whether the delay was inside the replay, in other ops after it or between submissions. The query compares each call in the selected replay with its usual contribution. An empty result can mean no period stood out. Check `traces` for enough repeated submissions.

For overlapping ops, count only the time each op adds to the end of the replay plus its preceding gap. For ordering across chips or against the host, compare the separation with the [clock error bounds](architecture.md#aligning-the-clocks) of both events. A missing bound leaves the order uncertain. If the separation is smaller than the sum of the bounds, the timestamps alone cannot tell which event came first. Use the chip clock for local durations.

### What limits an op

```sh
tt-pilot query latest "costs(per := 'label')"
tt-pilot query latest "limits(per := 'label')"
tt-pilot query latest "help WHERE name = 'limits'"
tt-pilot query latest "trace_ops() ORDER BY idle_before_us DESC"
```

To choose a trace and chip, take their IDs from `traces` and pass them to the macro, for example `costs(of_trace := 4, on_chip := 1)`.

Check the measured shares behind `limited_by`. Engines can work in the same cycle, and the unpacker can appear busy while waiting for registers. A missing wait at level 1 tells you nothing about its length. Even at level 2, rounding can turn a short wait into zero. Compare the last core to finish with the others using `op_cores` and the call number.

Treat possible savings as overlapping estimates. Fusion can change the cost of neighboring ops. A new schedule can beat the best observed read rate.

If gaps grow after a small edit, compile the code without executing it. Larger binaries can stop consecutive programs from fitting together in the kernel ring in L1. If the gap persists, try a smaller `worker_l1_size` to leave more room for dispatch.

### Follow a slow request

For a server that emits [request events](#host-events), find the longest time to first token and inspect its steps.

```sh
tt-pilot query latest - <<'SQL'
WITH slow AS (
    SELECT pid, request FROM requests JOIN request_life USING (request, arrived_ns)
    WHERE ttft_ms IS NOT NULL
    ORDER BY ttft_ms DESC LIMIT 1
)
SELECT pid, engine_step, wait_ms, chip, replay, complete, sent, ops, slow_op
FROM request_steps JOIN slow USING (pid, request)
ORDER BY wait_ms DESC NULLS LAST LIMIT 5
SQL
```

The query uses the request ID and arrival time to find the process. It assumes that pair is unique. A wait can appear on several chips or replays. Count it once per request and step. Other requests may share the work. Check completeness before naming a slow op. Outside a trace, compare calls sent with ops observed per chip.

The first token time starts at scheduler arrival. Without an explicit token read, SQL uses sample or model completion. Measure client latency at the client. A final step or preemption can leave speculative token counts unknown.

For slow startup, run `tt-pilot query latest startup`. Compare the whole window with individual activities. Compilation can overlap model loading. A build event alone cannot establish a JIT cache miss.

### Compare two flights

For servers, replace these example flight numbers with repeated starts on each side.

```sh
tt-pilot diff 41,43 42,44 --chip 1 --by label
```

Check that the busiest trace represents comparable work in each flight. Compare two unchanged starts first. A difference smaller than the spread between starts is weak evidence. Use [compare](#compare-changes) when you can repeat the same steps.

### Read the chips' registers

On Wormhole, sample registers to check for a power limit or a change in traffic. The intervals are in milliseconds.

```sh
TT_METAL_FLIGHT_RECORDER_READ=firmware=100,dram=100,eth=100 tt-pilot run bench.py
tt-pilot query latest conditions
tt-pilot query latest traffic
tt-pilot stop
```

Check whether power stays near its limit as the clock falls. A cool N300 can still [reach its power limit](decisions.md#trust-the-cycle-counter-for-the-clock). Compare elapsed time even if an edit saves cycles. Clock estimates alone need no register reads.

Register differences cover a whole interval. Overlap cannot assign bytes to one op. Core NoC reads can include other cores. [Faster polling](decisions.md#read-registers-from-the-host) can slow the benchmark.

## Query local history

```sh
tt-pilot query history --rows 20
tt-pilot query history "SELECT id, command_id, request, sql, error FROM history WHERE kind = 'query' ORDER BY id DESC LIMIT 10"
tt-pilot query history "SELECT id, fully_read, result_columns, result(id) FROM history WHERE sql = 'FROM health' AND query_ok ORDER BY id DESC LIMIT 1"
tt-pilot query history "SELECT id, variant, benchmark, base_ms, change_ms, margin_ms, output, valid, faster_than_noise FROM comparisons ORDER BY id DESC"
tt-pilot query history "SELECT result(max(id)) FROM comparisons"
```

Run `tt-pilot query latest health` first to give the third example a result. History reads do not log themselves. Use the event ID with `result(id)`. A query event holds rows in column order. The last example retrieves the original reports, edits and warm-up for the latest comparison with measurements. The flight number and event ID count different things.

Open [History](http://127.0.0.1:9002/history) while `tt-pilot serve` runs. Expand an invocation to inspect its request, SQL and errors. The page groups the latest 500 events, so the oldest group can be partial. Use `tt-pilot query history` for older events and saved results.

`source` distinguishes CLI, Python and browser queries. For new CLI and Python activity, `agent` reports Codex when `CODEX_THREAD_ID` is set or Claude Code when `CLAUDECODE=1`. A child process can inherit these markers. Browser requests have no agent label, even when an agent started the server.

Group events by `command_id`. One invocation can issue extra SQL to check for loss. Match later queries by flight path and `flight_started`. For a copy, verify the start time and original command. Git metadata describes the checkout at invocation, including `--tree`. The dirty flag excludes untracked files and cannot reconstruct edits.

Check the original inputs, timing boundaries, errors and [recording health](#check-for-missing-work). Successful SQL can read incomplete data. `valid` checks reported outputs and failures only. An unchecked output leaves correctness unknown. `faster_than_noise` compares the saving with the adaptive margin independently of correctness. Without a margin it is NULL. Neither flag proves a speedup or explains its cause.

### What Python records

`tt_pilot.evidence.open_recording()` returns a [wrapped connection](../src/tt_pilot/history.py). In an environment with tt-pilot you can also wrap DuckDB directly.

```python
import duckdb
from tt_pilot.history import Connection

with Connection(duckdb.connect()) as db:
    rows = db.sql("SELECT i FROM range(10) t(i)")
    print(rows.filter("i < 2").fetchall())
```

The source stays lazy. The query that reads the two rows links to the source through `parent_id`. History saves the filtered SQL and both rows when you call `fetchall()`. This also works with `table` and `read_parquet`.

After `execute` or `executemany`, history saves the rows returned by `fetchone`, `fetchmany` and `fetchall` in order. Only `fully_read = true` confirms that the reader reached the end. The CLI fetches the full result before applying `--rows`. Use SQL `LIMIT` to bound it. Other result formats such as Arrow and direct reads outside the wrapper bypass row capture.

To repeat a read, inspect the SQL first because it can write files. Open the same flight and pass the saved SQL and decoded parameters to `execute`. Restore types such as timestamps, decimals and blobs that JSON stored as text. A live flight may have changed since the query.

History stays in `history/history.sqlite` beside the flights directory. It survives flight expiry and has no automatic size limit. Arguments, SQL, parameters, results and errors can contain secrets. Keep it private. Stop writers before removing the history directory to clear it. A failed save can leave a gap even when the query succeeded.

## Inspect a hang

On builds with dispatch timeout support, check the flight's `hang/report.json` and the Python traceback. For a warm command set `TT_PILOT_HANG` to change the no-progress timeout in seconds. For `record` use `TT_METAL_OPERATION_TIMEOUT_SECONDS`. A client timeout can also interrupt a host stall.

The first report may download the packages required by the workload's tt-triage. If a remote chip fails to answer, check `triage-local.csv` for a retry limited to PCIe chips.

For a process still stuck outside tt-pilot, run `tt-pilot hang FOLDER` from another terminal only when ready to end the workload. [Some tt-triage checks halt cores](https://github.com/tenstorrent/tt-metal/blob/v0.83.0/tools/triage/tt-triage.md#scripts-that-change-device-state). Wait for the process to exit before resetting the card.

Compare the waiting line with circular buffer counts. If a consumer waits after eight pushes and eight pops, check whether the producer finished before sending a ninth page. A missing remote chip or a transaction count mismatch alone cannot identify the cause. Check which chips answered in the raw triage output.

## Instrument a workload

### Look inside a kernel

One op can hide a whole pipeline, such as a program that reads weights, multiplies, exchanges results with the other chip and normalizes them. Place up to ten marks in its kernels and record at level 2.

```cpp
{
    FLIGHT_SPAN(0);  // adds the time until the end of this block
    while (*busy != 0);
}
FLIGHT_POINT(1);  // keeps the time since the op began
```

The kernels of a core share the ten numbers, so give each place its own. `tt-pilot query latest "marks(per := 'scope')"` prints the least, the mean and the most of the cores that set each mark. At level 1 the marks compile to nothing. Remove them before building with TTNN versions that lack the recorder macros. Marks hold sums and last moments. For the order of events inside a kernel, use TT-Metal's marker profiler with Tracy.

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
