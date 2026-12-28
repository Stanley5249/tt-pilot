<script lang="ts">
  import DataBar from "./DataBar.svelte";
  import { ExternalLink } from "@lucide/svelte";
  import { interval, format, type Query } from "./api";
  let { data, id }: { data: Query; id: number } = $props();
  const rows = $derived(
    data.rows.map((row) => Object.fromEntries(data.columns.map((key, i) => [key, row[i]]))),
  );
  const host = $derived(rows[0]);
  function link(row: Record<string, unknown>) {
    return interval(id, data.started, Number(row.start_ns), Number(row.end_ns));
  }
  function measure(value: unknown, unit = "ms") {
    return typeof value === "number" ? value + " " + unit : "Unknown";
  }
  function share(value: unknown) {
    return typeof value === "number" ? (value * 100).toFixed(1) + "%" : "Unknown";
  }
</script>

<div class="toolbar">
  <h2>
    {data.view === "first_token" ? "Longest wait for a first token" : "Longest waits"}
  </h2>
  <code>tt-pilot query {id} {data.view}</code>
  <a href={"?view=" + data.view}>View query</a>
</div>
{#if data.warnings.length}
  <details class="warning">
    <summary>
      {data.warnings.length} recording
      {data.warnings.length === 1 ? "check needs" : "checks need"} attention
    </summary>
    {#each data.warnings as w, i (i)}
      <p data-error={w.grade === "bad" || undefined}>{w.check} = {w.value} · {w.meaning}</p>
    {/each}
  </details>
{/if}
{#if !host}
  <p>
    No timed requests or steady replays. Check <a href="?view=coverage">coverage</a> or inspect
    <a href="?view=ops">operations</a>.
  </p>
{:else if data.view === "first_token"}
  <div class="toolbar">
    <code class="request-id">{format(host.request)}</code>
    <a href={link(host)} target="_blank">Open interval <ExternalLink size={12} /></a>
  </div>
  <div class="latency">
    <span>Queue <b>{measure(host.queue_ms)}</b></span>
    <span>Prefill <b>{measure(host.prefill_ms)}</b></span>
    <span>First token <b>{measure(host.ttft_ms)}</b></span>
  </div>
  {#if
    typeof host.queue_ms === "number" &&
    typeof host.prefill_ms === "number" &&
    Number(host.ttft_ms) > 0 &&
    host.queue_ms >= 0 &&
    host.prefill_ms >= 0
  }
    <svg class="split" width="100%" height="8" aria-hidden="true">
      <rect width="100%" height="8" fill="var(--action)" />
      <rect
        width={(100 * host.queue_ms) / Number(host.ttft_ms) + "%"}
        height="8"
        fill="var(--line)"
      />
    </svg>
  {/if}
  <h2>Work during the request</h2>
  {#if host.chip == null}
    <p>No device work could be matched to this request.</p>
  {:else}
    <div class="measurements">
      <table>
        <thead>
          <tr>
            <th>Session</th>
            <th>Chip</th>
            <th data-type="number">Mean clock</th>
            <th data-type="number">Work span</th>
            <th>Top operation label</th>
            <th data-type="number">Attributed time</th>
            <th data-type="number">FPU</th>
            <th data-type="number">SFPU</th>
          </tr>
        </thead>
        <tbody>
          {#each rows as r, i (i)}
            <tr>
              <td>{format(r.session)}</td>
              <td>{format(r.chip)}{#if !r.work_found}· incomplete{/if}</td>
              <td data-type="number">{measure(r.mean_mhz, "MHz")}</td>
              <td data-type="number">{measure(r.chip_ms)}</td>
              <td><code>{format(r.label)}</code></td>
              <td data-type="number">{measure(r.label_ms)}</td>
              <td data-type="number">{share(r.fpu_share)}</td>
              <td data-type="number">{share(r.sfpu_share)}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
    <p class="annotation">
      Steps can serve several requests. Work spans include gaps. FPU and SFPU show busy time for the
      top label and can overlap.
    </p>
  {/if}
{:else}
  <div class="measurements">
    <table>
      <thead>
        <tr>
          <th>Timeline</th>
          <th>Wait</th>
          <th>Track</th>
          <th data-type="number">Duration</th>
          <th data-type="number">Usual</th>
          <th data-type="number">Start</th>
        </tr>
      </thead>
      <tbody>
        {#each rows as row, i (i)}
          <tr>
            <td>
              <a target="_blank" href={link(row)}>Open <ExternalLink size={12} /></a>
            </td>
            <td>{format(row.what)}</td>
            <td>{row.chip == null ? format(row.track) : "Chip " + row.chip}</td>
            <td data-type="number"><DataBar value={row.ms} max={host.ms} />{measure(row.ms)}</td>
            <td data-type="number">{measure(row.usual_ms)}</td>
            <td data-type="number">{measure(row.at_s, "s")}</td>
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
  {#if data.more}<p>Showing the first {rows.length} waits.</p>{/if}
{/if}
