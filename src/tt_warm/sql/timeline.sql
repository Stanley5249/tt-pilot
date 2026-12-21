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
-- cores still have, so nothing is known between two stretches. Records are numbered from 0, so a first one with a higher
-- number follows others.
CREATE VIEW unread AS
WITH stretches AS (
  SELECT session, chip, stretch, min(start_ns) AS first_ns, max(end_ns) AS last_ns, arg_min(error_ns, start_ns) AS first_error, arg_max(error_ns, end_ns) AS last_error
  FROM ops GROUP BY ALL),
pairs AS (
  SELECT session, chip, lag(last_ns) OVER w AS last_ns, lag(last_error) OVER w AS last_error, first_ns, first_error
  FROM stretches WINDOW w AS (PARTITION BY session, chip ORDER BY stretch)),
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

CREATE VIEW timeline AS
SELECT 'chip ' || chip || ' steps' AS track, 'trace ' || coalesce(trace::VARCHAR, '?') AS name, start_ns, end_ns,
  {replay: replay, complete: complete, error_us: error_ns / 1e3}::JSON AS detail, error_ns FROM steps
UNION ALL SELECT 'chip ' || chip || if(limit_by = 'background', ' background', ' ops'), label, start_ns, end_ns,
  {program: program, scope: scope, outputs: outputs, limit_by: limit_by, cores: cores, own_us: own_ns / 1e3, whole: whole, error_us: error_ns / 1e3}::JSON, error_ns FROM ops
UNION ALL SELECT 'chip ' || chip || ' unread', what, start_ns, end_ns, {error_us: error_ns / 1e3}::JSON, error_ns FROM unread
UNION ALL SELECT 'host ' || pid || ' thread ' || thread, name, start_ns, end_ns, {a: a, b: b, c: c, d: d, text: text,
  step: CASE WHEN name = 'scheduler.schedule' THEN nullif(d, 0) - 1 WHEN name IN ('model.execute', 'runner.execute', 'runner.sample', 'runner.read_tokens') THEN a END}::JSON, 0 FROM events;
COMMENT ON VIEW timeline IS
'What did the host and both chips do around one moment?
Filter by start_ns and end_ns. error_ns bounds how far a time of a chip can be off the host clock, and is NULL when
nobody knows. Host events are on that clock already.';

CREATE MACRO perfetto(from_ns, to_ns) AS TABLE
WITH shown AS (SELECT *, dense_rank() OVER (ORDER BY track) AS tid FROM timeline WHERE coalesce(end_ns, if(track LIKE '% unread', to_ns, NULL)) >= from_ns AND start_ns <= to_ns),
slices AS (
  SELECT {ph: 'X', pid: 1, tid: tid, name: name, ts: (start_ns - from_ns) / 1e3, dur: (coalesce(end_ns, to_ns) - start_ns) / 1e3, args: detail} AS event FROM shown
  UNION ALL SELECT DISTINCT {ph: 'M', pid: 1, tid: tid, name: 'thread_name', ts: 0.0, dur: 0.0, args: {name: track}::JSON} FROM shown
  UNION ALL SELECT {ph: 'C', pid: 1, tid: 0, name: counter || ' (' || unit || ')', ts: (start_ns - from_ns) / 1e3, dur: 0.0, args: {value: value}::JSON}
  FROM counters WHERE value IS NOT NULL AND end_ns >= from_ns AND start_ns <= to_ns)
SELECT list(event) AS traceEvents FROM slices;
COMMENT ON MACRO TABLE perfetto IS
'How do I look at the timeline in a viewer?
COPY (FROM perfetto(FROM_NS, TO_NS)) TO ''trace.json'', then open the file in ui.perfetto.dev.
Perfetto draws a counter until its next value, so look at the unread track before you trust a flat line.';
