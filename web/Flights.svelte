<script module>
  import { duration, moment } from "./lib.svelte.js";

  /** Draw a state as text with a mark, so that color is not the only sign. */
  export function stateCell({ value }) {
    const cell = document.createElement("span");
    cell.className = `state ${value}`;
    cell.textContent = value;
    return cell;
  }

  export function flightCell({ value }) {
    if (value == null) return "";
    const cell = document.createElement("a");
    cell.href = `/${value}`;
    cell.textContent = value;
    return cell;
  }

  /** The options of a command are quiet, but there, because runs may differ in nothing else. */
  export function titleCell({ value, data }) {
    const cell = document.createElement("span");
    const [what, ...how] = value.split(/(?= --[a-z]| \(--)/);
    const rest = document.createElement("span");
    rest.className = "quiet";
    rest.textContent = how.join("");
    cell.append(what, rest);
    cell.title = data.command;
    return cell;
  }

  function perfettoCell({ data }) {
    if (!data.recorded) return "";
    const cell = document.createElement("a");
    cell.href = `/${data.flight}/perfetto`;
    cell.target = "_blank";
    cell.textContent = "Perfetto";
    return cell;
  }

  const text = { filter: "agTextColumnFilter" };
  export const FLIGHT = { field: "flight", headerName: "Flight", filter: "agNumberColumnFilter", cellClass: "number", cellRenderer: flightCell };
  const COLUMNS = [
    FLIGHT,
    { field: "state", headerName: "State", ...text, cellRenderer: stateCell },
    { field: "submitted", headerName: "Submitted", ...text, cellClass: "number", valueFormatter: ({ value }) => moment(value) },
    { field: "seconds", headerName: "Duration", filter: "agNumberColumnFilter", cellClass: "number right", headerClass: "ag-right-aligned-header", valueFormatter: ({ value }) => duration(value) },
    { colId: "recording", headerName: "Recording", valueGetter: ({ data }) => data.recorded, cellRenderer: perfettoCell, filter: false },
    { field: "project", headerName: "Project", ...text },
    { field: "title", headerName: "Command", ...text, cellClass: "code", minWidth: 280, flex: 2, suppressAutoSize: true, cellRenderer: titleCell },
    { field: "about", headerName: "Note or result", ...text, minWidth: 180, flex: 1, suppressAutoSize: true },
    { field: "agent", headerName: "Agent", ...text },
    { field: "branch", headerName: "Branch", ...text, minWidth: 90, flex: 0.6, suppressAutoSize: true },
  ];
</script>

<script>
  import Grid from "./Grid.svelte";
  import { go } from "./lib.svelte.js";

  let { found } = $props();
  let filter = $state("");
  let chosen = $state.raw([]);
  let grid = $state();
  let rows = $derived(
    found?.flights
      .filter((flight) => flight.parent == null)
      .map((flight) => ({ ...flight, about: flight.note || flight.result })),
  );
  // The first one is the base, so the older one comes first.
  let names = $derived(chosen.map((row) => row.flight).toSorted((a, b) => a - b).join(","));
</script>

<div class="page">
  <header class="bar">
    <input
      type="search"
      placeholder="Filter flights"
      aria-label="Filter flights"
      bind:value={filter}
    />
    {#if chosen.length > 1}
      <button class="primary" onclick={() => go(`/${names}`)}>
        Compare {names.replaceAll(",", ", ")}
      </button>
      <button onclick={() => grid.clear()}>Clear</button>
    {/if}
  </header>
  {#if rows}
    <Grid
      bind:this={grid}
      label="Flights"
      columns={COLUMNS}
      {rows}
      id="flight"
      {filter}
      several
      onselect={(rows) => (chosen = rows)}
      onopen={(row) => go(`/${row.flight}`)}
    />
  {/if}
</div>
