WITH replays AS (
  SELECT p.name AS chip, s.name, s.dur, extract_arg(s.arg_set_id, 'debug.args.wait_for_host_us') AS gap
  FROM slice s JOIN track t ON t.id = s.track_id JOIN track p ON p.id = t.parent_id
  WHERE t.name = 'replays' AND s.name <> 'wait for host'),
ranked AS (
  SELECT *, row_number() OVER (PARTITION BY chip, name ORDER BY dur) AS n,
    row_number() OVER (PARTITION BY chip, name ORDER BY gap NULLS LAST) AS m,
    count(*) OVER (PARTITION BY chip, name) AS runs, count(gap) OVER (PARTITION BY chip, name) AS gaps
  FROM replays)
SELECT chip, name AS replay, runs, round(avg(CASE WHEN n BETWEEN (runs + 1) / 2 AND (runs + 2) / 2 THEN dur END) / 1e6, 3) AS median_ms,
  round(max(dur) / 1e6, 3) AS longest_ms, gaps,
  round(avg(CASE WHEN m BETWEEN (gaps + 1) / 2 AND (gaps + 2) / 2 THEN gap END) / 1e3, 3) AS median_wait_for_host_ms,
  round(max(gap) / 1e3, 3) AS longest_wait_for_host_ms
FROM ranked GROUP BY 1, 2 ORDER BY chip, sum(dur) DESC
