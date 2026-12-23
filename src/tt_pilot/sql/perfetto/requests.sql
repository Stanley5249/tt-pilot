SELECT t.name AS request, extract_arg(s.arg_set_id, 'args.prompt') AS prompt_tokens, extract_arg(s.arg_set_id, 'args.cached') AS cached_tokens, extract_arg(s.arg_set_id, 'args.output') AS output_tokens,
  extract_arg(s.arg_set_id, 'args.ttft_ms') AS ttft_ms, round(extract_arg(s.arg_set_id, 'args.tpot_ms'), 1) AS tpot_ms,
  extract_arg(s.arg_set_id, 'args.longest_token_wait_ms') AS longest_token_wait_ms, extract_arg(s.arg_set_id, 'args.preempted') AS preempted, s.ts, s.dur, s.track_id, s.id
FROM slice s JOIN thread_track k ON k.id = s.track_id JOIN thread t USING (utid) WHERE t.name GLOB 'request *' AND s.depth = 0 ORDER BY ttft_ms DESC
