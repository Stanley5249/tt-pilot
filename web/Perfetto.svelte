<script>
  import { address, get, link } from "./lib.svelte.js";

  let { flight, active } = $props();
  let frame = $state();
  let trace = $state.raw(null);
  let problem = $state("");
  let ready = $state(false);

  /** The part that is exported, and the part that is in view. Both are seconds of the flight. */
  const part = (text) => {
    const query = new URLSearchParams(text);
    return { from: query.get("from") ?? "", to: query.get("to") ?? "", at: query.get("at") ?? "" };
  };
  let wanted = $state(part(location.search));
  $effect(() => {
    if (active) wanted = part(address.query);
  });
  let whole = $derived(`from=${wanted.from}&to=${wanted.to}`);

  $effect(() => {
    const now = whole;
    ready = false;
    trace = null;
    problem = "";
    get(`${flight.flight}/perfetto?${now}`).then(
      (found) => now === whole && (trace = found),
      (error) => now === whole && (problem = error.message),
    );
  });

  // No banner about the cookies of Google, which this copy never sets, and the colors of our page.
  localStorage.setItem("cookieAck", "true");
  const theme = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  localStorage.setItem("perfettoSettings", JSON.stringify({ ...JSON.parse(localStorage.getItem("perfettoSettings") ?? "{}"), theme }));

  // Perfetto takes a trace and a time to show once it answers PING.
  $effect(() => {
    if (!trace || !frame) return;
    let over = false;
    const page = frame.contentWindow;
    const buffer = fetch(trace.trace).then((found) => found.arrayBuffer());
    const ping = setInterval(() => page.postMessage("PING", location.origin), 100);
    async function pong({ source, data }) {
      if (source !== page || data !== "PONG") return;
      clearInterval(ping);
      removeEventListener("message", pong);
      const bytes = await buffer;
      if (over) return;
      page.postMessage({ perfetto: { buffer: bytes, title: `Flight ${flight.flight}`, keepApiOpen: true } }, location.origin, [bytes]);
      // Its start page would flash until the trace is loaded. Then it goes to its viewer.
      const loading = setInterval(() => {
        ready = !over && page.location.hash.startsWith("#!/viewer");
        if (ready || over) clearInterval(loading);
      }, 100);
    }
    addEventListener("message", pong);
    return () => {
      over = true;
      clearInterval(ping);
      removeEventListener("message", pong);
    };
  });
  $effect(() => {
    if (!ready || !wanted.at) return;
    const [start, end] = wanted.at.split("-").map(Number);
    frame.contentWindow.postMessage({ perfetto: { timeStart: start, timeEnd: end, viewPercentage: 0.4 } }, location.origin);
  });
</script>

{#if problem}
  <p class="empty">{problem}</p>
{:else}
  {#if trace && !trace.cores}
    <p class="bar">
      Too many ops to draw every core.
      <a
        href={link(flight.flight, "perfetto", {
          from: "0",
          to: String(Math.min(10, Math.ceil(flight.seconds))),
        })}
      >
        Open the first 10 s with cores
      </a>
    </p>
  {:else if wanted.from || wanted.to}
    <p class="bar">
      {wanted.from || 0} s to {wanted.to || "the end"}
      <a href={link(flight.flight, "perfetto")}>Open the whole flight</a>
    </p>
  {/if}
  {#if !ready}<p class="empty" role="status">Loading the timeline</p>{/if}
  {#if trace}
    {#key trace}
      <iframe class={{ ready }} bind:this={frame} src={trace.address} title="Perfetto"></iframe>
    {/key}
  {/if}
{/if}
