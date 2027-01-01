<script>
  import { address, colors, duration, follow, get, turn } from "./lib.svelte.js";
  import Flight from "./Flight.svelte";
  import Flights from "./Flights.svelte";
  import History from "./History.svelte";

  let found = $state.raw(null);
  let problem = $state("");
  let page = $derived(address.names === "" ? "flights" : address.names === "history" ? "history" : "flight");
  // Pages stay alive once they were open, so their scroll position, filter and selection do too.
  /** @type {Record<string, boolean>} */
  let opened = $state({});
  let last = $state("");

  $effect(() => {
    opened[page] = true;
    if (page === "flight") last = address.names;
    document.title = page === "flight" ? `${address.names} · tt-pilot` : "tt-pilot";
  });

  async function refresh() {
    try {
      const now = await get("flights");
      // The same answer keeps the same rows, so nothing on the page moves.
      if (JSON.stringify(now) !== JSON.stringify(found)) found = now;
      problem = "";
    } catch {
      problem = "The server does not answer";
    }
  }
  $effect(() => {
    refresh();
    const timer = setInterval(() => document.hidden || refresh(), 3000);
    return () => clearInterval(timer);
  });

  let holder = $derived(found?.card.find((row) => row.state !== "waiting"));
  let waiting = $derived(found?.card.filter((row) => row.state === "waiting").length ?? 0);
</script>

<svelte:document onclick={follow} />

<nav>
  <a href="/" aria-current={page === "flights" ? "page" : undefined}>Flights</a>
  <a href="/history" aria-current={page === "history" ? "page" : undefined}>History</a>
  {#if last}
    <a href="/{last}" aria-current={page === "flight" ? "page" : undefined}>{last}</a>
  {/if}
  <span class="card" role="status">
    {#if problem}
      <span class="state failed">{problem}</span>
    {:else if holder}
      <span class="state running">Card</span>
      {#if holder.flight}
        <a href="/{holder.flight}">{holder.flight}</a>
      {:else}
        <span title={holder.title}>no turn</span>
      {/if}
      {holder.project} <span class="number">{duration(holder.seconds)}</span>
      {#if waiting}<span class="quiet">{waiting} waiting</span>{/if}
    {:else if found}
      <span class="state">Card free</span>
    {/if}
  </span>
  <button
    onclick={turn}
    aria-label="Dark colors"
    aria-pressed={colors.theme === "dark"}
    title={colors.theme === "dark" ? "Use light colors" : "Use dark colors"}
  >
    <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
      {#if colors.theme === "dark"}
        <circle cx="8" cy="8" r="3" />
        <path d="M8 1v1.5M8 13.5V15M1 8h1.5M13.5 8H15M3 3l1 1M12 12l1 1M3 13l1-1M12 4l1-1" />
      {:else}
        <path d="M13.5 9.5A6 6 0 0 1 6.5 2.5a6 6 0 1 0 7 7z" />
      {/if}
    </svg>
  </button>
</nav>

<main>
  {#if opened.flights}
    <section hidden={page !== "flights"}><Flights {found} /></section>
  {/if}
  {#if opened.history}
    <section hidden={page !== "history"}>
      <History names="all" flights={found?.flights ?? []} active={page === "history"} />
    </section>
  {/if}
  {#if last}
    <section hidden={page !== "flight"}>
      {#key last}
        <Flight names={last} active={page === "flight"} {refresh} flights={found?.flights ?? []} />
      {/key}
    </section>
  {/if}
</main>
