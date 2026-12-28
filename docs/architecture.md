# tt-pilot architecture

There are three things to know.

- A **flight** is one command on the card and the folder with everything about it. A run of a comparison is a flight whose `parent` is the comparison.
- A **table** is what SQL sees of flights. Every table has a column `flight`. Some come from the recorder, and the workload adds its own.
- The **history** is what people and agents did with tt-pilot, and what they saw.

```text
tt-pilot run / compare
   |
   v
Flight.create          the next number, and a folder
   |
card.turn              waits in line, holds the card, and writes down the end
   |
   +-- Collector       a thread that copies records from shared memory into the folder
   +-- card.command    a new process
   +-- warm.run        Python, in the worker that keeps the mesh open
   |
   v
database.open_flights  one flight, several or all of them as SQL tables
   |
   +-- cli.py          prints the rows
   +-- server.py       gives the same rows to the browser
   +-- perfetto.py     draws every table that has a time
```

| Module | What it does |
| --- | --- |
| [flight.py](../src/tt_pilot/flight.py) | the folder, `flight.json`, numbers and states |
| [card.py](../src/tt_pilot/card.py) | the queue, the turn, and how a command starts and stops |
| [warm.py](../src/tt_pilot/warm.py), [worker.py](../src/tt_pilot/worker.py) | our side and the worker's side of the warm worker |
| [collect.py](../src/tt_pilot/collect.py) | copies the streams of the flight recorder |
| [database.py](../src/tt_pilot/database.py), [sql](../src/tt_pilot/sql) | tables, and the meaning of their columns |
| [history.py](../src/tt_pilot/history.py) | writes and reads the history |
| [compare.py](../src/tt_pilot/compare.py) | edits of a source tree, the order of runs, and the difference between flights |
| [perfetto.py](../src/tt_pilot/perfetto.py), [hang.py](../src/tt_pilot/hang.py) | the trace, and the report of a hang |
| [cli.py](../src/tt_pilot/cli.py), [server.py](../src/tt_pilot/server.py), [web](../web) | the two interfaces |

## Flight files

| Path | Contents |
| --- | --- |
| `flight.json` | command, checkout, environment, times, exit code, note |
| `source.diff` | how tracked files differed from the commit |
| `output.log` | what the command printed |
| `tables/` | measurements of the command, one SQL table per file name |
| `history.jsonl` | questions and commands about this flight, with their answers |
| `records/`, `replays/` | ops on cores, and executions of traces on chips |
| `events/`, `captures/` | host events, with those during a trace capture kept apart |
| `clocks/`, `telemetry/`, `readings/` | clock samples, counters of the reader, and words from registers |
| `definitions/` | strings, ops, chips and registers that the other files name by ID |
| `hang/` | the report of a hang, and the raw output of tt-triage |
| `cache-*`, `trace-*` | built from the rest. You can delete them at any time |

A command about no flight or about several is in `history.jsonl` of the state folder, `~/.local/state/tt-pilot`. The table `history` reads both. tt-pilot deletes none of these files. Only `--disk-mb` discards records of a flight, and `coverage` counts them. What the warm worker records between two flights belongs to neither, so nobody keeps it. If a copy fails, such as on a full disk, the rest stays in shared memory until a question about the flight can copy it.

## From files to tables

| Tables | Defined by |
| --- | --- |
| `flights`, `history` | `flight.json` and `history.jsonl` |
| recording, such as `ops`, `replays` and `trace_ops` | [flight.sql](../src/tt_pilot/sql/flight.sql), saved as a cache in the folder of the flight |
| serving, such as `requests` | [sql/serving](../src/tt_pilot/sql/serving), one SELECT per table |
| workload | `tables/NAME.parquet`, `.jsonl`, `.csv` or `.sql` |

The serving tables use the same way in as a `tables/NAME.sql` of a workload. They know the events of vLLM, and no other module does. The name of the cache covers the SQL and the flight, so new SQL builds a new cache from the raw records.

`perfetto.py` draws the recording and every workload or serving table with a column `start_ns`. A new project therefore needs no change here to appear in SQL, in the browser and in Perfetto.

## Python environments

tt-pilot has its own environment, and the workload has another one with TTNN. Only `worker.py` and what it runs may import TTNN or PyTorch. The worker runs in the Python of the workload, the first `python` on `PATH`. Keep tt-pilot dependencies such as DuckDB out of worker imports. `hang.py` uses only the standard library. It finds the tt-triage of the program that has the card through the memory map of that program, and runs tt-triage with the packages in its own requirements file.

## Card ownership

[card.turn](../src/tt_pilot/card.py) gives the lowest live ticket the card lock. The queue and warm worker belong to the account and boot. Changing `HOME` cannot bypass them. `TT_PILOT_FLIGHT` names the flight that a process belongs to, and `TT_PILOT_TURN` the flight that has the card, so an inner flight shares the turn of the outer one. A detached flight runs in a temporary systemd user service.

The queue is the only scheduler. The worker takes one command at a time from the flight that has the turn, and ends on SIGTERM.

A dead waiter loses its ticket. A child inherits the card lock so killing its parent cannot give the card to another job. On normal exit tt-pilot unlocks explicitly in case a daemon inherited the descriptor. A killed supervisor leaves a lost flight. Releasing the lock does not recover a hung chip.

If the supervisor dies, [opening the flight](../src/tt_pilot/database.py) tries to recover records left in the command's shared memory. The warm worker shares its stream across flights, so this recovery path cannot restore its uncollected records.

## Warm worker reuse

The worker runs one Python command at a time. Each command gets its own arguments, environment and working directory, and imports the modules of the project again.

| Resource | When the worker can reuse it |
| --- | --- |
| Python packages | The workload's Python, the environment and the files of tt-pilot match. If a class survives cleanup and its source changes, the worker restarts. |
| Mesh | The next call to `open_mesh_device` requests the same configuration. |
| Weights | The same file loads onto the open mesh with default options. The worker checks cached weights after each command. |
| Compiled kernels | The source and local headers have the same contents, even in another copy of the project. |

`warm.run` adds the recorder variables to each command after it chose the worker, because TT-Metal reads them from the environment of the command when it opens the mesh.

The worker intercepts TTNN calls, including private bindings. When updating TTNN, check that the workload still goes through those calls. A script that opens a device another way may need `run --cold SCRIPT`.

Programs and traces contain addresses that depend on earlier allocations. The worker releases them between commands and checks for unexpected allocations. If cleanup fails, the next command gets a new process. A command that changes cached weights fails because its results could affect later runs.

## Comparing flights

The runs of a [comparison](usage.md#compare-edits) alternate variant order between rounds to limit drift. Keep all benchmark steps for timing. Check failures and output separately. A failed variant stops running.

[compare.sql](../src/tt_pilot/sql/compare.sql) puts flights side by side, also those that had nothing to do with each other. It takes the busiest trace of the first chip, and the mean of each op in it. An op without a row counts as zero only when `coverage` shows that the flight lost nothing. Otherwise the change is NULL. Busy replays lose more records, so durations come from all timed replays. See [why we report spread](decisions.md#compare-edits-against-repeated-baseline-runs).

## From raw records to measurements

Collect raw rows and loss counts. Derive measurements in SQL so a corrected analysis works on old recordings. Use TT-Metal's `stream.hpp` and `hostdev/flight_recorder.h` as the stream specification.

When the reader skips overwritten records, start a new segment for that chip. The gap and attributed time of the first op after a loss are NULL because missing work can look like idle time.

### Host and device clocks

Replay counters connect host submissions to device execution. TTNN runtime IDs connect operations to their kernels and tensors. Matching by ID lets us check the result against time independently.

The reader samples each chip clock between two host clock reads. The analysis interpolates between samples on the host's monotonic clock and reports an error bound. On an N300, reading the second chip through Ethernet adds uncertainty. Use the chip's own clock for durations on that chip.

### Register sampling intervals

Keep raw words, addresses and host times around each read. [Traffic](decisions.md#read-registers-from-the-host) belongs to an interval. If a counter can wrap between two reads, the bytes in `flows` are NULL. A partial sum understates traffic.

## Join keys across processes and chips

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

Follow the [naming rules](decisions.md#name-a-table-after-its-rows) so that equal names are the joins.

## Stream boundaries and data loss

TT-Metal writes one stream per kind of data and process under `/dev/shm`. The collector turns each finished file into one [Parquet file](decisions.md#write-live-recordings-in-parquet-parts) with the same columns and the process ID. With an explicit disk limit it removes the oldest core records first, then host events, and counts them in `flight.json`.

The warm worker writes on into the same files while flights come and go. A flight therefore begins at the number of the next row of each stream. An `empty-*` file names the columns and that number, so SQL can tell a lost row from one of an earlier flight.

When a chip stops answering, keep reading the others and save the hang report before a reset destroys the evidence.
