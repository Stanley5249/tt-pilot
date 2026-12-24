-- From the first to the last op of the chip on the page, because the trace always spans the whole flight.
SELECT replace(p.name, ' Tensix cores', '') AS chip, t.name AS tensix_core, count(*) AS ops, round(100.0 * sum(s.dur) / (max(max(s.ts + s.dur)) OVER (PARTITION BY p.id) - min(min(s.ts)) OVER (PARTITION BY p.id)), 1) AS in_use_pct, round(100.0 * sum(extract_arg(s.arg_set_id, 'debug.args.fpu')) / sum(extract_arg(s.arg_set_id, 'debug.args.cycles')), 1) AS fpu_pct,
  round(100.0 * sum(extract_arg(s.arg_set_id, 'debug.args.sfpu')) / sum(extract_arg(s.arg_set_id, 'debug.args.cycles')), 1) AS sfpu_pct,
  round(sum(extract_arg(s.arg_set_id, 'debug.args.noc_read_bytes')) / 1e9, 2) AS noc_read_gb, round(sum(extract_arg(s.arg_set_id, 'debug.args.noc_write_bytes')) / 1e9, 2) AS noc_write_gb
FROM slice s JOIN track t ON t.id = s.track_id JOIN track p ON p.id = t.parent_id WHERE p.name GLOB '*Tensix cores' GROUP BY t.id ORDER BY in_use_pct DESC
