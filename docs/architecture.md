# tt-pilot architecture

A [Flight](../src/tt_pilot/flight.py) owns a command and its evidence. A comparison groups multiple trials in one flight. The CLI and browser read the same tables through [database.py](../src/tt_pilot/database.py).

## Flight files

| Path | Contents |
| --- | --- |
| `flight.json` | command, checkout, environment, times, exit code, note, result |
| `output.log` | what the command printed, unless it had a terminal |
| `tables/` | measurements of the command: one SQL table per file name |
| `queries.jsonl` | the questions about the flight, who asked, and the returned rows or error |
| `trials/N.log` | the output of one trial of a comparison |
| `records/`, `replays/` | ops on cores, and executions of traces on chips |
| `events/`, `captures/` | host events, with those during a trace capture kept apart |
| `clocks/`, `telemetry/`, `readings/` | clock samples, counters of the reader, and words from registers |
| `definitions/` | strings, ops, chips and registers that the other files name by ID |
| `hang/` | the report of a hang, and the raw output of tt-triage |
| `cache-*`, `trace-*` | built from the rest. You can delete them at any time |

Comparisons add `variants.jsonl`, `trials.jsonl` and `report/N.jsonl` under `tables/`. The [workload](usage.md#add-your-own-measurements) supplies its own join keys.

## Python environments

tt-pilot has its own environment, and the workload has another one with TTNN. Only `worker.py` and what it runs may import TTNN or PyTorch. The worker runs in the Python of the workload, the first `python` on `PATH`. Keep tt-pilot dependencies such as DuckDB out of worker imports. `hang.py` uses only the standard library. It finds the tt-triage of the program that has the card through the memory map of that program, and runs tt-triage with the packages in its own requirements file.

## Card ownership

[card.turn](../src/tt_pilot/card.py) gives the lowest live ticket the card lock. The queue and warm worker belong to the account and boot. Changing `HOME` cannot bypass them. Nested flights inherit the turn through `TT_PILOT_FLIGHT`. A detached flight runs in a temporary systemd user service.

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

The worker intercepts TTNN calls, including private bindings. When updating TTNN, check that the workload still goes through those calls. A script that opens a device another way may need `run python SCRIPT`.

Programs and traces contain addresses that depend on earlier allocations. The worker releases them between commands and checks for unexpected allocations. If cleanup fails, the next command gets a new process. A command that changes cached weights fails because its results could affect later runs.

## Comparing trials and matching replays

[Trials](usage.md#compare-edits) alternate variant order between rounds to limit drift. Keep all benchmark steps for timing. Check failures and output separately. A failed variant stops running.

Match complete replays by phase, trace and position across runs. Check coverage against the expected trials because a missing run can disappear from a join. Busy replays lose more records, so use all timed replays for durations. See [why we report spread](decisions.md#compare-edits-against-repeated-baseline-runs).

## From raw records to measurements

Collect raw rows and loss counts. Derive measurements in SQL so a corrected analysis works on old recordings. Use TT-Metal's `stream.hpp` and `hostdev/flight_recorder.h` as the stream specification.

When the reader skips overwritten records, start a new segment for that chip. The gap and attributed time of the first op after a loss are NULL because missing work can look like idle time.

### Host and device clocks

Replay counters connect host submissions to device execution. TTNN runtime IDs connect operations to their kernels and tensors. Matching by ID lets us check the result against time independently.

The reader samples each chip clock between two host clock reads. The analysis interpolates between samples on the host's monotonic clock and reports an error bound. On an N300, reading the second chip through Ethernet adds uncertainty. Use the chip's own clock for durations on that chip.

### Register sampling intervals

Keep raw words, addresses and host times around each read. [Traffic](decisions.md#read-registers-from-the-host) belongs to an interval. If any counter can [wrap](../src/tt_pilot/sql/registers.sql), withhold the affected total, rates and comparisons. A partial sum understates traffic.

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

Follow the [naming rules](decisions.md#name-a-table-after-its-rows) so the browser can find related rows.

## Stream boundaries and data loss

TT-Metal writes one stream per kind of data and process under `/dev/shm`. The collector turns each finished file into one [Parquet file](decisions.md#write-live-recordings-in-parquet-parts) with the same columns and the process ID. With an explicit disk limit it removes the oldest core records first, then host events, and counts them in `flight.json`.

The warm worker writes on into the same files while flights come and go. A flight therefore begins at the number of the next row of each stream. An `empty-*` file names the columns and that number, so SQL can tell a lost row from one of an earlier flight.

When a chip stops answering, keep reading the others and save the hang report before a reset destroys the evidence.
