# Glossary

## What ran?

| Term | What it counts |
| --- | --- |
| Benchmark step | One interval the script times. Each value in the report's `ms` array measures one such interval. |
| vLLM scheduler step | One scheduling decision about which requests to run and how many tokens to process for each. The scheduler can select no work. |
| Batch | The requests and tokens selected to run together. A batch can mix prefill and decode. |
| vLLM engine step | One iteration of the engine. It can skip model execution if there is no work to run. |
| Decode step | One advance of the model during generation. With speculative decoding, a request can accept several tokens in one step. |
| Metal trace | A saved sequence of device commands. The trace ID selects that sequence. |
| Replay | One execution of a trace. The recorder assigns a replay number to each submission. One submission can run on several chips. |
| Variant | A named set of edits to the base. An empty set gives an unchanged control. |
| Run | One invocation of the benchmark on the base or a variant. |
| Round | One pass over the variants still being measured, followed by another run of the base. |

One model execution can submit several replays. The `steps` table counts each replay separately on each chip. A benchmark step can also include host work, depending on where the script starts and stops its timer.

## What does capture mean?

- **Metal trace capture** saves a sequence of device commands for later replay. One capture can produce many executions.
- The **Flight Recorder** collects observations while a workload runs. It can include trace capture, replay and commands issued outside a trace. Querying a recording never executes the saved commands.
- **Tracy capture** saves profiler events for a timeline. A read from the TT-Metal DRAM profiler transfers buffered markers to the host and can stall the workload. The Flight Recorder and the DRAM profiler share device buffers. Use separate runs to compare them.

## What was recorded?

- A **marker** in the TT-Metal device profiler identifies an event, such as entering or leaving a code region. Two markers can delimit one region.
- A **TTNN operation** can launch several TT-Metal **programs**. Each program assigns kernels and resources such as circular buffers to cores. A **kernel** is code that runs on a core processor.
- A **core record** summarizes one program execution on one participating Tensix core. It can include several counters and kernel marks. A mark can hold a timestamp or accumulated time.
- An **op** in the `ops` table groups the core records for one program execution on one chip.
- A **row** is one entry in a file or table. A row in `records` holds one core record. A row in `clocks` holds a clock sample. In a model input, a tensor row is a separate concept and may contain padding.
- A **stream** is all entries of one kind written by one process, in order. For example, the process writes one sequence of core records and another of clock samples. Each can span many files.
- A **segment** is a group of core records between two skips by the chip reader. The stored field is called `stretch`. A new file, a new replay or a period of inactivity does not by itself change this number.

## What can be missing?

A benchmark report contains the times and outputs the script supplied. A device recording contains the events the recorder could collect and retain. A missing core record can prevent a program comparison even when the benchmark reported every duration. See the [two-chip example](design.md#what-does-one-decode-step-produce).
