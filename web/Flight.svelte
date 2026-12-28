<script>
  import { address, duration, get, link, moment, short } from "./lib.svelte.js";
  import History from "./History.svelte";
  import Output from "./Output.svelte";
  import Overview from "./Overview.svelte";
  import Perfetto from "./Perfetto.svelte";
  import Tables from "./Tables.svelte";

  /** names: one flight, or several with commas between them. */
  let { names, active, refresh, flights } = $props();
  let one = $derived(!names.includes(",") && names !== "all");
  let flight = $state.raw(null);
  let problem = $state("");
  let tab = $derived((active && address.tab) || "");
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

  let tabs = $derived(
    one
      ? [["", "Overview"], ["perfetto", "Perfetto"], ["tables", "Tables"], ["output", "Output"], ["history", "History"]]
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
  <header class="about">
    {#if flight}
      <div class="facts">
        <h1>{flight.flight || names}</h1>
        <span class="state {flight.state}">
          {flight.state}{flight.exit_code ? `, exit code ${flight.exit_code}` : ""}
        </span>
        <span class="number">{duration(flight.seconds)}</span>
        <span>{flight.project}</span>
        <span class="code">{flight.commit}{flight.dirty ? " with edits" : ""}</span>
        <span class="number quiet">{moment(flight.submitted)}</span>
        {#if flight.agent}<span class="quiet">{flight.agent}</span>{/if}
        {#if flight.parent}<a href="/{flight.parent}">part of {flight.parent}</a>{/if}
        {#if flight.variant}<span>{flight.variant}, round {flight.round}</span>{/if}
      </div>
      <p class="code command" title={flight.command}>{short(flight.command)}</p>
      <input
        class="note"
        aria-label="Note"
        placeholder={running ? "A note can be written after the end" : "Add a note"}
        disabled={running}
        value={flight.note}
        onchange={note}
        onkeydown={(event) => event.key === "Enter" && event.target.blur()}
      />
    {:else if !one}
      <ul class="several">
        {#each names.split(",") as name, i (name)}
          {@const row = flights.find((flight) => String(flight.flight) === name)}
          <li class="facts">
            <a class="number" href="/{name}">{name}</a>
            {#if row}
              <span class="state {row.state}">{row.state}</span>
              <span class="number">{duration(row.seconds)}</span>
              {#if row.note}<span>{row.note}</span>{/if}
              <span class="code">{short(row.command)}</span>
            {/if}
            {#if i === 0}<span class="quiet">base</span>{/if}
          </li>
        {/each}
      </ul>
    {/if}
    {#if problem}<p class="problem" role="alert">{problem}</p>{/if}
  </header>
  {#if flight || !one}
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
    <div class="body">
      {#if opened[""]}
        <div hidden={tab !== ""} class="scroll"><Overview {names} {flight} /></div>
      {/if}
      {#if opened.perfetto}
        <div hidden={tab !== "perfetto"}><Perfetto {flight} active={tab === "perfetto"} /></div>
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
