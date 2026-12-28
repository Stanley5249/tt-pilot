# Architecture

A benchmark can answer "Did this edit make the model faster, and did the output change?" with the TTNN it already uses. To find which device programs account for a change, tt-pilot also needs a TTNN build with the flight recorder.

```text
compare -> worker -> benchmark -> step times and outputs -> comparison
              |
              +-> optional flight recorder -> collector -> recording
                                                              |
                                       program times <--------+---> query
```

## What does one decode step produce?

In this example, a benchmark times one decode step. It runs a saved sequence of TTNN commands once on two chips.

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
| Command line and collector | tt-pilot's | duckdb and numpy |
| Page server | tt-pilot's | Starlette and Uvicorn, plus the query dependencies |
| Worker, and the benchmark in it | The first `python` on `PATH` | The workload's |
| tt-triage | tt-pilot's, through `uv run` | Those of the `requirements.txt` beside tt-triage |

The worker imports the `tt_pilot` package from tt-pilot's environment and nothing else from there. Modules that run there can depend only on the standard library, `ttnn` and `torch`. Keep TTNN and PyTorch out of tt-pilot's dependencies. The workload chooses versions that match its native libraries.

[hang.py](../src/tt_pilot/hang.py) uses only the standard library. It finds the matching tt-triage through the memory map of the process holding the card, even when a launcher started the server. Run tt-triage in isolation because it requires the package versions bundled in its own requirements file.

## Who has the card?

[turn.py](../src/tt_pilot/turn.py) queues flights with file locks, so no service has to run. Each waiting flight locks a numbered ticket that names the flight. The lowest live ticket takes the lock of the card.

- An account has one queue and one warm worker per boot, under `~/.local/state/tt-pilot/run`. The home folder comes from the user database, so a shell cannot leave the queue by changing `HOME` or an `XDG_*` variable. Logging out can delete `$XDG_RUNTIME_DIR` while a command still runs, so the queue cannot live there.
- The kernel frees the locks of a process that dies. A killed waiter cannot block the queue.
- A command inherits the lock of the card. If only tt-pilot is killed, the command keeps its turn.
- tt-pilot unlocks the card when the command ends, even if a daemon from the command still has the file open.
- The warm worker never holds the lock. A flight with another command closes the idle worker first.
- A saved process has its number, its boot and the time it started, because the kernel reuses numbers. [process.py](../src/tt_pilot/process.py) checks all three behind a pidfd before it sends a signal. Without pidfd support, it checks them just before the signal. Older flights stored only a process number. Their results remain readable, but `stop` cannot verify who owns that number and refuses to signal it.
- `run` and `record` handle requests to stop in the same [`Job`](../src/tt_pilot/turn.py).
- `TT_PILOT_HELD` names the flight that a process belongs to. A tt-pilot inside that flight takes no second turn.

## What survives between commands?

The worker runs one Python command at a time. Each command gets its own arguments, environment and working directory. The worker imports project modules again on the next command. Saving a file has no effect on a command already running.

| Resource | When the worker can reuse it |
| --- | --- |
| Python packages | The workload's Python, the environment and the files of tt-pilot match. If a class survives cleanup and its source changes, the worker restarts. |
| Mesh | The next call to `open_mesh_device` requests the same configuration. |
| Weights | The same file loads onto the open mesh with default options. The worker checks cached weights after each command. |
| Compiled kernels | The source and local headers have the same contents, even in another copy of the project. |

[client.run](../src/tt_pilot/client.py) must add recorder variables for each command after choosing the worker. TT-Metal reads the command's environment when it opens the mesh.

The worker intercepts TTNN calls, including private bindings. When updating TTNN, check that the workload still goes through those calls. A script that opens a device another way may need `run python SCRIPT`.

Programs and traces contain addresses that depend on earlier allocations. The worker releases them between commands and checks for unexpected allocations. If cleanup fails, the next command gets a new process. A command that changes cached weights fails because its results could affect later runs.

## What does a comparison establish?

Each variant runs on a copy of the source tree. The first base run warms the worker. The measured base runs bracket each round of variants. Once a variant stops, later rounds cannot change its baseline.

The benchmark defines the inputs, timing boundaries and outputs. It appends [JSON lines](usage.md#use-your-own-benchmark) without importing tt-pilot. Validate reports when reading them. Keep earlier reports outside the benchmark input tree because one benchmark changed its work after reading them.

With `--least`, `decide.py` chooses which variants to repeat. Its estimate of timing variation depends on the workload and host. The terminal shows a summary and points to the [benchmark reports](usage.md#read-the-measurements). The reports preserve the original samples, even those excluded from the estimate.

## How does a recording explain a change?

The [collector](../src/tt_pilot/collect.py) copies raw rows, tracks loss and samples host resource use. [SQL](../src/tt_pilot/sql) decodes the streams and computes metrics for one recording. Keep answers about one flight reproducible with `tt-pilot query`. [programs.py](../src/tt_pilot/programs.py) compares runs using those results and the baseline rounds selected by the benchmark driver.

The host marks each command, variant and round. Within a named phase, tt-pilot matches replays by trace and position. A change in trace order can put different work at the same position. In that case tt-pilot withholds the program comparison.

A core records its start time, duration, compute counters and NoC traffic. Level 2 adds data movement timing, waits and kernel marks. The device must keep working even if the host falls behind, so a full device buffer overwrites its oldest records.

If the reader falls behind on any core, it can skip older records to catch up. It starts a new segment for the whole chip. The other chip keeps its own segment number.

```text
Chip 0 ran           A   B   C   D   E   F   G
Reader kept          A   B   C   .   .   F   G
Segment              0   0   0           1   1
```

D and E ran while the reader was behind. Treating the time from C to F as idle would count their work as a gap. The analysis leaves the gap and attributed time for F unknown (`NULL`).

Use all timed replays for replay durations and `costs()` for op estimates. Only complete replays at matching positions contribute to program comparisons. Busy replays can lose more records, so the recorded subset can give a biased average. Keep all benchmark steps for the overall timing comparison.

### Aligning the clocks

Replay counters connect host submissions to device execution. TTNN runtime IDs connect operations to their kernels and tensors. Matching by ID lets us check the result against time independently.

The reader samples each chip clock between two host clock reads. The analysis interpolates between samples on the host's monotonic clock and reports an error bound. On an N300, reading the second chip through Ethernet adds uncertainty. Use the chip's own clock for durations on that chip.

### Reading registers

The host can read firmware status and counters for DRAM tiles and Ethernet links. Nothing extra runs on the chip. The counters can wrap. The analysis leaves the byte count unknown when the time from the start of the first read to the end of the second reaches the [wrap limit](../src/tt_pilot/sql/registers.sql). A partial sum would understate traffic, so the analysis also withholds rates and bank or link comparisons for the affected direction and window.

```text
Host reads counter     10 GB                  16 GB
                         |---- 100 ms ----------|
Ops on the chip        A B C D E A B C D E A B C D
```

The 6 GB are exact for the interval. Which op moved them is unknown, because the interval holds many ops. Each reading keeps the host time before and after the read, the raw words and the address. The [SQL files](../src/tt_pilot/sql) turn them into bytes, degrees and watts, so a wrong unit can be fixed later without a new run.

See [why the host reads the registers](decisions.md#read-registers-from-the-host) instead of a program on the chip.

## Match work across processes and chips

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

A host call captured once can run in many replays. Join calls to programs by process and program number. Match submissions inside the model span on the same host thread to device work by ID. The device can finish after the span ends. Include the session and chip when matching ops to replays because a process can reopen the mesh and each chip records its own work.

Use `tt-pilot query latest help` and `tt-pilot query latest ops --columns` for the [schema](decisions.md#name-a-table-after-its-rows).

## Keep loss visible across file and flight boundaries

TT-Metal writes separate streams per process under `/dev/shm`. A file boundary can split a stream anywhere. A segment changes when the reader skips work. More shared memory can help a slow collector but cannot recover records overwritten on a chip.

The collector copies finished files to [separate Parquet files](decisions.md#keep-live-recordings-in-parts) with process IDs. Readers can query finished parts while collection continues. A replacement collector can recover them after a crash. At completion, merge only contiguous parts of smaller streams and preserve row numbers across gaps. At the disk limit discard the oldest core records first, then host events.

A warm worker runs the commands of many flights, and one collector follows it. The collector writes to a folder of its own. When a flight ends, or a command of another flight begins, it copies all rows up to that moment and [moves the files](../src/tt_pilot/handover.py) to the flight. Each row therefore belongs to exactly one flight. If the worker dies, the flight that was running gets the rest. An `-empty` file names the columns of a stream and the number of the first row that the flight may have, so a query can tell a lost row from one of an earlier flight.

DuckDB reads Parquet directly. The first query after a run builds a DuckDB cache for derived results so repeated queries can skip the work of combining cores into operations. Its name depends on the run, SQL and DuckDB version. Keep the original recording to apply new analysis to old data. The cache alone cannot replace the raw records or a hang report.

[History](usage.md#query-local-history) has a separate lifetime. [history.py](../src/tt_pilot/history.py) stores query results and comparison reports outside the flight. Neither history nor a cache can recover missing device rows.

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

## Preserve evidence on a hang

When a chip stops answering, keep reading the others. Save the observed waits and which chips answered before any reset. A wait identifies where progress stopped. Establishing the cause takes a separate investigation.
