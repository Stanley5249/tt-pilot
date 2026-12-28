<script lang="ts">
  import { Download } from "@lucide/svelte";
  import { LazyRequest } from "./LazyRequest.svelte";
  let { path, range }: { path: string; range: string } = $props();
  type Export = { opener: string; trace: string; left_out: boolean };
  const request = new LazyRequest<Export>();
  const result = $derived(request.data);
  let link = $state("");
  $effect(() => {
    if (!result) return;
    const url = URL.createObjectURL(new Blob([result.opener], { type: "text/html" }));
    link = url;
    return () => URL.revokeObjectURL(url);
  });
</script>

{#if result && link}
  <a href={result.trace} download={"flight-" + path.slice(1) + ".pftrace.zst"}>Download trace</a>
  <a href={link} download={"flight-" + path.slice(1) + ".html"}>Download HTML</a>
  <span role="status">
    {result.left_out
      ? "Overview only. Shorten the range to include ops."
      : "Share both files to include the Perfetto tables."}
  </span>
{:else}
  <button
    type="button"
    onclick={(event) => {
      if (event.currentTarget.form?.reportValidity())
        void request.load(path + "/download?" + range);
    }}
    aria-disabled={request.busy}
  >
    <Download size={14} />{request.error ? "Retry download" : "Prepare download"}
  </button>
  {#if request.busy}<span role="status">Preparing trace…</span>{/if}
  {#if request.error}<span role="alert">{request.error}</span>{/if}
{/if}
