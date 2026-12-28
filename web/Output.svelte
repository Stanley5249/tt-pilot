<script>
  import { tick } from "svelte";
  import { get } from "./lib.svelte.js";

  let { flight, active } = $props();
  let text = $state(null);
  let box = $state();
  let wrap = $state(true);

  $effect(() => {
    if (!active) return;
    // While the flight runs, its page loads it again every two seconds, and this follows.
    get(`${flight.flight}/output`).then(async (found) => {
      if (found === text) return;
      const end = !box || box.scrollHeight - box.scrollTop - box.clientHeight < 40;
      text = found;
      await tick();
      if (end && box) box.scrollTop = box.scrollHeight;
    });
  });
</script>

{#if text}
  <div class="bar">
    <label><input type="checkbox" bind:checked={wrap} /> Wrap lines</label>
  </div>
  <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
  <pre class={["output", { wrap }]} bind:this={box} tabindex="0" aria-label="Output">{text}</pre>
{:else if text === ""}
  <p class="empty">No output was kept. The command printed nothing, or it printed to a terminal.</p>
{/if}
