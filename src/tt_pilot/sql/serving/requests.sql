-- One request, with its time split into queue, prefill and decode. tokens_per_s counts all three.
WITH life AS (
  -- A request can be scheduled again after a preemption. Its first arrival and schedule count.
  SELECT flight, pid, text AS request, min(start_ns) FILTER (name = 'request.arrived') AS arrived_ns, min(start_ns) FILTER (name = 'request.scheduled') AS scheduled_ns,
    max(start_ns) FILTER (name = 'request.released') AS released_ns, coalesce(max(a) FILTER (name = 'request.arrived'), max(b) FILTER (name = 'request.scheduled')) AS prompt,
    arg_min(c, start_ns) FILTER (name = 'request.scheduled') AS cached, count(*) FILTER (name = 'request.preempted') AS preempted
  FROM events WHERE name LIKE 'request.%' GROUP BY flight, pid, text),
waits AS (
  SELECT *, 1 + coalesce(accepted, 0) AS made, ready_ns - lag(ready_ns IGNORE NULLS) OVER (PARTITION BY flight, pid, request ORDER BY engine_step) AS wait FROM tokens),
made AS (
  SELECT flight, pid, request, sum(prefilled) AS prefilled, sum(made) FILTER (ready_ns IS NOT NULL) AS output,
    min(ready_ns) AS first, max(ready_ns) AS last, median(wait / made) AS token, max(wait) AS worst FROM waits GROUP BY ALL)
SELECT flight, pid, request, dense_rank() OVER (PARTITION BY flight, pid ORDER BY coalesce(arrived_ns, scheduled_ns), request) AS arrival,
  arrived_ns, scheduled_ns, released_ns, prompt, cached, prefilled, coalesce(output, 0) AS output,
  round((scheduled_ns - arrived_ns) / 1e6, 1) AS queue_ms, round((first - scheduled_ns) / 1e6, 1) AS prefill_ms, round((first - arrived_ns) / 1e6, 1) AS ttft_ms,
  round((last - first) / 1e6, 1) AS decode_ms, round(token / 1e6, 2) AS token_ms, round(worst / 1e6, 1) AS worst_token_ms,
  round(1e9 * output / (last - arrived_ns), 1) AS tokens_per_s, preempted
FROM life LEFT JOIN made USING (flight, pid, request) ORDER BY arrived_ns
