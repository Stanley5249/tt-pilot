<script>
  import { address, duration, get, link } from "./lib.svelte.js";
  import Details from "./Details.svelte";
  import History from "./History.svelte";
  import Output from "./Output.svelte";
  import Overview from "./Overview.svelte";
  import Tables from "./Tables.svelte";

  /** names: one flight, or several with commas between them. */
  let { names, active, refresh, flights } = $props();
  let one = $derived(!names.includes(",") && names !== "all");
  let flight = $state.raw(null);
  let problem = $state("");
  let tab = $derived((active && address.tab) || "");
  /** @type {Record<string, boolean>} */
  let opened = $state({});
  // Each tab goes back to its own address, with its query.
  let left = $state({});
  $effect(() => {
    if (active) {
      opened[tab] = true;
      left[tab] = address.query;
    }
  });

  async function load() {
    try {
      flight = await get(names);
      problem = "";
    } catch (error) {
      problem = error.message;
    }
  }
  let running = $derived(["waiting", "running"].includes(flight?.state));
  $effect(() => {
    if (one) load();
  });
  $effect(() => {
    if (!running || !active) return;
    const timer = setInterval(load, 2000);
    return () => clearInterval(timer);
  });

  let compared = $derived(!one || Boolean(flight?.trials.some((trial) => trial.variant && trial.variant !== "base")));
  let worked = $derived(Boolean(flight?.recorded) && !running);
  // Lists that scroll fill the page, so that the wheel moves one thing. The details then have a tab of their own.
  let full = $derived(compared || worked);

  let tabs = $derived(
    one
      ? [
          ["", "Overview"],
          ["tables", "Tables"],
          ["output", "Output"],
          ["history", "History"],
          ...(full ? [["details", "Details"]] : []),
        ]
      : [["", "Comparison"], ["tables", "Tables"], ["history", "History"]],
  );

  async function note(event) {
    const text = event.target.value.trim();
    if (text === flight.note) return;
    try {
      await get(`${names}/note`, { method: "PUT", body: text });
      flight = { ...flight, note: text };
      problem = "";
      refresh();
    } catch (error) {
      problem = error.message;
    }
  }
</script>

<div class="page">
  {#if !one}
    <ul class="several">
      {#each names.split(",") as name, i (name)}
        {const row = $derived(flights.find((flight) => String(flight.flight) === name))}
        <li class="facts">
          <a class="number" href="/{name}">{name}</a>
          {#if row}
            <span class="state {row.state}">{row.state}</span>
            <span class="number">{duration(row.seconds)}</span>
            {#if row.note}<span>{row.note}</span>{/if}
            <span class="code command">{row.title}</span>
          {/if}
          {#if i === 0}<span class="quiet">base</span>{/if}
        </li>
      {/each}
    </ul>
  {/if}
  {#if problem}<p class="problem" role="alert">{problem}</p>{/if}
  {#if flight || !one}
    <header class="strip">
      <div class="tabs" role="tablist">
        {#each tabs as [name, title] (name)}
          <a
            role="tab"
            aria-selected={tab === name}
            href={link(names, name) + (tab === name ? address.query : (left[name] ?? ""))}
          >
            {title}
          </a>
        {/each}
      </div>
      {#if one}
        <!-- Its wheel zooms and its keys move, so it gets a browser tab of its own. -->
        <form class="part" action={link(names, "perfetto")} target="_blank">
          <input
            name="from"
            type="number"
            min="0"
            step="any"
            placeholder="0"
            aria-label="From, s"
          />
          to
          <input
            name="to"
            type="number"
            min="0"
            step="any"
            placeholder={flight?.seconds?.toFixed(1)}
            aria-label="To, s"
          />
          s
          <button title="A short part shows every core and its waits">
            Perfetto
            <svg width="12" height="12" viewBox="0 0 12 12" role="img" aria-label="in a new tab">
              <path d="M4.5 2H2v8h8V7.5M7 2h3v3M10 2 5.5 6.5" />
            </svg>
          </button>
        </form>
      {/if}
      {#if flight}
        <div class="facts">
          <span class="state {flight.state}">
            {flight.state}{flight.exit_code ? `, exit code ${flight.exit_code}` : ""}
          </span>
          <span class="number">{duration(flight.seconds)}</span>
          {#if flight.parent}<a href="/{flight.parent}">part of {flight.parent}</a>{/if}
          {#if flight.variant}<span>{flight.variant}, round {flight.round}</span>{/if}
          <span class="code command" title={flight.command}>{flight.title}</span>
        </div>
        <input
          class="note"
          aria-label="Note"
          title={flight.note}
          placeholder={running ? "A note can be written after the end" : "Add a note"}
          disabled={running}
          value={flight.note}
          onchange={note}
          onkeydown={(event) => event.key === "Enter" && event.currentTarget.blur()}
        />
      {/if}
    </header>
    <div class="body">
      {#if opened[""]}
        <div hidden={tab !== ""} class={full ? "fill" : "scroll"}>
          <Overview {names} {flight} {compared} {worked} active={active && tab === ""} />
          {#if !full}<Details {flight} {compared} />{/if}
        </div>
      {/if}
      {#if opened.details && flight}
        <div hidden={tab !== "details"} class="scroll"><Details {flight} {compared} /></div>
      {/if}
      {#if opened.tables}
        <div hidden={tab !== "tables"}><Tables {names} active={tab === "tables"} /></div>
      {/if}
      {#if opened.output}
        <div hidden={tab !== "output"}><Output {flight} active={tab === "output"} /></div>
      {/if}
      {#if opened.history}
        <div hidden={tab !== "history"}>
          <History {names} flights={[]} active={tab === "history"} />
        </div>
      {/if}
    </div>
  {/if}
</div>
