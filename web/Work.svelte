<script module>
  // One row per trace and chip, and the traces that took the most time first. Ops outside traces have no replays.
  const TRACES = `SELECT trace, chip, replays, ms, longest_ms, host_wait_ms
FROM (SELECT chip, trace, sum(own_us + idle_before_us) / 1e3 AS ms FROM trace_ops GROUP BY ALL)
LEFT JOIN (SELECT chip, trace, count(*) AS replays, max(ns) / 1e6 AS longest_ms, avg(wait_for_host_ns) / 1e6 AS host_wait_ms
  FROM replays GROUP BY ALL) USING (chip, trace)
ORDER BY replays * ms DESC NULLS LAST, chip, trace`;
  const ops = ({ chip, trace }) => `SELECT label, count(*) AS ops, sum(own_us) AS own_us, sum(idle_before_us) AS idle_before_us, any_value(cores) AS cores,
  sum(fpu_share * own_us) / nullif(sum(own_us), 0) AS fpu_share, sum(buffer_share * own_us) / nullif(sum(own_us), 0) AS buffer_share, sum(sync_share * own_us) / nullif(sum(own_us), 0) AS sync_share
FROM trace_ops WHERE chip = ${chip} AND trace IS NOT DISTINCT FROM ${trace}
GROUP BY label ORDER BY sum(own_us) DESC NULLS LAST`;
  const LOST = "SELECT chip, source, lost, lost_pct FROM coverage WHERE lost > 0 ORDER BY lost_pct DESC";
</script>

<script>
  import Grid from "./Grid.svelte";
  import { get, go, link } from "./lib.svelte.js";

  /** What the chips did in one flight: its traces, and the ops of the chosen one. */
  let { names } = $props();
  let traces = $state.raw(null);
  let chosen = $state.raw(null);
  let found = $state.raw(null);
  let shown = $state.raw(null); // the trace of the ops on the page, while those of the chosen one load
  let lost = $state.raw([]);
  let problem = $state("");

  // Nobody typed these, so they leave no line in the history.
  async function ask(sql) {
    const { columns, rows } = await get(`${names}/query?${new URLSearchParams({ sql, unasked: "1" })}`);
    return rows.map((row, id) => Object.fromEntries([["id", id], ...row.map((value, i) => [columns[i], value])]));
  }
  $effect(() => {
    ask(TRACES).then(
      (rows) => {
        traces = rows;
        chosen = rows[0] ?? null;
      },
      (error) => (problem = error.message),
    );
    ask(LOST).then((rows) => (lost = rows), () => {});
  });
  $effect(() => {
    const now = chosen;
    if (now)
      ask(ops(now)).then(
        (rows) => now === chosen && ([found, shown] = [rows, now]),
        (error) => (problem = error.message),
      );
  });

  const number = (digits, factor = 1) => ({ value }) =>
    value == null ? "" : (value * factor).toLocaleString("en", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const right = { cellClass: "number right", headerClass: "ag-right-aligned-header" };

  /** Draw the time of an op, and after it the idle time of the chip before it, against the longest row. */
  function barCell({ data, context }) {
    const cell = document.createElement("span");
    cell.className = "share";
    for (const [value, name] of [[data.own_us, "work"], [data.idle_before_us, "idle"]]) {
      const part = cell.appendChild(document.createElement("i"));
      part.className = name;
      part.style.width = `${(100 * (value ?? 0)) / context.longest}%`;
    }
    return cell;
  }
  const TRACE = [
    { field: "trace", headerName: "Trace", cellClass: "number", valueFormatter: ({ value }) => value ?? "none" },
    { field: "chip", headerName: "Chip", ...right },
    { field: "replays", headerName: "Replays", ...right, valueFormatter: number(0) },
    { field: "ms", headerName: "Time, ms", ...right, valueFormatter: number(3) },
    { field: "longest_ms", headerName: "Longest, ms", ...right, valueFormatter: number(3) },
    { field: "host_wait_ms", headerName: "Host wait, ms", ...right, valueFormatter: number(3) },
  ];
  let context = $derived({ longest: Math.max(1e-9, ...(found ?? []).map((row) => (row.own_us ?? 0) + (row.idle_before_us ?? 0))) });
  let waits = $derived(found?.some((row) => row.buffer_share != null) ?? false);
  let columns = $derived([
    { field: "label", headerName: "Op", cellClass: "code", maxWidth: 300 },
    { field: "ops", headerName: "Ops", ...right, valueFormatter: number(0) },
    { field: "own_us", headerName: "Time, us", ...right, valueFormatter: number(1) },
    { field: "idle_before_us", headerName: "Idle before, us", ...right, valueFormatter: number(1) },
    { colId: "bar", headerName: "Share", cellRenderer: barCell, sortable: false, filter: false, width: 160, minWidth: 100, flex: 1, suppressAutoSize: true },
    { field: "fpu_share", headerName: "FPU, %", ...right, valueFormatter: number(1, 100) },
    ...(waits
      ? [
          { field: "buffer_share", headerName: "Buffer wait, %", ...right, valueFormatter: number(1, 100) },
          { field: "sync_share", headerName: "Semaphore wait, %", ...right, valueFormatter: number(1, 100) },
        ]
      : []),
    { field: "cores", headerName: "Cores", ...right, valueFormatter: number(0) },
  ]);
  const open = (sql) => link(names, "tables", { sql });
  const text = (value) => `'${value.replaceAll("'", "''")}'`;
  const each = ({ label }) => open(`SELECT * FROM ops WHERE chip = ${shown.chip} AND trace IS NOT DISTINCT FROM ${shown.trace} AND label = ${text(label)} ORDER BY own_ns DESC`);
</script>

{#if problem}
  <p class="problem" role="alert">{problem}</p>
{:else if !traces || traces.length}
  {#if lost.length}
    <p>
      <a href={open(LOST)}>
        {lost[0].lost_pct.toPrecision(2)}% of the {lost[0].source} of chip {lost[0].chip} were lost
      </a>
    </p>
  {/if}
  <div class="work">
    <section aria-label="Traces">
      <header>
        <h2>Traces</h2>
        <a href={open(TRACES)}>SQL</a>
      </header>
      {#if traces}
        <Grid
          label="Traces"
          plain
          columns={TRACE}
          rows={traces}
          id="id"
          selected={chosen?.id}
          onopen={(row) => (chosen = traces[row.id])}
        />
      {/if}
    </section>
    <section aria-label="Ops">
      {#if shown}
        <header>
          <h2>
            {shown.trace == null
              ? "Ops outside traces"
              : `Ops in one replay of trace ${shown.trace}`}
          </h2>
          <a href={open(ops(shown))}>SQL</a>
        </header>
        <Grid
          label="Ops"
          plain
          {columns}
          rows={found}
          {context}
          id="id"
          onopen={(row) => go(each(row))}
        />
      {/if}
    </section>
  </div>
{/if}
