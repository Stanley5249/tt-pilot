# Inspect a recording in Perfetto

```sh
tt-pilot perfetto 184                         # opens the timeline of flight 184
tt-pilot perfetto 184 --from 31.4 --to 32.6   # a part, in seconds of the flight
tt-pilot perfetto 184 -o part.pftrace.zst     # a file for ui.perfetto.dev
```

In `tt-pilot serve`, choose **Perfetto** beside the tabs of a flight. Fill in the seconds before it to open only that part. You can also choose a row with a time in Tables and then **Show in Perfetto**. Perfetto opens in a new browser tab.

Perfetto is bundled and works offline. If your browser runs on another machine, forward the port first, such as with `ssh -L 9002:127.0.0.1:9002 HOST`. A trace holds names and paths of the workload, so read it before you share it.

## Long recordings

A flight opens with every op on every core. Above [4 million core slices](../src/tt_pilot/perfetto.py) tt-pilot leaves the tracks of the cores out of the trace, and a slice on `Tensix cores` says so. The flight keeps the records. The limit exists because Perfetto needs about half a minute and 4 GB of memory for that many. The ops and the replays stay. The use of each chip becomes the mean of each millisecond, and its tracks say so. To see the cores, click a replay or an engine step and then its link `open_this_part`. You can also open a shorter part with the range beside **Perfetto** or with `--from` and `--to`, or choose a row such as an engine step in Tables and then **Show with cores**.

The time axis counts from the start of the flight, also in a part. SQL times such as `ops.start_ns` use the monotonic clock of the host, so subtract `flights.started_ns` first.

## Tracks

Your own tables come first, then each process with its calls, events, memory and CPU, then each chip with replays, ops, cores and counters. The upper slices on `ops` are [scopes](usage.md#name-parts-of-a-model), such as layers. A process has the name that it gives itself, such as `VLLM::EngineCore`, or that of its script. Flights before this version did not record it. The table `processes` has the PID. A Tensix track has the column and the row of its core. Select a slice and press `F` to zoom. Use `W` and `S` to zoom and `A` and `D` to pan.

For a server, the tables `engine_steps` and `request_waits` are tracks too. A request has one line, and its slices say what it waited for:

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

One step serves all running requests, so the same step appears on several request tracks. The track `engine_steps` shows it once.

The engine sends the next step before it reads the token of the last one. The chips can therefore work on the next step during `wait for read`. That step shows on the request only from the moment of the read, but its full length is on `engine_steps`.

## Follow an op to its cores

Click an op. Its details name the tensors, the kernels and the number of cores. `own_us` is how far the op moved the end of the replay, and `idle_before_us` is the idle time before it. An arrow leads to the core that finished last. That core decided when the op ended, so compare it with the other cores of the op.

The details of a core slice are in cycles of the chip clock, which is about 1000 cycles per microsecond on Wormhole:

| Detail | Meaning |
| --- | --- |
| `cycles` | How long the core ran the op. |
| `fpu`, `sfpu` | Time with a math instruction in flight. |
| `unpacker`, `packer` | Time that the unpacker or packer was busy. |
| `brisc`, `ncrisc` | Time of the two data movement kernels. |
| `brisc_buffer`, `ncrisc_buffer` | Part of it that waited for circular buffers. Needs `--record waits`. |
| `brisc_semaphore`, `ncrisc_semaphore` | Part of it that waited for semaphores. Needs `--record waits`. |
| `marks` | Your own [marks inside a kernel](usage.md#look-inside-a-kernel). Needs `--record waits`. |

The recorder knows how long each kernel ran but not when, so these numbers have no slices of their own.

## Arrows

| Arrow       | From                              | To                        |
| ----------- | --------------------------------- | ------------------------- |
| `submit`    | `trace.submit` on the host        | the replay on each chip   |
| `send`      | the call of an op outside a trace | the op on each chip       |
| `last core` | an op                             | the core that finished it |

Check the [clock uncertainty](architecture.md#host-and-device-clocks) before you infer an order. An arrow inside `clock_error_us` can hide that the chip started earlier than drawn.

## Counters

`Tensix cores in use`, `FPU use`, `SFPU use`, `NoC read` and `NoC write` come from the records of the ops, so every recording has them. 100% use means that all cores of the chip ran an op for the whole time.

DRAM and Ethernet traffic, power, current and temperature need [registers](usage.md#read-chip-registers) in the recording. `NoC read` also counts what a core reads from other cores, so it can be higher than `dram read`.

A counter shares the time with the op above it. That alone does not prove that the op caused it.

## Host or chip?

On the track `replays`, the slice `wait for host` fills the time from the end of a replay until the host sent the next one. No op can win that time back, so look at the main thread of the process. First check the track `missing records` and the table [`coverage`](usage.md#check-for-missing-records), because lost records can look like idle time.

`op.build` on the host means that TTNN compiled a program. Check whether it also happens in a later part. If users of a server meet it, add those shapes to its warm-up.

## Examples from real flights

A chat stopped for a quarter of a second. Its request had a `wait for read` of 248 ms, while the mean is 3.6 ms. The chips had finished the step. The host thread was busy in the next `model.execute`, which sent the prefill of another request op by op. A faster chip would not have helped.

Two versions of a model had ops of the same length, but replays of 0.90 ms and 0.94 ms. `idle_before_us` of one layer had grown from 2.7 to 6.3 us. Its kernel of 32 KB did not fit beside the others in L1, so the dispatcher sent it in every step.

## Check what you see

- Slices are cut at the ends of a part. Their details still describe the full event.
- Perfetto draws a counter flat until its next value. A track `missing records` marks the times without records, and the counter `overwritten` counts the lost ones. Look there before you trust a flat line or an idle chip.
