<script>
  import * as Plot from "@observablehq/plot";
  import { isNumber } from "./lib.svelte.js";

  /** columns: [{name, type}]. chart: the text "x,y,color" from the address. */
  let { columns, rows, chart, onchart } = $props();
  let box = $state();
  let width = $state(0);
  let height = $state(0);

  let numbers = $derived(columns.filter((column) => isNumber(column.type)).map((column) => column.name));
  let names = $derived(columns.map((column) => column.name));
  let picked = $derived.by(() => {
    const [x, y, color] = (chart || "").split(",");
    const words = names.filter((name) => !numbers.includes(name) && name !== "flight");
    const plain = numbers.filter((name) => name !== "flight");
    const first = names.includes(x) ? x : (words[0] ?? plain[0] ?? names[0]);
    return {
      x: first,
      y: names.includes(y) ? y : (plain.findLast((name) => name !== first) ?? numbers[0]),
      color: names.includes(color) ? color : "",
    };
  });
  const pick = (change) => onchart(Object.values({ ...picked, ...change }).join(","));

  $effect(() => {
    if (!box || !width || !picked.y) return;
    const { x, y } = picked;
    const color = picked.color || undefined;
    const channels = { x, y, ...(color && { stroke: color }) };
    const scale = { legend: Boolean(color), scheme: "Observable10", range: undefined, ...(color && !numbers.includes(color) && { type: "categorical", range: ["blue", "peach", "green", "mauve", "teal", "red", "pink", "yellow"].map((name) => `var(--${name})`) }) };
    const across = numbers.includes(x);
    // A bar for each row of a category, and else a point for each row.
    const marks = across
      ? [Plot.ruleY([0], { stroke: "var(--line)" }), Plot.dot(rows, { ...channels, stroke: color ?? "var(--blue)", r: rows.length > 500 ? 1.5 : 3, tip: true })]
      : [
          Plot.barX(rows, { x: y, y: x, fill: color ?? "var(--blue)", sort: { y: "-x", limit: 60 }, tip: true }),
          Plot.ruleX([0], { stroke: "var(--quiet)" }),
        ];
    const drawn = Plot.plot({
      width,
      height: across ? height : Math.max(height, Math.min(60, new Set(rows.map((row) => row[x])).size) * 22 + 60),
      marginLeft: across ? 70 : 220,
      ...(across ? { marginBottom: 40 } : { marginTop: 40 }),
      color: scale,
      x: { grid: true, axis: across ? "bottom" : "top", label: across ? x : y },
      y: { grid: across, label: across ? y : null, tickFormat: across ? undefined : (text) => (String(text).length > 28 ? `${String(text).slice(0, 27)}…` : String(text)) },
      style: { background: "transparent", color: "var(--ink)", fontFamily: "inherit", fontSize: "12px" },
      marks,
    });
    box.replaceChildren(drawn);
    return () => drawn.remove();
  });
</script>

<div class="bar">
  {#each
    [
      ["By", "x", names],
      ["Value", "y", numbers],
      ["Color", "color", ["", ...names]],
    ] as [title, key, options] (key)
  }
    <label>
      {title}
      <select value={picked[key]} onchange={(event) => pick({ [key]: event.target.value })}>
        {#each options as option (option)}<option value={option}>{option || "none"}</option>{/each}
      </select>
    </label>
  {/each}
</div>
{#if numbers.length}
  <div class="chart" bind:clientWidth={width} bind:clientHeight={height} bind:this={box}></div>
{:else}
  <p class="empty">A chart needs a column with numbers.</p>
{/if}
