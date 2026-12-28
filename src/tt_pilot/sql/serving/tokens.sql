-- What one engine step did for one request.
-- ready_ns estimates when the engine produced output, not when a client got it. accepted is unknown for the last step of a request.
WITH part AS (
  SELECT flight, pid, a AS engine_step, start_ns, d AS prefill,
    unnest(regexp_extract_all(text, '(\d+):(\d+)-(\d+)(d?)', ['slot', 'first', 'last', 'suffix'])) AS item
  FROM events WHERE name = 'model.execute'),
piece AS (
  SELECT *, item.slot::BIGINT AS slot, item.first::BIGINT AS first, item.last::BIGINT AS last, item.suffix = 'd' AS decode FROM part),
ready AS (
  SELECT flight, pid, a AS engine_step, coalesce(max(end_ns) FILTER (name = 'runner.read_tokens'), max(end_ns)) AS ns
  FROM events WHERE name IN ('runner.read_tokens', 'runner.sample', 'model.execute') GROUP BY ALL)
SELECT p.flight, p.pid, r.text AS request, p.engine_step, p.slot, if(decode, 0, last - first) AS prefilled, p.prefill - prefilled AS prefill_beside,
  if(decode OR last >= r.d, ready.ns, NULL) AS ready_ns, if(decode, last - first - 1, 0) AS drafts,
  -- The next step starts behind the drafts that were accepted. After a preemption it starts earlier.
  if(decode, lead(first) OVER (PARTITION BY p.flight, p.pid, r.text ORDER BY p.engine_step) - first - 1, 0) AS ahead, if(ahead BETWEEN 0 AND drafts, ahead, NULL) AS accepted
FROM piece p ASOF JOIN (FROM events WHERE name = 'request.scheduled') r ON r.flight = p.flight AND r.pid = p.pid AND r.a = p.slot AND r.start_ns <= p.start_ns
LEFT JOIN ready ON ready.flight = p.flight AND ready.pid = p.pid AND ready.engine_step = p.engine_step
