<script module>
  // Answers of this visit, so that going back asks nothing again.
  const answers = new Map();
</script>

<script>
  import Axes from "./Axes.svelte";
  import Editor from "./Editor.svelte";
  import { address, get, go, link } from "./lib.svelte.js";
  import Result from "./Result.svelte";

  let { names, active } = $props();
  let tables = $state.raw(null);
  let query = $state(new URLSearchParams(location.search));
  let sql = $state("");
  let found = $state.raw(null);
  let problem = $state("");
  let busy = $state(false);
  let expanded = $state("");

  $effect(() => {
    get(`${names}/tables`).then((list) => (tables = list), (error) => (problem = error.message));
  });
  $effect(() => {
    if (active) query = new URLSearchParams(address.query);
  });
  let asked = $derived(query.get("sql") ?? "");
  let view = $derived(query.get("view") ?? "");
  $effect(() => {
    if (!asked) return;
    sql = asked;
    ask(asked);
  });

  async function ask(text, again = false) {
    const key = `${names}\n${text}`;
    const known = again ? null : answers.get(key);
    if (known) {
      found = known;
      problem = "";
      return;
    }
    busy = true;
    try {
      const answer = await get(`${names}/query?${new URLSearchParams({ sql: text })}`);
      answers.set(key, answer);
      if (text === asked) {
        found = answer;
        problem = "";
      }
    } catch (error) {
      if (text === asked) problem = error.message;
    } finally {
      busy = false;
    }
  }
  function run() {
    const text = sql.trim();
    if (!text) return;
    if (text === asked) ask(text, true);
    else go(link(names, "tables", { sql: text, view }));
  }
  const change = (more) => go(link(names, "tables", { sql: asked, view, chart: query.get("chart"), ...more }), { replace: true });

  let groups = $derived.by(() => {
    const full = (tables ?? []).filter((table) => !table.empty);
    return [
      ["Workload", full.filter((table) => table.source === "workload")],
      ["Serving", full.filter((table) => table.source === "serving")],
      ["tt-pilot", full.filter((table) => table.source === "tt-pilot")],
      ["Empty", (tables ?? []).filter((table) => table.empty)],
    ].filter(([, list]) => list.length);
  });
  let schema = $derived(Object.fromEntries((tables ?? []).map((table) => [table.name, table.columns.map((c) => c.name)])));
  let shown = $derived(/^FROM (\w+)$/.exec(asked)?.[1]);
</script>

<div class="columns">
  <aside class="tables" aria-label="Tables">
    {#each groups as [title, list] (title)}
      <h2>{title}</h2>
      <ul>
        {#each list as table (table.name)}
          <li>
            <div class={["table", { chosen: shown === table.name, quiet: table.empty }]}>
              <a
                class="code"
                href={link(names, "tables", { sql: `FROM ${table.name}` })}
                title={table.about}
              >
                {table.name}
              </a>
              <button
                class="expand"
                aria-expanded={expanded === table.name}
                aria-label="Columns of {table.name}"
                onclick={() => (expanded = expanded === table.name ? "" : table.name)}
              ></button>
            </div>
            {#if expanded === table.name}
              <p class="quiet">{table.about}</p>
              <dl>
                {#each table.columns as column (column.name)}
                  <dt class="code" title={column.type}>{column.name}</dt>
                  <dd>{column.meaning ?? column.type.toLowerCase()}</dd>
                {/each}
              </dl>
            {/if}
          </li>
        {/each}
      </ul>
    {/each}
  </aside>
  <section class="answer">
    <Editor bind:value={sql} {schema} onrun={run} />
    <div class="bar">
      <button class="primary" onclick={run} disabled={!sql.trim()} title="Ctrl+Enter">Run</button>
      {#if found && !problem}
        <div class="choice" role="group" aria-label="View">
          <button aria-pressed={view !== "chart"} onclick={() => change({ view: "" })}>
            Table
          </button>
          <button aria-pressed={view === "chart"} onclick={() => change({ view: "chart" })}>
            Chart
          </button>
        </div>
        {#if view === "chart"}
          <Axes
            columns={found.columns.map((name, i) => ({ name, type: found.types[i] }))}
            chart={query.get("chart")}
            onchart={(chart) => change({ chart })}
          />
        {/if}
        <span class="quiet number" role="status">
          {busy
            ? "Running"
            : `${found.more ? "First " : ""}${found.row_count.toLocaleString()} rows in ${found.ms} ms`}
        </span>
      {:else if busy}
        <span class="quiet" role="status">Running</span>
      {/if}
    </div>
    {#if problem}
      <pre class="problem" role="alert">{problem}</pre>
    {:else if found}
      <Result {found} flight={names} {view} chart={query.get("chart")} />
    {/if}
  </section>
</div>
