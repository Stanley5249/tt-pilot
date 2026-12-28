-- What one engine step sent to one chip: a row per trace replay, and a row with replay NULL for all ops outside traces.
-- chip is NULL when no chip has a record of the work. Fewer ops than sent may mean lost records.
WITH runs AS (SELECT flight, pid, thread, a AS engine_step, start_ns, end_ns FROM events WHERE name = 'model.execute'),
submitted AS (
  SELECT s.flight, s.pid, r.engine_step, s.a AS replay, s.start_ns AS submit_ns FROM (FROM events WHERE name = 'trace.submit') s
  ASOF JOIN runs r ON r.flight = s.flight AND r.pid = s.pid AND r.thread = s.thread AND r.start_ns <= s.start_ns WHERE s.start_ns <= r.end_ns),
eager AS (
  SELECT c.flight, c.pid, r.engine_step, c.call, c.start_ns AS submit_ns, count(*) OVER (PARTITION BY c.flight, c.pid, r.engine_step) AS sent FROM (FROM calls WHERE trace IS NULL) c
  ASOF JOIN runs r ON r.flight = c.flight AND r.pid = c.pid AND r.thread = c.thread AND r.start_ns <= c.start_ns WHERE c.start_ns <= r.end_ns)
SELECT r.flight, r.pid, r.engine_step, 'chip ' || s.chip AS track, 'trace ' || coalesce(s.trace::VARCHAR, '?') AS name, s.session, s.chip, r.replay, s.trace, r.submit_ns, s.start_ns, s.end_ns, s.clock_error_ns, s.complete, NULL::BIGINT AS sent, s.ops
FROM submitted r LEFT JOIN (FROM replays JOIN (SELECT DISTINCT flight, pid, session FROM chips) USING (flight, session)) s
  ON s.flight = r.flight AND s.pid = r.pid AND s.replay = r.replay AND s.submit_ns = r.submit_ns
UNION ALL BY NAME
SELECT e.flight, e.pid, e.engine_step, 'chip ' || o.chip AS track, 'ops outside traces' AS name, o.session, o.chip, min(e.submit_ns) AS submit_ns, min(o.start_ns) AS start_ns, max(o.end_ns) AS end_ns,
  if(count(o.clock_error_ns) = count(*), max(o.clock_error_ns), NULL) AS clock_error_ns, any_value(e.sent) AS sent, count(o.call) AS ops
FROM eager e LEFT JOIN ops o ON o.flight = e.flight AND o.pid = e.pid AND o.call = e.call GROUP BY e.flight, e.pid, e.engine_step, o.session, o.chip
