<script lang="ts">
  let { value, max }: { value: unknown; max: unknown } = $props();
</script>

{#if typeof value === "number" && value > 0 && typeof max === "number" && max > 0}
  <span class="bar" aria-hidden="true" style:width={(100 * value) / max + "%"}></span>
{/if}
