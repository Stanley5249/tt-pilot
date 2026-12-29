# Design decisions

These are the choices that still shape tt-pilot, with their evidence. The measurements come from Gemma 4 and Inkling 2 Mini on a Wormhole N300. Repeat the control on your workload before using a number as a noise estimate.

## One idea for each thing

Up to version 0.3, a run of a comparison was a trial inside a flight, with commands and tables of its own. One flight, several flights and all flights had three ways to ask. The SQL had 89 named relations. In 732 saved queries, about 59 of them never appeared, and most queries were plain SQL on `events`, `ops`, `replays` and `cores`. In 139 flights nobody had used `compare`.

- A run of a comparison is a flight. `logs`, `query` and `perfetto` need no option for it, and a comparison of edits and one of saved flights are the same SQL.
- Every table has a column `flight`, so one flight and all flights take the same query.
- Views that a filter or a `GROUP BY` can replace are gone, as are their labels and thresholds. `trace_ops` keeps the shares that a reader needs to judge an op.
- `python bench.py` uses the warm worker by itself. 120 of the 139 flights ran other commands or typed `python` and so missed it.

## Keep what somebody saw

The history keeps the answer beside the question, because an agent decides from what it saw. A later run of the same SQL can give another answer. It also keeps failed commands and mistyped ones, which show what is hard to use. It holds no guess about intent and no conversation.

## Let projects bring tables, and SQL that relates them

A schema for the loss or the games of a round would need a change here for each project. A file in `tables/` is a table instead, and a `.sql` file relates it to ours. With `start_ns` it is in Perfetto. In a test with a copy of a Shuai training run, nine lines of SQL joined the policy loss of 64 optimizer steps to the chip time of each and drew the steps above the replays.

The tables for vLLM use the same way in. If another engine needs other tables, nothing else changes.

## Share the card between experiments

A turn per sweep step lets other jobs run between steps. In a scaled replay with nine short jobs, their mean turnaround fell from 20.4 s to 9.3 s. The five-step sweep grew from 29.5 s to 30.3 s.

File locks release a dead waiter's ticket. The warm worker can restart independently when it cannot isolate the next run. Keeping the mesh and weights saved 40% of task time in our trials. A shared installation lets workloads use different TTNN builds but gives them all the same tt-pilot version.

## Collect records within each flight

A separate collector followed the warm worker across flights. Handing off each recording cost about 0.7 s and required three processes to agree on ownership. A collector thread now starts at the flight's first row in each stream.

## Compare edits against repeated baseline runs

Keep every step. Trimming five slow steps out of 100 can hide a 2.5 ms regression if each costs 50 ms extra. Show the median alongside the mean. Report output checks separately because matching tokens can hide different logits.

Use repeated controls to show spread. A rule that checked for a winner after every round gave a wrong verdict in 8% of simulations with 1% spread. For servers, compare several starts because requests and batching change between runs.

Collector threads interrupted the benchmark for 1 to 3 ms in 18 of 121 runs. Moving them off its CPU eliminated those interruptions in the next 121 runs. A change first measured at 0.457 ms then measured 0.095 +/- 0.002 ms.

### Show measurements, not labels

The column `limited_by` once named what limits an op, by a rule with thresholds. We removed it and kept the shares. An unpacker can look 98% busy while waiting for the math engine to release registers. Check the compute counters before blaming unpacking.

## Record commands when TTNN supports it

The first run often exposes the problem. Recording added 0.1% to Gemma 4 step time and 0.6% to the Inkling median, with some Inkling steps up to 8 ms slower. Check [server overhead](experiments/2026-12-22-server-recording.md) separately.

Tracy lost markers on a server run despite using 12.5 GB of host memory and writing 5 GB. One record per op and core keeps totals cheaply. Use Tracy instead when you need ordered zones inside a kernel. The two profilers cannot share a process.

## Make kernel wait timing optional

Time an op when dispatch releases it. Starting at load hid idle time because the previous op could still be running. Gemma 4 gaps totaled 195 us per step instead of 66 us.

`--record waits` adds waits and marks. Extra instructions can prevent two programs from fitting together in the L1 ring. An early build slowed decode by 25%. After moving work into firmware, Gemma 4 overhead fell to 0.13% for `ops` and 0.5% for `waits`. Check `trace.launch` bytes when gaps grow.

## Read registers from the host

A sampler on an Ethernet core added 0.8 ms to an Inkling step and changed which variant won. Host reads every 100 ms stayed within run variation on Gemma 4. At 5 ms, steps took 2.7% longer.

Report traffic per interval. Fitting intervals to known ops estimated 163 GB/s for an op that ran at 191 GB/s. More samples did not fix the bias.

## Measure clock speed with the cycle counter

Firmware reported 500 and 1000 MHz where cycle counts gave 486.0 and 985.5 MHz. On our N300, power held near 85 W as the clock fell from 932 to 538 MHz across loads. Temperature stayed below 57 C.

Using the median clock as full speed missed up to 59% of held-out samples under throttling. Using the fastest clock over ten samples missed none of 52,000 predictions. The bound can still be loose.

## Write live recordings in Parquet parts

Readers can query finished Parquet files while the collector writes the next part. A Gemma 4 recording took 107 MB and 1.4 CPU seconds as Parquet versus 304 MB and 6.0 CPU seconds as DuckDB tables.

With an explicit disk budget, keep a continuous interval. Sampling whole steps lost 66% of selected Inkling steps on chip 1 and favored short ones. Random 50 ms windows missed long prefill delays.

## Omit fields that can be reconstructed

In 50 million older records, the sequence number, checksum and short replay number matched values derived from other columns. Omitting them reduced op record storage by 20% on Gemma 4 and 19% on Inkling 2 Mini. TT-Metal still checks the sequence and checksum on read.

## Query with DuckDB

DuckDB and streaming Polars both grouped 51.6 million records in about 2.5 s. DuckDB could also run all 15 analysis views of that time. Polars SQL accepted eight. Caching derived tables cut repeat queries to 0.12 to 0.23 s. Keep the original records so new analysis can revisit old runs.

## Name a table after its rows

A model given only the schema mistook trace replays called `steps` for engine steps and a call ID called `program` for a program key. Use `replays.replay`, `calls.call` and `programs.program`. Qualify ambiguous terms such as `engine_step`. A change in meaning needs a new name.

## Show the timeline in Perfetto

Perfetto's native format keeps track order, names and units. A million core slices took about 1 GB in the browser, so [long recordings](perfetto.md#long-recordings) leave out the cores. Keep exports serialized because one can use 5 GB and the lock lives in one server process.

Perfetto opens as itself in its own browser tab, without a frame or a bar of ours. `/N/perfetto` only sends the browser to the bundled copy with the address of the trace. What Perfetto should say, such as that the cores were left out, goes into the trace, so a saved file says it too.

An earlier trace also had eight tables of statistics inside Perfetto and an overview mode with other tracks. The tables repeated what SQL answers, so they are gone. The link `open_this_part` of that mode stays, because it is the shortest way from a long flight to the cores of one step.

## Build the browser with Svelte

The page uses AG Grid for tables, Observable Plot for charts and CodeMirror for SQL, because each does more than we could maintain. Vite builds one script of them. The result is in the repository, so installing tt-pilot needs no JavaScript tools. `uv` installs from Git and cannot run a build of its own.
