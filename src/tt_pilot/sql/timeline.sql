-- ---------------------------------------------------------------------------------------------------------------
-- Everything on one clock
-- ---------------------------------------------------------------------------------------------------------------

-- A round adds up the intervals of all banks or links, which the host reads one after the other. When one of them is
-- missing, or the rounds got out of step, the sum is unknown. DuckDB takes a bare from_ns for the parameter of perfetto(),
-- so the columns of flows need their table here.
CREATE VIEW counters AS
WITH places AS (
  SELECT session, chip, tile, if(metric LIKE 'write%', 'write', metric) AS direction, f.from_ns AS begin_ns, f.to_ns AS end_ns, clock_error_ns, bytes / (f.to_ns - f.from_ns) AS rate,
    row_number() OVER (PARTITION BY session, source, metric ORDER BY f.from_ns) AS round, count(DISTINCT (source, metric)) OVER (PARTITION BY session, chip, tile, direction) AS places
  FROM flows f WHERE metric IN ('read', 'write', 'write_posted', 'sent', 'received') AND if(tile = 'eth', channel, bank) IS NOT NULL),
rounds AS (
  SELECT chip, tile, direction, min(p.begin_ns) AS start_ns, max(p.end_ns) AS last_ns, max(p.begin_ns) - min(p.begin_ns) + max(p.end_ns) - min(p.end_ns) AS spread,
    if(count(rate) = any_value(places) AND spread < 0.5 * (last_ns - start_ns), sum(rate), NULL) AS value, max(p.clock_error_ns) + spread AS clock_error_ns
  FROM places p GROUP BY session, chip, tile, direction, round),
used AS (SELECT if(a = (SELECT collector_pid FROM run), 'tt-pilot', 'process ' || a) AS owner, start_ns, b, c, d, lag(start_ns) OVER w AS before_ns, c - lag(c) OVER w AS cpu_ns FROM events WHERE name = 'process' WINDOW w AS (PARTITION BY a ORDER BY start_ns))
SELECT 'chip ' || chip || ' ' || if(tile = 'eth', 'ethernet', tile) || ' ' || direction AS counter, start_ns, last_ns AS end_ns, value, 'GB/s' AS unit, clock_error_ns::BIGINT AS clock_error_ns FROM rounds
UNION ALL SELECT 'chip ' || chip || ' ' || unnest(['power', 'current', 'temperature', 'firmware clock']), before_ns, after_ns,
  unnest([power_w, current_a, asic_c, aiclk_mhz]::DOUBLE[]), unnest(['W', 'A', 'C', 'MHz']), NULL FROM firmware
UNION ALL SELECT 'chip ' || chip || ' clock', start_ns, start_ns + ns, 1000 / rate, 'MHz', clock_error_ns FROM clock
UNION ALL SELECT 'chip ' || chip || ' overwritten', time_ns::BIGINT, time_ns::BIGINT, overwritten::DOUBLE, 'records', 0 FROM telemetry
UNION ALL SELECT owner || ' memory', start_ns, start_ns, b / 1e9, 'GB', NULL FROM used
UNION ALL SELECT owner || ' cpu', before_ns, start_ns, if(cpu_ns >= 0, cpu_ns / (start_ns - before_ns), NULL), 'cores', NULL FROM used WHERE before_ns IS NOT NULL
UNION ALL SELECT DISTINCT 'host free memory', start_ns, start_ns, d / 1e9, 'GB', NULL FROM used
UNION ALL SELECT 'engine ' || pid || ' ' || unnest(['running', 'waiting', 'kv cache']), end_ns, end_ns, unnest([a, b, c / 1e4]::DOUBLE[]),
  unnest(['requests', 'requests', '%']), 0 FROM events WHERE name = 'scheduler.schedule';
COMMENT ON VIEW counters IS
'How did traffic, power, memory and load change over time?
A rate is the mean from start_ns to end_ns. Other values were read between the two.
When both are equal, that is the moment of the reading.
clock_error_ns bounds the error of the ends, and is NULL when nobody knows how old a value was.
A value only shares the time with the op or request beside it.';

-- Where the chip may have worked although no op is shown. A reader that fell behind skips to the oldest records that all
-- cores still have, so nothing is known between two segments. Records are numbered from 0, so a first one with a higher
-- number follows others.
CREATE VIEW unread AS
WITH segments AS (
  SELECT session, chip, segment, min(start_ns) AS first_ns, max(end_ns) AS last_ns, arg_min(clock_error_ns, start_ns) AS first_error, arg_max(clock_error_ns, end_ns) AS last_error
  FROM ops GROUP BY ALL),
pairs AS (
  SELECT session, chip, lag(last_ns) OVER w AS last_ns, lag(last_error) OVER w AS last_error, first_ns, first_error
  FROM segments WINDOW w AS (PARTITION BY session, chip ORDER BY segment)),
late AS (SELECT DISTINCT session, chip FROM core_records WHERE first_index > 0)
SELECT chip, least(last_ns, first_ns) AS start_ns, first_ns AS end_ns, if(last_error IS NULL OR first_error IS NULL, NULL, greatest(last_error, first_error)) AS clock_error_ns,
  'op records skipped' AS reason FROM pairs WHERE last_ns IS NOT NULL
UNION ALL SELECT chip, c.time_ns, first_ns, first_error, 'first op records missing' FROM pairs p JOIN chips c USING (session, chip) SEMI JOIN late USING (session, chip) WHERE last_ns IS NULL
UNION ALL SELECT chip, coalesce(unreadable_since_ns, opened_ns), ended_ns, 0, 'chip stopped answering'
  FROM coverage JOIN (SELECT chip, max(time_ns) AS opened_ns FROM chips GROUP BY chip) USING (chip), run WHERE error IS NOT NULL
UNION ALL SELECT regexp_extract(counter, '\d+')::UTINYINT, start_ns, end_ns, clock_error_ns, 'no rate of ' || regexp_replace(counter, '^chip \d+ ', '') FROM counters WHERE unit = 'GB/s' AND value IS NULL;
COMMENT ON VIEW unread IS
'When may a chip have worked although nothing here shows it?
Lists skipped or removed op records, a chip that stopped answering and counter intervals without a value.
An op that lacks only some cores has whole = false instead. end_ns is NULL while a recording runs.';

-- A step without a ready token computed a part of the prompt, so its work belongs to the wait for the next token.
CREATE VIEW request_waits AS
WITH life AS (
  SELECT pid, text AS request, min(start_ns) FILTER (name = 'request.arrived') AS arrived_ns, min(start_ns) FILTER (name = 'request.scheduled') AS scheduled_ns
  FROM events WHERE name IN ('request.arrived', 'request.scheduled') GROUP BY ALL),
span AS (
  SELECT t.*, max(ready_ns) OVER (PARTITION BY pid, request ORDER BY engine_step ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW) AS token_ns, coalesce(token_ns, scheduled_ns) AS since_ns,
    min(ready_ns) OVER (PARTITION BY pid, request ORDER BY engine_step ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS until_ns
  FROM tokens t LEFT JOIN life USING (pid, request)),
chip AS (SELECT pid, engine_step, min(start_ns) AS first_ns, max(end_ns) AS last_ns, if(count(clock_error_ns) = count(*), max(clock_error_ns), NULL) AS clock_error_ns
  FROM step_work WHERE end_ns IS NOT NULL GROUP BY ALL),
work AS (
  SELECT s.*, max(clock_error_ns) OVER (PARTITION BY pid, request, until_ns) AS clock_error_ns,
    greatest(since_ns, first_ns, max(last_ns) OVER (PARTITION BY pid, request, until_ns ORDER BY engine_step ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW)) AS start_ns, if(last_ns IS NULL, NULL, least(until_ns, last_ns)) AS end_ns -- least skips a NULL
  FROM span s LEFT JOIN chip USING (pid, engine_step) WHERE until_ns IS NOT NULL),
ran AS (FROM work WHERE end_ns > start_ns),
part AS (
  SELECT pid, request, 'queue' AS part, NULL::BIGINT AS engine_step, arrived_ns AS start_ns, scheduled_ns AS end_ns, 0 AS clock_error_ns FROM life WHERE arrived_ns IS NOT NULL
  UNION ALL SELECT pid, request, if(prefilled > 0, 'prefill', if(prefill_beside > 0, 'decode + prefill chunk', 'decode')), engine_step, start_ns, end_ns, clock_error_ns FROM ran
  -- Only a request that lost its place computes its prompt again after a token.
  UNION ALL SELECT pid, request, if(prefilled > 0 AND token_ns IS NOT NULL AND lag(engine_step) OVER w IS NULL, 'preempted', 'wait for step'), engine_step, coalesce(lag(end_ns) OVER w, since_ns), start_ns, clock_error_ns
  FROM ran WINDOW w AS (PARTITION BY pid, request, until_ns ORDER BY engine_step)
  UNION ALL SELECT pid, request, if(count(end_ns) = count(*), 'wait for read', 'no chip times'), max(engine_step), coalesce(max(end_ns) FILTER (end_ns > start_ns), any_value(since_ns)), until_ns, any_value(clock_error_ns)
  FROM work GROUP BY pid, request, until_ns)
SELECT pid, request, dense_rank() OVER (PARTITION BY pid ORDER BY coalesce(arrived_ns, scheduled_ns), request) AS arrival, engine_step, part AS waiting_for, start_ns, end_ns, clock_error_ns
FROM part JOIN life USING (pid, request) WHERE end_ns IS NULL OR end_ns > start_ns;
COMMENT ON VIEW request_waits IS
'What was a request waiting for at each moment?
The parts of a step add up to the time between two tokens. prefill and decode are the times when a chip ran the step, for
all requests in it. wait for step: the chips had not started the next step of this request. preempted: the same, after the
engine took the request off the batch, so its next step computes the prompt again. wait for read: they had
finished it, and the engine had not read the token. They may run the next step by then, which counts for the next token
only from the moment of the read. no chip times: the recording lacks the end of the step on the chips.';

-- Every flight has a decode and a prefill, so the longest of each kind of wait says more than the longest waits of all.
CREATE VIEW moments AS
WITH waits AS (
  SELECT waiting_for AS what, 'request ' || arrival || ' (' || request || ')' AS track, (end_ns - start_ns) / 1e6 AS ms, median(ms) OVER (PARTITION BY waiting_for) AS usual_ms, start_ns, end_ns FROM request_waits WHERE waiting_for <> 'no chip times' AND end_ns IS NOT NULL),
-- A replay lasts until the next one starts, because the time between them is what a user waits for. All
-- chips of a mesh run the same replays, so one is enough.
periods AS (
  SELECT 'replay of trace ' || trace AS what, 'replays' AS track, period_ns / 1e6 AS ms, median(ms) OVER (PARTITION BY session, trace) AS usual_ms, start_ns, start_ns + period_ns AS end_ns
  FROM steady_replays WHERE chip = (SELECT min(chip) FROM replays) AND period_ns IS NOT NULL AND trace IS NOT NULL AND NOT EXISTS (FROM request_waits))
SELECT what, track, round((start_ns - (SELECT started_ns FROM run)) / 1e9, 3) AS at_s, round(ms, 1) AS ms, round(usual_ms, 1) AS usual_ms, start_ns, end_ns
FROM (FROM waits UNION ALL FROM periods) QUALIFY row_number() OVER (PARTITION BY what ORDER BY ms DESC, start_ns, track) = 1 -- requests of a batch share a wait
ORDER BY ms DESC, what LIKE '%+%'; -- a prefill explains the step that it shares with a decode
COMMENT ON VIEW moments IS
'Where should I look first?
Has the longest wait of a request for each reason, or without requests the longest replay of each trace. `tt-pilot log` shows
the first row, and `tt-pilot perfetto` opens there.';

-- An op adds its share of the chip when it starts and takes it away when it ends, so ops that overlap add up.
-- How much of each chip did the ops use at each moment? Each op counts with its mean from its start to its end. 100%
-- means all Tensix cores of the chip for the whole time. The NoC rates count what the kernels of the ops read and
-- wrote.
CREATE VIEW chip_use AS
WITH size AS (SELECT session, chip, count(DISTINCT (x, y)) AS cores FROM cores JOIN chips USING (pid, opening, chip) GROUP BY ALL),
rates AS (
  SELECT chip, start_ns, end_ns, unnest(['Tensix cores in use', 'FPU use', 'SFPU use', 'NoC read', 'NoC write']) AS counter, unnest(['%', '%', '%', 'GB/s', 'GB/s']) AS unit,
    unnest([100 * o.cycles / op_cycles / s.cores, 100 * fpu / op_cycles / s.cores, 100 * sfpu / op_cycles / s.cores, 32 * noc_read / ns, 32 * noc_write / ns]) AS value
  FROM ops o JOIN size s USING (session, chip) WHERE ns > 0),
changes AS (
  SELECT chip, counter, unit, start_ns AS at_ns, value FROM rates WHERE value > 0
  UNION ALL SELECT chip, counter, unit, end_ns, -value FROM rates WHERE value > 0)
SELECT chip, counter, unit, at_ns AS start_ns, greatest(0, round(sum(sum(value)) OVER (PARTITION BY chip, counter ORDER BY at_ns), 3)) AS value
FROM changes GROUP BY chip, counter, unit, at_ns;

-- Host spans of one thread nest, and so do the rows of every other track, because a viewer stacks what overlaps.
CREATE VIEW timeline AS
WITH parts AS (SELECT *, 'request ' || arrival || ' (' || request || ')' AS track FROM request_waits),
-- One step can hold ops outside traces and several replays, on two chips whose times differ a little.
work AS (
  SELECT pid, engine_step, if(replay IS NULL, 'untraced ops', 'replay of trace ' || coalesce(any_value(trace)::VARCHAR, '?')) AS name, replay, sum(ops) AS ops, min(start_ns) AS first_ns, max(end_ns) AS last_ns,
    if(count(clock_error_ns) = count(*), max(clock_error_ns), NULL) AS clock_error_ns
  FROM step_work WHERE end_ns IS NOT NULL GROUP BY pid, engine_step, replay),
ran AS (
  SELECT pid, engine_step, greatest(min(first_ns), max(max(last_ns)) OVER (PARTITION BY pid ORDER BY engine_step ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW)) AS start_ns, max(last_ns) AS end_ns, sum(ops) AS ops,
    if(count(clock_error_ns) = count(*), max(clock_error_ns), NULL) AS clock_error_ns
  FROM work GROUP BY pid, engine_step),
-- Low means that the chips waited, for example until the host had sent the next op.
busy AS (
  SELECT r.pid, r.engine_step, 100 * sum(own_ns) / count(DISTINCT o.chip) / any_value(r.end_ns - r.start_ns) AS pct
  FROM ops o ASOF JOIN ran r ON o.pid = r.pid AND o.start_ns >= r.start_ns WHERE o.start_ns < r.end_ns GROUP BY ALL),
-- The work starts 1 ns late, because an arrow meets the innermost slice and should meet the prefill or decode.
nested AS (
  SELECT t.pid, t.track, t.clock_error_ns, i.name, i.engine_step, i.replay, i.ops, least(t.end_ns, i.last_ns) AS end_ns,
    greatest(t.start_ns + 1, i.first_ns, max(i.last_ns) OVER (PARTITION BY t.pid, t.request, t.engine_step ORDER BY i.first_ns ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW)) AS start_ns
  FROM parts t JOIN (FROM work QUALIFY count(*) OVER (PARTITION BY pid, engine_step) > 1) i USING (pid, engine_step) WHERE t.waiting_for LIKE 'prefill%' OR t.waiting_for LIKE 'decode%'),
-- Ops that follow each other in one scope, such as a layer of the model.
islands AS (
  SELECT *, row_number() OVER (PARTITION BY session, chip ORDER BY start_ns, call) - row_number() OVER (PARTITION BY session, chip, replay, scope ORDER BY start_ns, call) AS island
  FROM ops WHERE limited_by <> 'background'),
scoped AS (
  SELECT chip, scope, replay, min(start_ns) AS start_ns, max(end_ns) AS end_ns, count(*) AS ops, sum(own_ns) AS own_ns, sum(idle_before_ns) AS idle_before_ns, max(clock_error_ns) AS clock_error_ns
  FROM islands WHERE scope IS NOT NULL GROUP BY session, chip, replay, scope, island),
-- The host can send other ops after a replay, so the wait starts at the end of the last op of any kind.
last_op AS (SELECT session, chip, replay, max(end_ns) AS last_ns FROM ops WHERE limited_by <> 'background' GROUP BY ALL),
late AS (
  SELECT chip, max(greatest(s.end_ns, last_ns)) OVER (PARTITION BY session, chip ORDER BY replay ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW) AS start_ns, least(submit_ns, s.start_ns) AS end_ns, clock_error_ns
  FROM replays s LEFT JOIN last_op USING (session, chip, replay))
SELECT 'chip ' || chip AS owner, 'replays' AS track, 'replay of trace ' || coalesce(trace::VARCHAR, '?') AS name, start_ns, end_ns,
  {replay: replay, trace: trace, complete: complete, queued_us: queued_ns / 1e3, wait_for_host_us: wait_for_host_ns / 1e3, after_last_op_us: after_last_op_ns / 1e3, clock_error_us: clock_error_ns / 1e3}::JSON AS detail, clock_error_ns FROM replays
UNION ALL SELECT 'chip ' || chip, 'replays', 'wait for host', start_ns, end_ns, {clock_error_us: clock_error_ns / 1e3}::JSON, clock_error_ns FROM late WHERE end_ns > start_ns
UNION ALL SELECT 'chip ' || chip, if(limited_by = 'background', 'background ops', 'ops'), o.label, start_ns, end_ns,
  {call: call, replay: replay, scope: scope, inputs: p.inputs, outputs: o.outputs, kernels: p.stems, fidelity: p.fidelity, limited_by: limited_by, cores: o.cores, own_us: own_ns / 1e3, idle_before_us: idle_before_ns / 1e3, clock_mhz: round(1e3 / ns_per_cycle),
   buffer_share: buffer_share, sync_share: sync_share, whole: whole,
   core_cycles: {total: cycles, fpu: fpu, sfpu: sfpu, unpacker: unpacker, packer: packer}, noc_read_bytes: 32 * noc_read, noc_write_bytes: 32 * noc_write, clock_error_us: clock_error_ns / 1e3}::JSON, clock_error_ns
  FROM ops o LEFT JOIN programs p USING (pid, program)
UNION ALL SELECT 'chip ' || chip, 'ops', scope, start_ns, end_ns, {replay: replay, ops: ops, own_us: own_ns / 1e3, idle_before_us: idle_before_ns / 1e3}::JSON, clock_error_ns FROM scoped
-- The counters fail at different times, so each has a track. Rounds that got out of step can overlap.
UNION ALL SELECT 'chip ' || chip, if(reason LIKE 'no rate of %', 'missing ' || reason[12:], 'missing records'), reason, start_ns, least(end_ns, lead(start_ns) OVER (PARTITION BY chip, reason ORDER BY start_ns)), {clock_error_us: clock_error_ns / 1e3}::JSON, clock_error_ns FROM unread
UNION ALL SELECT 'host process ' || pid, 'thread ' || thread, if(name = 'scope', text, name), start_ns, end_ns, {a: a, b: b, c: c, d: d, text: text,
  engine_step: CASE WHEN name = 'scheduler.schedule' THEN nullif(d, 0) - 1 WHEN name IN ('model.execute', 'runner.execute', 'runner.sample', 'runner.read_tokens') THEN a END}::JSON, 0
  FROM events WHERE name <> 'process'
UNION ALL SELECT 'host process ' || pid, 'thread ' || thread, coalesce(p.label, 'unknown'), start_ns, end_ns,
  {call: call, trace: trace, cache_hit: cache_hit, inputs: p.inputs, outputs: p.outputs, kernels: p.kernels, attributes: p.attributes}::JSON, 0
  FROM calls c LEFT JOIN programs p USING (pid, program)
UNION ALL SELECT 'engine ' || pid, 'engine steps', CASE WHEN prefill_rows = 0 THEN 'decode' WHEN decode_rows = 0 THEN 'prefill' ELSE 'decode + prefill chunk' END, start_ns, end_ns,
  {engine_step: engine_step, decode_rows: decode_rows, prefill_rows: prefill_rows, prefill_tokens: prefill_tokens, running: running, waiting: waiting, kv_pct: kv_pct, model_ms: model_ms, replays: replays, ops: ran.ops, chip_busy_pct: round(pct, 1), clock_error_us: clock_error_ns / 1e3}::JSON, clock_error_ns
  FROM ran JOIN engine_steps USING (pid, engine_step) LEFT JOIN busy USING (pid, engine_step) WHERE end_ns > start_ns
UNION ALL SELECT 'engine ' || pid, track, coalesce('TTFT ' || ttft_ms::BIGINT || ' ms' || coalesce(', TPOT ' || round(decode_ms / nullif(output - 1, 0), 1) || ' ms', ''), 'no token'), start_ns, end_ns, {request: request, prompt: prompt, cached: cached, output: output, ttft_ms: ttft_ms, tpot_ms: decode_ms / nullif(output - 1, 0),
  queue_ms: queue_ms, prefill_ms: prefill_ms, decode_ms: decode_ms, longest_token_wait_ms: worst_token_ms, preempted: preempted, finished: finished}::JSON, clock_error_ns
  FROM (SELECT pid, track, request, min(start_ns) AS start_ns, max(coalesce(end_ns, start_ns)) AS end_ns, max(clock_error_ns) AS clock_error_ns FROM parts GROUP BY ALL) JOIN requests USING (request)
UNION ALL SELECT 'engine ' || pid, track, waiting_for, start_ns, end_ns, {engine_step: engine_step, prefilled: prefilled, prefill_beside: prefill_beside, drafts: drafts, accepted: accepted, clock_error_us: clock_error_ns / 1e3}::JSON, clock_error_ns
  FROM parts LEFT JOIN tokens USING (pid, request, engine_step)
UNION ALL SELECT 'engine ' || pid, track, name, start_ns, end_ns, {engine_step: engine_step, replay: replay, ops: ops, clock_error_us: clock_error_ns / 1e3}::JSON, clock_error_ns
  FROM nested WHERE end_ns > start_ns;
COMMENT ON VIEW timeline IS
'What did the host and both chips do around one moment?
Filter by start_ns and end_ns. clock_error_ns bounds how far a time of a chip can be off the host clock, and is NULL when
nobody knows. Host events are on that clock already.';

-- An arrow leaves and arrives inside a row of the timeline. The clocks of a chip and the host may disagree by clock_error_ns, so
-- work that seems to start before it was sent arrives at the moment of sending.
-- Which work caused which? schedule: a schedule made an engine step. submit: the host sent a trace replay to a chip.
-- send: the host sent an op outside a trace. token: an engine step computed a token of a request, or a part of its
-- prompt. read: a request waited until the host read its token. An engine step holds its submissions, because it runs
-- on the same thread.
CREATE VIEW arrows AS
SELECT 'submit' AS kind, 'host process ' || e.pid AS owner, 'thread ' || e.thread AS track, e.start_ns, 'chip ' || s.chip AS to_owner, 'replays' AS to_track,
  greatest(s.start_ns, e.start_ns) AS end_ns
FROM replays s JOIN (SELECT DISTINCT session, pid FROM chips) h USING (session) JOIN events e ON e.pid = h.pid AND e.name = 'trace.submit' AND e.a = s.replay AND e.start_ns = s.submit_ns
UNION ALL
SELECT 'send', 'host process ' || c.pid, 'thread ' || c.thread, c.start_ns, 'chip ' || o.chip, if(o.limited_by = 'background', 'background ops', 'ops'), greatest(o.start_ns, c.start_ns)
FROM calls c JOIN ops o USING (pid, call) WHERE c.trace IS NULL
UNION ALL
SELECT 'schedule', 'host process ' || s.pid, 'thread ' || s.thread, s.start_ns, 'host process ' || m.pid, 'thread ' || m.thread, m.start_ns
FROM events s JOIN events m ON m.pid = s.pid AND m.a = s.d - 1 AND m.name = 'model.execute' WHERE s.name = 'scheduler.schedule' AND s.d > 0 AND m.start_ns >= s.start_ns
UNION ALL
SELECT 'token', 'host process ' || t.pid, 'thread ' || m.thread, m.start_ns, 'engine ' || t.pid, 'request ' || t.arrival || ' (' || t.request || ')', greatest(t.start_ns, m.start_ns)
FROM request_waits t JOIN events m ON m.pid = t.pid AND m.name = 'model.execute' AND m.a = t.engine_step WHERE (t.waiting_for LIKE 'prefill%' OR t.waiting_for LIKE 'decode%') AND t.end_ns > m.start_ns
UNION ALL
SELECT 'read', 'engine ' || t.pid, 'request ' || t.arrival || ' (' || t.request || ')', t.start_ns, 'host process ' || r.pid, 'thread ' || r.thread, greatest(r.start_ns, t.start_ns)
FROM request_waits t JOIN events r ON r.pid = t.pid AND r.name = 'runner.read_tokens' AND r.a = t.engine_step WHERE t.waiting_for = 'wait for read' AND r.end_ns > t.start_ns;

-- One core runs one op at a time, so the cores of a track never overlap. Both ends use the lines of `clock`, which meet.
CREATE MACRO core_times(from_ns, to_ns) AS TABLE
WITH near AS (SELECT session, pid, chip, segment, replay, call, label FROM ops WHERE end_ns >= from_ns AND start_ns <= to_ns),
placed AS (
  SELECT n.session, n.label, c.*, c.start_cycle + c.cycles AS stop FROM cores c JOIN chips h USING (pid, opening, chip)
  JOIN near n ON n.session = h.session AND n.pid = c.pid AND n.chip = c.chip AND n.segment = c.segment AND n.replay IS NOT DISTINCT FROM c.replay AND n.call = c.call)
SELECT p.chip, p.x, p.y, p.call, p.replay, p.label, k.start_ns + ((p.start_cycle - k.cycle) * k.rate)::BIGINT AS start_ns, l.start_ns + ((p.stop - l.cycle) * l.rate)::BIGINT AS end_ns,
  p.session, p.segment, p.compute, p.cycles, p.fpu, p.sfpu, p.unpacker, p.packer, p.noc_read, p.noc_write, p.brisc, p.brisc_buffer, p.brisc_semaphore, p.ncrisc, p.ncrisc_buffer, p.ncrisc_semaphore, p.marks
FROM placed p ASOF JOIN clock k ON k.session = p.session AND k.chip = p.chip AND k.cycle <= p.start_cycle
ASOF JOIN clock l ON l.session = p.session AND l.chip = p.chip AND l.cycle <= p.stop;
COMMENT ON MACRO TABLE core_times IS
'When did each core run its part of each op?
One replay can hold ten thousand rows. The times of the kernels are in cycles, because the recorder does not know when a
kernel started.';

-- A long recording has more ops than a viewer can hold, so this has a fixed number of values instead. An op that lasts
-- longer than a part counts in each of them with its share.
-- How busy was each Tensix core over a long time? Divides the time into equal parts and gives the mean of each. Use
-- core_times for every op of a short time.
CREATE MACRO core_use(from_ns, to_ns, parts := 2000) AS TABLE
WITH near AS (
  SELECT session, chip, segment, replay, call, ns_per_cycle, start_ns, end_ns, unnest(range(greatest(0, (start_ns - from_ns) * parts // (to_ns - from_ns)), least(parts, (end_ns - from_ns) * parts // (to_ns - from_ns) + 1))) AS part
  FROM ops WHERE end_ns >= from_ns AND start_ns < to_ns AND end_ns > start_ns),
length AS (SELECT (to_ns - from_ns) / parts AS ns),
shares AS (
  SELECT session, chip, segment, replay, call, part, ns_per_cycle, (least(end_ns, from_ns + (part + 1) * ns) - greatest(start_ns, from_ns + part * ns)) / (end_ns - start_ns) AS share FROM near, length),
used AS (
  SELECT chip, x, y, part, sum(cycles * ns_per_cycle * share) AS ns, sum(fpu * ns_per_cycle * share) AS fpu, sum(sfpu * ns_per_cycle * share) AS sfpu, 32 * sum(noc_read * share) AS noc_read, 32 * sum(noc_write * share) AS noc_write
  FROM cores c JOIN chips h USING (pid, opening, chip) JOIN shares n USING (session, chip, segment, call) WHERE n.replay IS NOT DISTINCT FROM c.replay GROUP BY ALL)
SELECT p.chip, p.x, p.y, (from_ns + part.part * length.ns)::BIGINT AS start_ns, least(100, round(100 * coalesce(u.ns, 0) / length.ns, 1)) AS in_use_pct, round(100 * coalesce(u.fpu, 0) / length.ns, 1) AS fpu_pct,
  round(100 * coalesce(u.sfpu, 0) / length.ns, 1) AS sfpu_pct, round(coalesce(u.noc_read, 0) / length.ns, 3) AS noc_read_gbps, round(coalesce(u.noc_write, 0) / length.ns, 3) AS noc_write_gbps
FROM (SELECT DISTINCT chip, x, y FROM used) p CROSS JOIN (SELECT unnest(range(parts)) AS part) part CROSS JOIN length LEFT JOIN used u ON u.chip = p.chip AND u.x = p.x AND u.y = p.y AND u.part = part.part;

-- Perfetto shows this text beside the name of a track.
CREATE MACRO track_help(track) AS CASE
  WHEN track = 'engine steps' THEN 'One slice per step of the engine, from the start to the end of its work on the chips.'
  WHEN track LIKE 'request %' THEN 'What this request waited for at each moment. wait for step: the chips had not started its next step. wait for read: they had finished it, but the engine had not read the token.'
  WHEN track = 'replays' THEN 'One slice per execution of a Metal trace. Between them, the chip may wait for the host.'
  WHEN track = 'ops' THEN 'Layers of the model, and below them their ops.'
  WHEN track = 'background ops' THEN 'Ops that run beside many others, such as a prefetcher.'
  WHEN track LIKE 'missing%' THEN 'Times without records or values. An empty track above does not mean an idle chip here.'
  WHEN track LIKE 'thread %' THEN 'Events and op calls of one host thread.'
  WHEN track LIKE 'core %' THEN 'What this Tensix core ran, or in an overview the share of the time in which it ran an op.'
  WHEN track = 'clock' THEN 'The clock of the Tensix cores. It falls when the chip is hot or reaches its power limit.'
  WHEN track = 'Tensix cores in use' THEN '100% means that all Tensix cores of the chip ran an op.'
  WHEN track IN ('FPU use', 'SFPU use') THEN '100% means that all Tensix cores of the chip computed with it all the time.'
  WHEN track IN ('NoC read', 'NoC write') THEN 'What the kernels of the ops moved, between cores or from and to DRAM.'
  WHEN track = 'overwritten' THEN 'Op records that the chip replaced before the host read them.'
  WHEN track = 'cpu' THEN 'How many processors of the host the process kept busy.'
  WHEN track = 'kv cache' THEN 'Share of the KV cache that requests hold.' END;

-- What a viewer draws, with times that count from the start of the flight.
-- What does Perfetto show? One row per track, slice, value or end of an arrow. from_ns and to_ns select a part. track
-- is the number of the track, and both ends of an arrow have its number. With overview := true it has layers and the
-- use of each core instead of every op. Perfetto points an arrow to the slice that starts later, so an arrow inside
-- clock_error_ns can point backwards. Perfetto draws a counter until its next value, so look at the track of missing
-- records before you trust a flat line.
CREATE MACRO perfetto(from_ns, to_ns, overview := false, link := '') AS TABLE
WITH shown AS (
  -- A slice that crosses the ends of the part is cut there. Its details still describe all of it.
  SELECT owner, track, replace(name, 'generic:', '') AS name, greatest(start_ns, from_ns) AS start_ns, -- short enough for a small slice
    least(coalesce(end_ns, if(track LIKE 'missing%', to_ns, start_ns)), to_ns) AS end_ns, detail FROM timeline
  WHERE coalesce(end_ns, if(track LIKE 'missing%', to_ns, start_ns)) >= from_ns AND start_ns <= to_ns AND NOT (overview AND (detail->>'call') IS NOT NULL)),
used AS (
  SELECT * REPLACE (greatest(start_ns, from_ns) AS start_ns, least(end_ns, to_ns) AS end_ns), 'chip ' || chip || ' Tensix cores' AS owner, 'core ' || x || ',' || y AS track,
    -- The core that finished last decided when the op ended.
    row_number() OVER (PARTITION BY session, chip, segment, replay, call ORDER BY end_ns DESC, x, y) = 1 AS last
  -- An op can reach into the part while some of its cores ran only outside it.
  FROM core_times(from_ns, to_ns) WHERE NOT overview AND end_ns >= from_ns AND start_ns <= to_ns),
means AS (FROM core_use(from_ns, to_ns) WHERE overview),
values AS (
  SELECT owner, coalesce(nullif(counter[length(owner) + 2:], ''), counter) AS name, start_ns, unit, value FROM (
    SELECT if(counter LIKE 'process %', 'host ', '') || coalesce(nullif(regexp_extract(counter, '^(chip|process|engine) \d+'), ''), 'host') AS owner,
      if(counter LIKE 'process %', 'host ', '') || counter AS counter, unit, value, greatest(start_ns, from_ns) AS start_ns
    FROM counters WHERE value IS NOT NULL AND end_ns >= from_ns AND start_ns <= to_ns)
  UNION ALL SELECT 'chip ' || chip, counter, greatest(start_ns, from_ns), unit, value FROM (
    FROM chip_use WHERE start_ns <= to_ns AND NOT overview QUALIFY coalesce(lead(start_ns) OVER (PARTITION BY chip, counter ORDER BY start_ns), to_ns) >= from_ns)
  UNION ALL SELECT 'chip ' || chip, unnest(['Tensix cores in use', 'FPU use', 'SFPU use', 'NoC read', 'NoC write']), start_ns, unnest(['%', '%', '%', 'GB/s', 'GB/s']),
    unnest([avg(in_use_pct), avg(fpu_pct), avg(sfpu_pct), sum(noc_read_gbps), sum(noc_write_gbps)]) FROM means GROUP BY chip, start_ns
  UNION ALL SELECT 'chip ' || chip || ' Tensix cores', 'core ' || x || ',' || y, start_ns, '%', in_use_pct FROM means),
found AS (
  SELECT owner, track, NULL AS unit FROM shown UNION SELECT DISTINCT owner, track, NULL FROM used UNION SELECT DISTINCT owner, name, unit FROM values),
groups AS (
  SELECT owner, row_number() OVER (ORDER BY list_position(['flight', 'engine', 'host process', 'chip', 'host'], regexp_extract(owner, '^\D*[^\d ]')), owner LIKE '%cores', try_cast(regexp_extract(owner, '\d+') AS BIGINT)) AS id
  FROM (SELECT 'flight' AS owner UNION SELECT owner FROM found)),
tracks AS (
  SELECT id AS parent, owner, track, unit, 1000 + row_number() OVER (ORDER BY id, unit IS NOT NULL AND owner NOT LIKE '%cores', track IN ('engine steps', 'replays') DESC, track = 'ops' DESC, track = 'background ops' DESC,
    try_cast(regexp_extract(track, '\d+') AS BIGINT), try_cast(regexp_extract(track, ',(\d+)$', 1) AS BIGINT), track) AS id
  FROM found JOIN groups USING (owner)),
linked AS (
  SELECT kind, owner, track, start_ns, to_owner, to_track, end_ns FROM arrows WHERE NOT (overview AND kind = 'send')
  UNION ALL SELECT 'last core', 'chip ' || o.chip, if(o.limited_by = 'background', 'background ops', 'ops'), o.start_ns, c.owner, c.track, greatest(c.start_ns, o.start_ns)
  FROM used c JOIN ops o ON o.session = c.session AND o.chip = c.chip AND o.segment = c.segment AND o.replay IS NOT DISTINCT FROM c.replay AND o.call = c.call WHERE c.last),
joined AS (
  SELECT a.*, row_number() OVER () AS arrow, f.id, t.id AS to_id
  FROM linked a JOIN tracks f USING (owner, track) JOIN tracks t ON t.owner = a.to_owner AND t.track = a.to_track WHERE a.start_ns >= from_ns AND a.end_ns <= to_ns),
drawn AS (
  -- Perfetto orders only what is inside another track, so the flight holds all groups.
  SELECT 'track' AS kind, id AS track, owner AS name, NULL::BIGINT AS at_ns, NULL::BIGINT AS dur_ns, NULL::DOUBLE AS value, NULL::BIGINT AS arrow, {parent: if(owner = 'flight', NULL, 1), rank: id}::JSON AS args FROM groups
  -- The main thread has the number of its process.
  UNION ALL SELECT 'track', id, if(track = replace(owner, 'host process', 'thread'), 'main thread', track), NULL, NULL, NULL, NULL, {parent: parent, rank: id, unit: unit, help: track_help(track)}::JSON FROM tracks
  -- Perfetto starts its axis at the first event, so this slice makes its times those of the flight, whatever the part.
  -- A saved file has no link and nobody tells Perfetto where to look, so there the slice is as long as the part.
  UNION ALL SELECT 'slice', id, concat_ws(' ', kind, array_to_string(command, ' ')), if(link = '', from_ns, started_ns), if(link = '', to_ns - from_ns, greatest(coalesce(ended_ns, 0), to_ns) - started_ns), NULL, NULL,
    if(overview, {note: note, overview: 'The ops are left out. Click a slice of engine steps or replays and its link open_this_part to see them.'}::JSON, {note: note}::JSON)
    FROM run JOIN groups ON owner = 'flight'
  UNION ALL SELECT 'slice', id, name, start_ns, end_ns - start_ns, NULL, NULL, if(overview AND link <> '' AND track IN ('engine steps', 'replays'),
      json_merge_patch(detail, json_object('open_this_part', format('{}?from={:.4f}&to={:.4f}', link, greatest(0, (start_ns - started_ns) / 1e9 - 0.005), (end_ns - started_ns) / 1e9 + 0.005))), detail)
    FROM shown JOIN tracks USING (owner, track), run
  UNION ALL SELECT 'slice', id, replace(label, 'generic:', ''), start_ns, end_ns - start_ns, NULL, NULL,
    -- Level 1 has no times of kernels, and millions of empty fields would double the size.
    if(brisc IS NULL, {call: call, replay: replay, cycles: cycles, fpu: fpu, sfpu: sfpu, unpacker: unpacker, packer: packer, noc_read_bytes: 32 * noc_read, noc_write_bytes: 32 * noc_write}::JSON,
      {call: call, replay: replay, cycles: cycles, fpu: fpu, sfpu: sfpu, unpacker: unpacker, packer: packer, noc_read_bytes: 32 * noc_read, noc_write_bytes: 32 * noc_write, brisc: brisc, brisc_buffer: brisc_buffer,
       brisc_semaphore: brisc_semaphore, ncrisc: ncrisc, ncrisc_buffer: ncrisc_buffer, ncrisc_semaphore: ncrisc_semaphore, marks: if(list_max(marks) > 0, marks, NULL)}::JSON) FROM used JOIN tracks USING (owner, track)
  UNION ALL SELECT 'value', id, name, start_ns, NULL, value, NULL, NULL FROM values v JOIN tracks t ON t.owner = v.owner AND t.track = v.name AND t.unit = v.unit
  UNION ALL SELECT 'arrow', id, kind, start_ns, NULL, NULL, arrow, NULL FROM joined
  UNION ALL SELECT 'arrow', to_id, kind, end_ns, NULL, NULL, arrow, NULL FROM joined)
SELECT d.kind, track, name, at_ns - started_ns AS at_ns, dur_ns, value, arrow, args FROM drawn d, run;
