# Decisions

Unless linked separately, measurements come from Gemma 4 and Inkling 2 Mini on a Wormhole N300. Repeat the control on your workload before using a number as a noise estimate.

## Run benchmarks in the workload's Python

Pinning tt-pilot in each project required lockfile updates across projects that shared one worker and flight store. A separate installation lets each workload keep its own TTNN build. The tradeoff is that projects share a tool version. Host tests alone cannot check the worker's private TTNN bindings.

Keeping the mesh and weights saved 40% of task time in our trials. A worker must restart if it cannot isolate the next run. Servers start too rarely to justify the same hooks, which broke across vLLM changes. They run as other commands.

## Queue commands without a service

Agents checked `fuser` in 59 of 257 sessions over three weeks, and four sessions wrote their own wait loops. Those loops have no order. Shuai evaluations also ran as one script of many short commands, so others waited for the whole script.

We replayed five steps of such a script at 1/20 of their length, with nine short jobs submitted at random times. With one turn per step, a short job took 9.3 s from submission to result on average. With one turn for the script, it took 20.4 s. The script itself took 30.3 s instead of 29.5 s.

[tt-device-mcp](https://github.com/tenstorrent/tt-device-mcp) also queues jobs and recovers the card. By default it ends a job after 300 s without output or disk access, and checks the card between jobs. Our training can stay quiet for longer, and some evaluations take 14 s. It also has no warm worker. Reconsider it for a machine with several users or cards.

`run` once had a `--fresh` option. `run python bench.py` says the same and also covers binaries and servers, so there is no separate command for a queue. `reset` is a command, because `tt-smi -r` looks for the chips too early and reported a failure after resets that worked.

## Measure a change against unchanged code

Read rates alone failed to predict which variant would win. A recording cannot show how many reads the new schedule will queue at a bank. We also tried saving every op's output. In blind tests, reverting a suspect line and rerunning the comparison found the change just as fast.

Keep every sample. If five of 100 steps each take an extra 50 ms, trimming the slowest five hides a 2.5 ms increase in the mean. Keep output checks separate too. A missing output once looked like a match, and matching token IDs can hide changes in logits.

### Label a heuristic and keep the numbers beside it

Keep a heuristic off until requested or show its label beside the measurements. Let the reader change thresholds and see which applied. A label must never replace a measurement.

### Leave the verdict to the reader

`compare` once chose how often to repeat a variant from an assumed noise, trimmed steps on request, and printed `margin_ms` and `faster_than_noise`. We removed all of it. An old margin assumed the same variation for every workload: with unchanged Gemma 4 code, `ff_compute` moved by 0.9 us against a margin of 12.9 us. In simulations with 1% spread between runs, the last rule still gave a wrong verdict in 8% of the cases, because it looked after every round. Now the result has the change beside the fastest and the slowest run of the base, and `--rounds` says how often to run.

## Compare server runs by their spread

An option that paired two recordings replay by replay did the work of `compare` by hand, so we removed it. Comparing two flights stays for servers, where no two runs take the same steps. It had a t test and a column that called a change real. Two starts of the same server often differ by more than that test allowed, so it now lists differences and the spread of each side.

## Keep collector threads off the benchmark core

`compare` once called a change of 0.095 ms in Gemma 4 `slower` by 0.457 ms after one run. The recorder's threads and the collector had woken up on the core that runs the steps, and each time they took 1 to 3 ms from a step. Of 121 runs, 18 had such stretches. With the threads kept apart, none of 121 had one, and the same change measured 0.095 +/- 0.002 ms.

The median of the steps was never fooled, but it hides a real loss of 3 ms in every tenth step. So `changes` has both `change_ms` and `median_change_ms`.

## Record commands when TTNN supports it

When recording required a separate command, we often missed the run that first showed a problem. The worker requests recording when TTNN supports it. Both sides of a comparison pay the cost. We measured 0.1% longer steps on Gemma 4 and a 0.6% increase in the median on Inkling 2 Mini. A few steps per hundred on Inkling took up to 8 ms longer.

A server with Inkling 2 Mini takes 2.5% longer, and two thirds of that go away when nobody reads chip 1. We tried reads of 1 KiB and 4 KiB instead of one large read per core. They took as long or longer, and at 1 KiB half of the records were lost. Pauses between reads of 4 KiB brought the cost down to 1.7%, which is not worth a second setting to tune.

## Replace Tracy instead of wrapping it

The first version of the analysis launched TT-Metal's Tracy build and checked its output. On a server run the device profiler took 12.5 GB of host memory, wrote 5 GB, needed 80 s to stop and still lost markers. A zone marker costs 8 to 16 bytes, one op writes ten or more per core, and the host must stop the queue to read them. No wrapper can change that.

We wrote a recorder for one purpose. One record per op and core holds the sums that we used to compute from many markers. We gave up the Tracy viewer, tt-perf-report, ttnn-visualizer and NoC congestion estimates. Zones inside kernels came back as [marks](#instrument-waits-on-request). Use TT-Metal's marker profiler when you need a list of every zone in order, or zones in hundreds of places. Only one of the two can run in a process.

## Keep collection and analysis apart

The first recorder folded cores into ops while it collected, and rewrote the run when it finished. A mistake in that code would have damaged evidence that cannot be measured again. It also decided what later questions could ask.

Now the recorder and the collector copy records and count what they leave out. SQL derives measurements from the saved rows without changing them. We changed the rule of `limited_by` several times while testing it, and old runs showed the new verdict each time.

Combining core records into ops in views repeated the joins on every query and cost 0.4 to 1.3 s each time. Caching the tables in DuckDB saves that work. The first question to 51.6 million records takes 2.1 s instead of 4.8 s, and the next ones 0.12 to 0.23 s.

## Capture continuous intervals

Choosing whole Inkling 2 Mini steps lost 66% of the chosen steps on chip 1 and favored smaller ones. Random 50 ms windows gave fair averages but missed most complete prefill delays of 100 to 800 ms. Looking back for slow steps caught 42 of 46 at the cost of special cases in every average.

In five minutes of Gemma 4 we captured all 218 million records and all 131 late tokens. Keep the newest continuous interval when disk space runs out. Deleting alternate files broke both request histories and comparisons. Reconsider sampling if a workload needs hours of op history or consistently outruns the link.

## Read registers from the host

An earlier recorder ran a program on an idle Ethernet core that read counters every few microseconds. It made an Inkling 2 Mini step 0.8 ms slower and changed which variant won, so we removed it.

The host reader can sample registers between reads of the core records. We compared two variants of a Gemma 4 decode step on an N300, three rounds each, with the steps chained on the device:

| Reads                        | Base step  | Slower variant |
| ---------------------------- | ---------- | -------------- |
| None                         | 13.4451 ms | 13.7314 ms     |
| All three groups, 100 ms     | 13.4490 ms | 13.7310 ms     |
| DRAM and Ethernet only, 5 ms | 13.8029 ms | 14.0839 ms     |

At 100 ms the cost is within the spread between runs. At 5 ms a step takes 2.7% longer and the slowest steps grow more, so do not compare variants that way.

The price is that no reading belongs to an op. We fitted 100 ms intervals to the ops inside them on a recording whose rates per op we knew. The fit gave 163 GB/s for an op that ran at 191 GB/s, and more intervals did not help. Use `noc_read` in `ops` for the bytes of one op. `traffic` reports whole phases only.

## Trust the cycle counter for the clock

Clock rates come from the chip's cycle counter against the host clock, not from the firmware. On our N300 the reference clock runs at 27.000 MHz. When the firmware says 500 and 1000 MHz, the counter shows 486.0 and 985.5 MHz. Both are multiples of 13.5 MHz, one step below the nearest setting. Under load the clock changes faster than the firmware reports it, so one firmware reading does not give the clock of the ops around it.

To find why the clock falls, we ran one matmul at different loads for 6 s each. These are seven of the nine runs:

| Load                   | Chip 0 power | Clock   | Temperature, peak |
| ---------------------- | ------------ | ------- | ----------------- |
| 2 rows of cores, HiFi2 | 71.9 W       | 985 MHz | 43.6 °C           |
| 3 rows, HiFi2          | 84.9 W       | 932 MHz | 53.6 °C           |
| 4 rows, HiFi2          | 85.0 W       | 862 MHz | 48.1 °C           |
| 8 rows, LoFi           | 84.9 W       | 830 MHz | 48.3 °C           |
| 8 rows, HiFi2, early   | 84.8 W       | 597 MHz | 41.8 °C           |
| 8 rows, HiFi2, late    | 85.3 W       | 561 MHz | 56.6 °C           |
| 8 rows, HiFi4          | 84.9 W       | 538 MHz | 52.9 °C           |

The clock falls as soon as the power reaches its limit of 85 W, and power then stays there. Current stayed below 120 of 160 A and temperature below 57 of 75 °C. So power sets the clock here.

A falling clock also makes host times less exact. `clock_error_ns` once assumed that the median clock was full speed. We left out every second clock sample and predicted it from its neighbours. On a throttled chip up to 59% of the predictions missed by more than `clock_error_ns`. Now the bound uses the fastest clock over ten samples, and none of 52,000 predictions missed. The bound is loose. With samples 11 ms apart in a MOSS run, it was 2.3 ms where 99% of the errors were below 0.45 ms.

## Start timing when dispatch releases the op

A core loads its next op while the op before it still runs on other cores. The first versions started the record at that moment, so ops seemed to overlap and the gap between them read as zero. An investigation of Gemma 4 showed it: the gaps of a step are 195 us, not 66.

Only the kernel sees when the dispatcher lets it run. Level 1 therefore adds one store to each BRISC kernel and no longer leaves the binaries untouched. `limited_by`, `uneven_us` and `cores` changed with it, so compare recordings only with others of the same recorder.

## Instrument waits on request

The fused feed-forward program took 56% of a Gemma 4 decode step with four users. A single duration cannot separate math, exchange and normalization. Level 2 keeps sums and milestones for [kernel marks](usage.md#look-inside-a-kernel). Only an ordered trace can show the sequence.

Level 2 times how long the two data movement kernels of each op wait for buffers and semaphores. The waits explain an op, but the code that takes them makes kernels larger. Kernels run from a ring in L1. When a program outgrows half of it, the dispatcher can no longer send it while the one before runs. The first version made decode 25% slower that way, and a draft of the current one made it 22% slower.

Both levels now do their work in the firmware of one processor, after the core has reported an op as done. Level 1 adds one store to the BRISC kernel. Level 2 adds a few instructions to the two data movement kernels and none to the compute kernels. We dropped the times of single RISCs and of NoC waits, because the rest of a kernel's time gives the second. A decode step of Gemma 4 now costs 0.13% more at level 1 and 0.5% at level 2. Level 1 stays the default, because a model with larger kernels can still cross the limit of the ring.

`trace.launch` records how many bytes each op makes the dispatcher send, so `trace_ops() ORDER BY idle_before_us DESC` shows this problem for any model.

## Save device state before reset

Resetting a hung card destroys the state needed for diagnosis. In a simulated loss of a remote chip, the reader itself ended the process before anyone could inspect it. Stop the affected reader alone. Give tt-triage a chance to read the responding chips. Forward interrupts and keep collecting until the workload exits because killing a script once left the next program stuck.

## Keep live recordings in parts

During capture the collector writes while another process can query finished data. We also need to discard the oldest core records at the disk limit and recover finished files if collection stops.

A single [Parquet file](https://parquet.apache.org/docs/file-format/) has one schema and a footer that locates its data. Mixing clocks, core counters and host events would require a combined schema. Separate files let the collector finish each part independently and delete it later without rewriting the rest.

A single DuckDB file can hold a table for each kind of data. With [DuckDB's embedded connection model](https://www.duckdb.org/docs/current/connect/concurrency), the writer would also have to serve live queries or close the file before another process could open it. Today an independent reader can query finished Parquet files while the collector writes the next one.

For a finished run, a single DuckDB file would be easier to share. But a Gemma 4 recording took 304 MB as DuckDB tables and 107 MB as Parquet, and writing it file by file took 6.0 s of CPU time instead of 1.4 s. Reconsider an export if recordings often move between machines.

## Leave out what the other columns say

A core adds a sequence number and a checksum to each record. tt-metal checks both when it reads the record, and then both follow from the other columns, as does the short replay number. The checksum looks random, so it hardly compresses. tt-metal no longer writes these three columns. Older recordings still have them, and the same SQL reads both.

On an N300, the files of op records became 20% smaller with Gemma 4 and 19% with Inkling 2 Mini. The collector used 3 to 5% less CPU time on Gemma 4. Step times and outputs stayed the same. In 50 million older records, all three columns matched the values computed from the rest.

We also sorted each file by op, because the cores of one op write similar records. That saved another 12%, but the collector needed 45% more CPU time while the workload ran.

Compressing on the card would shorten the reads of chip 1. From saved records we estimate 21 to 27 bytes per record instead of 32. The reader lost nothing with either model, so this did not justify more work on each core after every op. Reconsider it for a workload whose `coverage` shows lost records.

## Query with DuckDB

We combined core records into ops in DuckDB and Polars on a server recording with 51.6 million records. Both gave the same rows in about 2.5 seconds with 2.0 to 2.6 GB of memory, as long as Polars used its streaming engine. Speed and memory did not decide.

DuckDB lets readers query the same SQL views that the tool uses. Polars SQL accepted 8 of our 15 views as they are, so the other views would need a second language next to the SQL.

We gave up predictable plans. DuckDB once guessed that a join had no rows, compared every pair, and needed four minutes. [The connection settings](../src/tt_pilot/database.py) disable nested loops for ASOF joins. The recording is plain Parquet, so any engine can read it today and the choice can change without new captures.

## Check waits before naming a bottleneck

The first rule called a `gelu` limited by unpacking, because the unpacker was busy for 98% of the time. The unpacker counts as busy while it waits for the math engine to free registers. The rule now trusts the FPU and SFPU counters first. Check any change to the rule against ops with a known limit.

## Answer questions in SQL

Five older commands took 850 lines of Python over the same tables. Asking for another column still required SQL. Use a filter or a group first, then a view or macro if the question needs one. A review of about 1,170 commands found eight views whose answers readers could get with a filter or group. Keep helpers out of `help`.

The browser and the command line now call the same function with the same SQL. The browser takes a single SELECT that can read only flights, because other pages can send requests to a local port.

## Name a table after its rows

We gave a small model only the names in the schema and asked what one row was. It took `steps` for the steps of the serving engine, but the rows were replays of a trace. It took `ops.program` for the key of `programs`, but it was the ID of a call.

- Use the plural for the table and the singular for its row number, as in `replays.replay`, `calls.call`, `programs.program`.
- A word has one meaning. A step is always a step of the engine or of a benchmark, never a replay.
- Prefer the word of TT-Metal or vLLM, unless the two disagree. Then use the more exact one, such as `engine_step`.
- A column means the same in every view. If it cannot, it needs another name.
- Rename everywhere at once and leave no alias. The cache builds itself again, so no recording needs a migration.

`limits` and `coverage` also said little without their question. We kept them, because no other name did better and `query` prints the question beside each name.

## Show the timeline in Perfetto

One Uvicorn process serves the local pages. Starlette runs synchronous handlers in its thread pool so DuckDB queries and trace exports leave the event loop free. Keep one process because the export lock lives in Python and one export can use 5 GB.

SQL builds the trace, and a [local page](perfetto.md) opens it in a frame. Direct file links failed behind a forwarded port. The page passes the trace to Perfetto and starts queries over the visible data.

JSON traces added process numbers to every chip name. [Perfetto's format](../src/tt_pilot/sql/protobuf.sql) preserves names, units and track order, but leaves the process minimap empty. Each million core slices took about 1 GB in the browser, so long recordings open as an overview.

## Let the flight collect its own records

One collector process used to follow the warm worker for its whole life, and handed the files over whenever a flight ended. That took about 0.7 s per command, a protocol between three processes, and a folder for records that belonged to nobody. Now each flight has a collector thread that starts at the next row of each stream. If the tt-pilot of a flight is killed, the command goes on and its records wait in shared memory. The next question to the flight collects them. A flight on the warm card loses them, because the worker goes on with other flights.

Counters can span flights, so SQL subtracts the first value.

## Keep the investigation in the flight

A wrapped DuckDB connection used to save every statement, parameter and result of every process in one SQLite file, which grew without a limit and outlived the flights. The rows of a past answer only make sense beside the flight that they describe. So a flight keeps the questions that somebody typed, with the first 100 rows of each answer.

## Take tables from any project

Projects measure what we cannot know, such as the loss or the games of a round. A schema for them would need a change here for each project. A file in `tables/` becomes a table under its own name, DuckDB reads its columns, and equal column names relate it to ours. Nothing is copied or converted, so the original values and types stay.

## Write the browser without a build step

The Svelte app had 1,900 lines of source, a bundle in the repository, and tools of its own for types, styles and layout. The page now has one script that the browser loads as it is. [Tabulator](https://tabulator.info) draws every table and [Plotly](https://plotly.com/javascript/) every chart. Our own versions of both needed more code, and could not zoom, resize a column or save a picture. The two libraries add 1.7 MB to the package.

## Open a flight with its answer

The browser first opened with an SQL box and the names of thirty tables. That showed how tt-pilot stores a flight, and a reader could not find the result in it. A second version explained every number in a sentence, and the sentences hid the numbers. A third one had only tables and plots with the names of the SQL, and nobody saw where to look. Now the first page is a dashboard: a few large numbers, what each variant changed, where the time goes and what could be saved. It does not repeat the timeline, because Perfetto does that well. The summary comes from [one function](../src/tt_pilot/database.py), which `show` prints too, and its first numbers are the view [`facts`](../src/tt_pilot/sql/summary.sql).
