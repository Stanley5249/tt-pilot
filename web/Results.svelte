<script lang="ts">
  import DataBar from "./DataBar.svelte";
  import { ExternalLink } from "@lucide/svelte";
  import { interval, format, type Result } from "./api";
  let {
    data,
    id,
    started,
    meanings = [],
  }: { data: Result; id?: number; started?: number; meanings?: (string | null)[] } = $props();
  const start = $derived(data.columns.indexOf("start_ns"));
  const end = $derived(data.columns.indexOf("end_ns"));
  const timed = $derived(id != null && started != null && start >= 0 && end >= 0);
  const stats = $derived(
    data.columns.map((name, i) => {
      const values = data.rows.map((row) => row[i]).filter((v) => typeof v === "number");
      return {
        numeric: values.length > 0,
        max: /_(ms|us|pct|mhz|gbps)$|^(ms|ns|execution_ns|period_ns|queued_ns|wait_for_host_ns)$/.test(
          name,
        )
          ? Math.max(0, ...values)
          : 0,
      };
    }),
  );
</script>

<div class="result">
  <table>
    <thead>
      <tr>
        {#if timed}<th>Timeline</th>{/if}
        {#each data.columns as name, i (i)}
          <th data-type={stats[i].numeric ? "number" : undefined} title={meanings[i] ?? undefined}>
            {name}
          </th>
        {/each}
      </tr>
    </thead>
    <tbody>
      {#each data.rows as row, r (r)}
        <tr>
          {#if timed}
            <td>
              {#if
                id != null &&
                started != null &&
                typeof row[start] === "number" &&
                typeof row[end] === "number"
              }
                <a
                  target="_blank"
                  href={interval(id, started, Number(row[start]), Number(row[end]))}
                >
                  Open <ExternalLink size={12} />
                </a>
              {/if}
            </td>
          {/if}
          {#each row as value, i (i)}
            <td
              data-type={stats[i].numeric ? "number" : undefined}
              data-missing={value == null || undefined}
              data-error={(data.columns[i] === "grade" && value === "bad") || undefined}
            >
              {#if stats[i]?.max}<DataBar {value} max={stats[i].max} />{/if}{format(value)}
            </td>
          {/each}
        </tr>
      {/each}
    </tbody>
  </table>
  {#if !data.rows.length}<p class="empty">No rows for this query.</p>{/if}
</div>
<p class="annotation">
  {data.more ? "Partial result · " : ""}{data.rows.length}
  {data.rows.length === 1 ? "row" : "rows"}{stats.some((s) => s.max)
    ? " · Bars compare values within each column."
    : ""}
</p>
