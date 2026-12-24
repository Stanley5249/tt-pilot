WITH slices AS (
  SELECT p.name AS chip, s.name, s.dur, lag(s.name) OVER w = 'wait for host' AS waited, lag(s.dur) OVER w AS wait
  FROM slice s JOIN track t ON t.id = s.track_id JOIN track p ON p.id = t.parent_id WHERE t.name = 'replays' WINDOW w AS (PARTITION BY t.id ORDER BY s.ts)),
replays AS (SELECT chip, name, dur, iif(waited, wait, 0) AS wait FROM slices WHERE name <> 'wait for host'),
-- The median, because the host is often late once, when it starts.
ranked AS (SELECT *, row_number() OVER (PARTITION BY chip, name ORDER BY dur) AS n, row_number() OVER (PARTITION BY chip, name ORDER BY wait) AS m, count(*) OVER (PARTITION BY chip, name) AS runs FROM replays)
SELECT chip, name AS replay, runs, round(max(iif(n = (runs + 1) / 2, dur, 0)) / 1e6, 3) AS median_ms, round(max(dur) / 1e6, 3) AS longest_ms,
  round(max(iif(m = (runs + 1) / 2, wait, 0)) / 1e6, 3) AS median_wait_for_host_ms, round(max(wait) / 1e6, 3) AS longest_wait_for_host_ms, round(100.0 * sum(wait) / sum(dur + wait), 1) AS wait_for_host_pct
FROM ranked GROUP BY 1, 2 ORDER BY chip, sum(dur) DESC
