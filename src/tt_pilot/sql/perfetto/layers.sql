SELECT p.name AS chip, s.name AS layer, count(*) AS runs, round(sum(extract_arg(s.arg_set_id, 'debug.args.own_us')) / 1e3, 1) AS total_ms,
  round(100 * sum(extract_arg(s.arg_set_id, 'debug.args.own_us')) / sum(sum(extract_arg(s.arg_set_id, 'debug.args.own_us'))) OVER (PARTITION BY p.name), 1) AS share_pct,
  round(avg(extract_arg(s.arg_set_id, 'debug.args.own_us')), 1) AS mean_us,
  round(avg(extract_arg(s.arg_set_id, 'debug.args.ops')), 1) AS ops, round(avg(extract_arg(s.arg_set_id, 'debug.args.idle_before_us')), 1) AS idle_before_us
FROM slice s JOIN track t ON t.id = s.track_id JOIN track p ON p.id = t.parent_id
WHERE t.name = 'ops' AND extract_arg(s.arg_set_id, 'debug.args.program') IS NULL GROUP BY 1, 2 ORDER BY chip, total_ms DESC
