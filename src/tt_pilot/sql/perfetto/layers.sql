SELECT p.name AS chip, s.name AS layer, count(*) AS runs, round(sum(extract_arg(s.arg_set_id, 'args.own_us')) / 1e3, 1) AS total_ms,
  round(100 * sum(extract_arg(s.arg_set_id, 'args.own_us')) / sum(sum(extract_arg(s.arg_set_id, 'args.own_us'))) OVER (PARTITION BY p.name), 1) AS share_pct,
  round(avg(extract_arg(s.arg_set_id, 'args.own_us')), 1) AS mean_us,
  round(avg(extract_arg(s.arg_set_id, 'args.ops')), 1) AS ops, round(avg(extract_arg(s.arg_set_id, 'args.gap_us')), 1) AS gap_us
FROM slice s JOIN thread_track k ON k.id = s.track_id JOIN thread t USING (utid) JOIN process p USING (upid)
WHERE t.name = 'ops' AND extract_arg(s.arg_set_id, 'args.program') IS NULL GROUP BY 1, 2 ORDER BY chip, total_ms DESC
