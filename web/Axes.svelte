<script module>
  import { isNumber } from "./lib.svelte.js";

  /** The columns that a chart draws. chart: the text "x,y,color" from the address. */
  export function axes(columns, chart) {
    const names = columns.map((column) => column.name);
    const numbers = columns.filter((column) => isNumber(column.type)).map((column) => column.name);
    const [x, y, color] = (chart || "").split(",");
    const words = names.filter((name) => !numbers.includes(name) && name !== "flight");
    const plain = numbers.filter((name) => name !== "flight");
    const first = names.includes(x) ? x : (words[0] ?? plain[0] ?? names[0]);
    // Our tables name a duration by its unit. A query usually ends with what it is about.
    const value = ["ns", "us", "ms"].find((name) => plain.includes(name) && name !== first) ?? plain.findLast((name) => name !== first);
    return {
      names,
      numbers,
      x: first,
      y: names.includes(y) ? y : (value ?? numbers[0]),
      color: names.includes(color) ? color : "",
    };
  }
</script>

<script>
  let { columns, chart, onchart } = $props();
  let picked = $derived(axes(columns, chart));
  const pick = (change) => {
    const { x, y, color } = { ...picked, ...change };
    onchart([x, y, color].join(","));
  };
</script>

{#each
  [
    ["By", "x", picked.names],
    ["Value", "y", picked.numbers],
    ["Color", "color", ["", ...picked.names]],
  ] as [title, key, options] (key)
}
  <label>
    {title}
    <select value={picked[key]} onchange={(event) => pick({ [key]: event.currentTarget.value })}>
      {#each options as option (option)}<option value={option}>{option || "none"}</option>{/each}
    </select>
  </label>
{/each}
