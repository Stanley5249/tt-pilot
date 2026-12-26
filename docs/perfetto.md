# Timeline in Perfetto

`tt-pilot perfetto` shows a [flight](usage.md#look-back-at-a-flight) on one time axis: what each request waited for, what the host did, and what every Tensix core ran. Use it to find where time went. Use [`tt-pilot query`](usage.md#query) when you know the question and want a number.

```sh
tt-pilot perfetto                              # the latest flight
tt-pilot perfetto 42 --from 31.4 --to 32.6     # a part, in seconds of the flight
```

Replace 42 with a flight number from `tt-pilot log`. The command prints a link such as `http://127.0.0.1:9002/42`. The page opens the flight in [Perfetto](https://ui.perfetto.dev) inside your browser and does not upload it. If the local server exits while the flight still exists, run `tt-pilot log` to restart it. `http://127.0.0.1:9002` lists all flights and opens each in a new tab.

To send a part to somebody who has no tt-pilot, save it as a file. The command also writes `part.html`, so send both. They open `part.html`, which goes to Perfetto, and drop the trace on the page. The trace also opens on https://ui.perfetto.dev alone, but without the [tables](#tables). Look for paths and names in the details that you do not want to share.

```sh
tt-pilot perfetto 42 --from 31.4 --to 32 --save part.pftrace.zst
```

If your browser runs on another machine, forward the port first. Any free local port works, such as `ssh -L 49002:127.0.0.1:9002 HOST` and then `http://127.0.0.1:49002`.

## Overview and parts

Short parts show individual core slices. Near the [detail limit](../src/tt_pilot/perfetto.py), Perfetto needed about half a minute and 4 GB of memory in our tests.

A longer part becomes an overview. It keeps the requests, engine steps, replays, layers and host events, but replaces the ops with the mean use of each core. The page tells you when this happens. To see the ops of one step, click it in `engine steps` or `replays` and then its link `open_this_part`. You can also read a time on the axis and use `--from` and `--to`. The time axis and command arguments count seconds from the start of the flight. SQL timestamps such as `ops.start_ns` use the host monotonic clock. Subtract `run.started_ns` before converting them to seconds.

A whole flight opens at its slowest moment, which is the longest single wait of a request. Without requests it is the longest replay of a trace, up to the start of the next one. Perfetto selects that moment, so its arrows show, and pins the request to the top. `tt-pilot query 42 moments` lists the longest one for each reason, with the usual length.

## Tracks

`flight` shows the command, from its start to its end. It holds these groups:

| Group | Tracks |
| --- | --- |
| `engine PID` | engine steps, one track per request in the order of arrival, and the scheduler's counters |
| `host process PID` | [host events](usage.md#host-events) and calls of ops, `main thread` first, with the memory and CPU use of the process |
| `chip N` | replays, ops inside their layers, background ops, missing records, and counters |
| `chip N Tensix cores` | one track per core: its ops, or its use in an overview |
| `host` | free memory, and what tt-pilot itself takes |

A PID tells two processes apart. The number of a chip is the one that TTNN uses, and `core 3,5` is the core in column 3 and row 5. Point at the name of a track and click its `?` to read what it shows.

Click the arrow beside a group to open or close it. Zoom with Ctrl and the mouse wheel or with `W` and `S`, and move with `A` and `D`. Click a slice to see its details, and press `F` to zoom to it. A narrow slice shows only the first letters of its name, so zoom in to read it.

## Follow a request

The upper slice of a request covers its life and shows its TTFT and TPOT. The slices below it name what the request waited for at each moment:

| Slice | Meaning |
| --- | --- |
| `queue` | The scheduler had not started the request. |
| `wait for step` | The chips had not started the next step of this request. |
| `prefill` | The chips computed a chunk of its prompt. |
| `decode` | The chips computed its next token. |
| `decode + prefill chunk` | The same, but the step also computed a chunk of another prompt, which makes it longer. |
| `wait for read` | The chips had finished the step, but the engine had not read the token. |
| `preempted` | The scheduler took the request off the batch because the KV cache was full. Look at `kv cache %`. Its next step computes the prompt again. |
| `no chip times` | The recording lacks the end of the step on the chips. |

A third row appears inside a step with several kinds of work. `untraced ops` are ops that the host sent one by one, and `replay of trace N` is one execution of a Metal trace.

One step serves all running requests, so the same step appears on several request tracks and in several rows of `Longest waits`. The track `engine steps` shows it once.

The engine sends the next step before it reads the token of the last one. The chips can therefore work on the next step during `wait for read`. That step shows on the request only from the moment of the read, but its full length is on `engine steps`.

## Tables

The tabs at the bottom are statistics of what the page shows. In `Requests` and `Longest waits`, click the `id` of a row to jump to its slice.

| Tab | Question |
| --- | --- |
| Requests | Which request was slow, and in what: TTFT, TPOT, or one long wait between two tokens? |
| Longest waits | What were the 100 longest single waits? |
| Waits | What did all requests together wait for? |
| Engine steps | How long do steps with and without a prefill chunk take, and did the chips work or wait during them? |
| Host | What did the host spend its time on? `own_ms` leaves out the events inside an event. |
| Layers | Which layer takes the most time on the chip? `median_idle_before_us` is the idle time of the chip before its ops, for one run of the layer. |
| Replays | How long does a replay of a trace take on the chip, and how long after it does the host submit the next replay? |
| Ops | Which op with which output shape takes the most time, on how many cores, and [what limits it](usage.md#what-limits-an-op)? |
| Tensix cores | Which cores are busy, and which are idle? |

`share_pct` in Layers and Ops is a share of the time that ops own. An op that runs beside another one owns only the time by which it moved the end. `fpu_pct` and `sfpu_pct` are shares of the time in which the cores ran an op.

The tables describe the part that you opened, but TTFT, TPOT and `longest_token_wait_ms` always describe the whole request. The time between two tokens can hold several waits, such as `wait for step`, `decode` and `wait for read`, so `longest_token_wait_ms` can be longer than any row of `Longest waits`. A layer needs [scopes](usage.md#name-parts-of-a-model) in the model.

The box at the top runs SQL on the same data. Empty it, type `:`, and then the query.

## Follow an op to its cores

The `ops` track of a chip has two rows. The upper one shows layers and the lower one shows ops, which are often too short to see until you zoom in. Click an op. Its details name the tensors, the kernels, the number of cores and [what limited it](usage.md#what-limits-an-op). `own_us` is how far the op moved the end of the replay, and `idle_before_us` is the idle time before it. `core_cycles` adds up the cycles of all its cores, so it is not how long the op took. An arrow leads to the core that finished last. That core decided when the op ended, so compare it with the other cores of the op.

The details of a core slice are in cycles of the chip clock, which is about 1000 cycles per microsecond on Wormhole:

| Detail | Meaning |
| --- | --- |
| `cycles` | How long the core ran the op. |
| `fpu`, `sfpu` | Time with a math instruction in flight. |
| `unpacker`, `packer` | Time that the unpacker or packer was busy. |
| `brisc`, `ncrisc` | Time of the two data movement kernels. |
| `brisc_buffer`, `ncrisc_buffer` | Part of it that waited for circular buffers. Needs `--level 2`. |
| `brisc_semaphore`, `ncrisc_semaphore` | Part of it that waited for semaphores. Needs `--level 2`. |
| `marks` | Your own [marks inside a kernel](usage.md#look-inside-a-kernel). Needs `--level 2`. |

The recorder knows how long each kernel ran but not when, so these numbers have no slices of their own.

## Arrows

An arrow connects related events. Check the [clock alignment](architecture.md#aligning-the-clocks) before inferring their order. Click a slice to see its arrows. Perfetto does not show their names, but the view `arrows` of `query` has them.

| Arrow       | From                                  | To                                     |
| ----------- | ------------------------------------- | -------------------------------------- |
| `schedule`  | `scheduler.schedule`                  | `model.execute` of the step it made    |
| `submit`    | `trace.submit` inside `model.execute` | the replay on each chip                |
| `send`      | the call of an op outside a trace     | the op on each chip                    |
| `token`     | `model.execute`                       | the requests in the step               |
| `read`      | `wait for read`                       | the `runner.read_tokens` that ended it |
| `last core` | an op                                 | the core that finished it              |

## Counters

`Tensix cores in use`, `FPU use`, `SFPU use`, `NoC read` and `NoC write` come from the records of the ops, so every recording has them. 100% use means that all cores of the chip ran an op for the whole time.

DRAM and Ethernet traffic, power, current and temperature need [registers](usage.md#read-the-chips-registers) in the recording. `NoC read` also counts what a core reads from other cores, so it can be higher than `dram read`.

A counter shares the time with the op above it. That alone does not prove that the op caused it.

## Is it the chip or the host?

A long `prefill` or `decode` only says that the step had not ended. `chip_busy_pct` in `Engine steps` is the share of the step in which the chips ran ops. The details of a single step have it too.

- Near 100, the chips limit the step. Continue with `Layers` and `Ops`.
- Much lower, check [recording loss](usage.md#check-for-missing-work) before looking for a host delay. On the track `replays`, this time is named `wait for host`. Continue with `Host` and the `host process` track.

A common case is `op.build` at the top of `Host`. Check whether the server has seen these shapes before. A build event alone cannot prove a cache miss. Open a later part and check that its steps have no `op.build`. If users see it, add the shapes to the warm-up of the server.

## Examples

These come from real flights.

### A token that came late

Four people chat with a model, and one of them sees the text stop for a quarter of a second.

1. `Waits` lists a `wait for read` of 248 ms, while the mean is 3.6 ms. Find that row in `Longest waits`, click its `id` and press `F`.
2. The chips had finished the step, but nobody collected the token. Follow the arrow to `runner.read_tokens` on the host thread.
3. `model.execute` fills the time before it. Its `engine_step` is one higher, so the engine was sending the next step. That step holds a prefill chunk, and its ops are not in a trace, so the host sends them one by one.
4. The token waited for the host to send the prefill of somebody else. A faster chip would not have helped.

### A cached prompt that was computed again

A user sends the same long prompt twice. The second answer still takes 18 s to start.

1. The flight opens at this wait. In `Requests`, the second request has 32,704 of its 32,768 `prompt_tokens` in `cached_tokens`.
2. Click the step in `engine steps`. Its `prefill_tokens` is 64, but its `ops` is 245,090. A normal step has about 1,000.
3. The cache worked for the scheduler, but the model computed the whole prompt again.

### A step that the host slows down

A benchmark runs one trace again and again, and `Ops` shows nothing unusual.

1. `Replays` has the median time that the chip waited for the host: 2.9 ms for each step of 50 ms, and 12.3 ms in the worst case.
2. On the track `replays`, `wait for host` fills that time. No op can win it back, so look at what the script does between two steps.

### A step that is slower than its math

1. Two versions of a model have the same `total_ms` in `Ops`, but `Replays` shows 0.90 ms and 0.94 ms.
2. In `Layers`, `median_idle_before_us` of a layer grows from 2.7 to 6.3, and `mean_us` stays the same. The chip waits before the ops start.
3. `tt-pilot query 42 "trace_ops() ORDER BY idle_before_us DESC"` lists what the dispatcher had to send in that time. Here it was a kernel of 32 KB, which did not fit beside the others and was sent in every step.

## What to trust

- Check `clock_error_us` in the slice details for uncertainty when placing device events on the host clock. Perfetto points an arrow to the slice that starts later, so an arrow inside this error can point backwards.
- Slices are cut at the ends of the part. Their details still describe all of them.
- Perfetto draws a counter flat until its next value. A track named `missing ...` marks the times without values or records, so look there before you trust a flat line or an idle chip.
- Run `tt-pilot query 42 health` to see whether the flight lost data.

The same data is in the views `timeline`, `request_waits`, `arrows`, `counters` and `chip_use` and the macros `core_times` and `core_use`. An op with its own kernels is called `routed_compute` here and `generic:routed_compute` there.
