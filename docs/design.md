# Design

A benchmark can answer "Did this edit make the model faster, and did the output change?" with the TTNN it already uses. To find which device programs account for a change, tt-pilot also needs a TTNN build with the flight recorder.

```text
compare -> worker -> benchmark -> step times and outputs -> comparison
              |
              +-> optional flight recorder -> collector -> recording
                                                              |
                                       program times <--------+---> query
```

## What does one decode step produce?

In this example, a benchmark times one decode step. It runs a saved sequence of TTNN commands once on two chips. [Words of tt-pilot](usage.md#words-of-tt-pilot) says what an op and a record count.

```text
Time ------------------------------------------------------>

Host    | feed tokens | submit trace | wait | read tokens |
Chip 0                 | op A | op B | op C |
Chip 1                   | op A | op B | op C |
        <------------- one benchmark step ---------------->
```

The script reports one duration. SQL's `replays` table has two rows for this replay, one per chip. Adding the two chip times would count overlapping work twice and omit the work on the host. Other benchmark steps can include several replays or none.

## Which Python runs what?

tt-pilot has its own environment, and the workload has another one with TTNN.

| Process | Python | Packages |
| --- | --- | --- |
| Command line, collector and page server | tt-pilot's | duckdb and numpy |
| Worker, and the benchmark in it | The first `python` on `PATH` | The workload's |
| tt-triage | tt-pilot's, through `uv run` | Those of the `requirements.txt` beside tt-triage |

The worker imports the `tt_pilot` package from tt-pilot's environment and nothing else from there. What it imports from `tt_pilot` may need only the standard library, ttnn and torch. A package of ours in the worker could hide that the workload lacks it.

tt-triage must match the TTNN that hangs, and it refuses other versions of its packages than it asks for. So tt-pilot cannot bring them. The hang report finds it through the memory map of the process that has the card open, so it also works for a server that `record` started through another command.

## What survives between commands?

The worker runs one Python command at a time. Each command gets its own arguments, environment and working directory. The worker imports project modules again on the next command. Saving a file has no effect on a command already running.

| Resource | When the worker can reuse it |
| --- | --- |
| Python packages | The workload's Python, the environment and the files of tt-pilot match. If a class survives cleanup and its source changes, the worker restarts. |
| Mesh | The next call to `open_mesh_device` requests the same configuration. |
| Weights | The same file loads onto the open mesh with default options. The worker checks cached weights after each command. |
| Compiled kernels | The source and local headers have the same contents, even in another copy of the project. |

The worker intercepts TTNN calls, including private bindings. When updating TTNN, check that the workload still goes through those calls. A script that opens a device another way may need `run --fresh`.

Programs and traces contain addresses that depend on earlier allocations. The worker releases them between commands and checks for unexpected allocations. If cleanup fails, the next command gets a new process. A command that changes cached weights fails because its results could affect later runs.

## What does a comparison establish?

Each variant runs on a copy of the source tree. The first base run warms the worker. The measured base runs bracket each round of variants. Once a variant stops, later rounds cannot change its baseline.

The benchmark supplies the input, the timing boundaries and the output to check. An exact match of reported tokens says nothing about unreported logits. If tokens diverge during generation, later steps may route to different experts. Replay fixed inputs before attributing a timing difference to the edit.

With `--least`, `decide.py` chooses which variants to repeat. Its estimate of timing variation depends on the workload and host. The terminal shows a summary and points to the [benchmark reports](usage.md#read-the-measurements). The reports preserve the original samples, even those excluded from the estimate.

## How does a recording explain a change?

The collector copies raw rows, tracks loss and samples host resource use. SQL decodes each recording. [programs.py](../src/tt_pilot/programs.py) compares runs using those results and the baseline rounds selected by the benchmark driver.

The host marks each command, variant and round. Within a named phase, tt-pilot matches replays by trace and position. A change in trace order can put different work at the same position. In that case tt-pilot withholds the program comparison.

A core records its start time, duration, compute counters and NoC traffic. Level 2 adds data movement timing, waits and kernel marks. The device must keep working even if the host falls behind, so a full device buffer overwrites its oldest records.

If the reader falls behind on any core, it can skip older records to catch up. It starts a new segment for the whole chip. The other chip keeps its own segment number.

```text
Chip 0 ran           A   B   C   D   E   F   G
Reader kept          A   B   C   .   .   F   G
Segment              0   0   0           1   1
```

D and E ran while the reader was behind. Treating the time from C to F as idle would count their work as a gap. The analysis leaves the gap and attributed time for F unknown (`NULL`).

Only complete replays at matching positions contribute to program comparisons. Busy replays can lose more records, so the recorded subset can give a biased average. Keep all benchmark steps for the overall timing comparison.

### Aligning the clocks

Replay counters connect host submissions to device execution. TTNN runtime IDs connect operations to their kernels and tensors. Matching by ID lets us check the result against time independently.

The reader samples each chip clock between two host clock reads. The analysis interpolates between samples on the host's monotonic clock and reports an error bound. On an N300, reading the second chip through Ethernet adds uncertainty. Use the chip's own clock for durations on that chip.

### Reading registers

The recorder can also read registers of each chip from the host: the status block of the firmware, the counters of the DRAM tiles and those of the Ethernet links. Nothing extra runs on the chip. The counters can wrap. The analysis leaves the byte count unknown when the time from the start of the first read to the end of the second reaches four seconds. A partial sum would understate traffic, so the analysis also withholds rates and bank or link comparisons for the affected direction and window.

```text
Host reads counter     10 GB                  16 GB
                         |---- 100 ms ----------|
Ops on the chip        A B C D E A B C D E A B C D
```

The 6 GB are exact for the interval. Which op moved them is unknown, because the interval holds many ops. Each reading keeps the host time before and after the read, the raw words and the address. The [SQL files](../src/tt_pilot/sql) turn them into bytes, degrees and watts, so a wrong unit can be fixed later without a new run.

See [why the host reads the registers](decisions.md#read-registers-from-the-host) instead of a program on the chip.

## What is one row?

SQL turns the raw files into a few tables of facts. A row belongs to the row above it, and `replays.replay` or `calls.call` numbers the rows of its table. An op is a call in a replay, a core has `x` and `y`, and `step_work` links an engine step to what it sent. Add `session` or `pid` and `chip` to a join, because processes and chips count on their own.

```text
What the engine asked for         What the host sent              What a chip ran

requests                                                          chips
   |  request                                                       |  session, chip
tokens                                                              |
   |  engine_step                                                   |
engine_steps ---- step_work ----> events 'trace.submit' --------> replays
                      |                                             |  replay
                      +---------> calls ------------------------> ops
                                    |  program      call            |  call
                                  programs                        cores
```

| Table          | One row is                                                |
| -------------- | --------------------------------------------------------- |
| `requests`     | One request of a serving engine                           |
| `tokens`       | One request in one engine step                            |
| `engine_steps` | One iteration of the engine, for all requests in it       |
| `calls`        | One op that the host sent, or captured into a trace       |
| `programs`     | One program that TTNN built, with its kernels and tensors |
| `replays`      | One execution of a trace on one chip                      |
| `ops`          | One execution of a call on one chip                       |
| `cores`        | One op on one Tensix core                                 |

The other names in `help` answer a question from these tables, such as `costs` and `request_steps`. Before you add one, check that a filter or a `GROUP BY` over the facts cannot answer it. [Decisions](decisions.md#name-a-table-after-its-rows) has the rules for names.

## Why does one recording contain several files?

tt-pilot gives TT-Metal a temporary directory under `/dev/shm`, a memory-backed filesystem on Linux. Each process writes a separate sequence of files for each kind of data. Here one operation runs on 42 cores of chip 0. The file boundary is illustrative.

```text
One process
  records  file 0: [chip 0, op A, core 0] ... [core 41]
           file 1: [chip 0, op B, core 0] ...
  replays  file 0: [chip 0, replay 7] [chip 1, replay 7]
```

Each bracket represents one row. The two `records` files belong to the same stream. The reader can start a new segment anywhere in that stream.

The default 256 MiB budget controls how many recent files of core records each process keeps while the collector catches up. Events, clocks and other streams have separate limits. More shared memory cannot recover records already overwritten on a chip.

At completion, the collector merges contiguous Parquet files per process in the six smaller streams. A gap keeps its original row numbers so `health` can count lost rows. Core records keep their file boundaries.

The collector reads the column descriptions and copies each finished file to Parquet with the process ID. It leaves interpretation to the SQL files. Readers can open finished files during a run, and a replacement collector can recover files left after a crash. At the disk limit the collector removes the oldest core records first, then host events. A retained time window may miss earlier phases of the workload.

See [why capture uses separate files](decisions.md#keep-live-recordings-in-parts) for the single-file alternatives.

A warm worker runs the commands of many flights, and one collector follows it. The collector writes to a folder of its own. When a flight ends, or a command of another flight begins, it copies all rows up to that moment and [moves the files](../src/tt_pilot/handover.py) to the flight. Each row therefore belongs to exactly one flight. If the worker dies, the flight that was running gets the rest. An `-empty` file names the columns of a stream and the number of the first row that the flight may have, so a query can tell a lost row from one of an earlier flight.

DuckDB reads Parquet directly. The first query after a run builds a DuckDB cache for derived results so repeated queries can skip the work of combining cores into operations. Its name depends on the run, SQL and DuckDB version. Keep the original recording to apply new analysis to old data. The cache alone cannot replace the raw records or a hang report.

## Layout of a flight

| Path | Contents |
| --- | --- |
| `records/`, `replays/` | Per-core operations and per-chip trace executions |
| `events/`, `captures/` | Host events, with events during trace capture kept separately |
| `clocks/`, `telemetry/` | Clock samples and reader counters |
| `readings/` | Words that the host read from registers, with the time of each read |
| `definitions/<pid>.jsonl` | Strings, operations, chips and registers referenced by ID |
| `events/<pid>.jsonl` | Events from processes without TTNN and from the collector |
| `run.json` | Command, environment, outcome, longest waits, collection costs and deletion counts |
| `reports.json` | What the benchmark reported to `compare` |
| `hang/` | Timeout report and raw tt-triage output |
| `cache-<hash>.duckdb` | Rebuildable query cache |
| `trace-<hash>.pftrace.zst` | Rebuildable timeline for Perfetto |

When a chip stops answering, keep reading the others. Save the observed waits and which chips answered before any reset. A wait identifies where progress stopped. Establishing the cause takes a separate investigation.
