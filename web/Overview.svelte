<script>
  import { get } from "./lib.svelte.js";
  import Comparison from "./Comparison.svelte";
  import Work from "./Work.svelte";

  /** What matters first: why a flight failed, and what the chips did or what changed. */
  let { names, flight, compared, worked, active } = $props();
  let output = $state("");
  let failed = $derived(["failed", "hung", "stopped", "lost"].includes(flight?.state));
  $effect(() => {
    if (failed && flight.output)
      get(`${names}/output`).then((text) => (output = text.trimEnd().split("\n").slice(-15).join("\n")), () => {});
  });

  let broken = $derived(compared && flight ? flight.trials.filter((trial) => trial.state === "failed" || trial.state === "hung") : []);
</script>

{#each broken as trial (trial.flight)}
  <p class="failed">
    <a href="/{trial.flight}">{trial.flight}</a> <span class="code">{trial.variant}</span>
    {trial.result}
  </p>
{/each}
{#if flight?.hang}<pre class="problem">{flight.hang}</pre>{/if}
{#if output}<pre class="tail" aria-label="Last output">{output}</pre>{/if}
{#if compared}<Comparison {names} />{/if}
{#if worked}<Work {names} {active} />{/if}
