SELECT t.name AS request, extract_arg(s.arg_set_id, 'debug.args.engine_step') AS engine_step, s.name AS waiting_for, round(s.ts / 1e9, 3) AS at_s, round(s.dur / 1e6, 1) AS wait_ms, extract_arg(s.arg_set_id, 'debug.args.prefilled') AS prompt_tokens,
  extract_arg(s.arg_set_id, 'debug.args.prefill_beside') AS prompt_tokens_of_others, s.ts, s.dur, s.track_id, s.id
FROM slice s JOIN slice r ON r.id = s.parent_id JOIN track t ON t.id = s.track_id WHERE t.name GLOB 'request *' AND r.depth = 0 ORDER BY s.dur DESC LIMIT 100
