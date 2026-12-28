-- What one request waited for from start_ns to end_ns. The parts of a step add up to the time between two tokens.
-- queue: the engine had not taken the request yet. prefill, decode and decode + prefill chunk: a chip ran the step, for all
-- requests in it, and a chunk of the prompt of another one made it longer. wait for step: the chips had not started the next step of
-- this request. preempted: the same, after the engine took the request off the batch. wait for read: the chips had finished,
-- and the engine had not read the token. no chip times: the recording lacks the end of the step.
WITH span AS (
  SELECT t.*, max(ready_ns) OVER (PARTITION BY flight, pid, request ORDER BY engine_step ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW) AS token_ns, coalesce(token_ns, scheduled_ns) AS since_ns,
    min(ready_ns) OVER (PARTITION BY flight, pid, request ORDER BY engine_step ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS until_ns
  FROM tokens t LEFT JOIN requests USING (flight, pid, request)),
chip AS (SELECT flight, pid, engine_step, min(start_ns) AS first_ns, max(end_ns) AS last_ns, if(count(clock_error_ns) = count(*), max(clock_error_ns), NULL) AS clock_error_ns
  FROM step_work WHERE end_ns IS NOT NULL GROUP BY ALL),
work AS (
  SELECT s.*, max(clock_error_ns) OVER (PARTITION BY flight, pid, request, until_ns) AS clock_error_ns,
    greatest(since_ns, first_ns, max(last_ns) OVER (PARTITION BY flight, pid, request, until_ns ORDER BY engine_step ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW)) AS start_ns, if(last_ns IS NULL, NULL, least(until_ns, last_ns)) AS end_ns -- least skips a NULL
  FROM span s LEFT JOIN chip USING (flight, pid, engine_step) WHERE until_ns IS NOT NULL),
ran AS (FROM work WHERE end_ns > start_ns),
part AS (
  SELECT flight, pid, request, 'queue' AS part, NULL::BIGINT AS engine_step, arrived_ns AS start_ns, scheduled_ns AS end_ns, 0 AS clock_error_ns FROM requests WHERE arrived_ns IS NOT NULL
  UNION ALL SELECT flight, pid, request, if(prefilled > 0, 'prefill', if(prefill_beside > 0, 'decode + prefill chunk', 'decode')), engine_step, start_ns, end_ns, clock_error_ns FROM ran
  -- Only a request that lost its place computes its prompt again after a token.
  UNION ALL SELECT flight, pid, request, if(prefilled > 0 AND token_ns IS NOT NULL AND lag(engine_step) OVER w IS NULL, 'preempted', 'wait for step'), engine_step, coalesce(lag(end_ns) OVER w, since_ns), start_ns, clock_error_ns
  FROM ran WINDOW w AS (PARTITION BY flight, pid, request, until_ns ORDER BY engine_step)
  UNION ALL SELECT flight, pid, request, if(count(end_ns) = count(*), 'wait for read', 'no chip times'), max(engine_step), coalesce(max(end_ns) FILTER (end_ns > start_ns), any_value(since_ns)), until_ns, any_value(clock_error_ns)
  FROM work GROUP BY flight, pid, request, until_ns)
SELECT flight, pid, request, engine_step, 'request ' || arrival || ' (' || request || ')' AS track, part AS name, start_ns, end_ns, clock_error_ns
FROM part JOIN requests USING (flight, pid, request) WHERE end_ns IS NULL OR end_ns > start_ns
