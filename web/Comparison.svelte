<script>
  import Grid from "./Grid.svelte";
  import { get } from "./lib.svelte.js";

  let { names } = $props();
  let rows = $state.raw(null);
  let problem = $state("");
  let by = $state("label");

  $effect(() => {
    get(`${names}/compare?by=${by}`).then(
      (found) => {
        rows = found.map((row, id) => ({ ...row, id }));
        problem = "";
      },
      (error) => (problem = error.message),
    );
  });

  const number = (digits, sign = false) => ({ value }) =>
    value == null ? "" : (sign && value > 0 ? "+" : "") + value.toLocaleString("en", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const right = { cellClass: "number right", headerClass: "ag-right-aligned-header" };
  const beyond = (row) => row.change_us != null && row.spread_us != null && Math.abs(row.change_us) > row.spread_us;

  /** Draw the change as a point, over a band as wide as runs of equal code differ. */
  function changeCell({ data, context }) {
    const cell = document.createElement("span");
    if (data.change_pct == null || !data.base_us) return cell;
    const at = (percent) => 50 + (48 * percent) / context.widest;
    cell.className = "change";
    if (data.spread_us != null) {
      const spread = (100 * data.spread_us) / data.base_us;
      const band = cell.appendChild(document.createElement("i"));
      band.style.cssText = `left:${at(-spread)}%;width:${at(spread) - at(-spread)}%`;
    }
    const point = cell.appendChild(document.createElement("b"));
    point.style.left = `${at(data.change_pct)}%`;
    if (beyond(data)) point.className = data.change_pct > 0 ? "slower" : "faster";
    return cell;
  }
  let context = $derived({ widest: Math.max(0.01, ...(rows ?? []).filter((row) => row.base_us).flatMap((row) => [Math.abs(row.change_pct ?? 0), (100 * (row.spread_us ?? 0)) / row.base_us])) });
  // One run of each side cannot tell how much equal code differs.
  let repeated = $derived(rows?.some((row) => row.spread_us != null));
  let columns = $derived([
    { field: "kind", headerName: "Kind" },
    { field: "name", headerName: "Name", cellClass: "code", minWidth: 160 },
    ...(new Set(rows?.map((row) => row.variant)).size > 1 ? [{ field: "variant", headerName: "Variant", cellClass: "code", maxWidth: 260 }] : []),
    { field: "base_us", headerName: "Base, us", ...right, valueFormatter: number(1) },
    { field: "new_us", headerName: "New, us", ...right, valueFormatter: number(1) },
    { field: "change_us", headerName: "Change, us", ...right, valueFormatter: number(1, true) },
    ...(repeated ? [{ field: "spread_us", headerName: "Spread, us", headerTooltip: "How much runs of equal code differ", ...right, valueFormatter: number(1) }] : []),
    { field: "change_pct", headerName: "Change, %", ...right, valueFormatter: number(2, true), cellClassRules: { quiet: ({ data }) => !beyond(data) } },
    { colId: "drawn", headerName: repeated ? "Change over spread" : `Change, up to ${context.widest.toFixed(1)}%`, cellRenderer: changeCell, sortable: false, filter: false, width: 220, minWidth: 160, flex: 1, suppressAutoSize: true },
    { field: "output", headerName: "Output" },
  ]);
</script>

{#if problem}
  <p class="problem" role="alert">{problem}</p>
{:else if rows?.length === 0}
  <p class="quiet">These flights share no trace, op or reported step.</p>
{:else if rows}
  <div class="bar">
    <label>
      Ops by
      <select bind:value={by}>
        <option>label</option>
        <option>outputs</option>
        <option>scope</option>
      </select>
    </label>
  </div>
  <div class="inset grow">
    <Grid label="Comparison" {columns} {rows} {context} id="id" />
  </div>
{/if}
