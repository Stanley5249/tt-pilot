<script>
  import { address, duration, follow, get } from "./lib.svelte.js";
  import Flight from "./Flight.svelte";
  import Flights from "./Flights.svelte";
  import History from "./History.svelte";

  let found = $state.raw(null);
  let problem = $state("");
  let page = $derived(address.names === "" ? "flights" : address.names === "history" ? "history" : "flight");
  // Pages stay alive once they were open, so their scroll position, filter and selection do too.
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
        <span title={holder.command}>no turn</span>
      {/if}
      {holder.project} <span class="number">{duration(holder.seconds)}</span>
      {#if waiting}<span class="quiet">{waiting} waiting</span>{/if}
    {:else if found}
      <span class="state">Card free</span>
    {/if}
  </span>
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
