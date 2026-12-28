<script lang="ts">
  import { Search } from "@lucide/svelte";
  import type { Query } from "./api";

  let { name, catalog }: { name: string; catalog: Query["catalog"] } = $props();
  const shortcuts = [
    ["overview", "Overview"],
    ["moments", "Moments"],
    ["request_steps", "Request steps"],
    ["slow_replays", "Slow replays"],
    ["costs", "Operation costs"],
    ["health", "Recording health"],
  ];
  let search = $state("");
  let input: HTMLInputElement;
  const words = $derived(search.trim().toLowerCase().split(/\s+/));
  let choices: HTMLDivElement;
  const key = $derived(words.join("_"));
  function rank(view: string) {
    return view === key ? 0 : view.startsWith(key) ? 1 : 2;
  }
  const matches = $derived(
    catalog
      .filter(({ name, question }) => {
        const text = (name + " " + question).toLowerCase();
        return words.every((word) => text.includes(word));
      })
      .sort((a, b) => rank(a.name) - rank(b.name)),
  );
</script>

<div class="tabs">
  {#each shortcuts as [view, label] (view)}
    <a
      href={view === "overview" ? location.pathname : "?view=" + view}
      aria-current={name === view ? "page" : undefined}
    >
      {label}
    </a>
  {/each}
  <button
    aria-current={!shortcuts.some(([view]) => view === name) ? "true" : undefined}
    popovertarget="queries"
    disabled={!catalog.length}
  >
    <Search size={14} />All queries
  </button>
</div>
<div
  id="queries"
  popover="auto"
  ontoggle={(event) => {
    if (event.newState === "open") {
      choices.scrollTop = 0;
      input.focus();
    } else search = "";
  }}
>
  <input
    type="search"
    aria-label="Search queries"
    placeholder="Search by name or question"
    bind:this={input}
    bind:value={search}
    oninput={() => (choices.scrollTop = 0)}
    onkeydown={(event) => {
      if (event.key === "Enter" && !event.isComposing && matches.length)
        location.assign("?view=" + matches[0].name);
    }}
  />
  <div class="choices" bind:this={choices}>
    {#each matches as item (item.name)}
      <a href={"?view=" + item.name} aria-current={name === item.name ? "page" : undefined}>
        <code>{item.name}</code>
        <span>{item.question}</span>
      </a>
    {:else}
      <p role="status">No matching queries.</p>
    {/each}
  </div>
</div>
