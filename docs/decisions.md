# Decisions

Numbers without a link come from recordings of Gemma 4 and Inkling 2 Mini on an N300 while the recorder was built.

## Let the workload supply TTNN and PyTorch

Keep `ttnn` and `torch` out of tt-pilot's package dependencies. The application chooses a TTNN wheel that matches its native TT-Metal libraries and pins the versions in its own environment. Installing tt-pilot should leave that choice intact.

The warm worker imports both packages from the application's environment. Comparing benchmark times and outputs works without the flight recorder. Collecting device program times requires a TTNN build with the recorder. Reading an existing recording requires neither TTNN nor a card.

This lets us use uv to develop tt-pilot and test the worker in a workload's Pixi environment. It also means that a passing host test suite cannot establish compatibility with a new TTNN wheel.

## Install once for all projects

tt-pilot used to be a dependency of each project, because the worker ran with the Python of the command line. Each project pinned its own version, although all of them share the flights and the worker, and each new version needed a lockfile change in every project.

The command line now starts the worker with the workload's Python, so one installation serves every project. The price is that a project cannot pin a version.

A project shares only data with tt-pilot: the report file, the names of host events and the files of a recording. We removed the functions that a workload could import. An import would make tt-pilot a dependency again, and no project used them.

## Leave performance decisions to the reader

Omit performance labels from both the terminal and JSON output of `compare`. Show timings, run counts and differences in the terminal. Report failures, missing measurements and whether the reported outputs match. People and agents decide whether a change helps their workload.

Keep the original benchmark reports for each run, including warm-up, in execution order with the edits and run status. Scripts must be able to recover every reported step time and output without rounding or trimming. Keep these reports separate from the device recording, which can lose data.

Let the caller specify any timing thresholds and sampling rules. Show which settings applied, including defaults, and why measurement stopped. A summary must point to the full measurements. Keep the original samples even if an analysis excludes some of them. A timeout or a failed run can still interrupt a comparison.

The same data can support different decisions. If five of 100 steps each take an extra 50 ms, the mean rises by 2.5 ms. Trimming the slowest five can hide the entire cost. A reader tuning throughput and a reader investigating stalls both need the original timings.

### Label a heuristic and keep the numbers beside it

A heuristic must follow these rules:

- It is off until the caller asks for it, or its result is a label in a column beside the measured numbers.
- The caller can change its thresholds, and the output shows which ones applied.
- It never removes or replaces a measured value.

`compare` used to print a margin with every change. The margin assumed that two runs differ by 0.1%, and the table did not say so. In a comparison of Gemma 4 with an unchanged copy, `ff_compute` moved by 0.9 us and its margin was 12.9 us. The table now shows the fastest and the slowest run of each side. The margin appears only with `--least`, which needs it to decide about another run, and `--noise-percent` sets the assumption.

`limited_by` is a label. `limits()` shows the shares behind it and takes other thresholds. The `grade` in `health` is a label beside `value`.

`compare` also printed verdicts once. A reader could not tell a verdict from a measurement, so we removed them. Trimming needs an explicit request, because the slowest steps can be the regression.

## Validate reports at the boundary

Keep the format of a report small enough to write by hand, because a benchmark cannot import tt-pilot. Check the structure when tt-pilot reads a report. Prefer Pydantic when a complex structure needs validation or several readers and writers repeat the same conversion logic. Keep simple internal messages in their existing form. The timeout script runs inside tt-triage and must use only the standard library.

## One tool instead of three

Until December 2026 runs, recordings and the search for wrong ops had a tool each. An agent had to learn each one, and the useful question fell between them: which program made this variant slower? Step time alone can hide the answer. Reading further ahead once cost a Gemma 4 program 13 us per layer, while the step moved by about 2%.

One command runs the variants and compares step times. When the flight recorder is available, it also names the programs that changed. The worker runs the benchmark, the collector copies records and SQL interprets them.

We also tried a tool that recorded every op's output to find the one that went wrong. In blinded tests, agents found the change as fast by reverting a suspect line and running `compare`, so we dropped the tool.

## Keep the card open

Agents spent most of a task waiting for imports, weights and kernels. With a warm worker and one command for many variants, they finished tasks in 40% less time and tried 3.5 times as many ideas per minute. The price is a process that must detect every leftover of the last command. When it cannot, it starts again.

## Record commands when TTNN supports it

When recording required a separate command, we often missed the run that first showed a problem. The worker now requests level 1 by default when TTNN supports it. Both sides of a comparison pay the cost. We measured 0.1% longer steps on Gemma 4 and a 0.6% increase in the median on Inkling 2 Mini. A few steps per hundred on Inkling took up to 8 ms longer.

A server with Inkling 2 Mini takes 2.5% longer, and two thirds of that go away when nobody reads chip 1. We tried reads of 1 KiB and 4 KiB instead of one large read per core. They took as long or longer, and at 1 KiB half of the records were lost. Pauses between reads of 4 KiB brought the cost down to 1.7%, which is not worth a second setting to tune.

The price is disk: about 5 MB/s with Gemma 4. A recording keeps its newest 2 GB, and a flight that nobody opens goes after three days.

## Compare recordings of servers without a rule

An option that paired two recordings replay by replay did the work of `compare` by hand, so we removed it. `diff` stays for servers, where no two runs take the same steps. It had a t test and a column that called a change real. Two starts of the same server often differ by more than that test allowed, so it now lists differences and the spread of each side.

## How host noise affects adaptive stopping

The margin decides whether a variant runs again. It once used the factor 2.6 for every spread. That is right for a spread that we know and too small for one that three runs estimate. We simulated equal code with a limit of 0.3%:

| Spread between runs | Wrong before | Wrong now | Rounds before | Rounds now |
| ------------------- | ------------ | --------- | ------------- | ---------- |
| 0.06%               | 0%           | 0%        | 2.1           | 2.1        |
| 0.1%                | 0%           | 0%        | 2.8           | 2.8        |
| 1%                  | 20%          | 8%        | 3.4           | 3.8        |

The warm worker usually stays below 0.1%. From twice the usual variance on, the factor now comes from Student's t. We also tried to refuse every verdict when the runs of the base differ by more than `--least`. That rule called a clear loss of 2% `unclear` in half of the cases at a spread of 0.3%.

At 1% spread the revised rule still gave a wrong verdict in 8% of the simulations. Checking the result after each round gave the rule up to four chances to mistake noise for a change.

## Say when nobody checked the output

A benchmark that reported no output once got the same empty note as one whose output matched. The output column now distinguishes missing results from a match. If the benchmark reports only token IDs, a match tells us nothing about differences in the logits.

A training step reports losses, and a change of rounding moves them slightly. With an exact match only, every such change was `different`, whether a loss moved by 0.01% or by half. So `--tolerance` adds `close`, and the table shows the error. The default stays exact, because a refactor should change nothing.

## Replace Tracy instead of wrapping it

The first version of the analysis launched TT-Metal's Tracy build and checked its output. On a server run the device profiler took 12.5 GB of host memory, wrote 5 GB, needed 80 s to stop and still lost markers. A zone marker costs 8 to 16 bytes, one op writes ten or more per core, and the host must stop the queue to read them. No wrapper can change that.

We wrote a recorder for one purpose. One record per op and core holds the sums that we used to compute from many markers. We gave up the Tracy viewer, tt-perf-report, ttnn-visualizer and NoC congestion estimates. Zones inside kernels came back as [marks](#let-kernel-authors-place-marks). Use TT-Metal's marker profiler when you need a list of every zone in order, or zones in hundreds of places. Only one of the two can run in a process.

## Keep collection and analysis apart

The first recorder folded cores into ops while it collected, and rewrote the run when it finished. A mistake in that code would have damaged evidence that cannot be measured again. It also decided what later questions could ask.

Now the recorder and the collector copy records and count what they leave out. SQL derives measurements from the saved rows without changing them. We changed the rule of `limited_by` several times while testing it, and old runs showed the new verdict each time.

The price is a fold on the first question. An earlier version folded in views, so each command paid for its joins again and needed 0.4 to 1.3 s. The fold now writes tables into a DuckDB file beside the recording. The first question to 51.6 million records takes 2.1 s instead of 4.8 s, and the next ones 0.12 to 0.23 s.

## Read everything

We tried three ways to read less. An earlier version chose whole steps. With the 14 to 27 MB steps of Inkling 2 Mini, chip 1 lost 66% of its chosen steps, and what arrived favored small ones. The next version read random slots of 50 ms, which gave fair averages at any rate. But a prefill pass that delays a token by 100 to 800 ms is longer than a slot, so the question that mattered on a server had no answer: a quarter of the slots held 1% of the late tokens completely. A third mode looked back for slow steps. It caught 42 of 46, and needed a history, a byte budget and special cases in every average.

Reading everything costs the server as little. In a session of five minutes all 218 million records of Gemma 4 arrived, and all 131 late tokens had every op. The agents were busy 0.1% longer, which is within the noise. So there is one way to read now, and nobody picks a mode before knowing the question.

We gave up complete op records beyond the disk limit, and fair averages for a model that outruns its link. We found no decision that needed hours of ops. For a late token that comes once in hours, the step times and host events say when it happened, and the ops need a run that reproduces it. Bring sampling back only if a real question cannot be answered within minutes.

## Read registers from the host

An earlier recorder ran a program on an idle Ethernet core that read counters every few microseconds. It made an Inkling 2 Mini step 0.8 ms slower and changed which variant won, so we removed it.

Now the thread that already reads the records also reads registers, every 100 ms. We compared two variants of a Gemma 4 decode step on an N300, three rounds each, with the steps chained on the device:

| Reads                        | Base step  | Slower variant |
| ---------------------------- | ---------- | -------------- |
| None                         | 13.4451 ms | 13.7314 ms     |
| All three groups, 100 ms     | 13.4490 ms | 13.7310 ms     |
| DRAM and Ethernet only, 5 ms | 13.8029 ms | 14.0839 ms     |

At 100 ms the cost is within the spread between runs. At 5 ms a step takes 2.7% longer and the slowest steps grow more, so do not compare variants that way.

The price is that no reading belongs to an op. We fitted 100 ms intervals to the ops inside them on a recording whose rates per op we knew. The fit gave 163 GB/s for an op that ran at 191 GB/s, and more intervals did not help. Use `noc_read` in `ops` for the bytes of one op. `traffic` reports whole phases only.

We left out the counters of PCIe, NoC links and worker L1:

- **PCIe.** Host events already have the bytes and time of each queue read and write. During 200 decode steps of Gemma 4, all queue writes together took 2.4 ms of 5.6 s. In the MOSS image model they took 10 ms of 60 s.
- **Worker L1.** Core records have the NoC words of each core and op. Their DRAM reads agreed with the DRAM counters within 1.2%.
- **NoC links.** A link is busy for microseconds, so a reading every 100 ms would show an average that hides it. The earlier recorder had dense link samples, and no decision in our experiments used them.

Add one when a question needs it. A new group takes a function in `readings.cpp` and no change to the collector.

## Trust the cycle counter for the clock

Clock rates come from the chip's cycle counter against the host clock, not from the firmware. On our N300 the reference clock runs at 27.000 MHz. When the firmware says 500 and 1000 MHz, the counter shows 486.0 and 985.5 MHz. Both are multiples of 13.5 MHz, one step below the nearest setting. We suspect that the firmware rounds down twice, but we have not seen its source. Under load the clock changes faster than the firmware reports it, so one firmware reading does not give the clock of the ops around it.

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

## Time an op from its go

A core loads its next op while the op before it still runs on other cores. The first versions started the record at that moment, so ops seemed to overlap and the gap between them read as zero. An investigation of Gemma 4 showed it: the gaps of a step are 195 us, not 66.

Only the kernel sees when the dispatcher lets it run. Level 1 therefore adds one store to each BRISC kernel and no longer leaves the binaries untouched. `limited_by`, `uneven_us` and `cores` changed with it, so compare recordings only with others of the same recorder.

## Let kernel authors place marks

Fused programs do most of the work in a mature model. One kind of program, the fused feed-forward, owns 41% of a decode step of Gemma 4 with one user and 56% with four. It reads weights, multiplies, exchanges results with the other chip and normalizes them. One record per op cannot say which part is late. Earlier work on the same model needed temporary Tracy zones for that, and stopped at a question that nobody measured.

At level 2 a record has room for ten marks. A mark is a sum of times or the last moment that a kernel reached. That is enough for waits and milestones, it needs no buffer that can overflow, and it adds 0.02% to a step of Gemma 4. They had a level of their own at first, which saved nothing else. Ten numbers per core and op cannot hold a list of events, so a kernel that runs through a whole step gets sums and no order.

## Record waits only on request

Level 2 times how long the two data movement kernels of each op wait for buffers and semaphores. The waits explain an op, but the code that takes them makes kernels larger. Kernels run from a ring in L1. When a program outgrows half of it, the dispatcher can no longer send it while the one before runs. The first version made decode 25% slower that way, and a draft of the current one made it 22% slower.

Both levels now do their work in the firmware of one processor, after the core has reported an op as done. Level 1 adds one store to the BRISC kernel. Level 2 adds a few instructions to the two data movement kernels and none to the compute kernels. We dropped the times of single RISCs and of NoC waits, because the rest of a kernel's time gives the second. A decode step of Gemma 4 now costs 0.13% more at level 1 and 0.5% at level 2. Level 1 stays the default, because a model with larger kernels can still cross the limit of the ring.

`trace.launch` records how many bytes each op makes the dispatcher send, so `trace_ops() ORDER BY idle_before_us DESC` shows this problem for any model.

## Keep the newest records when the disk is full

The collector once deleted every second file, so that a long run stayed covered from start to end. But half of the files cannot show a late token or a whole comparison, and the rate had to fall with time to make it work.

The collector removes the oldest op records first, then older host events if necessary. Stopping at the limit would leave a warm worker without program times after its first 2 GB and could miss the hang we wanted to explain.

## End a hung command and keep what is known

Without a limit, a server waits forever on a hung program, and the reset that frees the card also removes the state of its cores. A lost remote chip is worse. Every read of it fails after 5 s, and in a simulated loss the recorder's own thread ended the process before anybody could notice the hang.

Now a wait without progress ends after 30 s, tt-triage reads the cores first, and a chip that fails to answer ends only its own reader. We do not look for the cause. A second tool that reads the NoC or the Ethernet firmware would need care for a case that we cannot reproduce.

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

We ran the same fold in DuckDB and Polars on a server recording with 51.6 million records. Both gave the same rows in about 2.5 seconds with 2.0 to 2.6 GB of memory, as long as Polars used its streaming engine. Speed and memory did not decide.

Maintenance did. In DuckDB one SQL file serves the prepared answers and the questions that a reader writes. Polars SQL accepted 8 of our 15 views as they are, so the other views would need a second language next to the SQL.

We gave up predictable plans. DuckDB once guessed that a join had no rows, compared every pair, and needed four minutes. A setting prevents that plan and a test fails if one comes back. The recording is plain Parquet, so any engine can read it today and the choice can change without new captures.

## Name a limit from what engines and waits say together

The first rule called a `gelu` limited by unpacking, because the unpacker was busy for 98% of the time. The unpacker counts as busy while it waits for the math engine to free registers. The rule now trusts the FPU and SFPU counters first. Check any change to the rule against ops with a known limit.

## Let the workload exit by itself

An interrupted script could leave a valid recording and a card that hung the next program. `record` passes SIGINT and SIGTERM to the command and keeps collecting until the command exits. The collector holds nothing that the workload needs, so the collector can die without harm.

## Answer with SQL instead of commands

An earlier version had 17 commands. `gains`, `explain`, `layers`, `ops` and `gaps` were 850 lines of Python over the same tables, each with its own options and output. An agent that needed one more column had to leave the command and write SQL anyway.

`query` prints any table, view or macro, and runs any query. A macro such as `costs(per := 'label')` takes the options that a command had, and an agent can filter, join or sort its result. We kept `compare` in Python, because it opens several recordings. Views that nobody asked for went again: `memory`, which needed a hook in the allocator, and `room`, whose numbers seldom predicted a gain. We dropped the folding of repeated layers, because a `scope` names them, and the command for Perfetto, because a query with the `perfetto` macro writes the same file.

In December 2026 we searched about 1,170 past commands that used a recording. Eight views had answered no question outside the work on tt-pilot itself, and a filter or a `GROUP BY` over a table that stays gives the same answers. So they went too. Ten helpers of other views left the list of `query`, because a reader had to skip them.

## Name a table after its rows

We gave a small model only the names in the schema and asked what one row was. It took `steps` for the steps of the serving engine, but the rows were replays of a trace. It took `ops.program` for the key of `programs`, but it was the id of a call.

- A table has the plural of its row. If the row has a number, that column has the singular: `replays.replay`, `calls.call`, `programs.program`.
- A word has one meaning. A step is always a step of the engine or of a benchmark, never a replay.
- Prefer the word of TT-Metal or vLLM, unless the two disagree. Then use the more exact one, such as `engine_step`.
- A column means the same in every view. If it cannot, it needs another name.
- Rename everywhere at once and leave no alias. The cache builds itself again, so no recording needs a migration.

`limits` and `coverage` also said little without their question. We kept them, because no other name did better and `query` prints the question beside each name.

## Show the timeline in Perfetto

We wanted to follow one slow token from its request to the cores. Perfetto already draws nested slices, counters and arrows, and it accepts a file from a page that holds it in a frame. So `tt-pilot perfetto` is one SQL macro and one page of a small server. The page is only a frame, because a bar of our own above Perfetto looked like a second program. A link with the address of the file needs no frame, but Perfetto reads local files only from port 9001, and Chrome asks for a permission first, so it failed behind a forwarded port.

We gave up control of the view. Perfetto chooses the direction of an arrow, and it cannot compare two recordings side by side or draw a map of the chip. A plugin could, but Perfetto loads only the plugins that it was built with, so we would have to host a fork. A separate page of our own can draw the map later.

We first wrote the JSON format, which is easy to read. Perfetto adds the number of a process or thread to every name in it, so a chip was `chip 0 1000001`. Its [own format](../src/tt_pilot/sql/protobuf.sql) shows names as they are, and gives a track its help text, unit and place. The price is an empty minimap at the top, because Perfetto draws it only for processes.

The statistics are queries that Perfetto runs on what it shows, through its documented startup commands. We first thought that a browser could not hold every op on every core. It can, but it needs about 1 GB and several seconds for each million, so a long recording becomes an overview.

## Build variants instead of predicting them

We tried to predict from a recording whether a change will pay. Spare time, read rates and the price of extra traffic were all correct numbers, and agents still got most verdicts wrong. What decides is how many reads wait in a bank's queue at once, and no recording of the old version shows the queue of the new one. So the tool makes trying cheap, and recordings only say where to look.

## Keep our own threads off the steps' core

`compare` once called a change of 0.095 ms in Gemma 4 `slower` by 0.457 ms after one run. The recorder's threads and the collector had woken up on the core that runs the steps, and each time they took 1 to 3 ms from a step. Of 121 runs, 18 had such stretches. With the threads kept apart, none of 121 had one, and the same change measured 0.095 +/- 0.002 ms.

We replayed the rule of `compare` on the disturbed runs before we changed it. Two runs for every variant cut the wrong `slower` verdicts for equal code from 3% to 0.5%, but doubled the cost of every clear change. The median of the steps was never fooled, but called a real loss of 3 ms in every tenth step `same`. Adding the gap between mean and median to the margin of a single run gave 0.1%, and costs a quiet run nothing.

## Keep servers and previous results out of the worker

tt-pilot once ran vLLM in the warm process. Servers start only a few times per session, and changes to vLLM broke the hooks. Use `tt-pilot record` to run a server in its own process.

One benchmark read notes from an earlier comparison, changing the work it measured. Save reports outside the benchmark's input tree and never feed them into later runs automatically.

## Number every command

Recordings used to live in `artifacts/recordings` of each project, with a time and an optional name. Three projects needed links, ignore rules and a cleaner for that folder, and a question about yesterday started with a search for the right path. Now each command of a user is a flight with a number, in one folder for the machine. The number is short enough to type and works from any project. A folder for each project would only make the path longer, and the page can list one project alone.

The worker's recording used to hold all its commands, so a query about one of them had to filter by time. The collector now moves the finished files to the flight when the command ends. A file belongs to one flight, so nothing needs a filter, but each command waits about 0.7 s until its last records arrived. Counters that go on from an earlier flight are the exception: the SQL subtracts their first value.

The list has one thing to look at per flight, the longest wait. We compute it when the query cache is built and never in the background, because a scan of millions of ops would disturb the next benchmark.

The page uses the server of Python's standard library. It has six addresses and no state, so it needs no web framework.
