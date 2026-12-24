WITH layer AS (
  SELECT p.name AS chip, s.name, extract_arg(s.arg_set_id, 'debug.args.own_us') AS own_us, extract_arg(s.arg_set_id, 'debug.args.ops') AS ops, extract_arg(s.arg_set_id, 'debug.args.idle_before_us') AS idle_us
  FROM slice s JOIN track t ON t.id = s.track_id JOIN track p ON p.id = t.parent_id WHERE t.name = 'ops' AND extract_arg(s.arg_set_id, 'debug.args.program') IS NULL),
-- The median, because the first layer also has the time between two steps, and the first run waits for the host.
idle AS (SELECT chip, name, idle_us FROM (
  SELECT chip, name, idle_us, row_number() OVER (PARTITION BY chip, name ORDER BY idle_us) AS n, count(*) OVER (PARTITION BY chip, name) AS runs FROM layer WHERE idle_us IS NOT NULL) WHERE n = (runs + 1) / 2)
SELECT chip, name AS layer, count(*) AS runs, round(sum(own_us) / 1e3, 1) AS total_ms, round(100 * sum(own_us) / sum(sum(own_us)) OVER (PARTITION BY chip), 1) AS share_pct,
  round(avg(own_us), 1) AS mean_us, round(avg(ops), 1) AS ops, round(idle.idle_us, 1) AS median_idle_before_us
FROM layer LEFT JOIN idle USING (chip, name) GROUP BY 1, 2 ORDER BY chip, total_ms DESC
