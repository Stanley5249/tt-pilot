SELECT s.name AS engine_step, count(*) AS steps, round(sum(s.dur) / 1e6, 1) AS total_ms, round(avg(s.dur) / 1e6, 2) AS mean_ms, round(max(s.dur) / 1e6, 1) AS longest_ms,
  round(sum(s.dur * extract_arg(s.arg_set_id, 'debug.args.chip_busy_pct')) / sum(s.dur), 1) AS chip_busy_pct,
  round(avg(extract_arg(s.arg_set_id, 'debug.args.decode_rows')), 1) AS decode_rows, round(avg(extract_arg(s.arg_set_id, 'debug.args.prefill_tokens'))) AS prefill_tokens
FROM slice s JOIN track t ON t.id = s.track_id WHERE t.name = 'engine steps' GROUP BY 1 ORDER BY total_ms DESC
