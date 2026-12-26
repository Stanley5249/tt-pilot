-- Answers questions about one recording. evidence.py runs this once, keeps the result as a DuckDB file beside the
-- recording, and puts the recording's path in place of $RUN. Nothing here changes the recording.
--
-- The first line of a comment is the question that the view answers, and the lines after it say how to read the answer.
-- `tt-pilot query RECORDING` lists the questions, and the view `help` has both.
CREATE VIEW help AS
WITH commented AS (
  SELECT function_name AS name, parameters, comment, 0 AS rank FROM duckdb_functions()
  UNION ALL SELECT view_name, [], comment, 1 FROM duckdb_views()
  UNION ALL SELECT table_name, [], comment, 2 FROM duckdb_tables())
SELECT name, parameters, split_part(comment, chr(10), 1) AS question, array_to_string(split(comment, chr(10))[2:], ' ') AS details
FROM commented WHERE comment IS NOT NULL ORDER BY rank, name;

-- ---------------------------------------------------------------------------------------------------------------
-- The recording's files
-- ---------------------------------------------------------------------------------------------------------------

-- Level 1 writes no waits and no marks. tt-metal's files call a segment `stretch`.
CREATE VIEW records AS
SELECT * FROM (SELECT NULL::UTINYINT AS brisc0, NULL::UTINYINT AS brisc1, NULL::UTINYINT AS brisc2,
  NULL::UTINYINT AS ncrisc0, NULL::UTINYINT AS ncrisc1, NULL::UTINYINT AS ncrisc2,
  NULL::UTINYINT AS mark0, NULL::UTINYINT AS mark1, NULL::UTINYINT AS mark2, NULL::UTINYINT AS mark3, NULL::UTINYINT AS mark4,
  NULL::UTINYINT AS mark5, NULL::UTINYINT AS mark6, NULL::UTINYINT AS mark7, NULL::UTINYINT AS mark8, NULL::UTINYINT AS mark9 WHERE false)
UNION ALL BY NAME SELECT * RENAME (stretch AS segment, program AS call) FROM read_parquet('$RUN/records/*.parquet');
CREATE VIEW raw_events AS FROM read_parquet(['$RUN/events/*.parquet', '$RUN/captures/*.parquet']);
CREATE VIEW telemetry AS FROM read_parquet('$RUN/telemetry/*.parquet');
CREATE VIEW run AS FROM read_json('$RUN/run.json', columns = {kind: 'VARCHAR', command: 'VARCHAR[]', note: 'VARCHAR', level: 'INTEGER',
  disk_mb: 'BIGINT', started_ns: 'BIGINT', ended_ns: 'BIGINT', exit_code: 'INTEGER', collector_pid: 'BIGINT', collector_cpu_s: 'DOUBLE',
  collector_peak_mb: 'BIGINT', dropped: 'MAP(VARCHAR, BIGINT)'});
COMMENT ON VIEW run IS
'What command was recorded, when, and what did recording cost?
Has one row. Every time in seconds of the flight counts from its started_ns.';

CREATE TEMP TABLE definitions AS
SELECT parse_filename(filename, true)::UINTEGER AS pid, * EXCLUDE (filename)
FROM read_ndjson('$RUN/definitions/*.jsonl', filename = true, columns = {kind: 'VARCHAR', id: 'UINTEGER', text: 'VARCHAR',
  time_ns: 'BIGINT', opening: 'UTINYINT', chip: 'UTINYINT', cores: 'INTEGER', aiclk_mhz: 'INTEGER', program: 'UBIGINT',
  last_ns: 'BIGINT', name: 'VARCHAR', inputs: 'VARCHAR', outputs: 'VARCHAR', kernels: 'VARCHAR[][]', attributes: 'VARCHAR',
  "group": 'VARCHAR', period_ns: 'BIGINT', x: 'INTEGER', y: 'INTEGER', noc: 'INTEGER', channel: 'INTEGER', queue: 'INTEGER', bank: 'INTEGER',
  address: 'UBIGINT', words: 'VARCHAR[]'});

-- ---------------------------------------------------------------------------------------------------------------
-- What the host did
-- ---------------------------------------------------------------------------------------------------------------

CREATE TABLE chips AS
SELECT pid, opening, chip, aiclk_mhz, cores, time_ns, dense_rank() OVER (ORDER BY opened, pid) AS session
FROM (SELECT *, min(time_ns) OVER (PARTITION BY pid, opening) AS opened FROM definitions WHERE kind = 'chip');
COMMENT ON TABLE chips IS
'Which chips did each process open, and when?
A session is one opening of all chips by one process.';

CREATE TABLE programs AS
SELECT pid, program, regexp_replace(name, '(DeviceOperation|Operation)$', '') AS op, inputs, outputs, cores,
  list_transform(kernels, lambda k: k[1]) AS kernels,
  array_to_string(list_sort(list_distinct(list_filter(list_transform(kernels, lambda k: k[2]),
    lambda f: f NOT IN ('DM', 'COMPUTE')))), ',') AS fidelity, attributes,
  list_transform(list_filter(kernels, lambda k: k[1] LIKE '%/%'), lambda k: parse_filename(k[1], true)) AS stems,
  -- A generic op takes the name of its compute kernel.
  CASE WHEN op NOT ILIKE 'generic%' THEN op ELSE 'generic:' || coalesce(
    list_filter(stems, lambda s: s LIKE '%compute%')[1],
    list_filter(stems, lambda s: s NOT LIKE '%reader%' AND s NOT LIKE '%writer%')[1], stems[1], 'inline') END AS label
FROM definitions WHERE kind = 'op';
COMMENT ON TABLE programs IS
'Which programs did each op create?
Has the tensors, kernels, attributes and cores of each one.';

CREATE TEMP TABLE texts AS SELECT pid, id, text FROM definitions WHERE kind = 'string';
-- These events outnumber all others by far, so they have a table of their own, `calls`.
CREATE TEMP TABLE op_events AS SELECT pid, id AS name FROM texts WHERE text = 'op';

CREATE TABLE events AS
SELECT e.pid, e.thread, name.text AS name, e.start_ns::BIGINT AS start_ns, e.end_ns::BIGINT AS end_ns,
  e.args0::BIGINT AS a, e.args1::BIGINT AS b, e.args2::BIGINT AS c, e.args3::BIGINT AS d, body.text
FROM (FROM raw_events ANTI JOIN op_events USING (pid, name)) e JOIN texts name ON name.pid = e.pid AND name.id = e.name
JOIN texts body ON body.pid = e.pid AND body.id = e.text
UNION ALL BY NAME
SELECT parse_filename(filename, true)::UINTEGER AS pid, coalesce(thread, 0)::UINTEGER AS thread, name, start_ns,
  coalesce(end_ns, start_ns) AS end_ns, args[1] AS a, args[2] AS b, args[3] AS c, args[4] AS d, text
FROM read_ndjson('$RUN/events/*.jsonl', filename = true, ignore_errors = true, columns = {name: 'VARCHAR',
  thread: 'BIGINT', start_ns: 'BIGINT', end_ns: 'BIGINT', args: 'BIGINT[]', text: 'VARCHAR'});
COMMENT ON TABLE events IS
'What did the host do?
docs/usage.md#host-events says what a, b, c and d mean for each name. Ops are in calls.';

-- An op may create several programs, one for each range of chips. The widest one names it, and of equally wide ones the
-- lowest number, so that every build gives the same answer. In the recordings we checked, such programs had the same
-- label, tensors and attributes.
CREATE TABLE calls AS
SELECT *, trace IS NOT NULL AND call = min(call) OVER (PARTITION BY pid, trace) AS opens_trace
FROM (
  SELECT e.pid, args0::UINTEGER AS call, nullif(any_value(args2), 0)::BIGINT - 1 AS trace, any_value(thread) AS thread,
    min(start_ns)::BIGINT AS start_ns, max(end_ns)::BIGINT AS end_ns, min(args3) = 1 AS cache_hit, arg_max(args1, if(cores IS NULL, NULL, [cores::BIGINT, -args1::BIGINT])) AS program, max(cores) AS cores
  FROM raw_events e SEMI JOIN op_events f ON f.pid = e.pid AND f.name = e.name
  LEFT JOIN programs p ON p.pid = e.pid AND p.program = e.args1 GROUP BY e.pid, args0);
COMMENT ON TABLE calls IS
'Which ops did the host send or capture?
call is the id that TT-Metal gives the call, its runtime id. program is its row in programs.';

-- The worker writes one JSON span per command. A failed command still has startup and power measurements.
CREATE VIEW commands AS
SELECT pid, start_ns, end_ns, text->>'variant' AS variant, (text->>'round')::INTEGER AS round, (text->>'code')::INTEGER AS code
FROM events WHERE name = 'tt-pilot.command' AND text LIKE '{%';

-- Host submissions survive even when the chip loses the records for a replay.
CREATE VIEW submissions AS
SELECT s.pid, s.a AS replay, r.a AS trace, s.start_ns AS submit_ns
FROM (FROM events WHERE name = 'trace.submit') s
ASOF JOIN (FROM events WHERE name = 'trace.replay') r ON r.pid = s.pid AND r.thread = s.thread AND r.start_ns <= s.start_ns;

CREATE VIEW host_spans AS
SELECT name, count(*) AS spans, round(sum(end_ns - start_ns) / 1e6, 1) AS total_ms, round(median(end_ns - start_ns) / 1e6, 3) AS median_ms,
  round(quantile_cont(end_ns - start_ns, 0.95) / 1e6, 3) AS p95_ms, round(max(end_ns - start_ns) / 1e6, 1) AS max_ms
FROM events WHERE end_ns > start_ns GROUP BY name ORDER BY total_ms DESC;
COMMENT ON VIEW host_spans IS
'Which host spans take the time?
An outer span includes its inner ones.';

-- The part of a span that no earlier span of its group covers. The sum over a group counts each moment once.
CREATE MACRO new_time(from_ns, to_ns, of_group) AS greatest(0, to_ns - greatest(from_ns, coalesce(max(to_ns) OVER (
  PARTITION BY of_group ORDER BY from_ns, to_ns ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), from_ns)));

-- A server is ready when its warmup ends, or else when it replays its first trace. A warm worker starts each command
-- with the chips open. Activities overlap, such as builds during warmup, so `busy_s` counts each moment of one once and
-- they do not add up. `other` is the time in none of them, such as Python and host work. An activity is NULL when the
-- process never recorded such an event, or the disk limit removed events from the start of the window.
CREATE VIEW startup AS
WITH ready AS (
  SELECT pid, max(end_ns) FILTER (name = 'worker.warmup') AS warm, min(start_ns) FILTER (name = 'trace.submit') AS replayed,
    bool_or(name = 'tt-pilot.command') AS commands FROM events GROUP BY pid),
windows AS (
  SELECT pid, start_ns AS begin_ns, end_ns AS until_ns, variant, round, 'command' AS until FROM commands
  UNION ALL
  SELECT pid, started_ns, coalesce(warm, replayed, ended_ns), NULL, NULL, CASE WHEN warm IS NOT NULL THEN 'warmup' WHEN replayed IS NOT NULL THEN 'first replay' ELSE 'end' END
  FROM (SELECT DISTINCT pid FROM chips) JOIN ready USING (pid), run WHERE NOT commands),
captured AS (
  SELECT b.pid, b.start_ns, e.end_ns FROM (FROM events WHERE name = 'trace.begin') b
  ASOF JOIN (FROM events WHERE name = 'trace.end') e ON e.pid = b.pid AND e.thread = b.thread AND e.a = b.a AND e.start_ns >= b.start_ns),
parts AS (
  SELECT pid, CASE name WHEN 'worker.load_model' THEN 'load model' WHEN 'worker.warmup' THEN 'warm up' WHEN 'op.build' THEN 'build programs'
    WHEN 'queue.write' THEN 'write to chips' WHEN 'queue.read' THEN 'read from chips' WHEN 'queue.finish' THEN 'wait for chips' END AS activity,
    start_ns, end_ns, if(name IN ('queue.write', 'queue.read'), b, NULL) AS bytes
  FROM events WHERE name IN ('worker.load_model', 'worker.warmup', 'op.build', 'queue.write', 'queue.read', 'queue.finish')
  UNION ALL SELECT pid, 'capture traces', start_ns, end_ns, NULL FROM captured
  UNION ALL SELECT pid, 'open chips', (SELECT started_ns FROM run), min(time_ns), NULL FROM chips GROUP BY pid),
names AS (SELECT unnest(['open chips', 'load model', 'build programs', 'write to chips', 'read from chips', 'wait for chips', 'capture traces', 'warm up']) AS activity),
known AS (SELECT DISTINCT pid, activity FROM parts),
clipped AS (
  SELECT w.*, p.activity, greatest(p.start_ns, w.begin_ns) AS start_ns, least(p.end_ns, w.until_ns) AS end_ns, p.bytes
  FROM windows w JOIN parts p ON p.pid = w.pid AND p.end_ns >= w.begin_ns AND p.start_ns <= w.until_ns),
merged AS (
  SELECT *, new_time(start_ns, end_ns, (pid, begin_ns, activity)) AS new_ns, new_time(start_ns, end_ns, (pid, begin_ns)) AS any_ns FROM clipped),
summed AS (
  SELECT pid, begin_ns, activity, count(*) AS n, sum(new_ns) AS busy, min(start_ns) AS first_ns, max(end_ns) AS last_ns, sum(bytes) AS bytes
  FROM merged GROUP BY ALL),
rows AS (
  SELECT w.*, activity, if(k.activity IS NULL, NULL, coalesce(s.n, 0)) AS n, if(k.activity IS NULL, NULL, coalesce(s.busy, 0)) AS busy, s.first_ns, s.last_ns, s.bytes
  FROM windows w CROSS JOIN names LEFT JOIN known k USING (pid, activity) LEFT JOIN summed s USING (pid, begin_ns, activity)
  UNION ALL SELECT w.*, 'other', NULL, w.until_ns - w.begin_ns - coalesce((SELECT sum(any_ns) FROM merged m WHERE m.pid = w.pid AND m.begin_ns = w.begin_ns), 0), NULL, NULL, NULL FROM windows w
  UNION ALL SELECT w.*, 'whole', NULL, w.until_ns - w.begin_ns, w.begin_ns, w.until_ns, NULL FROM windows w),
-- Removed events leave the start of a window without them.
cut AS (SELECT (SELECT coalesce(dropped['events'], 0) > 0 FROM run) AS removed, min(start_ns) AS oldest FROM events)
SELECT pid, round((begin_ns - (SELECT started_ns FROM run)) / 1e9, 2) AS at_s, variant, round, until, activity, n AS events,
  if(removed AND begin_ns < oldest AND activity <> 'whole', NULL, round(busy / 1e9, 3)) AS busy_s,
  round((first_ns - begin_ns) / 1e9, 3) AS first_s, round((last_ns - begin_ns) / 1e9, 3) AS last_s, round(bytes / 1e9, 3) AS gb
FROM rows, cut ORDER BY begin_ns, pid, CASE activity WHEN 'whole' THEN 0 WHEN 'other' THEN 2 ELSE 1 END, busy_s DESC NULLS LAST, activity;
COMMENT ON VIEW startup IS
'Where did the time go until a server was ready, or in each command of a warm worker?
Read the row `whole` first. busy_s counts each moment of an activity once, but activities overlap, so they do not add up.
`other` is the time in none of them. first_s and last_s count from the start of the window.
A long build suggests that kernels were compiled. The recording does not say whether the kernel cache had them.';

