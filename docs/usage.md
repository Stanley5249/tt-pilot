# Usage

Run `tt-pilot COMMAND --help` for options. Tables show all rows and full cell values by default. Use `--rows N` to limit a table or `--json` for machine-readable output.

With your existing TTNN, use [run](#run) to repeat a script, [compare](#compare-changes) to test edits and `tt-pilot stop` to release the card. Each of these commands is a [flight](#look-back-at-a-flight) that you can open later. Start with [the benchmark format](#use-your-own-benchmark) if you already have a timing script.

Program times and [record](#record) need a TTNN build with the flight recorder, such as [TT-Metal v0.83.0-conda.5](https://github.com/Stanley5249/tt-metal/releases/tag/v0.83.0-conda.5). [query](#query) and [perfetto](perfetto.md) read a flight without them.

## Words of tt-pilot

The [Tenstorrent glossary](https://github.com/Stanley5249/tt-skills/blob/main/skills/tenstorrent/references/glossary.md) covers shared words, such as decode step, program and replay. These belong to tt-pilot:

| Word | What it counts |
| --- | --- |
| Flight | One `run`, `compare` or `record` command. It has a number and keeps its recording. |
| Moment | A part of a flight that is worth a look, such as its longest prefill. |
| Benchmark step | One interval that the script times, a value in the `ms` array of its report. It can include host work and several replays, or none. |
| Variant | A named set of edits to the base. An empty set gives an unchanged control. |
| Run | One invocation of the benchmark on the base or a variant. |
| Round | One pass over the variants that are still measured, followed by another run of the base. |
| Core record | What the recorder saw of one program on one Tensix core. It can hold several counters and kernel marks. |
| Op | The core records of one program execution on one chip, a row in `ops`. |
| Call | One op that the host sent or captured, a row in `calls`. Every replay of a trace runs the same calls again. |
| Stream | All entries of one kind that one process wrote, in order. It can span many files. |
| Segment | The core records between two skips of the chip reader, stored as `segment`. A new file or replay does not start one. |

## Run

`tt-pilot run SCRIPT`, `-m MODULE` and `-c CODE` work like `python`. `--tree model/try1` runs the sources of another checkout. A fresh run saves its command, duration and exit status without starting the worker or enabling profiling. Open the card with `ttnn.open_mesh_device`, because `ttnn.open_device` only works with `--fresh`.

## Look back at a flight

The project filter groups linked Git worktrees by their common Git directory. Outside Git it uses the working directory name. `log --json` includes the original directory.

tt-pilot numbers every `run`, `compare` and `record` on this machine, from any project.

```sh
tt-pilot record -- vllm serve MODEL     # says: flight 42
tt-pilot log                            # lists the flights and the longest wait of each
tt-pilot perfetto 42                    # opens the timeline at that wait
tt-pilot query 42 requests              # answers a question with numbers
tt-pilot diff 41 42                     # compares the replays of two flights
```

`log` also prints the address of a page with the same list, `http://127.0.0.1:9002`. There a click on a flight or on one of its waits opens the [timeline](perfetto.md). `log` and `perfetto` start this page in the background, and it ends after 12 hours without a visitor. Like the timeline, it only answers this machine. From another one, forward the port with `ssh -L 9002:127.0.0.1:9002 HOST`.

Instead of a number, `latest` is the newest flight, and a path opens [a copied one](#folders-of-flights).

A `run` or `compare` shows its longest wait only after you opened it once, because finding it takes some seconds. A `record` looks for it at the end.

## Compare changes

`tt-pilot compare` copies `src`, applies one change per variant, runs all of them and saves the benchmark reports. Put variants in one command to share the base runs.

```sh
tt-pilot compare \
    --grid 'ff_reader.cpp:kDepth = 3=>kDepth = {}' 2 4 5 \
    --try no-barrier no-barrier.patch \
    --try both 'ff_reader.cpp:kDepth = 3=>kDepth = 4' 'routes.py:STEPS = 40000=>STEPS = 80000' \
    -- scripts/bench/steps.py inkling2 --rows 8
```

- `--try NAME EDIT...` is one variant. An edit is `FILE:OLD=>NEW`, a patch made with `git diff`, or the folder of another checkout. FILE is the end of a path in `src`, and OLD must occur exactly once in it.
- `--grid EDIT VALUE...` makes one variant per value, which replaces `{}`.
- By default each variant runs once between two measured base runs. Use `--rounds 3` to measure each variant three times. Each round ends with another base run.
- Use `--least 0.3%` or `--least 0.1ms` to enable adaptive stopping. A variant runs again while any case's interval touches either threshold, up to four rounds. Set `--rounds` to change that limit. The interval starts from an assumption that two runs of the same code differ by 0.1%. Set `--noise-percent` to change it.
- A run that takes three times as long as the base plus 45 s counts as a hang. That variant fails, and the others go on. `--timeout` sets another limit.

### Read the measurements

The terminal prints a summary and the path to `reports.json` in the folder of the flight. With `--json`, read the path from `artifact`.

- `mean_ms` averages all reported durations for that case after warm-up. `fastest_run_ms` and `slowest_run_ms` are the means of single runs, so you can see how far apart the runs are.
- `change_pct` expresses the change as a percentage of the untrimmed mean of the surrounding base runs. The flight list marks cases with different, close or unchecked outputs.
- `change_ms` estimates the change relative to the surrounding base runs. All steps count by default. To trim the lowest and highest 5% of step differences in each run, use `--trim-percent 5`. This affects the benchmark estimate and stopping rule. The means, saved samples and device breakdown keep all observations.
- `margin_ms` appears only with `--least`. It is the distance from the estimate to either end of the [interval that decides about another run](decisions.md#how-host-noise-affects-adaptive-stopping).

The file includes the benchmark command, source diffs with paths that start at `src`, thresholds, run order and why each variant stopped. Each run keeps its timeout, exit code, error and original report as JSON lines in `report_jsonl`. This preserves the benchmark's number precision and any unfinished line on failure. Check the error before parsing a failed run. Review outputs and diffs before sharing the file.

Each run also records `elapsed_s` from the client, including worker startup and cleanup. The `worker` fields show execution and cleanup in seconds, mesh and weight reuse, and why a new worker started. A missing worker reply leaves reuse unknown. Environment changes list variable names only.

To read every duration from a completed comparison, set `path` to the printed file name.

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

`output` says whether the steps computed the same as those of the base:

| Output | Meaning |
| --- | --- |
| `same` | The reported values match exactly. Other results, such as logits when you report tokens, may still differ. |
| `close` | Only with `--tolerance`. Floating-point numbers differ by at most that relative error, for example a training loss after a change of rounding. A close loss does not prove that the gradients are right. |
| `different` | The results changed. Judge them with the quality check of your project, such as a KL test, before you take the speed. |
| `unchecked` | The benchmark reported no `output`, so a faster variant may compute something else. |

`output_error` is the largest relative error of the numbers behind `close` and `different`. It is empty if something else differs, such as a length. Integers must always match, because a token ID next to another is a different token.

All variants of one command share the runs of the base. If those happen to be fast, every variant looks a little slower, so several small changes in the same direction are not several proofs.

To check whether a gain holds in fresh processes, alternate the two versions with `tt-pilot run --fresh`. A single pair of runs can hide how much startup conditions vary.

### Which programs changed

With a flight recorder, `compare` also prints a summary of program times.

```text
variant  phase  trace  chip  clock_pct  program                  base_us  base_fastest_run_us  base_slowest_run_us  fastest_run_us  slowest_run_us  change_us
same                1     0        0.0  generic:ff_compute      7168.161             7167.444             7168.797        7167.794        7168.222  -0.153
depth 4             1     0        0.0  generic:ff_compute      7168.161             7167.444             7168.797        7422.076         7422.31  254.032
depth 4             1     0        0.0  generic:linear_compute   3464.89             3464.763             3465.136        3494.197        3495.989  30.204
```

This excerpt compares Gemma 4 decode with an unchanged copy (`same`) and with a deeper read buffer (`depth 4`). The command lists every program label in the matched complete replays, including labels with no change.

- `base_us` is the average time per matched complete replay in the base. It includes all occurrences of the program label on that chip and the idle gaps before them. Overlapping time counts only once. A program that only one version runs shows its whole time as the change.
- `clock_pct` is how much faster the chip's clock ran than in the base. At -3, a program that only computes takes 3% longer for the same cycles. Near 0, the clock does not explain a change. See [a chip at its power limit](#a-chip-at-its-power-limit).
- The fastest and slowest run of each side show how far apart its runs are. Device times are never trimmed.
- Each variant is compared with the base runs around its own, so `base_us` can differ between variants.
- Read both chips. A chip that gets slower makes the other one wait, and that wait shows in another program.

Name the parts of a benchmark, so the table can tell a prefill trace from a decode trace. A part is a [span](#name-parts-of-a-model) with the name `tt-pilot.phase`.

`trace` then counts the traces of that phase in the order in which they first ran. Without names, it counts those of the whole run.

`compare` also lists what it could not compare, and why. `--json` has the same list in `withheld`. It does not mean "no change":

- Too few runs have a full record of a trace. Let the benchmark take more steps. With dozens of variants, the runs outgrow the 2 GB of the worker's recording and the oldest ones go, so compare fewer at once.
- The variant replayed other traces than the base, or in another order.

Only traced programs appear, so a benchmark without traces gets a timing and output comparison and no program times. The table needs a TTNN with the flight recorder, and tt-pilot says when it is missing.

### Use your own benchmark

Append one JSON line per case after timing the steps. For example, if `step_ms` and `tokens` are lists from your benchmark, add:

```python
import json
import os

if path := os.getenv("TT_PILOT_REPORT"):
    with open(path, "a", encoding="utf-8") as report:
        print(json.dumps({"name": "4 users", "ms": step_ms, "output": tokens}), file=report)
```

Give each case a unique name and use the same inputs and step count across variants. For autoregressive decode, check that the generated tokens match. If they diverge, replay fixed tokens before comparing speeds because different tokens can route to different experts.

### What to trust

- **Timing.** `tt-pilot` puts the host thread and TTNN's reader on one fast core. Runs of the same code then differ by about 0.001 ms on Gemma 4 and 0.02 ms on Inkling 2, against 0.1 ms or more in plain processes. Absolute times therefore differ a little from those of a plain process or a server. Compare only times from `tt-pilot`.
- **Isolation.** After each command, traces, sub-devices and programs are removed. If device memory is still in use, the next command gets a new process. A checksum over all weights detects a command that wrote to them. That command fails with exit code 70.
- **Hangs.** On TTNN builds with dispatch timeout support, a program whose cores make no progress for 10 s counts as hung. Set another limit with `TT_PILOT_HANG=3`, or `0` for none. tt-metal then runs tt-triage while the cores still wait, the command ends, and `tt-pilot` prints where the cores wait, by kernel, RISC-V and source line, and which circular buffers hold pages:

  ```text
  tt-pilot: a program hung, see /home/me/.local/state/tt-pilot/flights/42/hang/report.json, so the next command gets a new process
  running: op 8 GenericOpDeviceOperation on 16 cores
  where the cores wait:
    sum_add_compute trisc0, 16 cores: model/try1/src/.../kernels/sum_add_compute.cpp:12 in cb_wait_front
        cb_wait_front(1, 1);
    sum_add_reader ncrisc, 16 cores: outside a kernel, in wait_for_brisc_notification: finished, or not started
  circular buffers that hold pages:
    16 cores: CB 1 holds 0 of 8 pages (8 pushed, 8 popped); CB 2 holds 0 of 8 pages (8 pushed, 8 popped)
  ```

  Here the compute kernel waits for a ninth page that the reader, which has finished, never pushed. The op that waited raises in the script, so its traceback names the Python call. The raw output of tt-triage stays beside the report. Look for `check_noc_status.py` in `triage.csv` (or `triage-local.csv` after a local retry). It compares hardware transaction counts with the counts the firmware expects. A difference can also mean traffic is still in flight.

  Run tt-triage only when you are ready to stop the workload. On Wormhole and Blackhole, [some checks halt cores and leave them halted](https://github.com/tenstorrent/tt-metal/blob/v0.83.0/tools/triage/tt-triage.md#scripts-that-change-device-state). Even a passing `check_noc_status` can prevent the mesh from closing. Wait for the process to exit before resetting the card.

  tt-triage comes from the TTNN of the program that hangs. tt-pilot runs it with `uv` and the package versions that this TTNN asks for, so the first report may download them. When a remote chip does not answer, tt-pilot runs tt-triage again for the chips on PCIe alone. The report lists the chips that answered and does not guess why the other one is silent.

- **Failures.** After a crash or a hang, the next command resets the card and starts a new process, which takes about 14 s. A command that hangs on the host ends after `--timeout` and 10 s more. Without a timeout, the next client ends a process that has not answered for 5 minutes.

Use a new process (`tt-pilot run --fresh`) for the final numbers of a record and for start-up time. TT-Metal's marker profiler must set up the device itself, so run `tt-pilot stop` first.

### What the worker records

With a TTNN build that supports the flight recorder, the worker records every `run` and `compare` at level 1. Each run of a script is a `tt-pilot.command` event with its arguments, exit code and variant.

| Variable | Meaning |
| --- | --- |
| `TT_PILOT_RECORD=0` | Do not record. `compare` then prints no program times. |
| `TT_PILOT_RECORD=2` | Record at that [level](#record). Another level starts a new worker. |
| `TT_METAL_FLIGHT_RECORDER_READ` | [Read registers](#read-the-chips-registers) during every command. Changing it restarts the worker on the next command. |

A flight of the worker takes up to 2 GB. The command waits about 0.7 s at its end until the flight has all records.

## Record

Use `record` for a server, a long run or a command that cannot run in the warm worker. `tt-pilot record -- COMMAND` sets the recorder's variables, runs the command and collects until it exits. If the worker still has the card open, `record` closes it first. Ctrl-C reaches the command, and the recording ends when the command does.

| Option | Use it to |
| --- | --- |
| `--level 2` | Also time what data movement kernels wait for, and keep the [marks](#look-inside-a-kernel) that you place in kernels. This makes kernels larger, so compare times at level 1. |
| `--disk MB` | Set the collection budget, 4096 MiB by default. The collector removes older op records first, then older host events if needed. The query cache can take several GB more and is safe to delete. |
| `--buffer MB` | Set the shared memory budget for core records per process. The default is 256 MiB. |
| `--note TEXT` | Say what you changed and what you expect. `log` shows it. |

A process that already records, or died before anyone collected, leaves its files in its `TT_METAL_FLIGHT_RECORDER` directory. `tt-pilot record --attach DIR` turns them into a flight. Use only one collector per directory. If a child outlives the recorded command, tt-pilot leaves its files in the reported directory. When the collector was killed and the folder of the flight still has its `spool` link, `tt-pilot record --attach FOLDER` finishes that flight in place.

### Where the numbers come from

Start with `pixi run tt-pilot query 42 health`. The recorder can miss whole records. A missing row and a measured zero have different meanings.

| Observation | How it gets there | What to enable |
| --- | --- | --- |
| Op duration and trace replay | Device firmware records clock values at execution boundaries. The reader periodically drains these records. Its polling interval does not set the duration's resolution. | Level 1, the default |
| Engine activity and NoC words | The device records hardware counters per core and op. Concurrent engines can each be busy in the same cycle. | Level 1 |
| Buffer and semaphore waits | Instrumented data movement code accumulates cycles spent waiting. | `record --level 2` |
| Time inside a custom kernel block | Kernel code adds an interval or records a point. | Level 2 and [explicit marks](#look-inside-a-kernel) |
| DRAM traffic, Ethernet traffic and firmware state | The host samples registers. A counter difference covers the whole interval between reads. A temperature reading describes one update. | Opt in to [register reads](#read-the-chips-registers) |
| Queue, program build and trace calls | TT-Metal emits host events at instrumented calls. A host call can return before the device finishes. | A recorder-enabled TTNN build |
| Requests, scheduling and token readiness | The serving engine emits [host events](#host-events). SQL derives per-request times from them. | A server with these hooks |

Use `ops.clock_error_ns` for uncertainty when comparing clocks and `resolution_cycles` for counter precision. They describe different errors. A register sample overlapping three ops cannot say which one caused a burst.

### How long to record

`record` tries to read every op on every core. A Gemma 4 server wrote about 9 MB of Parquet per second, so the default limit held more than five minutes at that rate.

For a longer run, use `slow_replays()` to locate delays in the retained replay times. Check `dropped` in `run.json` before relying on earlier events. Raise `--disk` when you need a longer history of ops.

Chip 1 of an N300 answers through Ethernet at 7 to 27 MB/s. A model that writes more records than that loses some, most of them at busy moments, so averages lean towards quiet ones. `query` warns when a chip lost more than 5%. `coverage` has the counts per chip, and `core_records` per core.

These reads share the Ethernet link with the model. The [overhead depends on the workload](decisions.md#record-commands-when-ttnn-supports-it). A [later test](experiments/2026-12-22-server-recording.md) of the Gemma 4 server also measured memory and stop time. Do not compare the speed of a recorded server with one that was not recorded.

On a card with two chips, use v0.83.0-conda.3 or later, which keeps the host queues out of UMD's buffers. With an older build that has the recorder, reading chip 1 can change the results of chip 0. An Inkling 2 Mini server crashed that way after 20 seconds.

### Read the chips' registers

Set `TT_METAL_FLIGHT_RECORDER_READ` to see how the chips ran and how much their memory and links moved. It works with `record`, `run` and `compare`, on Wormhole only.

```sh
export TT_METAL_FLIGHT_RECORDER_READ=firmware=100,dram=100,eth=100
tt-pilot compare ...
tt-pilot query latest conditions
tt-pilot query latest traffic
```

Each number is the time between reads in milliseconds. Leave out a group that you do not need.

| Group | What it reads | View |
| --- | --- | --- |
| `firmware` | Clock, power, current and temperature with their limits, and fault words. The firmware updates them about every 100 ms. | `conditions`, `firmware` |
| `dram` | Bytes and requests of every DRAM bank | `traffic`, `flows` |
| `eth` | Bytes sent and received on every active Ethernet channel | `traffic`, `flows` |

`traffic` shows whether an edit moved other bytes or moved the same bytes more slowly. It has totals per phase and cannot name an op. For that, use `noc_read` in `ops`.

Keep 100 ms when you compare times. At 5 ms a Gemma 4 step took 2.7% longer.

#### A chip at its power limit

Each chip of an N300 lowers its clock to stay at 85 W. It then shows `mean_w` near `power_limit_w` and a low `mean_mhz`, even when it is far from `throttle_c`. The `throttler` word stays 0, so do not use it to rule this out.

Identical code can get slower while the chip warms up during a comparison. A matmul ran at 597 MHz when the chip peaked at 42 °C, and at 561 MHz 42 s later at 57 °C. Check `mean_mhz` in `conditions`, which needs no register reads, or `clock_pct` in the output of `compare`. Use several `--rounds`, so that base runs surround each variant.

On such a chip, more cores or a busier engine also lower the clock. Judge an edit by its time, not by its cycles.

### When the card hangs

A command under `record` ends when a wait for the device sees no progress for 30 s. tt-metal first runs tt-triage, then the op that waited raises. `record` prints [the report](#what-to-trust) and keeps it in the `hang` folder of the recording, beside everything that was recorded until then. Set `TT_METAL_OPERATION_TIMEOUT_SECONDS` for another limit. Reset the card with `tt-smi -r` only after the command has ended.

A command that you start without `record` waits forever, and nothing can be read once its process has ended. While it still hangs, write a report from another terminal with `tt-pilot hang FOLDER`.

"Timed out waiting for ETH heartbeat" when a program opens the card usually means that the program before it hung and was then killed, not that a link broke. A dispatch core on Ethernet stops its heartbeat while it waits for a hung op and more commands are queued behind it. Reset the card with `tt-smi -r`. A program that its own timeout ended leaves a card that opens again.

If one chip stops answering, its reader ends and the others continue. `health` then shows `chip1_unreadable_s`, the time at which the chip was last read, with the error.

### Servers

```sh
tt-pilot record -- vllm serve MODEL
```

Ask questions from another terminal while it runs. A live run is folded in memory each time, so questions take longer than after the run.

`requests` splits each request's latency into queue, prefill, decode and the time that its decode waited for other prompts. It needs a server that records [request events](#host-events).

The recorder takes some DRAM of each chip. If a server that fills the memory stops with an allocation error under `record`, start it with a shorter `--max-model-len`.

`requests.ttft_ms` runs from scheduler arrival to the first token-ready event. It excludes the network and any front-end queue before the scheduler. `decode_ms` runs from the first to the last observed token readiness. The query prefers the end of `runner.read_tokens` and falls back to the latest sample or model completion for that step. For client latency, measure the request at the client.

`tokens.accepted` uses the next position of the same request to infer how many speculative tokens advanced it. The last decode step has no next position. A preemption can also make the difference invalid. Both can leave the count unknown.

### Look inside a kernel

One op can hide a whole pipeline, such as a program that reads weights, multiplies, exchanges results with the other chip and normalizes them. Place up to ten marks in its kernels and record at level 2.

```cpp
{
    FLIGHT_SPAN(0);  // adds the time until the end of this block
    while (*busy != 0);
}
FLIGHT_POINT(1);  // keeps the time since the op began
```

The kernels of a core share the ten numbers, so give each place its own. `query 42 "marks(per := 'scope')"` prints the least, the mean and the most of the cores that set each mark. Without the recorder, or at level 1, the marks compile to nothing. A TTNN build without the recorder does not know them, so take them out before you commit. Marks hold sums and last moments. For the order of events inside a kernel, use TT-Metal's marker profiler with Tracy.

### Name parts of a model

A `scope` event groups the ops enqueued inside it, also in every later replay of a trace captured there. `costs(per := 'scope')` then ranks layers. Scopes can be nested.

```python
if (recorder := getattr(ttnn._ttnn, "flight_recorder", None)) and recorder.enabled():
    began = recorder.now_ns()
    ...  # enqueue or capture the ops of layer 3
    recorder.span("scope", began, recorder.now_ns(), text="layer 3")
```

tt-models has this as a [context manager](https://github.com/Stanley5249/tt-models/blob/main/src/tt_models/common/timeline.py) to copy.

A process without TTNN, such as a load generator, can append JSON lines to `<pid>/events.jsonl` in the same directory. Use `time.monotonic_ns()` for the times.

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

## Query

`tt-pilot query 42` lists the tables, views and macros that answer a question. The helpers behind them, such as `arrows`, are not in the list, and comments in the [SQL files](../src/tt_pilot/sql) describe them. The view `help` also says how to read each answer. `tt-pilot query 42 VIEW` prints one, and `tt-pilot query 42 "SELECT ..."` runs any SQL of [DuckDB](https://duckdb.org/docs/stable/sql/introduction).

```sh
tt-pilot query 42 "help WHERE name = 'costs'"
tt-pilot query 42 costs --columns
tt-pilot query 42 "columns WHERE meaning ILIKE '%semaphore%'"
tt-pilot query 42 - <<'SQL'
SELECT label, round(sum(own_ns) / 1e6, 1) AS ms
FROM ops WHERE trace IS NULL GROUP BY label ORDER BY ms DESC LIMIT 5
SQL
```

`--columns` prints the type and meaning of each column instead of the rows. It takes any view, macro or SQL. The table `columns` holds all definitions. With `-` the query comes from stdin, so quotes and `$` need no escaping.

| Start with                       | When you ask                                          |
| -------------------------------- | ----------------------------------------------------- |
| `health`                         | Can this recording be trusted?                        |
| `traces`, then `costs()`         | Which ops make a replay slow?                         |
| `slow_replays()`, then `ops`     | [Why was one replay slow](#find-a-slow-replay)?       |
| `requests`, then `request_steps` | [Why was a request slow](#follow-a-slow-request)?     |
| `startup`                        | [Why did the start take long](#inspect-startup)?      |
| `conditions`, `traffic`          | [Did the chips run alike](#read-the-chips-registers)? |
| `timeline`                       | [What happened around one moment](#timeline)?         |

The macros take named arguments. They look at the costliest trace on chip 0 unless you pass `on_chip := 1` or `of_trace := 4`. `costs` groups by `per := 'op'`, `'label'`, `'scope'` or `'call'`.

```sh
tt-pilot query 42 "costs(per := 'scope', on_chip := 1) ORDER BY idle_before_us DESC"
tt-pilot query 42 "SELECT label, avg(ns) FROM ops WHERE scope LIKE 'layer 3%' GROUP BY label"
tt-pilot query 42 "DESCRIBE ops"
```

In a script, run `tt-pilot query 42 --json "SELECT ..."` and parse its output.

### What limits an op

| `limited_by` | Meaning |
| --- | --- |
| `compute: fpu`, `compute: sfpu` | The math engine is busy. Lower the fidelity, simplify the function or use more cores. |
| `compute: unpack`, `compute: pack` | Moving tiles into or out of the math registers is the slow stage. |
| `compute: code` | Data movement waits for compute, but no engine is busy. Look at the compute kernel's code. |
| `data: move` | The slower data movement kernel moves data or runs its own instructions. |
| `data: sync` | It waits for a semaphore from another core. |
| `data: buffer` | Both kernels wait for circular buffers, yet compute is idle. |
| `data` | The engines are idle. Record at level 2 for the reason. |

`limited_by` is a label from rules of thumb. `costs` prints only the most common one. `limits` prints all of them beside the shares that decide them, and takes other thresholds for that query. `help` explains each threshold.

```sh
tt-pilot query 42 "limits(per := 'label')"
tt-pilot query 42 "limits(per := 'label', math_min := 0.4)"
tt-pilot query 42 "help WHERE name = 'limits'"
```

The waits are NULL at level 1. A wait of 0 can also be one that was too short to count. Each time of a core is rounded down to its resolution, and `resolution_cycles` in `ops` is the coarsest one of the op's cores. It is 1 for ops shorter than 65,536 cycles and 256 for one of 10 million.

### What a change could give

| Column of `costs` | Estimated saving under this assumption |
| --- | --- |
| `uneven_us` | Even work over the cores, so that the op ends when its average core does |
| `over_best_us` | Every op of the row as fast as the fastest one |
| `over_least_us` | Every op limited only by its math, or by its reads at the best rate of this replay |
| `idle_before_us` | No idle time before the op |

These estimates overlap. `least_us` assumes no gaps and uses the best observed read rate. A new schedule can beat that rate. Only rule out a goal if the assumptions must hold. For example, removing a group's entire time cannot save more than that time **if every other contribution stays fixed**. Fusion and prefetch can change those contributions.

### When more code costs time

Dispatch sends a program's binaries while the one before it still runs, as long as both fit into the kernel ring in L1. A few hundred bytes more can be too much. Then every launch of that program waits, and the loss looks like the fault of whatever the code does. To tell them apart, compile the new code in but never run it. If that alone is slower, open the device with a smaller `worker_l1_size`, which leaves more L1 for the ring, and compare again. The recorder adds code of its own, so confirm such a result by timing both builds without it.

**Find the core that decides.** An op waits for its last core on either chip, so spare time on average is not enough. `op_cores(CALL)` lists what each core did, last to finish first. At level 2 it also has the time that the two data movement kernels ran and waited. One Wormhole DRAM bank gives at most 24 GB/s to all its readers together, so a core that already reads near that rate cannot take more.

### Compare two flights

Use this for servers and other runs that `tt-pilot compare` cannot repeat. It lists differences and gives no verdict, because no two runs of a server take the same steps.

```sh
tt-pilot diff 41,43,45 42,44,46 --chip 1 --by label
```

Name several flights per side when you can. `spread_us` then shows how far apart those of one side are, so you can see whether a change is larger. Servers also differ between starts, so compare two unchanged runs first.

For a benchmark that you can repeat, use `tt-pilot compare`. It compares the same steps on both sides and judges them by how much the base varies.

`change_us` is the time that an op owns plus the gap before it, so the rows of a chip add up to the replay. Read both chips. If one chip gets slower, the other one waits for it at the next exchange, and the loss then shows up in an op that you did not touch. The times of an op are empty when its records were lost, because the op may still have run.

### Find a slow replay

`slow_replays()` tells apart a slow replay, other ops after it and an idle chip. Take its `replay` and compare each op with its median over all replays.

```sh
tt-pilot query 42 - <<'SQL'
SELECT label, scope, own_ns, own_ns - usual_ns AS extra_ns, idle_before_ns
FROM (SELECT *, median(own_ns) OVER (PARTITION BY pid, chip, call) AS usual_ns FROM ops)
WHERE replay = 1234 AND chip = 0 ORDER BY extra_ns DESC LIMIT 10
SQL
```

### Follow a slow request

Find the request with the longest time to first token and inspect its longest waits.

```sh
pixi run tt-pilot query 42 "SELECT engine_step, wait_ms, chip, replay, complete, sent, ops, slow_op FROM request_steps WHERE request = (SELECT arg_max(request, ttft_ms) FROM requests) ORDER BY wait_ms DESC NULLS LAST LIMIT 5"
```

Read one step at a time. The same wait appears on several rows when a step runs on several chips or submits several replays. The work can serve multiple requests. Do not sum these waits or charge the entire step to one request.

- `engine_steps` matches the schedule to the step by process and step number. The schedule columns are NULL when no schedule names the step. A runner can skip the model if all requests have stopped.
- `step_work` uses calls and replay submissions inside the model span on the same host thread. It matches them to device records by the number of the call or replay. Device execution can finish after the host span ends.
- Check `complete` before interpreting a replay. Outside traces, `replay` is NULL. Compare the number of calls sent across all chips with the ops observed on each chip. A NULL chip indicates no matching device record. `slow_op` contributed the most time among observed ops. Missing records can change that answer.

### Inspect startup

```sh
pixi run tt-pilot query 42 startup
```

Read `whole` first. A server window ends at warm-up completion, falling back to the first replay submission or recording end. A warm worker has one window per command, including execution. `open chips` covers time from recording start to the first chip opening, including earlier host setup.

`busy_s` counts overlapping intervals within an activity once. Building programs can overlap loading the model, so adding activities can exceed the total. `other` covers time outside known activities. A missing measurement can leave a NULL. A long build suggests compilation, but the recorder cannot tell whether the JIT cache hit.

### Timeline

`tt-pilot perfetto 42` opens the flight as a timeline in your browser, from the requests down to the Tensix cores. [Timeline in Perfetto](perfetto.md) explains how to read it.

Compare `timeline.clock_error_ns` with the separation between events. Zero denotes a host timestamp on the recording clock. NULL means the bound is unknown. `counters` reports rates over intervals and samples at their read times. Overlap alone cannot attribute a counter to one op.

Check the view `unread` for gaps before treating missing work as idle time. Also check `health` for lost rows and `core_records.first_index` for missing prefixes. `unread` cannot identify every loss inside a stream.

## Query local history

`tt-pilot query history` lists recent commands, flights and SQL, including failures. History queries do not record themselves. Use the same SQL, stdin, `--columns` and `--json` options as for a flight.

```sh
tt-pilot query history --rows 20
tt-pilot query history "select id, request, sql, error from history where kind='query' order by id desc limit 10"
tt-pilot query history "select id, variant, benchmark, base_ms, change_ms, margin_ms, output, valid, faster_than_noise from comparisons"
tt-pilot query history "select result_columns, result(id) from history where id=42"
```

Replace 42 with a query ID for the complete rows or a comparison flight ID for the benchmark reports, including edits and warmup. A command can issue several queries, including checks for lost records. Follow `command_id` within an invocation. Join a later query to a flight on `flight_started` and `flight`. For a copied flight, verify the original start time and command before linking it. The Git revision and tracked changes describe the checkout at invocation, including `--tree`. A dirty revision alone cannot reproduce the code.

To repeat a read, open the same flight and pass the saved `sql` and decoded `parameters` to `execute`. Inspect SQL before running it because it can write files. A query that ran successfully can still use incomplete data. Check the flight's `health`, matching inputs and timing boundaries. In a comparison, `valid` checks reported output and run errors only. An unchecked output or missing noise estimate leaves the corresponding decision unknown. Cite the query and comparison IDs in your notes and say which hypothesis the evidence supports and why. Order alone cannot establish a cause.

Python's `tt_pilot.evidence.open_recording()` records SQL automatically. For a separate DuckDB script in an environment with tt-pilot, wrap the connection:

```python
import duckdb
from tt_pilot.history import Connection

with Connection(duckdb.connect()) as db:
    print(db.execute("select count(*) from read_parquet(?)", ["rounds.parquet"]).fetchall())
```

The wrapper reads the whole result once, even for `fetchone()` or `--rows 1`. This costs memory and makes `sql()` eager. A SQL script or `executemany` stores the final result that DuckDB returns. Results use JSON in column order. Values such as timestamps, decimals and blobs use their Python text form, so convert those parameters back to their original types before replay. A relation created by `table` or `read_parquet` records the source rows. Further operations on that relation, raw connections, other processes reading Parquet and other engines are outside the wrapper. No system monitor runs.

History stays in `$XDG_STATE_HOME/tt-pilot/history/history.sqlite`, under `~/.local/state` by default. It survives flight expiry and has no automatic size limit. It includes arguments, SQL, parameters, results, paths and errors that can contain secrets. Keep the database private. After all writers stop, remove the history folder to clear it. A storage error prints a warning and leaves the original query outcome intact.

## Read the numbers

- Host and device times share the host's monotonic clock, in nanoseconds. `clock_error_ns` bounds the error. Differences on one chip are much more exact than differences between chips or between a chip and the host.
- `own_ns` is how far an op moved the end of its replay, so `own_ns` and `idle_before_ns` add up to the replay even when ops overlap. `ns` is the op's own span. It starts when the dispatcher lets the op run and its kernels are loaded.
- Counters such as `fpu` and `brisc_buffer` are sums over the op's cores, in cycles. `costs` prints them as shares.
- `fpu` and `sfpu` count cycles with an instruction in flight. `unpacker` also counts cycles in which it waits for free registers.
- Check `timed_replays` against `replays` in `traces`. Work after the trace can extend a replay record. `replays.after_last_op_ns` shows the excluded time. If the end is unknown, `ns` is NULL. With no complete read, `inferred_size` flags a guess based on the smallest record count. A constant tail can then go undetected.
- The recorder covers Tensix worker cores. A CCL op shows its workers, but not how busy the Ethernet links are. [Read the registers](#read-the-chips-registers) for that.
- A chip lowers its clock when it gets hot or reaches its power limit. `health` shows the share of time more than 3% below its fastest rate in the recording. `ns_per_cycle` in `ops` has the rate at each op.

## Host events

Every event has a name, a thread, a start, up to four numbers `a` to `d` and a text. The `events` table holds them all except `op`, which is in `calls`.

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

## Folders of flights

Each flight is a folder `~/.local/state/tt-pilot/flights/NUMBER/`, or below `$XDG_STATE_HOME`. [Design](design.md#layout-of-a-flight) lists its files. tt-pilot never changes the records of a finished flight. It only adds `cache-*` and `trace-*` files, which you may delete.

tt-pilot deletes a flight that nobody opened for three days when another one starts. To keep one, copy its folder and open it by path, such as `tt-pilot query ~/slow-prefill requests`.

To share a flight, omit the `cache-*` and `trace-*` files and review request IDs, paths and environment variables first. The first query builds the cache again.
