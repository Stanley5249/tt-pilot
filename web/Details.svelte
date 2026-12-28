<script>
  import { duration, get, go, link, moment } from "./lib.svelte.js";
  import { commandCell, stateCell } from "./Flights.svelte";
  import Grid from "./Grid.svelte";

  /** Where a flight came from, what it wrote and what it started. */
  let { names, flight, compared } = $props();
  let tables = $state.raw([]);
  $effect(() => {
    get(`${names}/tables`).then((found) => (tables = found), () => {});
  });

  let facts = $derived(
    [
          ["Command", flight.command, "code"],
          ["Submitted", [moment(flight.submitted), flight.agent && `by ${flight.agent}`].filter(Boolean).join(" ")],
          ["Commit", flight.commit && `${flight.commit}${flight.dirty ? " with edits" : ""}`, "code"],
          ["Directory", flight.directory, "code"],
          ["Branch", flight.branch, "code"],
          ["Result", compared ? "" : flight.result],
          ["Recorded", flight.record === "off" ? "" : flight.record],
          ["Worker", reuse(flight.worker && JSON.parse(flight.worker))],
          ["Variables", Object.entries(flight.environment).map((pair) => pair.join("=")).join("\n"), "code"],
          ["Folder", flight.path, "code"],
    ].filter(([, value]) => value),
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
    ...(compared ? [] : [{ field: "command", headerName: "Command", cellClass: "code", cellRenderer: commandCell }]),
    { field: "result", headerName: "Result", flex: 1, minWidth: 240 },
  ]);
  const kind = (line) =>
    /^(diff |@@)/.test(line) ? "place" : /^\+(?!\+\+)/.test(line) ? "added" : /^-(?!--)/.test(line) ? "removed" : "";
  let mine = $derived(tables.filter((table) => table.source !== "tt-pilot" && !table.empty));
</script>

{#if flight.trials.length}
  <div class="inset">
    <Grid
      whole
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
    <pre class="diff">{#each flight.source_diff.split("\n") as line}<span class={kind(line)}>{line}
</span>{/each}</pre>
  </details>
{/if}
