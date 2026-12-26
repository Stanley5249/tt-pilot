-- ---------------------------------------------------------------------------------------------------------------
-- What a serving engine did
-- ---------------------------------------------------------------------------------------------------------------

CREATE VIEW tokens AS
WITH part AS (
  SELECT e.pid, e.a AS engine_step, e.start_ns, e.d AS prefill, unnest(regexp_extract_all(e.text, '\d+:\d+-\d+d?')) AS item
  FROM events e WHERE e.name = 'model.execute'),
piece AS (
  SELECT *, split_part(item, ':', 1)::BIGINT AS slot, regexp_extract(item, ':(\d+)-(\d+)', 1)::BIGINT AS first,
    regexp_extract(item, ':(\d+)-(\d+)', 2)::BIGINT AS last, item LIKE '%d' AS decode FROM part),
ready AS (
  SELECT pid, a AS engine_step, coalesce(max(end_ns) FILTER (name = 'runner.read_tokens'), max(end_ns)) AS ns
  FROM events WHERE name IN ('runner.read_tokens', 'runner.sample', 'model.execute') GROUP BY pid, a)
SELECT p.pid, r.text AS request, p.engine_step, p.slot, if(decode, 0, last - first) AS prefilled, p.prefill - prefilled AS prefill_beside,
  if(decode OR last >= r.d, ready.ns, NULL) AS ready_ns, if(decode, last - first - 1, 0) AS drafts,
  -- The next step starts behind the drafts that were accepted. After a preemption it starts earlier.
  if(decode, lead(first) OVER (PARTITION BY p.pid, r.text ORDER BY p.engine_step) - first - 1, 0) AS ahead, if(ahead BETWEEN 0 AND drafts, ahead, NULL) AS accepted
FROM piece p ASOF JOIN (FROM events WHERE name = 'request.scheduled') r ON r.pid = p.pid AND r.a = p.slot AND r.start_ns <= p.start_ns
LEFT JOIN ready ON ready.pid = p.pid AND ready.engine_step = p.engine_step;
COMMENT ON VIEW tokens IS
'What did each engine step do for each request?
ready_ns estimates when the engine produced output. It does not measure delivery to the client. accepted is unknown for the last step of a request.';

CREATE VIEW drafts AS
SELECT position, count_if(drafts >= position) AS proposed, count_if(drafts >= position AND accepted >= position - 1) AS reached, count_if(accepted >= position) AS kept,
  round(100 * kept / nullif(reached, 0), 1) AS kept_pct
FROM tokens, unnest(range(1, (SELECT max(drafts) + 1 FROM tokens))) AS p(position) WHERE accepted IS NOT NULL GROUP BY position ORDER BY position;
COMMENT ON VIEW drafts IS
'How many drafts does the model keep at each position?
reached counts the drafts that had only accepted ones before them. kept counts those of them that the model accepted.';


-- One request can be scheduled again after preemption. All views use its first arrival and schedule.
CREATE VIEW request_life AS
  SELECT pid, text AS request, min(start_ns) FILTER (name = 'request.arrived') AS arrived_ns, min(start_ns) FILTER (name = 'request.scheduled') AS scheduled_ns,
    max(start_ns) FILTER (name = 'request.released') AS released, coalesce(max(a) FILTER (name = 'request.arrived'), max(b) FILTER (name = 'request.scheduled')) AS prompt,
    arg_min(c, start_ns) FILTER (name = 'request.scheduled') AS cached, count(*) FILTER (name = 'request.preempted') AS preempted
  FROM events WHERE name LIKE 'request.%' GROUP BY pid, text;

CREATE VIEW requests AS
WITH waits AS (SELECT *, 1 + coalesce(accepted, 0) AS made, ready_ns - lag(ready_ns) OVER (PARTITION BY pid, request ORDER BY engine_step) AS wait FROM tokens WHERE ready_ns IS NOT NULL),
usual AS (SELECT pid, request, median(wait) FILTER (prefill_beside = 0) AS usual FROM waits GROUP BY ALL),
made AS (
  SELECT pid, request, sum(made) AS output, min(ready_ns) AS first, max(ready_ns) AS last, median(wait / made) AS token, max(wait) AS worst,
    sum(greatest(0, wait - usual)) FILTER (prefill_beside > 0) AS stalled FROM waits JOIN usual USING (pid, request) GROUP BY ALL),
filled AS (SELECT pid, request, sum(prefilled) AS prefilled FROM tokens GROUP BY ALL)
SELECT request, round((arrived_ns - (SELECT started_ns FROM run)) / 1e9, 2) AS at_s, prompt, cached, prefilled, coalesce(output, 0) AS output,
  round((scheduled_ns - arrived_ns) / 1e6, 1) AS queue_ms, round((first - scheduled_ns) / 1e6, 1) AS prefill_ms, round((first - arrived_ns) / 1e6, 1) AS ttft_ms,
  round((last - first) / 1e6, 1) AS decode_ms, round(token / 1e6, 2) AS token_ms, round(worst / 1e6, 1) AS worst_token_ms,
  round(coalesce(stalled, 0) / 1e6, 1) AS stalled_by_prefill_ms, round(1e9 * output / (last - arrived_ns), 1) AS tokens_per_s, preempted, released IS NOT NULL AS finished,
  arrived_ns
FROM request_life LEFT JOIN made USING (pid, request) LEFT JOIN filled USING (pid, request) ORDER BY arrived_ns;
COMMENT ON VIEW requests IS
'Why was a request slow?
Splits it into queue, prefill and decode time. tokens_per_s counts all three.';

-- The links from an engine step to the chips. A replay and an op say by number what the host sent, and the host sent it
-- inside the model.execute span of the same thread.
CREATE TABLE step_work AS
WITH ran AS (
  SELECT pid, thread, a AS engine_step, start_ns, end_ns FROM events WHERE name = 'model.execute'),
submitted AS (
  SELECT s.pid, r.engine_step, s.a AS replay, s.start_ns AS submit_ns FROM (FROM events WHERE name = 'trace.submit') s
  ASOF JOIN ran r ON r.pid = s.pid AND r.thread = s.thread AND r.start_ns <= s.start_ns WHERE s.start_ns <= r.end_ns),
eager AS (
  SELECT c.pid, r.engine_step, c.call, c.start_ns AS submit_ns, count(*) OVER (PARTITION BY c.pid, r.engine_step) AS sent FROM (FROM calls WHERE trace IS NULL) c
  ASOF JOIN ran r ON r.pid = c.pid AND r.thread = c.thread AND r.start_ns <= c.start_ns WHERE c.start_ns <= r.end_ns),
traced AS (
  SELECT session, chip, replay, count(*) AS ops, arg_max({label: label, call: call, ns: own_ns}, own_ns) AS slow
  FROM ops WHERE trace IS NOT NULL AND EXISTS (FROM ran) GROUP BY ALL)
SELECT r.pid, r.engine_step, s.session, s.chip, r.replay, s.trace, r.submit_ns, s.start_ns, s.end_ns, s.clock_error_ns, s.complete,
  coalesce(t.ops, 0) AS ops, t.slow.label AS slow_op, t.slow.call AS slow_call, t.slow.ns AS slow_op_ns
FROM submitted r LEFT JOIN (FROM replays JOIN (SELECT DISTINCT pid, session FROM chips) USING (session)) s
  ON s.pid = r.pid AND s.replay = r.replay AND s.submit_ns = r.submit_ns
LEFT JOIN traced t ON t.session = s.session AND t.chip = s.chip AND t.replay = s.replay
UNION ALL BY NAME
SELECT e.pid, e.engine_step, o.session, o.chip, min(e.submit_ns) AS submit_ns, min(o.start_ns) AS start_ns, max(o.end_ns) AS end_ns,
  if(count(o.clock_error_ns) = count(*), max(o.clock_error_ns), NULL) AS clock_error_ns, any_value(e.sent) AS sent, count(o.call) AS ops,
  arg_max(o.label, o.own_ns) AS slow_op, arg_max(o.call, o.own_ns) AS slow_call, max(o.own_ns) AS slow_op_ns
FROM eager e LEFT JOIN ops o ON o.pid = e.pid AND o.call = e.call GROUP BY e.pid, e.engine_step, o.session, o.chip;
COMMENT ON TABLE step_work IS
'What did each engine step send to each chip?
One row per trace replay, and one with a NULL replay for all ops outside traces.
A NULL chip means that no chip has a record of the work. Fewer ops than sent may mean lost records.
slow_op moved the end of the work most among the ops that were read.';

-- scheduler.schedule has the step + 1 in d. Async scheduling overlaps steps, so neither order nor time can replace it.
CREATE VIEW engine_steps AS
WITH model AS (SELECT *, a AS engine_step FROM events WHERE name = 'model.execute'),
plan AS (SELECT *, d - 1 AS engine_step FROM events WHERE name = 'scheduler.schedule' AND d > 0),
sent AS (SELECT pid, engine_step, count(DISTINCT replay) AS replays FROM step_work GROUP BY ALL)
SELECT pid, engine_step, plan.start_ns AS schedule_ns, round((plan.end_ns - plan.start_ns) / 1e6, 3) AS schedule_ms, plan.a AS running, plan.b AS waiting,
  round(plan.c / 1e4, 2) AS kv_pct, model.start_ns AS model_ns, round((model.end_ns - model.start_ns) / 1e6, 3) AS model_ms, model.b AS decode_rows,
  model.c AS prefill_rows, model.d AS prefill_tokens, if(model.start_ns IS NULL, NULL, coalesce(replays, 0)) AS replays
FROM model FULL JOIN plan USING (pid, engine_step) LEFT JOIN sent USING (pid, engine_step);
COMMENT ON VIEW engine_steps IS
'Which schedule made each engine step?
The schedule columns are NULL when no schedule names the step. The model columns are NULL when it did not run or finish.';

CREATE VIEW request_steps AS
WITH part AS (
  SELECT t.*, ready_ns - coalesce(lag(ready_ns IGNORE NULLS) OVER (PARTITION BY t.pid, t.request ORDER BY engine_step), arrived_ns) AS wait FROM tokens t LEFT JOIN request_life USING (pid, request))
SELECT p.request, p.engine_step, round(wait / 1e6, 2) AS wait_ms, p.prefilled, p.prefill_beside, p.drafts, e.running, e.waiting, e.kv_pct, e.schedule_ms,
  e.model_ms, e.replays, w.chip, w.replay, w.trace, round((w.end_ns - w.start_ns) / 1e6, 3) AS chip_ms, round(w.clock_error_ns / 1e3, 1) AS clock_error_us, w.complete, w.sent, w.ops,
  w.slow_op, w.slow_call, round(w.slow_op_ns / 1e6, 3) AS slow_op_ms, p.pid, w.session, e.schedule_ns, e.model_ns, w.submit_ns, w.start_ns, w.end_ns, p.ready_ns
FROM part p LEFT JOIN engine_steps e USING (pid, engine_step) LEFT JOIN step_work w USING (pid, engine_step);
COMMENT ON VIEW request_steps IS
'Which steps and device work did a request wait for?
One step can produce several tokens. Count wait_ms once per request and step, even when several chips or replays appear.
A step also works for other requests. ops WHERE replay = REPLAY has all ops of a replay. For the slowest request:
request_steps WHERE request = (SELECT arg_max(request, ttft_ms) FROM requests) ORDER BY wait_ms DESC NULLS LAST';
