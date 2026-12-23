SELECT replace(p.name, ' Tensix cores', '') AS chip, t.name AS tensix_core, count(*) AS ops, round(100.0 * sum(s.dur) / (SELECT max(ts + dur) - min(ts) FROM slice JOIN thread_track k ON k.id = track_id JOIN thread USING (utid)
    WHERE thread.name = 'ops'), 1) AS in_use_pct, round(100.0 * sum(extract_arg(s.arg_set_id, 'args.fpu')) / sum(extract_arg(s.arg_set_id, 'args.cycles')), 1) AS fpu_pct,
  round(100.0 * sum(extract_arg(s.arg_set_id, 'args.sfpu')) / sum(extract_arg(s.arg_set_id, 'args.cycles')), 1) AS sfpu_pct,
  round(sum(extract_arg(s.arg_set_id, 'args.noc_read_bytes')) / 1e9, 2) AS noc_read_gb, round(sum(extract_arg(s.arg_set_id, 'args.noc_write_bytes')) / 1e9, 2) AS noc_write_gb
FROM slice s JOIN thread_track k ON k.id = s.track_id JOIN thread t USING (utid) JOIN process p USING (upid) WHERE p.name GLOB '*Tensix cores' GROUP BY 1, 2 ORDER BY in_use_pct DESC
