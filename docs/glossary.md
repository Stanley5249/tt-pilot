# Glossary

## What ran?

| Term | What it counts |
| --- | --- |
| Benchmark step | One interval the script times. Each value in the report's `ms` array measures one such interval. |
| vLLM scheduler step | One scheduling decision about which requests to run and how many tokens to process for each. It can mix prefill and decode. |
| Decode step | One advance of the model during generation. With speculative decoding, a request can accept several tokens in one step. |
| TTNN trace | A saved sequence of device commands. |
| Replay | One execution of a trace. The SQL table `steps` has one row per replay **per chip**. |
| Run | One invocation of the benchmark on the base or an edited version. |
| Round | One pass over the variants still being measured, followed by another run of the base. |

Use the timer that answers your question. Benchmark steps include whatever host work the script times. A replay measures device work. A scheduler step can lead to several replays.

## What does capture mean?

- **Metal trace capture** saves a sequence of device commands for later replay. One capture can produce many executions.
- **Flight Recorder recording** collects observations while a workload runs. It can include trace capture, replay and commands issued outside a trace. Querying a recording never executes the saved commands.
- **Tracy capture** saves profiler events for a timeline. A device profiler read transfers buffered markers to the host and can stall the workload. The Flight Recorder and the marker profiler share device buffers. Use separate runs to compare them.

## What was recorded?

- A **marker** in the TT-Metal device profiler identifies an event, such as entering or leaving a code region. Two markers can delimit one region.
- A **core record** in the flight recorder summarizes one operation on one core. It can include several counters and kernel marks. A mark can hold a timestamp or accumulated time.
- A **row** is one entry in a file or table. A row in `records` holds one core record. A row in `clocks` holds a clock sample. In a model input, a tensor row is a separate concept and may contain padding.
- A **stream** is all entries of one kind written by one process, in order. For example, the process writes one sequence of core records and another of clock samples. Each can span many files.
- A **segment** is a group of core records between two skips by the chip reader. The stored field is called `stretch`. A new file, a new replay or a period of inactivity does not by itself change this number.

## What can be missing?

A benchmark report contains the times and outputs the script supplied. A device recording contains the events the recorder could collect and retain. A missing core record can prevent a program comparison even when the benchmark reported every duration. See the [two-chip example](design.md#what-does-one-decode-step-produce).
