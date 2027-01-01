<script>
  import * as Plot from "@observablehq/plot";
  import { axes } from "./Axes.svelte";

  /** columns: [{name, type}]. chart: the text "x,y,color" from the address. */
  let { columns, rows, chart } = $props();
  let box = $state();
  let width = $state(0);
  let height = $state(0);

  let picked = $derived(axes(columns, chart));

  $effect(() => {
    if (!box || !width || !picked.y) return;
    const { x, y, numbers } = picked;
    const color = picked.color || undefined;
    const channels = { x, y, ...(color && { stroke: color }) };
    /** @type {Plot.PlotOptions["color"]} */
    const scale = color && !numbers.includes(color)
      ? {
          type: "categorical",
          range: ["blue", "peach", "green", "mauve", "teal", "red", "pink", "yellow"].map((name) => `var(--${name})`),
          legend: true,
        }
      : { legend: Boolean(color) };
    const across = numbers.includes(x);
    // A bar for each row of a category, and else a point for each row.
    const marks = across
      ? [Plot.ruleY([0], { stroke: "var(--line)" }), Plot.dot(rows, { ...channels, stroke: color ?? "var(--blue)", r: rows.length > 500 ? 1.5 : 3, tip: true })]
      : [
          Plot.barX(rows, { x: y, y: x, fill: color ?? "var(--blue)", sort: { y: "-x", limit: 60 }, shapeRendering: "crispEdges", tip: true }),
          Plot.ruleX([0], { stroke: "var(--quiet)" }),
        ];
    const drawn = Plot.plot({
      width,
      height: across ? height : Math.max(height, Math.min(60, new Set(rows.map((row) => row[x])).size) * 22 + 60),
      marginLeft: across ? 70 : 220,
      ...(across ? { marginBottom: 40 } : { marginTop: 40 }),
      color: scale,
      x: { grid: true, ticks: width / 130, axis: across ? "bottom" : "top", label: across ? x : y },
      y: { grid: across, label: across ? y : null, tickFormat: across ? undefined : (text) => (String(text).length > 28 ? `${String(text).slice(0, 27)}…` : String(text)) },
      style: { background: "transparent", color: "var(--ink)", fontFamily: "inherit", fontSize: "12px" },
      marks,
    });
    box.replaceChildren(drawn);
    return () => drawn.remove();
  });
</script>

{#if picked.y}
  <div class="chart" bind:clientWidth={width} bind:clientHeight={height} bind:this={box}></div>
{:else}
  <p class="empty">A chart needs a column with numbers.</p>
{/if}
