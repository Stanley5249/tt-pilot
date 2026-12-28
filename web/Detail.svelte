<script lang="ts">
  import { ExternalLink, Download } from "@lucide/svelte";
  import { read, params, duration, type Query, type Flight } from "./api";
  import Results from "./Results.svelte";
  import QueryNav from "./QueryNav.svelte";
  import Overview from "./Overview.svelte";
  import DownloadLinks from "./DownloadLinks.svelte";
  let { id }: { id: number } = $props();
  const path = $derived("/" + id);
  const name = params.get("view") || "overview";
  const summary = $derived(read<Flight>(path + "/summary"));
  let from = $state<number>();
  let to = $state<number>();
  const range = $derived("from=" + (from ?? 0) + (to == null ? "" : "&to=" + to));
  let end = $state<HTMLInputElement>();
  const invalid = $derived(to != null && to <= (from ?? 0));
  $effect(() => {
    end?.setCustomValidity(invalid ? "To must be later than From." : "");
  });
</script>

{#await summary}
  <p role="status">Reading flight…</p>
{:then f}
  <header class="toolbar">
    <h1>Flight {id}</h1>
    <span class="project">{f.project}</span>
    <span data-error={["hung", "failed", "collector died"].includes(f.status) || undefined}>
      {f.status} · {duration(f.seconds * 1000)}
    </span>
    {#if f.hung}<a data-error href={path + "/hang"}>Hang report</a>{/if}
    {#if f.recorded}
      <button popovertarget="range"><Download size={14} />Range &amp; downloads</button>
      <a class="primary-action" target="_blank" href={path + "?timeline"}>
        Open Perfetto <ExternalLink size={14} />
      </a>
    {/if}
  </header>
  {#if f.recorded}
    <div id="range" popover="auto">
      <h2>Timeline range in seconds</h2>
      <form class="toolbar" method="get" target="_blank" action={path}>
        <input type="hidden" name="timeline" value="1" />
        <label>
          From
          <input type="number" name="from" min="0" step="any" placeholder="0" bind:value={from} /> s
        </label>
        <label>
          To
          <input
            type="number"
            name="to"
            bind:this={end}
            aria-invalid={invalid}
            aria-describedby={invalid ? "range-error" : undefined}
            min="0"
            step="any"
            placeholder="End"
            bind:value={to}
          />
          s
        </label>
        <button type="submit">Open interval <ExternalLink size={14} /></button>
        {#key range}<DownloadLinks {path} {range} />{/key}
        {#if invalid}<span id="range-error" role="alert">To must be later than From.</span>{/if}
      </form>
    </div>
  {/if}
  {#if f.command.length > 110}
    <details class="command">
      <summary><code>{f.title}</code></summary>
      <pre>{f.command}</pre>
    </details>
  {:else}
    <code>{f.command}</code>
  {/if}
  {#if f.note}<p>{f.note}</p>{/if}
  {#if f.result}<p>{f.result}</p>{/if}
  {#if f.recorded}
    {#await read<Query>(path + "/query?view=" + encodeURIComponent(name))}
      <QueryNav {name} catalog={[]} />
      <p role="status">Reading the recording. The first query can take a minute.</p>
    {:then data}
      <QueryNav {name} catalog={data.catalog} />
      {#if name === "overview"}
        <Overview {id} {data} />
      {:else}
        <div class="toolbar">
          <h2>{data.catalog.find((c) => c.name === name)?.question}</h2>
          <code>tt-pilot query {id} {name}</code>
        </div>
        <p class="description">{data.catalog.find((c) => c.name === name)?.details}</p>
        <details>
          <summary>Column meanings</summary>
          <dl>
            {#each data.columns as col, i (i)}
              <dt><code>{col}</code></dt>
              <dd>{data.meanings[i] ?? "Unknown"}</dd>
            {/each}
          </dl>
        </details>
        <Results {data} {id} started={data.started} meanings={data.meanings} />
      {/if}
    {:catch error}
      <QueryNav {name} catalog={[]} />
      <p role="alert">{error.message}</p>
    {/await}
  {:else}
    <p>No device records.</p>
  {/if}
{:catch error}
  <p role="alert">{error.message}</p>
{/await}
