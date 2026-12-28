<script module>
  // One row per trace and chip, and the traces that took the most time first. Ops outside traces have no replays.
  const TRACES = `SELECT trace, chip, replays, total_ms, ms, longest_ms, host_wait_ms, all_waits_ms
FROM (SELECT chip, trace, sum(own_us + idle_before_us) / 1e3 AS ms FROM trace_ops GROUP BY ALL)
LEFT JOIN (SELECT chip, trace, count(*) AS replays, sum(ns) / 1e6 AS total_ms, max(ns) / 1e6 AS longest_ms, avg(wait_for_host_ns) / 1e6 AS host_wait_ms, sum(wait_for_host_ns) / 1e6 AS all_waits_ms
  FROM replays GROUP BY ALL) USING (chip, trace)
ORDER BY total_ms DESC NULLS LAST, chip, trace`;
  const ops = ({ chip, trace }) => `SELECT label, count(*) AS ops, sum(own_us) AS own_us, sum(idle_before_us) AS idle_before_us, any_value(cores) AS cores,
  sum(fpu_share * own_us) / nullif(sum(own_us), 0) AS fpu_share, sum(buffer_share * own_us) / nullif(sum(own_us), 0) AS buffer_share, sum(sync_share * own_us) / nullif(sum(own_us), 0) AS sync_share
FROM trace_ops WHERE chip = ${chip} AND trace IS NOT DISTINCT FROM ${trace ?? "NULL"}
GROUP BY label ORDER BY sum(own_us) DESC NULLS LAST`;
  const LOST = "SELECT chip, source, lost, lost_pct FROM coverage WHERE lost > 0 ORDER BY lost_pct DESC";
</script>

<script>
  import Grid from "./Grid.svelte";
  import { address, get, go, link } from "./lib.svelte.js";

  /** What the chips did in one flight: its traces, and after a click the ops of one. The address names that trace. */
  let { names, active } = $props();
  let query = $state("");
  $effect(() => {
    if (active) query = address.query;
  });
  let chosen = $derived.by(() => {
    const [trace, chip] = ["trace", "chip"].map((key) => new URLSearchParams(query).get(key));
    return /^\d+$/.test(chip) && /^(\d+|none)$/.test(trace) ? { trace: trace === "none" ? null : trace, chip } : null;
  });
  let sql = $derived(chosen ? ops(chosen) : TRACES);
  let found = $state.raw(null);
  let lost = $state.raw([]);
  let problem = $state("");

  // Nobody typed these, so they leave no line in the history. Going back shows the rows of before at once.
  const answers = new Map();
  async function ask(sql) {
    if (!answers.has(sql)) {
      const { columns, rows } = await get(`${names}/query?${new URLSearchParams({ sql, unasked: "1" })}`);
      answers.set(sql, rows.map((row, id) => Object.fromEntries([["id", id], ...row.map((value, i) => [columns[i], value])])));
    }
    return answers.get(sql);
  }
  $effect(() => {
    const now = sql;
    ask(now).then(
      (rows) => now === sql && ([found, problem] = [{ sql: now, chosen, rows }, ""]),
      (error) => now === sql && (problem = error.message),
    );
  });
  $effect(() => {
    ask(LOST).then((rows) => (lost = rows), () => {});
  });

  const number = (digits, factor = 1) => ({ value }) =>
    value == null ? "" : (value * factor).toLocaleString("en", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const right = { cellClass: "number right", headerClass: "ag-right-aligned-header" };

  /** Draw the time of a row, and after it the time that the chip waited, against the longest row. */
  const parts = (row) => (row.total_ms === undefined ? [row.own_us, row.idle_before_us] : [row.total_ms, row.all_waits_ms]);
  function barCell({ data, context }) {
    const cell = document.createElement("span");
    cell.className = "share";
    for (const [i, value] of parts(data).entries()) {
      const part = cell.appendChild(document.createElement("i"));
      part.className = ["own", "idle"][i];
      part.style.width = `${(100 * (value ?? 0)) / context.longest}%`;
    }
    return cell;
  }
  const SHARE = { colId: "bar", headerName: "Share", cellRenderer: barCell, sortable: false, filter: false, minWidth: 120, flex: 1, suppressAutoSize: true };
  const TRACE = [
    { field: "trace", headerName: "Trace", cellClass: "number", valueFormatter: ({ value }) => value ?? "none" },
    { field: "chip", headerName: "Chip", ...right },
    { field: "replays", headerName: "Replays", ...right, valueFormatter: number(0) },
    { field: "total_ms", headerName: "Total, ms", ...right, valueFormatter: number(1) },
    SHARE,
    { field: "ms", headerName: "One replay, ms", ...right, valueFormatter: number(3) },
    { field: "longest_ms", headerName: "Longest, ms", ...right, valueFormatter: number(3) },
    { field: "host_wait_ms", headerName: "Host wait, ms", ...right, valueFormatter: number(3) },
  ];
  const op = (waits) => [
    { field: "label", headerName: "Op", cellClass: "code" },
    { field: "ops", headerName: "Ops", ...right, valueFormatter: number(0) },
    { field: "own_us", headerName: "Time, us", ...right, valueFormatter: number(1) },
    { field: "idle_before_us", headerName: "Idle before, us", ...right, valueFormatter: number(1) },
    SHARE,
    { field: "fpu_share", headerName: "FPU, %", ...right, valueFormatter: number(1, 100) },
    ...(waits
      ? [
          { field: "buffer_share", headerName: "Buffer wait, %", ...right, valueFormatter: number(1, 100) },
          { field: "sync_share", headerName: "Semaphore wait, %", ...right, valueFormatter: number(1, 100) },
        ]
      : []),
    { field: "cores", headerName: "Cores", ...right, valueFormatter: number(0) },
  ];
  let rows = $derived(found?.rows ?? []);
  let context = $derived({ longest: Math.max(1e-9, ...rows.map((row) => parts(row).reduce((sum, part) => sum + (part ?? 0), 0))) });
  let columns = $derived(found?.chosen ? op(rows.some((row) => row.buffer_share != null)) : TRACE);
  const open = (sql) => link(names, "tables", { sql });
  const text = (value) => `'${value.replaceAll("'", "''")}'`;
  const each = ({ trace, chip }, { label }) => open(`SELECT * FROM ops WHERE chip = ${chip} AND trace IS NOT DISTINCT FROM ${trace ?? "NULL"} AND label = ${text(label)} ORDER BY own_ns DESC`);
  /** Each click goes one step closer: from a trace to its ops, and from an op to its executions. */
  const closer = (row) => go(found.chosen ? each(found.chosen, row) : link(names, "", { trace: row.trace ?? "none", chip: String(row.chip) }));
</script>

{#if problem}
  <p class="problem" role="alert">{problem}</p>
{:else if found && !found.chosen && rows.length === 0}
  <p class="empty">The recording has no ops.</p>
{:else if found}
  {#if lost.length}
    <p>
      <a href={open(LOST)}>
        {lost[0].lost_pct.toPrecision(2)}% of the {lost[0].source} of chip {lost[0].chip} were lost
      </a>
    </p>
  {/if}
  <section class="work" aria-label="Work of the chips">
    <header>
      <h2>
        {#if found.chosen}
          <a href={link(names)}>Traces</a>
          /
          {found.chosen.trace == null
            ? "Ops outside traces"
            : `Ops in one replay of trace ${found.chosen.trace}`}, chip {found.chosen.chip}
        {:else}
          Traces
        {/if}
      </h2>
      <a href={open(found.sql)}>SQL</a>
    </header>
    {#key found.sql}
      <Grid label="Work" plain {columns} {rows} {context} id="id" onopen={closer} />
    {/key}
  </section>
{:else}
  <p class="empty" role="status">Reading the recording</p>
{/if}
