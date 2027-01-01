<script>
  import Chart from "./Chart.svelte";
  import { flightCell } from "./Flights.svelte";
  import Grid from "./Grid.svelte";
  import { get, isNumber, link } from "./lib.svelte.js";
  import { show } from "./value.js";

  /** found: an answer as the server gives it. flight: the flight of a row that does not name one. */
  let { found, flight = "", view = "", chart = "" } = $props();
  let chosen = $state(null);
  $effect(() => {
    found;
    chosen = null;
  });

  let columns = $derived(
    found.columns.map((name, i) => ({
      field: name,
      headerName: name,
      headerTooltip: found.types[i],
      filter: isNumber(found.types[i]) ? "agNumberColumnFilter" : "agTextColumnFilter",
      cellClass: isNumber(found.types[i]) ? "number right" : "",
      headerClass: isNumber(found.types[i]) ? "ag-right-aligned-header" : "",
      ...(name === "flight" ? { cellRenderer: flightCell } : { valueFormatter: ({ value }) => show(value) }),
      cellClassRules: { missing: ({ value }) => value == null },
    })),
  );
  let rows = $derived(
    found.rows.map((row, id) => Object.fromEntries([["\0id", id], ...row.map((value, i) => [found.columns[i], value])])),
  );
  let row = $derived(chosen == null ? null : rows[chosen]);
  let start = $state(null);
  // A time of a row leads to the same moment in Perfetto. The server knows when the flight began.
  let place = $derived.by(() => {
    const number = row?.flight ?? flight;
    if (!row || row.start_ns == null || !/^\d+$/.test(number)) return null;
    return { number, from: Number(row.start_ns), to: Number(row.end_ns ?? row.start_ns) };
  });
  $effect(() => {
    if (!place) return;
    const { number, from, to } = place;
    get(number).then(({ started_ns }) => (start = { number, from: (from - started_ns) / 1e9, to: (to - started_ns) / 1e9 }));
  });
  const readable = (value) => (value != null && typeof value === "object" ? JSON.stringify(value, null, 2) : show(value));
</script>

{#if view === "chart"}
  <Chart
    columns={found.columns.map((name, i) => ({ name, type: found.types[i] }))}
    {rows}
    {chart}
  />
{:else}
  <div class="split">
    <Grid
      label="Result"
      {columns}
      {rows}
      id={"\0id"}
      selected={chosen}
      onopen={(data) => (chosen = chosen === data["\0id"] ? null : data["\0id"])}
    />
    {#if row}
      <aside class="detail" aria-label="Row">
        <div class="bar">
          {#if place && start?.number === place.number}
            <a
              class="button"
              target="_blank"
              href={link(place.number, "perfetto", { at: `${start.from}-${start.to}` })}
            >
              Show in Perfetto
            </a>
            {#if start.to > start.from}
              <a
                class="button"
                target="_blank"
                href={link(place.number, "perfetto", { from: start.from, to: start.to })}
              >
                Show with cores
              </a>
            {/if}
          {/if}
          <button class="close" onclick={() => (chosen = null)}>Close</button>
        </div>
        <dl>
          {#each found.columns as name (name)}
            <dt class="code">{name}</dt>
            <dd class={["code", { missing: row[name] == null }]}>{readable(row[name])}</dd>
          {/each}
        </dl>
      </aside>
    {/if}
  </div>
{/if}
