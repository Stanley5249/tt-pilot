<script lang="ts">
  import { onMount, tick } from "svelte";
  import { RefreshCw, Search, ExternalLink } from "@lucide/svelte";
  import { read, params, duration, interval, type Flight, type EventRow } from "./api";
  import SavedResult from "./SavedResult.svelte";
  const historyPage = location.pathname === "/history";
  let flights = $state.raw<Flight[]>([]);
  let events = $state.raw<EventRow[]>([]);
  const filter = historyPage ? "source" : "project";
  let q = $state(params.get("q") ?? "");
  let choice = $state(params.get(filter) ?? "");
  let busy = $state(false);
  let error = $state("");
  let scroller: HTMLDivElement;
  const date = new Intl.DateTimeFormat("en-GB", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  function group(items: EventRow[]) {
    const command = items.find((e) => e.kind === "command");
    const { command_id: id, agent, source } = items[0];
    const action = command?.action || items.find((e) => e.action)?.action;
    const label = agent || source || (action === "server" ? "Server" : command ? "CLI" : "Unknown");
    const request = items.find((e) => e.request)?.request;
    const title = [action || items[0].kind, request].filter(Boolean).join(" ");
    const ids = [...new Set(items.flatMap((e) => (e.flight ? [e.flight] : [])))];
    const count = items.filter((e) => e.sql).length;
    const failed = items.some((e) => e.error || e.exit_code);
    const outcome = failed
      ? "Failed"
      : command?.exit_code === 0
        ? "Completed"
        : count
          ? "SQL recorded"
          : "Recorded";
    return {
      id,
      agent,
      label,
      title,
      ids,
      count,
      failed,
      outcome,
      items: items.toReversed(),
      started: Math.min(...items.map((e) => e.started)),
      text: [title, label, ...ids, ...items.flatMap((e) => [e.sql, e.error])].join(" "),
    };
  }
  const groups = $derived(
    [...Map.groupBy(events, (e) => e.command_id).values()]
      .map(group)
      .sort((a, b) => b.started - a.started),
  );
  const options = $derived.by(() => {
    if (historyPage)
      return new Map([
        ["agents", "Agents only"],
        ...[...new Set(groups.map((g) => g.label))].sort().map((n) => [n, n] as const),
      ]);
    const projects = new Map(flights.map((f) => [f.repository || f.project, f.project]));
    const names = [...projects.values()];
    return new Map(
      [...projects]
        .sort((a, b) => a[1].localeCompare(b[1]))
        .map(([k, n]) => [k, names.indexOf(n) === names.lastIndexOf(n) ? n : k]),
    );
  });
  const words = $derived(q.trim().toLowerCase().split(/\s+/));
  function matches(text: string) {
    const lower = text.toLowerCase();
    return words.every((w) => lower.includes(w));
  }
  const runs = $derived(
    flights.filter(
      (f) => (!choice || choice === (f.repository || f.project)) && matches(JSON.stringify(f)),
    ),
  );
  const activity = $derived(
    groups.filter(
      (g) => (!choice || (choice === "agents" ? g.agent : g.label === choice)) && matches(g.text),
    ),
  );
  const total = $derived(historyPage ? groups.length : flights.length);
  const count = $derived(historyPage ? activity.length : runs.length);
  $effect(() => {
    const search = new URLSearchParams();
    if (q) search.set("q", q);
    if (choice) search.set(filter, choice);
    history.replaceState(history.state, "", location.pathname + (search.size ? "?" + search : ""));
  });
  async function refresh() {
    if (busy) return;
    busy = true;
    try {
      if (historyPage) events = await read("/activity");
      else flights = await read("/flights");
      error = "";
    } catch (e) {
      error = String(e);
    } finally {
      busy = false;
    }
  }
  onMount(() => {
    const saved = history.state;
    void refresh().then(async () => {
      await tick();
      if (saved) {
        scroller.scrollTop = saved.top;
        scroller.scrollLeft = saved.left;
      }
    });
    if (historyPage) return;
    const timer = setInterval(() => {
      if (!document.hidden && !scroller.contains(document.activeElement)) void refresh();
    }, 2000);
    return () => clearInterval(timer);
  });
  function remember() {
    history.replaceState({ top: scroller.scrollTop, left: scroller.scrollLeft }, "");
  }
</script>

<svelte:window onpagehide={remember} />
<header class="toolbar">
  <h1>{historyPage ? "History" : "Flights"}</h1>
  <span class="result-count">{count === total ? total : count + " of " + total}</span>
  <label class="search">
    <Search size={16} /><input
      type="search"
      aria-label="Search"
      placeholder={
        historyPage ? "Search flights, requests and SQL" : "Search commands, notes and results"
      }
      bind:value={q}
    />
  </label>
  <select aria-label={historyPage ? "Source" : "Project"} bind:value={choice}>
    <option value="">{historyPage ? "All sources" : "All projects"}</option>
    {#if choice && !options.has(choice)}<option value={choice}>{choice}</option>{/if}
    {#each options as [key, name] (key)}<option value={key}>{name}</option>{/each}
  </select>
  {#if historyPage}
    <button onclick={refresh} aria-disabled={busy} aria-busy={busy}>
      <RefreshCw size={14} />Refresh
    </button>
  {/if}
</header>
{#if error}<p role="alert">{error}</p>{/if}
<div class="listing" bind:this={scroller}>
  {#if historyPage}
    <table>
      <thead>
        <tr>
          <th>Started</th>
          <th>Source</th>
          <th>Command or request</th>
          <th>Flight</th>
          <th data-type="number">SQL events</th>
          <th>Outcome</th>
        </tr>
      </thead>
      <tbody>
        {#each activity as g (g.id)}
          <tr>
            <td class="timestamp">{date.format(g.started)}</td>
            <td>{g.label}</td>
            <td class="command-cell">
              <details>
                <summary>
                  <code>{g.title.length > 120 ? g.title.slice(0, 120) + "…" : g.title}</code>
                </summary>
                {#if g.title.length > 120}<pre>{g.title}</pre>{/if}
                {#each g.items as e (e.id)}
                  {#if e.sql}
                    <p class="annotation">
                      #{e.id} · {e.kind} {e.elapsed_ms != null ? " · " + e.elapsed_ms + " ms" : ""}
                      {e.row_count != null ? " · " + e.row_count + " rows" : ""}
                    </p>
                    <pre>{e.sql}</pre>
                    {#if e.row_count && e.kind === "query"}<SavedResult id={e.id} />{/if}
                  {/if}
                  {#if e.error}<p role="alert">{e.error}</p>{/if}
                {/each}
                <pre>tt-pilot query history "FROM history WHERE command_id = '{
                    g.id
                  }' ORDER BY id"</pre>
              </details>
            </td>
            <td>
              {#each g.ids as id (id)}
                {#if /^\d+$/.test(id)}<a href={"/" + id}>#{id}</a>{:else}{id}{/if}
              {/each}
            </td>
            <td data-type="number">{g.count}</td>
            <td data-error={g.failed || undefined}>{g.outcome}</td>
          </tr>
        {/each}
      </tbody>
    </table>
  {:else}
    <table>
      <thead>
        <tr>
          <th>Flight</th>
          <th>Started</th>
          <th data-type="number">Length</th>
          <th>Project</th>
          <th>Command</th>
          <th>Result or longest waits</th>
        </tr>
      </thead>
      <tbody>
        {#each runs as f (f.flight)}
          <tr>
            <td><a href={"/" + f.flight}>#{f.flight}</a></td>
            <td class="timestamp">{date.format(f.started)}</td>
            <td data-type="number">
              {f.status === "collector died" ? "" : duration(f.seconds * 1000)}
              {#if f.status !== "complete"}
                <div
                  data-error={["failed", "hung", "collector died"].includes(f.status) || undefined}
                >
                  {f.status}
                </div>
              {/if}
            </td>
            <td title={f.directory}>{f.project}</td>
            <td class="command-cell">
              <a href={"/" + f.flight} title={f.command}><code>{f.title}</code></a>
              {#if f.note}<div class="annotation">{f.note}</div>{/if}
            </td>
            <td class="waits">
              {#if f.hung}<a data-error href={"/" + f.flight + "/hang"}>Hang report</a>{/if}
              {#if f.result}
                {f.result}
              {:else}
                {#each f.moments?.slice(0, 3) ?? [] as m, i (i)}
                  <div>
                    <a
                      target="_blank"
                      href={interval(f.flight, f.started_ns, m.start_ns, m.end_ns)}
                    >
                      {m.chip == null ? "" : "Chip " + m.chip + " · "}{m.what}
                      <b>{duration(m.ms)}</b> <ExternalLink size={12} />
                    </a>
                    {#if m.usual_ms != null && m.usual_ms < 0.9 * m.ms}
                      <span class="annotation">usually {duration(m.usual_ms)}</span>
                    {/if}
                  </div>
                {:else}
                  <span class="annotation">
                    {f.status === "running"
                      ? "Running"
                      : !f.recorded
                        ? "No device records"
                        : f.moments
                          ? "No waits"
                          : "Open flight to inspect"}
                  </span>
                {/each}
              {/if}
            </td>
          </tr>
        {/each}
      </tbody>
    </table>
  {/if}
  {#if !count && !error}
    <p class="empty">
      {busy
        ? "Loading…"
        : total
          ? "No matches. Try another search."
          : historyPage
            ? "No history yet."
            : "No flights yet."}
    </p>
  {/if}
</div>
{#if historyPage}
  <p class="history-note">
    Latest 500 events grouped by invocation. Agent labels come from environment markers. Unmarked
    activity may also come from agents.
  </p>
{/if}
