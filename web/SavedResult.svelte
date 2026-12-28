<script lang="ts">
  import { LazyRequest } from "./LazyRequest.svelte";
  import type { Result } from "./api";
  import Results from "./Results.svelte";
  let { id }: { id: number } = $props();
  const request = new LazyRequest<Result>();
  const load = () => request.load("/activity/" + id);
</script>

<details
  ontoggle={(event) => {
    if (event.currentTarget.open) void load();
  }}
>
  <summary>Saved result</summary>
  {#if request.data}
    <Results data={request.data} />
  {:else if request.error}
    <p role="alert">{request.error}</p>
    <button onclick={load}>Retry</button>
  {:else if request.busy}
    <p role="status">Reading saved rows…</p>
  {/if}
</details>
