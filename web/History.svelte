<script>
  import {get, address, grid} from "./views.js";
  let {name, at} = $props();
  const all = $derived(name === "all");
  const offset = $derived(Math.max(0, Number.parseInt(at.offset) || 0));
  const size = 50;
  const href = (offset) => address(name, {view:"history",offset,q:at.q??""});
  async function ask(sql) {
    const result = await get(`/api/${name}/query?${new URLSearchParams({sql})}`);
    return result.rows.map(row => Object.fromEntries(result.columns.map((k,i)=>[k,row[i]])));
  }
  let selected = $state.raw(null);
  const entries = $derived(ask(`SELECT ${all ? "flight," : ""} asked_realtime_ns, "by", sql, parameters, round(ms, 2) AS ms, row_count, more, error
    FROM queries WHERE contains(lower(concat_ws(' ', sql, "by", error)), lower('${(at.q ?? "").replaceAll("'", "''")}')) ORDER BY asked_realtime_ns DESC LIMIT ${size+1} OFFSET ${offset}`));
  function resultTable(node, answer) {
    const rows = JSON.parse(answer.rows ?? "[]", (_,v,ctx) => typeof v === "number" && Number.isInteger(v) && !Number.isSafeInteger(v) ? ctx?.source ?? v : v);
    const table = grid(node,rows.map(row=>Object.fromEntries(answer.columns.map((c,i)=>[c,row[i]]))),{maxHeight:"45vh"});
    return ()=>table.destroy();
  }
  async function result(item) {
    const flight = all ? `flight = ${item.flight} AND` : "";
    const [answer] = await ask(`SELECT columns, rows FROM queries WHERE ${flight} asked_realtime_ns = ${item.asked_realtime_ns}`);
    return answer;
  }
</script>

<form action={address(name)} method="get">
  <input type="hidden" name="view" value="history" />
  <input
    aria-label="Search history"
    type="search"
    name="q"
    placeholder="SQL, agent, error"
    value={at.q ?? ""}
  />
  <button>Search</button>
</form>
{#await entries}
  <small>Loading…</small>
{:then items}
  {#each items.slice(0, size) as item}
    <details
      class="question card"
      open={selected === item}
      ontoggle={(e) => {
        if (e.currentTarget.open) selected = item;
        else if (selected === item) selected = null;
      }}
    >
      <summary>
        <small>
          {#if all}Flight {item.flight} ·{/if}{new Date(
            Number(item.asked_realtime_ns) / 1e6,
          ).toLocaleString()}
          · {item.by || "–"} ·
          {item.error ? "Failed" : (item.row_count ?? "–") + (item.more ? "+" : "") + " rows"} ·
          {item.ms ?? "–"} ms
        </small>
        <code>{item.sql}</code>
      </summary>
      <a href={address(item.flight ?? name)}>Flight {item.flight ?? name}</a>
      {#if item.parameters}
        <pre>{item.parameters}</pre>
      {:else if /^\s*(select|from|with|show|describe|[a-z_]+$)/i.test(item.sql)}
        <a href={address(item.flight ?? name, { view: "data", sql: item.sql })}>Run again</a>
      {/if}
      {#if item.error}
        <pre class="bad">{item.error}</pre>
      {:else if selected === item}
        {#await result(item) then answer}
          {#if answer?.rows && answer.columns}
            <div {@attach (node) => resultTable(node, answer)}></div>
          {:else}
            <small>No saved result</small>
          {/if}
        {:catch e}
          <pre>{e.message}</pre>
        {/await}
      {/if}
    </details>
  {:else}
    <small>No queries</small>
  {/each}
  {#if offset}<a href={href(offset - size)}>Newer</a>{/if}
  {#if items.length > size}<a href={href(offset + size)}>Older</a>{/if}
{:catch e}
  <pre class="bad">{e.message}</pre>
{/await}
