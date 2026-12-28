<script>
  import { onMount } from "svelte";
  import { address, duration, get, render } from "./views.js";
  import History from "./History.svelte";

  let flights = $state.raw([]);
  let filter = $state("");
  let page = $state.raw(null);
  let problem = $state("");
  const name = $derived(page?.open.name);
  const about = $derived(page?.open.about);
  let main;
  let request = 0;
  const clock = new Intl.DateTimeFormat("sv-SE", { dateStyle: "short", timeStyle: "short" });

  async function route(keep = false) {
    const ticket = ++request;
    const name = location.pathname.slice(1) || String(flights.find(f => f.flight)?.flight ?? "all");
    const at = { view: name === "all" ? "data" : "summary", ...Object.fromEntries(new URLSearchParams(location.search)) };
    try {
      const about = name === "all" ? null : await get(`/api/${name}`);
      if (ticket !== request) return;
      problem = "";
      main.scrollTop = 0;
      page = { open: {name, about}, at, flights, go, keep };
    } catch (e) {
      if (ticket === request) problem = e.message;
    }
  }

  function go(href, keep = false) {
    history.pushState(null, "", href);
    return route(keep);
  }

  function run(event) {
    event.preventDefault();
    go(address(name,{view:"data",sql:event.currentTarget.elements.sql.value.trim()}),true);
  }

  function follow(event) {
    const link = event.target.closest("a[href^='/']");
    if (!link || link.target || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    go(link.getAttribute("href"));
  }

  async function refresh() {
    const found = await get("/api/flights");
    flights = [...found.card.filter(row => row.state === "no turn"), ...found.flights];
    const now = flights.find(row => String(row.flight) === page?.open.name);
    if (!page || (now && (now.state !== page.open.about?.state ||
      (now.state === "running" && page.at.view === "output")))) await route();
  }

  async function save(event) {
    try {
      await get(`/api/${page.open.name}/note`, {method:"PUT",body:event.target.value});
      await refresh();
    } catch (e) { problem = e.message; }
  }

  onMount(() => {
    const update = () => refresh().catch(e => problem = e.message);
    update();
    const timer = setInterval(() => { if (!document.hidden) update(); }, 3000);
    return () => clearInterval(timer);
  });
</script>

<svelte:window onclick={follow} onpopstate={() => route()} />
<svelte:head>
  <title>{page?.open.name ?? ""} · tt-pilot</title>
</svelte:head>
<aside aria-label="Flights">
  <div class="tools">
    <strong>tt-pilot</strong>
    <a href="/all?view=history">All history</a>
    <input aria-label="Search flights" placeholder="Search" bind:value={filter} />
  </div>
  <div class="list">
    {#each
      flights.filter((row) =>
        filter
          .toLowerCase()
          .split(/\s+/)
          .every((word) => JSON.stringify(row).toLowerCase().includes(word)),
      ) as row
    }
      <a
        class="flight"
        href={row.flight ? address(row.flight) : undefined}
        aria-current={String(row.flight) === page?.open.name ? "page" : undefined}
        title={row.command}
      >
        <i class={row.state.replace(" ", "-")}></i>
        <b>{row.note || row.command.replace(/^(run|record) (--record \d )?/, "")}</b>
        <small>
          {[
            row.flight,
            row.project,
            row.submitted && clock.format(new Date(row.submitted * 1000)).slice(5),
            duration(row.seconds == null ? null : row.seconds * 1000),
          ]
            .filter(Boolean)
            .join(" · ")}
        </small>
      </a>
    {/each}
  </div>
</aside>
<main bind:this={main}>
  {#if problem}<pre class="bad">{problem}</pre>{/if}
  {#if page}
    {#key page}
      {#if about}
        <header>
          <input
            aria-label="Note"
            placeholder={about.title}
            title={about.title}
            value={about.note}
            disabled={["running", "waiting"].includes(about.state)}
            onchange={save}
          />
          <span class="badge {about.state}">
            {about.state}{about.exit_code ? " " + about.exit_code : ""}
          </span>
          <small>
            {[
              name,
              about.project,
              about.branch,
              about.commit,
              duration(about.seconds == null ? null : about.seconds * 1000),
            ]
              .filter(Boolean)
              .join(" · ")}
          </small>
          {#if about.note}<code title={about.title}>{about.title}</code>{/if}
        </header>
      {:else}
        <strong>All flights</strong>
      {/if}
      <nav>
        {#each
          about
            ? [
                "summary",
                "output",
                "data",
                "history",
                ...(about.recorded ? ["compare"] : []),
                "details",
              ]
            : ["history", "data"] as view
        }
          <a
            href={address(name, { view })}
            aria-current={page.at.view === view ? "page" : undefined}
          >
            {view}
          </a>
        {/each}
        {#if about?.recorded}<a href="/{name}/timeline" target="_blank">timeline</a>{/if}
      </nav>
      {#if page.at.view === "history"}
        <History {name} at={page.at} />
      {:else}
        {#if page.at.view === "data"}
          <form onsubmit={run}>
            <textarea
              aria-label="SQL"
              name="sql"
              rows="2"
              placeholder="SQL"
              value={page.at.sql ?? ""}
              onkeydown={(event) => {
                if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
                  event.preventDefault();
                  event.currentTarget.form.requestSubmit();
                }
              }}
            ></textarea>
            <button>Run</button>
          </form>
        {/if}
        <section {@attach (node) => render(node, page)}></section>
      {/if}
    {/key}
  {/if}
</main>
