# Architecture

tt-pilot has one concept, the flight. A flight is one command on the card and the folder with everything about it. The command line, the browser, the Python class [`Flight`](../src/tt_pilot/flight.py), the SQL tables and the files use the same names.

```text
tt-pilot run / compare
   |
   v
 Flight.create      takes the next number and makes the folder
   |
 card.turn          waits in line, holds the card, and writes down the end whatever happens
   |
   +-- Collector    a thread that copies records from shared memory into the folder
   |
   +-- card.command      any program, as a child process
   +-- warm.run          a Python script, in the worker that keeps the mesh open
   |
   v
 database.open_flight    the folder as SQL tables  <--  tt-pilot query, show, serve
```

| Module | What it does |
| --- | --- |
| [flight.py](../src/tt_pilot/flight.py) | the folder and `flight.json`, numbers, states, expiry |
| [card.py](../src/tt_pilot/card.py) | the queue, the turn, and how a command starts and stops |
| [warm.py](../src/tt_pilot/warm.py), [worker.py](../src/tt_pilot/worker.py) | our side and the worker's side of the warm card |
| [collect.py](../src/tt_pilot/collect.py) | copies the streams of the flight recorder |
| [database.py](../src/tt_pilot/database.py), [sql](../src/tt_pilot/sql) | tables, questions, and the meaning of columns |
| [compare.py](../src/tt_pilot/compare.py) | edits of a source tree, and the order of trials |
| [cli.py](../src/tt_pilot/cli.py), [server.py](../src/tt_pilot/server.py), [web](../src/tt_pilot/web) | the two interfaces, which ask `database.ask` the same questions |
| [perfetto.py](../src/tt_pilot/perfetto.py), [hang.py](../src/tt_pilot/hang.py) | the timeline, and the report of a hang |

## The folder of a flight

| Path | Contents |
| --- | --- |
| `flight.json` | command, checkout, environment, times, exit code, note, result |
| `output.log` | what the command printed, unless it had a terminal |
| `tables/` | measurements of the command: one SQL table per file name |
| `queries.jsonl` | the questions about the flight, who asked, and the start of each answer |
| `trials/N.log` | the output of one trial of a comparison |
| `records/`, `replays/` | ops on cores, and executions of traces on chips |
| `events/`, `captures/` | host events, with those during a trace capture kept apart |
| `clocks/`, `telemetry/`, `readings/` | clock samples, counters of the reader, and words from registers |
| `definitions/` | strings, ops, chips and registers that the other files name by ID |
| `hang/` | the report of a hang, and the raw output of tt-triage |
| `cache-*`, `trace-*` | built from the rest. You can delete them at any time |

A comparison writes `variants.jsonl`, `trials.jsonl` and `report/N.jsonl` into `tables/`. Its results are SQL views over these files, so nothing is computed twice or lost in a summary.

The device records go after three idle days. The cache of a finished flight has a name that covers the SQL, the flight and the version of DuckDB, so a change of any of them builds a new one.

## Which Python runs what?

tt-pilot has its own environment, and the workload has another one with TTNN. Only `worker.py` and what it imports run in the Python of the workload, the first `python` on `PATH`. That code may import TTNN and PyTorch, and nothing that the workload may lack, such as DuckDB. `hang.py` uses only the standard library. It finds the tt-triage of the program that has the card through the memory map of that program, and runs tt-triage with the packages in its own requirements file.

## Who has the card?

File locks make the queue, so no service has to run. A waiting flight locks a ticket with its number. The lowest live ticket takes the lock of the card.

- An account has one queue and one warm worker per boot, under `~/.local/state/tt-pilot/run`. The home folder comes from the user database, so a shell cannot leave the queue by changing `HOME` or an `XDG_*` variable.
- The kernel frees the locks of a process that dies, so a killed waiter cannot block the queue.
- A command inherits the lock of the card. If only tt-pilot is killed, the command keeps its turn. What it still records waits in shared memory until somebody opens the flight.
- tt-pilot unlocks the card when the command ends, even if a daemon of the command still has the lock file open.
- `card.turn` ends the flight on every way out: success, an error, Ctrl-C and `stop`. A flight whose tt-pilot was killed shows as `lost`.
- `TT_PILOT_FLIGHT` names the flight that a process belongs to. A tt-pilot inside a flight starts a flight of its own with that `parent`, and shares the turn.
- `-d` makes the flight first and starts a systemd user service that carries it out. If the service does not start, the flight ends as `failed`.
- A saved process has its number, its boot and its start time, because the kernel reuses numbers. [process.py](../src/tt_pilot/process.py) checks all three behind a pidfd before it sends a signal.

## What survives between commands?

The worker runs one Python command at a time. Each command gets its own arguments, environment and working directory, and imports the modules of the project again.

| Resource | When the worker can reuse it |
| --- | --- |
| Python packages | The workload's Python, the environment and the files of tt-pilot match. If a class survives cleanup and its source changes, the worker restarts. |
| Mesh | The next call to `open_mesh_device` requests the same configuration. |
| Weights | The same file loads onto the open mesh with default options. The worker checks cached weights after each command. |
| Compiled kernels | The source and local headers have the same contents, even in another copy of the project. |

`warm.run` adds the recorder variables to each command after it chose the worker, because TT-Metal reads them from the environment of the command when it opens the mesh.

The worker intercepts TTNN calls, including private bindings. When updating TTNN, check that the workload still goes through those calls. A script that opens a device another way may need `run python SCRIPT`.

Programs and traces contain addresses that depend on earlier allocations. The worker releases them between commands and checks for unexpected allocations. If cleanup fails, the next command gets a new process. A command that changes cached weights fails because its results could affect later runs.

## What does a comparison establish?

Each variant runs on its own copy of the source tree. The first run of the base warms the worker, and further runs of the base surround each round. The order of the variants alternates, so a slow drift favors nobody. The benchmark defines the inputs, the timing and the outputs, and does not import tt-pilot.

`changes` shows means, a change per step, and the fastest and slowest run of each side. tt-pilot does not trim samples, and it does not say whether a change is real. A variant that fails once does not run again, and its failed trials do not count.

`program_changes` matches replays by phase, trace and position. It uses only replays that every run recorded in full. A variant that replayed other traces is left out, and `health` says so.

## How does a recording explain a change?

The collector copies raw rows and counts what it lost. SQL derives everything else, so a mistake in the analysis never damages a measurement, and old flights show the answer of new SQL.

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

A column name means the same in every table, so equal names are the joins. The browser follows them from row to row. See [how tables get their names](decisions.md#name-a-table-after-its-rows).

## Keep loss visible

TT-Metal writes one stream per kind of data and process under `/dev/shm`. The collector turns each finished file into one [Parquet file](decisions.md#keep-live-recordings-in-parts) with the same columns and the process ID. At the disk limit it removes the oldest core records first, then host events, and counts them in `flight.json`.

The warm worker writes on into the same files while flights come and go. A flight therefore begins at the number of the next row of each stream. An `empty-*` file names the columns and that number, so SQL can tell a lost row from one of an earlier flight.

When a chip stops answering, the recorder keeps reading the others.
