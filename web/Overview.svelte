<script>
  import { duration, get, link, short } from "./lib.svelte.js";
  import Comparison from "./Comparison.svelte";
  import { stateCell } from "./Flights.svelte";
  import Grid from "./Grid.svelte";
  import { go } from "./lib.svelte.js";
  import Work from "./Work.svelte";

  let { names, flight } = $props();
  let tables = $state.raw([]);
  let output = $state("");

  let compared = $derived(!flight || flight.trials.some((trial) => trial.variant && trial.variant !== "base"));
  let failed = $derived(["failed", "hung", "stopped", "lost"].includes(flight?.state));
  $effect(() => {
    if (flight) get(`${names}/tables`).then((found) => (tables = found), () => {});
  });
  $effect(() => {
    if (failed && flight.output)
      get(`${names}/output`).then((text) => (output = text.trimEnd().split("\n").slice(-15).join("\n")), () => {});
  });

  let facts = $derived(
    flight
      ? [
          ["Command", short(flight.command) === flight.command ? "" : flight.command, "code"],
          ["Directory", flight.directory, "code"],
          ["Branch", flight.branch, "code"],
          ["Result", compared ? "" : flight.result],
          ["Recorded", flight.record === "off" ? "" : flight.record],
          ["Worker", reuse(flight.worker && JSON.parse(flight.worker))],
          ["Variables", Object.entries(flight.environment).map((pair) => pair.join("=")).join("\n"), "code"],
          ["Folder", flight.path, "code"],
        ].filter(([, value]) => value)
      : [],
  );
  function reuse(worker) {
    if (!worker) return "";
    const weights = worker.weights_reused == null ? "" : `, weights ${worker.weights_reused} reused and ${worker.weights_loaded} loaded`;
    return `mesh ${worker.mesh_reused == null ? "unknown" : worker.mesh_reused ? "reused" : "opened"}${weights}`;
  }
  let columns = $derived([
    { field: "flight", headerName: "Flight", cellClass: "number" },
    { field: "state", headerName: "State", cellRenderer: stateCell },
    { field: "variant", headerName: "Variant", cellClass: "code" },
    { field: "round", headerName: "Round", cellClass: "number right", headerClass: "ag-right-aligned-header" },
    { field: "seconds", headerName: "Duration", cellClass: "number right", headerClass: "ag-right-aligned-header", valueFormatter: ({ value }) => duration(value) },
    ...(compared ? [] : [{ field: "command", headerName: "Command", cellClass: "code", valueFormatter: ({ value }) => short(value) }]),
    { field: "result", headerName: "Result", flex: 1, minWidth: 240 },
  ]);
  let broken = $derived(compared && flight ? flight.trials.filter((trial) => trial.state === "failed" || trial.state === "hung") : []);
  const kind = (line) =>
    /^(diff |@@)/.test(line) ? "place" : /^\+(?!\+\+)/.test(line) ? "added" : /^-(?!--)/.test(line) ? "removed" : "";
  let mine = $derived(tables.filter((table) => table.source !== "tt-pilot" && !table.empty));
</script>

{#each broken as trial (trial.flight)}
  <p class="failed">
    <a href="/{trial.flight}">{trial.flight}</a> <span class="code">{trial.variant}</span>
    {trial.result}
  </p>
{/each}
{#if compared}<Comparison {names} />{/if}
{#if flight?.recorded && flight.state !== "running"}<Work {names} />{/if}
{#if flight}
  {#if flight.hang}<pre class="problem">{flight.hang}</pre>{/if}
  {#if output}<pre class="tail" aria-label="Last output">{output}</pre>{/if}
  {#if flight.trials.length}
    <div class="inset" style:height="{Math.min(flight.trials.length, 12) * 28 + 36}px">
      <Grid
        label="Flights in this one"
        {columns}
        rows={flight.trials}
        id="flight"
        onopen={(row) => go(`/${row.flight}`)}
      />
    </div>
  {/if}
  {#if mine.length}
    <ul class="chips" aria-label="Tables of the workload">
      {#each mine as table (table.name)}
        <li>
          <a
            class="code"
            href={link(names, "tables", { sql: `FROM ${table.name}` })}
            title={table.about}
          >
            {table.name}
          </a>
        </li>
      {/each}
    </ul>
  {/if}
  <dl>
    {#each facts as [name, value, kind] (name)}
      <dt>{name}</dt>
      <dd class={kind}>{value}</dd>
    {/each}
  </dl>
  {#if flight.source_diff}
    <details open={flight.source_diff.length < 20000}>
      <summary>Source changes</summary>
      <pre
        class="diff"
      >{#each flight.source_diff.split("\n") as line}<span class={kind(line)}>{line}
</span>{/each}</pre>
    </details>
  {/if}
{/if}
