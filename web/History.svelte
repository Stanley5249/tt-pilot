<script>
  import { FLIGHT } from "./Flights.svelte";
  import Grid from "./Grid.svelte";
  import { address, get, go, link, moment, brief } from "./lib.svelte.js";
  import Result from "./Result.svelte";

  /** names: whose history. flights: rows of the page of all flights, which stand between the questions. */
  let { names, flights, active } = $props();
  let lines = $state.raw(null);
  let problem = $state("");
  let filter = $state("");
  let full = $state.raw(null);
  let query = $state("");
  $effect(() => {
    if (active) query = address.query;
  });
  let chosen = $derived(new URLSearchParams(query).get("asked"));
  const path = (asked) => (names === "all" ? "/history" : `/${names}/history`) + (asked ? `?asked=${asked}` : "");

  $effect(() => {
    if (active) get(`${names}/history`).then((found) => (lines = found), (error) => (problem = error.message));
  });
  $effect(() => {
    const id = chosen;
    full = null;
    if (id) get(`${names}/history?asked=${id}`).then((found) => id === chosen && (full = found), (error) => (problem = error.message));
  });

  const words = (list) => list?.map((word) => (/\s/.test(word) ? JSON.stringify(word) : word)).join(" ") ?? "";
  const answer = (line) => (line.error ? line.error.split("\n")[0] : line.row_count == null ? "" : `${line.more ? "more than " : ""}${line.row_count} rows`);
  let rows = $derived(
    lines && [
      ...lines.map((line) => ({
        id: String(line.asked_realtime_ns),
        when: line.asked,
        agent: line.agent,
        session: line.session?.slice(0, 8),
        flight: line.flight,
        action: line.command,
        text: line.sql ?? words(line.arguments),
        answer: answer(line),
        failed: Boolean(line.error),
      })),
      ...flights.map((flight) => ({
        id: `flight ${flight.flight}`,
        when: flight.submitted,
        agent: flight.agent,
        session: flight.session?.slice(0, 8),
        flight: flight.flight,
        action: "flight",
        text: brief(flight.command).join(""),
        answer: [flight.state, flight.result].filter(Boolean).join(": "),
        failed: ["failed", "hung", "lost"].includes(flight.state),
      })),
    ].sort((a, b) => (a.when < b.when ? 1 : -1)),
  );
  const text = { filter: "agTextColumnFilter" };
  let columns = $derived([
    { field: "when", headerName: "Time", cellClass: "number", ...text, valueFormatter: ({ value }) => moment(value) },
    ...(names === "all" ? [FLIGHT] : []),
    { field: "action", headerName: "Action", ...text },
    { field: "text", headerName: "Command or SQL", cellClass: "code", minWidth: 320, flex: 3, suppressAutoSize: true, ...text },
    { field: "answer", headerName: "Answer", minWidth: 160, flex: 1, suppressAutoSize: true, ...text, cellClassRules: { failed: ({ data }) => data.failed } },
    { field: "agent", headerName: "Agent", ...text },
    { field: "session", headerName: "Session", cellClass: "code", ...text },
  ]);
  let subject = $derived(full?.flights?.length ? full.flights.join(",") : (full?.flight ?? "all"));
  let rowsOf = $derived(full?.columns && { ...full, types: full.types ?? full.columns.map(() => ""), rows: typeof full.rows === "string" ? JSON.parse(full.rows) : (full.rows ?? []) });
  let session = $derived(lines?.find((line) => String(line.asked_realtime_ns) === chosen)?.session);
</script>

<div class="page">
  <header class="bar">
    <input
      type="search"
      placeholder="Filter history"
      aria-label="Filter history"
      bind:value={filter}
    />
    {#if session}
      <button
        aria-pressed={filter === session.slice(0, 8)}
        onclick={() => (filter = filter ? "" : session.slice(0, 8))}
      >
        {filter ? "All sessions" : "Only this session"}
      </button>
    {/if}
  </header>
  {#if problem}<p class="problem" role="alert">{problem}</p>{/if}
  {#if rows}
    <div class="split">
      <Grid
        label="History"
        {columns}
        {rows}
        id="id"
        {filter}
        selected={chosen}
        onopen={(row) =>
          row.action === "flight"
            ? go(`/${row.flight}`)
            : go(path(row.id === chosen ? "" : row.id), { replace: Boolean(chosen) })
        }
      />
      {#if chosen && full}
        <aside class="evidence" aria-label="Answer">
          <div class="bar">
            {#if full.sql}
              <a class="button" href={link(subject, "tables", { sql: full.sql })}>Open in Tables</a>
            {/if}
            <span class="quiet number">{full.ms} ms</span>
            <button class="close" onclick={() => go(path(""), { replace: true })}>Close</button>
          </div>
          <pre class="question">{full.sql ?? `${full.command} ${words(full.arguments)}`}</pre>
          {#if full.error}<pre class="problem">{full.error}</pre>{/if}
          {#if full.printed}<pre class="output">{full.printed}</pre>{/if}
          {#if rowsOf?.columns.length}<Result found={rowsOf} flight={String(subject)} />{/if}
        </aside>
      {/if}
    </div>
  {/if}
</div>
