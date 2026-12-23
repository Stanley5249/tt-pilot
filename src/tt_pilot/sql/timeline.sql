-- ---------------------------------------------------------------------------------------------------------------
-- Everything on one clock
-- ---------------------------------------------------------------------------------------------------------------

-- A round adds up the intervals of all banks or links, which the host reads one after the other. When one of them is
-- missing, or the rounds got out of step, the sum is unknown. DuckDB takes a bare from_ns for the parameter of perfetto(),
-- so the columns of flows need their table here.
CREATE VIEW counters AS
WITH places AS (
  SELECT session, chip, kind, if(metric LIKE 'write%', 'write', metric) AS way, f.from_ns AS begin_ns, f.to_ns AS end_ns, error_ns, bytes / (f.to_ns - f.from_ns) AS rate,
    row_number() OVER (PARTITION BY session, source, metric ORDER BY f.from_ns) AS round, count(DISTINCT (source, metric)) OVER (PARTITION BY session, chip, kind, way) AS places
  FROM flows f WHERE metric IN ('read', 'write', 'write_posted', 'sent', 'received') AND if(kind = 'eth', channel, bank) IS NOT NULL),
rounds AS (
  SELECT chip, kind, way, min(p.begin_ns) AS start_ns, max(p.end_ns) AS last_ns, max(p.begin_ns) - min(p.begin_ns) + max(p.end_ns) - min(p.end_ns) AS spread,
    if(count(rate) = any_value(places) AND spread < 0.5 * (last_ns - start_ns), sum(rate), NULL) AS value, max(p.error_ns) + spread AS error_ns
  FROM places p GROUP BY session, chip, kind, way, round),
used AS (SELECT a AS process, start_ns, b, c, d, lag(start_ns) OVER w AS before_ns, c - lag(c) OVER w AS cpu_ns FROM events WHERE name = 'process' WINDOW w AS (PARTITION BY a ORDER BY start_ns))
SELECT 'chip ' || chip || ' ' || if(kind = 'eth', 'ethernet', kind) || ' ' || way AS counter, start_ns, last_ns AS end_ns, value, 'GB/s' AS unit, error_ns::BIGINT AS error_ns FROM rounds
UNION ALL SELECT 'chip ' || chip || ' ' || unnest(['power', 'current', 'temperature', 'firmware clock']), before_ns, after_ns,
  unnest([power_w, current_a, asic_c, aiclk_mhz]::DOUBLE[]), unnest(['W', 'A', 'C', 'MHz']), NULL FROM firmware
UNION ALL SELECT 'chip ' || chip || ' clock', ns, ns + length, 1000 / rate, 'MHz', error_ns FROM clock
UNION ALL SELECT 'chip ' || chip || ' records overwritten', time_ns::BIGINT, time_ns::BIGINT, overwritten::DOUBLE, 'records', 0 FROM telemetry
UNION ALL SELECT 'process ' || process || ' memory', start_ns, start_ns, b / 1e9, 'GB', NULL FROM used
UNION ALL SELECT 'process ' || process || ' cpu', before_ns, start_ns, if(cpu_ns >= 0, cpu_ns / (start_ns - before_ns), NULL), 'cores', NULL FROM used WHERE before_ns IS NOT NULL
UNION ALL SELECT DISTINCT 'host free memory', start_ns, start_ns, d / 1e9, 'GB', NULL FROM used
UNION ALL SELECT 'engine ' || pid || ' ' || unnest(['running', 'waiting', 'kv cache']), end_ns, end_ns, unnest([a, b, c / 1e4]::DOUBLE[]),
  unnest(['requests', 'requests', '%']), 0 FROM events WHERE name = 'scheduler.schedule';
COMMENT ON VIEW counters IS
'How did traffic, power, memory and load change over time?
A rate is the mean from start_ns to end_ns. Other values were read between the two.
When both are equal, that is the moment of the reading.
error_ns bounds the error of the ends, and is NULL when nobody knows how old a value was.
A value only shares the time with the op or request beside it.';

-- Where the chip may have worked although no op is shown. A reader that fell behind skips to the oldest records that all
-- cores still have, so nothing is known between two segments. Records are numbered from 0, so a first one with a higher
-- number follows others.
CREATE VIEW unread AS
WITH segments AS (
  SELECT session, chip, segment, min(start_ns) AS first_ns, max(end_ns) AS last_ns, arg_min(error_ns, start_ns) AS first_error, arg_max(error_ns, end_ns) AS last_error
  FROM ops GROUP BY ALL),
pairs AS (
  SELECT session, chip, lag(last_ns) OVER w AS last_ns, lag(last_error) OVER w AS last_error, first_ns, first_error
  FROM segments WINDOW w AS (PARTITION BY session, chip ORDER BY segment)),
late AS (SELECT DISTINCT session, chip FROM core_records WHERE first_index > 0)
SELECT chip, least(last_ns, first_ns) AS start_ns, first_ns AS end_ns, if(last_error IS NULL OR first_error IS NULL, NULL, greatest(last_error, first_error)) AS error_ns,
  'op records skipped' AS what FROM pairs WHERE last_ns IS NOT NULL
UNION ALL SELECT chip, c.time_ns, first_ns, first_error, 'first op records missing' FROM pairs p JOIN chips c USING (session, chip) SEMI JOIN late USING (session, chip) WHERE last_ns IS NULL
UNION ALL SELECT chip, coalesce(unreadable_since_ns, opened_ns), ended_ns, 0, 'chip stopped answering'
  FROM coverage JOIN (SELECT chip, max(time_ns) AS opened_ns FROM chips GROUP BY chip) USING (chip), run WHERE error IS NOT NULL
UNION ALL SELECT regexp_extract(counter, '\d+')::UTINYINT, start_ns, end_ns, error_ns, 'no rate of ' || regexp_replace(counter, '^chip \d+ ', '') FROM counters WHERE unit = 'GB/s' AND value IS NULL;
COMMENT ON VIEW unread IS
'When may a chip have worked although nothing here shows it?
Lists skipped or removed op records, a chip that stopped answering and counter intervals without a value.
An op that lacks only some cores has whole = false instead. end_ns is NULL while a recording runs.';

-- A step without a ready token computed a part of the prompt, so its work belongs to the wait for the next token.
CREATE VIEW token_times AS
WITH life AS (
  SELECT pid, text AS request, min(start_ns) FILTER (name = 'request.arrived') AS arrived_ns, min(start_ns) FILTER (name = 'request.scheduled') AS scheduled_ns
  FROM events WHERE name IN ('request.arrived', 'request.scheduled') GROUP BY ALL),
span AS (
  SELECT t.*, coalesce(max(ready_ns) OVER (PARTITION BY pid, request ORDER BY step ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW), scheduled_ns) AS since_ns,
    min(ready_ns) OVER (PARTITION BY pid, request ORDER BY step ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS until_ns
  FROM tokens t LEFT JOIN life USING (pid, request)),
chip AS (SELECT pid, step, min(start_ns) AS first_ns, max(end_ns) AS last_ns, if(count(error_ns) = count(*), max(error_ns), NULL) AS error_ns
  FROM step_work WHERE end_ns IS NOT NULL GROUP BY ALL),
work AS (
  SELECT s.*, max(error_ns) OVER (PARTITION BY pid, request, until_ns) AS error_ns,
    greatest(since_ns, first_ns, max(last_ns) OVER (PARTITION BY pid, request, until_ns ORDER BY step ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW)) AS start_ns, if(last_ns IS NULL, NULL, least(until_ns, last_ns)) AS end_ns -- least skips a NULL
  FROM span s LEFT JOIN chip USING (pid, step) WHERE until_ns IS NOT NULL),
ran AS (FROM work WHERE end_ns > start_ns),
part AS (
  SELECT pid, request, 'queue' AS part, NULL::BIGINT AS step, arrived_ns AS start_ns, scheduled_ns AS end_ns, 0 AS error_ns FROM life WHERE arrived_ns IS NOT NULL
  UNION ALL SELECT pid, request, if(prefilled > 0, 'prefill', if(prefill_beside > 0, 'decode + prefill of others', 'decode')), step, start_ns, end_ns, error_ns FROM ran
  UNION ALL SELECT pid, request, 'wait for step', step, coalesce(lag(end_ns) OVER (PARTITION BY pid, request, until_ns ORDER BY step), since_ns), start_ns, error_ns FROM ran
  UNION ALL SELECT pid, request, if(count(end_ns) = count(*), 'wait for read', 'no chip times'), max(step), coalesce(max(end_ns) FILTER (end_ns > start_ns), any_value(since_ns)), until_ns, any_value(error_ns)
  FROM work GROUP BY pid, request, until_ns)
SELECT pid, request, dense_rank() OVER (PARTITION BY pid ORDER BY coalesce(arrived_ns, scheduled_ns), request) AS arrival, step, part, start_ns, end_ns, error_ns
FROM part JOIN life USING (pid, request) WHERE end_ns IS NULL OR end_ns > start_ns;
COMMENT ON VIEW token_times IS
'What was a request waiting for at each moment?
The parts of a step add up to the time between two tokens. prefill and decode are the times when a chip ran the step, for
all requests in it. wait for step: the chips had not started the next step of this request. wait for read: they had
finished it, and the engine had not read the token. They may run the next step by then, which counts for the next token
only from the moment of the read. no chip times: the recording lacks the end of the step on the chips.';

-- Host spans of one thread nest, and so do the rows of every other track, because a viewer stacks what overlaps.
CREATE VIEW timeline AS
-- One step can hold ops outside traces and several replays, on two chips whose times differ a little.
WITH inside AS (
  SELECT pid, step, if(replay IS NULL, 'untraced ops', 'trace ' || coalesce(any_value(trace)::VARCHAR, '?')) AS name, replay, sum(ops) AS ops, min(start_ns) AS first_ns, max(end_ns) AS last_ns
  FROM step_work WHERE end_ns IS NOT NULL GROUP BY pid, step, replay QUALIFY count(*) OVER (PARTITION BY pid, step) > 1),
-- The work starts 1 ns late, because an arrow meets the innermost slice and should meet the prefill or decode.
nested AS (
  SELECT t.pid, t.request, t.arrival, t.error_ns, i.name, i.step, i.replay, i.ops, least(t.end_ns, i.last_ns) AS end_ns,
    greatest(t.start_ns + 1, i.first_ns, max(i.last_ns) OVER (PARTITION BY t.pid, t.request, t.step ORDER BY i.first_ns ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW)) AS start_ns
  FROM token_times t JOIN inside i USING (pid, step) WHERE t.part LIKE 'prefill%' OR t.part LIKE 'decode%')
SELECT 'chip ' || chip AS owner, 'traces' AS track, 'trace ' || coalesce(trace::VARCHAR, '?') AS name, start_ns, end_ns,
  {replay: replay, complete: complete, queued_us: queued_ns / 1e3, starved_us: starved_ns / 1e3, tail_us: tail_ns / 1e3, error_us: error_ns / 1e3}::JSON AS detail, error_ns FROM steps
UNION ALL SELECT 'chip ' || chip, if(limit_by = 'background', 'background', 'ops'), o.label, start_ns, end_ns,
  {program: program, replay: replay, scope: scope, inputs: p.inputs, outputs: o.outputs, kernels: p.stems, fidelity: p.fidelity, limit_by: limit_by, cores: o.cores, own_us: own_ns / 1e3, gap_us: gap_ns / 1e3,
   buffer_share: buffer_share, sync_share: sync_share, whole: whole, error_us: error_ns / 1e3}::JSON, error_ns
  FROM ops o LEFT JOIN programs p USING (pid, number)
UNION ALL SELECT 'chip ' || chip, 'unread', what, start_ns, end_ns, {error_us: error_ns / 1e3}::JSON, error_ns FROM unread
UNION ALL SELECT 'process ' || pid, 'thread ' || thread, if(name = 'scope', text, name), start_ns, end_ns, {a: a, b: b, c: c, d: d, text: text,
  step: CASE WHEN name = 'scheduler.schedule' THEN nullif(d, 0) - 1 WHEN name IN ('model.execute', 'runner.execute', 'runner.sample', 'runner.read_tokens') THEN a END}::JSON, 0
  FROM events WHERE name <> 'process'
UNION ALL SELECT 'process ' || pid, 'thread ' || thread, coalesce(p.label, 'unknown'), start_ns, end_ns,
  {program: program, trace: trace, cache_hit: cache_hit, inputs: p.inputs, outputs: p.outputs, kernels: p.kernels, attributes: p.attributes}::JSON, 0
  FROM calls c LEFT JOIN programs p USING (pid, number)
UNION ALL SELECT 'engine ' || pid, 'request ' || arrival || ' (' || request || ')', part, start_ns, end_ns, {step: step, prefilled: prefilled, prefill_beside: prefill_beside, drafts: drafts, accepted: accepted, error_us: error_ns / 1e3}::JSON, error_ns
  FROM token_times LEFT JOIN tokens USING (pid, request, step)
UNION ALL SELECT 'engine ' || pid, 'request ' || arrival || ' (' || request || ')', name, start_ns, end_ns, {step: step, replay: replay, ops: ops, error_us: error_ns / 1e3}::JSON, error_ns
  FROM nested WHERE end_ns > start_ns;
COMMENT ON VIEW timeline IS
'What did the host and both chips do around one moment?
Filter by start_ns and end_ns. error_ns bounds how far a time of a chip can be off the host clock, and is NULL when
nobody knows. Host events are on that clock already.';

-- An arrow leaves and arrives inside a row of the timeline. The clocks of a chip and the host may disagree by error_ns, so
-- work that seems to start before it was sent arrives at the moment of sending.
CREATE VIEW arrows AS
SELECT 'submit' AS kind, 'process ' || e.pid AS owner, 'thread ' || e.thread AS track, e.start_ns, 'chip ' || s.chip AS to_owner, 'traces' AS to_track,
  greatest(s.start_ns, e.start_ns) AS end_ns
FROM steps s JOIN (SELECT DISTINCT session, pid FROM chips) h USING (session) JOIN events e ON e.pid = h.pid AND e.name = 'trace.submit' AND e.a = s.replay AND e.start_ns = s.submit_ns
UNION ALL
SELECT 'send', 'process ' || c.pid, 'thread ' || c.thread, c.start_ns, 'chip ' || o.chip, if(o.limit_by = 'background', 'background', 'ops'), greatest(o.start_ns, c.start_ns)
FROM calls c JOIN ops o USING (pid, program) WHERE c.trace IS NULL
UNION ALL
SELECT 'schedule', 'process ' || s.pid, 'thread ' || s.thread, s.start_ns, 'process ' || m.pid, 'thread ' || m.thread, m.start_ns
FROM events s JOIN events m ON m.pid = s.pid AND m.a = s.d - 1 AND m.name = 'model.execute' WHERE s.name = 'scheduler.schedule' AND s.d > 0 AND m.start_ns >= s.start_ns
UNION ALL
SELECT 'token', 'process ' || t.pid, 'thread ' || m.thread, m.start_ns, 'engine ' || t.pid, 'request ' || t.arrival || ' (' || t.request || ')', greatest(t.start_ns, m.start_ns)
FROM token_times t JOIN events m ON m.pid = t.pid AND m.name = 'model.execute' AND m.a = t.step WHERE (t.part LIKE 'prefill%' OR t.part LIKE 'decode%') AND t.end_ns > m.start_ns;
COMMENT ON VIEW arrows IS
'Which work caused which?
schedule: a schedule made an engine step. submit: the host sent a trace replay to a chip. send: the host sent an op outside
a trace. token: an engine step computed a token of a request, or a part of its prompt.
An engine step holds its submissions, because it runs on the same thread.';

-- One core runs one op at a time, so the cores of a track never overlap. Both ends use the lines of `clock`, which meet.
CREATE MACRO core_times(from_ns, to_ns) AS TABLE
WITH near AS (SELECT session, pid, chip, segment, replay, program, label FROM ops WHERE end_ns >= from_ns AND start_ns <= to_ns),
placed AS (
  SELECT n.session, n.label, c.*, c.start + c.cycles AS stop FROM cores c JOIN chips h USING (pid, opening, chip)
  JOIN near n ON n.session = h.session AND n.pid = c.pid AND n.chip = c.chip AND n.segment = c.segment AND n.replay IS NOT DISTINCT FROM c.replay AND n.program = c.program)
SELECT p.chip, p.x, p.y, p.program, p.replay, p.label, k.ns + ((p.start - k.cycle) * k.rate)::BIGINT AS start_ns, l.ns + ((p.stop - l.cycle) * l.rate)::BIGINT AS end_ns,
  {program: program, replay: replay, compute: compute, cycles: cycles, fpu: fpu, sfpu: sfpu, unpacker: unpacker, packer: packer, noc_read: noc_read, noc_write: noc_write,
   brisc: brisc, brisc_buffer: brisc_buffer, brisc_semaphore: brisc_semaphore, ncrisc: ncrisc, ncrisc_buffer: ncrisc_buffer, ncrisc_semaphore: ncrisc_semaphore, marks: marks}::JSON AS detail
FROM placed p ASOF JOIN clock k ON k.session = p.session AND k.chip = p.chip AND k.cycle <= p.start
ASOF JOIN clock l ON l.session = p.session AND l.chip = p.chip AND l.cycle <= p.stop;
COMMENT ON MACRO TABLE core_times IS
'When did each core run its part of each op?
Pick a short time, because one step can hold ten thousand rows. detail has the times of the kernels in cycles. The
recorder does not know when a kernel started.';

-- One event of the Trace Event Format per row. A viewer needs an outer slice before its inner ones, and a slice before
-- the arrows that touch it, and the start of an arrow before its end. Perfetto rejects a row whose ts or dur is null.
CREATE MACRO perfetto(from_ns, to_ns, with_cores := false) AS TABLE
WITH shown AS (
  SELECT owner, track, name, start_ns, coalesce(end_ns, if(track = 'unread', to_ns, start_ns)) AS end_ns, detail FROM timeline
  WHERE coalesce(end_ns, if(track = 'unread', to_ns, start_ns)) >= from_ns AND start_ns <= to_ns
  UNION ALL SELECT 'chip ' || chip || ' cores', 'core ' || x || ',' || y, label, start_ns, end_ns, detail FROM core_times(if(with_cores, from_ns, NULL), to_ns)),
values AS (
  SELECT coalesce(nullif(regexp_extract(counter, '^(chip|process|engine) \d+'), ''), 'host') AS owner, counter AS name, greatest(start_ns, from_ns) AS start_ns, json_object(unit, value) AS value -- Perfetto adds the unit to the name
  FROM counters WHERE value IS NOT NULL AND end_ns >= from_ns AND start_ns <= to_ns),
tracks AS (
  SELECT owner, track, dense_rank() OVER (ORDER BY owner) AS pid, row_number() OVER (ORDER BY owner, track) AS tid
  FROM (SELECT DISTINCT owner, track FROM shown UNION SELECT DISTINCT owner, '' FROM values)),
joined AS (
  SELECT a.*, row_number() OVER () AS id, f.pid, f.tid, t.pid AS to_pid, t.tid AS to_tid
  FROM arrows a JOIN tracks f USING (owner, track) JOIN tracks t ON t.owner = a.to_owner AND t.track = a.to_track WHERE a.start_ns >= from_ns AND a.end_ns <= to_ns),
origin AS (SELECT least((SELECT min(start_ns) FROM timeline), (SELECT min(start_ns) FROM counters)) AS zero_ns),
rows AS (
  SELECT 'M' AS ph, pid, tid, 'process_name' AS name, NULL::BIGINT AS at_ns, NULL::BIGINT AS dur_ns, NULL::BIGINT AS id, {name: owner}::JSON AS args FROM tracks
  UNION ALL SELECT 'M', pid, tid, 'process_sort_index', NULL, NULL, NULL, {sort_index: CASE split_part(owner, ' ', 1) WHEN 'engine' THEN 1 WHEN 'process' THEN 2 WHEN 'chip' THEN 3 ELSE 4 END}::JSON FROM tracks
  UNION ALL SELECT 'M', pid, tid, 'thread_name', NULL, NULL, NULL, {name: track}::JSON FROM tracks WHERE track <> ''
  UNION ALL SELECT 'X', pid, tid, name, start_ns, end_ns - start_ns, NULL, detail FROM shown JOIN tracks USING (owner, track)
  UNION ALL SELECT 'C', pid, tid, name, start_ns, NULL, NULL, value FROM values JOIN tracks USING (owner) WHERE track = ''
  UNION ALL SELECT 's', pid, tid, kind, start_ns, NULL, id, NULL FROM joined
  UNION ALL SELECT 'f', to_pid, to_tid, kind, end_ns, NULL, id, NULL FROM joined)
SELECT ph, pid, tid, name, 'tt-pilot' AS cat, coalesce(at_ns - zero_ns, 0) / 1e3 AS ts, coalesce(dur_ns, 0) / 1e3 AS dur, id, 'e' AS bp, args
FROM rows, origin ORDER BY at_ns NULLS FIRST, strpos('XCsf', ph), dur_ns DESC;
COMMENT ON MACRO TABLE perfetto IS
'How do I look at the timeline in a viewer?
`tt-pilot perfetto` prints a link that opens it. from_ns and to_ns select a part, and with_cores := true adds core_times.
Perfetto points an arrow to the slice that starts later, so an arrow inside error_ns can point backwards.
Perfetto draws a counter until its next value, so look at the unread track before you trust a flat line.';
