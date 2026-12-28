<script lang="ts">
  import { Activity } from "@lucide/svelte";
  import Browser from "./Browser.svelte";
  import Detail from "./Detail.svelte";
  const historyPage = location.pathname === "/history";
  const id = Number(location.pathname.slice(1));
</script>

<svelte:head>
  <title>{id ? "Flight " + id : historyPage ? "History" : "Flights"} · tt-pilot</title>
</svelte:head>
<nav>
  <div class="wrap">
    <b><Activity size={20} strokeWidth={2.5} />tt-pilot</b>
    <a href="/" aria-current={!historyPage ? "page" : undefined}>Flights</a>
    <a href="/history" aria-current={historyPage ? "page" : undefined}>History</a>
  </div>
</nav>
<main class={{ wrap: true, browser: !id }}>
  {#if id}<Detail {id} />{:else}<Browser />{/if}
</main>
