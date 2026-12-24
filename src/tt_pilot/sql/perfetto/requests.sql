SELECT t.name AS request, round(s.ts / 1e9, 3) AS at_s, extract_arg(s.arg_set_id, 'debug.args.prompt') AS prompt_tokens, extract_arg(s.arg_set_id, 'debug.args.cached') AS cached_tokens, extract_arg(s.arg_set_id, 'debug.args.output') AS output_tokens,
  extract_arg(s.arg_set_id, 'debug.args.ttft_ms') AS ttft_ms, round(extract_arg(s.arg_set_id, 'debug.args.tpot_ms'), 1) AS tpot_ms,
  extract_arg(s.arg_set_id, 'debug.args.longest_token_wait_ms') AS longest_token_wait_ms, extract_arg(s.arg_set_id, 'debug.args.preempted') AS preempted, s.ts, s.dur, s.track_id, s.id
FROM slice s JOIN track t ON t.id = s.track_id WHERE t.name GLOB 'request *' AND s.depth = 0 ORDER BY ttft_ms DESC
