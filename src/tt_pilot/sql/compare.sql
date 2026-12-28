-- ---------------------------------------------------------------------------------------------------------------
-- What a comparison or a benchmark measured
-- ---------------------------------------------------------------------------------------------------------------

CREATE TABLE variants AS FROM read_ndjson($LINES(tables/variants.jsonl), columns = {variant: 'VARCHAR', edits: 'VARCHAR[]', diff: 'VARCHAR'});
COMMENT ON TABLE variants IS
'Which edits did the comparison try?
diff is the exact change of the sources against the base.';

CREATE TABLE trials AS SELECT * RENAME (code AS exit_code, cleanup AS cleanup_s) FROM read_ndjson($LINES(tables/trials.jsonl), columns = {trial: 'INTEGER', variant: 'VARCHAR', round: 'INTEGER',
  warmup: 'BOOLEAN', start_ns: 'BIGINT', end_ns: 'BIGINT', code: 'INTEGER', error: 'VARCHAR', restarts: 'VARCHAR[]', cleanup: 'DOUBLE',
  mesh_reused: 'BOOLEAN', weights_reused: 'INTEGER', weights_loaded: 'INTEGER'}) ORDER BY trial;
COMMENT ON TABLE trials IS
'In what order did the comparison run its variants, and which runs failed?
The first run of the base only warms the worker. trials/N.log in the folder of the flight has the output of trial N.';

CREATE TABLE reports AS
SELECT parse_filename(filename, true)::INTEGER AS trial, coalesce(name, '') AS "case", ms AS steps_ms, output
FROM read_ndjson($LINES(tables/report/*.jsonl), filename = true, ignore_errors = true, columns = {name: 'VARCHAR', ms: 'DOUBLE[]', output: 'JSON'});

CREATE VIEW steps AS
SELECT trial, variant, round, warmup, "case", generate_subscripts(steps_ms, 1) AS step, unnest(steps_ms) AS ms
FROM reports LEFT JOIN trials USING (trial);
COMMENT ON VIEW steps IS
'How long did every step of the benchmark take?
The samples as the benchmark reported them. variant and round are NULL outside a comparison.';

-- Outputs are JSON of any shape. Their leaves tell how far two of them are apart.
CREATE VIEW changes AS
WITH runs AS (
  SELECT r.*, variant, list_avg(steps_ms) AS mean_ms FROM reports r JOIN trials USING (trial) WHERE NOT warmup AND error = ''),
sides AS (
  SELECT variant, "case", count(*) AS runs, avg(mean_ms) AS ms, min(mean_ms) AS fastest, max(mean_ms) AS slowest,
    count(output) = count(*) AS checked, list(DISTINCT output::VARCHAR) AS outputs, any_value(output) AS output FROM runs GROUP BY ALL),
places AS (SELECT variant, "case", step, median(ms) AS ms FROM steps JOIN trials USING (trial, variant) WHERE NOT trials.warmup AND error = '' GROUP BY ALL),
moved AS (
  SELECT p.variant, "case", median(p.ms - b.ms) AS ms FROM places p JOIN (FROM places WHERE variant = 'base') b USING ("case", step) GROUP BY ALL),
leaves AS (SELECT variant, "case", t.fullkey, t.atom::VARCHAR AS atom FROM sides, json_tree(output) t WHERE t.atom IS NOT NULL),
apart AS (
  SELECT variant, "case", if(bool_and(n.atom IS NOT DISTINCT FROM b.atom OR (x IS NOT NULL AND y IS NOT NULL)),
    max(if(x = y, 0, abs(x - y) / greatest(abs(x), abs(y)))), NULL) AS error
  FROM (SELECT v.variant, b."case", b.fullkey, b.atom FROM leaves b CROSS JOIN (SELECT DISTINCT variant FROM sides) v WHERE b.variant = 'base') b
  FULL JOIN (FROM leaves) n USING (variant, "case", fullkey), LATERAL (SELECT try_cast(n.atom AS DOUBLE) AS x, try_cast(b.atom AS DOUBLE) AS y) GROUP BY ALL)
SELECT v.variant, v."case", b.ms AS base_ms, v.ms AS ms, v.ms - b.ms AS change_ms, 100 * (v.ms - b.ms) / nullif(b.ms, 0) AS change_pct,
  m.ms AS median_change_ms, b.fastest AS base_fastest_run_ms, b.slowest AS base_slowest_run_ms, v.fastest AS fastest_run_ms, v.slowest AS slowest_run_ms, v.runs,
  CASE WHEN NOT (v.checked AND b.checked) THEN 'unchecked' WHEN len(b.outputs) > 1 THEN 'base varies' WHEN len(v.outputs) > 1 THEN 'varies'
    WHEN v.outputs = b.outputs THEN 'same' ELSE 'different' END AS output, if(v.outputs <> b.outputs, a.error, NULL) AS output_error
FROM sides v JOIN sides b ON b."case" = v."case" AND b.variant = 'base' LEFT JOIN moved m ON m.variant = v.variant AND m."case" = v."case"
LEFT JOIN apart a ON a.variant = v.variant AND a."case" = v."case" JOIN variants o ON o.variant = v.variant
WHERE v.variant <> 'base' ORDER BY v."case", (SELECT min(trial) FROM trials t WHERE t.variant = v.variant);
COMMENT ON VIEW changes IS
'How did each variant change the time of a step, and did it compute the same?
Means over all steps and runs without an error. Compare change_ms with the distance between the fastest and the slowest run of the base, and with a
variant without edits. median_change_ms compares step by step, so a few slow steps do not move it. output is `unchecked` when the benchmark reports none.';

-- The events of the host always arrive, so they say which replay is which, whatever the recorder read of it. Traces are
-- captured again in every run, so each gets a number in the order of its first replay in the phase.
CREATE VIEW replay_order AS
WITH named AS (
  SELECT c.variant, c.round, s.pid, s.submit_ns, s.trace, coalesce(if(s.submit_ns < p.end_ns, p.text, ''), '') AS phase
  FROM submissions s JOIN commands c ON c.pid = s.pid AND s.submit_ns >= c.start_ns AND s.submit_ns < c.end_ns
  ASOF LEFT JOIN (FROM events WHERE name = 'tt-pilot.phase') p ON p.pid = s.pid AND p.start_ns <= s.submit_ns
  WHERE c.code = 0 AND NOT (c.variant = 'base' AND c.round = 0)),
placed AS (SELECT *, row_number() OVER (PARTITION BY variant, round, phase ORDER BY submit_ns) AS position FROM named),
first AS (SELECT *, min(position) OVER (PARTITION BY variant, round, phase, trace) AS first FROM placed)
SELECT * EXCLUDE (first), dense_rank() OVER (PARTITION BY variant, round, phase ORDER BY first) AS trace_number FROM first;

CREATE VIEW replay_orders AS
WITH runs AS (SELECT variant, round, phase, list(trace_number ORDER BY position) AS traces FROM replay_order GROUP BY ALL)
SELECT v.variant, v.phase, count(DISTINCT r.traces) = 1 AS same FROM (SELECT DISTINCT variant, phase FROM runs WHERE variant <> 'base') v
JOIN runs r ON r.phase = v.phase AND r.variant IN ('base', v.variant) GROUP BY ALL;

CREATE VIEW program_changes AS
WITH whole AS (
  SELECT s.variant AS side, s.round, s.phase, s.trace_number, r.chip, s.position, r.ns / 1e3 AS replay_us, o.label,
    sum(o.own_ns + o.idle_before_ns) FILTER (o.trace = r.trace) / 1e3 AS us, sum(o.op_cycles) AS cycles, sum(o.op_cycles * o.ns_per_cycle) AS elapsed
  FROM replay_order s JOIN chips c USING (pid) JOIN whole_replays r USING (session, chip, submit_ns) JOIN ops o USING (session, chip, replay) GROUP BY ALL),
pairs AS (SELECT o.variant, w.* FROM replay_orders o JOIN whole w ON w.phase = o.phase AND w.side IN ('base', o.variant) WHERE o.same),
counted AS (
  SELECT variant, phase, trace_number, chip, count(DISTINCT (side, round)) AS runs FROM pairs GROUP BY ALL
  HAVING count(DISTINCT round) FILTER (side = 'base') >= 2 AND count(*) FILTER (side <> 'base') > 0),
shared AS (
  SELECT variant, phase, trace_number, chip, position FROM pairs JOIN counted USING (variant, phase, trace_number, chip)
  GROUP BY ALL HAVING count(DISTINCT (side, round)) = any_value(runs)),
kept AS (FROM pairs SEMI JOIN shared USING (variant, phase, trace_number, chip, position)),
parts AS (
  SELECT variant, side, round, phase, trace_number, chip, position, label AS program, us FROM kept WHERE us IS NOT NULL
  UNION ALL SELECT DISTINCT variant, side, round, phase, trace_number, chip, position, 'replay', replay_us FROM kept),
runs AS (
  SELECT variant, phase, trace_number, chip, side, round, count(DISTINCT position) AS replays, 1e3 * sum(cycles) / sum(elapsed) AS mhz FROM kept GROUP BY ALL),
-- A program without a time in a replay that was read in full did not run.
times AS (
  SELECT r.*, n.program, coalesce(p.us, 0) / r.replays AS us
  FROM runs r JOIN (SELECT DISTINCT variant, phase, trace_number, chip, program FROM parts) n USING (variant, phase, trace_number, chip)
  LEFT JOIN (SELECT * EXCLUDE (position, us), sum(us) AS us FROM parts GROUP BY ALL) p USING (variant, phase, trace_number, chip, side, round, program))
SELECT * FROM (SELECT variant, phase, trace_number, chip, program, avg(us) FILTER (side = 'base') AS base_us, avg(us) FILTER (side <> 'base') AS new_us, new_us - base_us AS change_us,
  min(us) FILTER (side = 'base') AS base_fastest_run_us, max(us) FILTER (side = 'base') AS base_slowest_run_us,
  min(us) FILTER (side <> 'base') AS fastest_run_us, max(us) FILTER (side <> 'base') AS slowest_run_us, any_value(replays) AS replays,
  100 * (avg(mhz) FILTER (side <> 'base') / avg(mhz) FILTER (side = 'base') - 1) AS clock_pct
FROM times GROUP BY ALL) ORDER BY variant, phase, trace_number, chip, program <> 'replay', abs(change_us) DESC;
COMMENT ON VIEW program_changes IS
'Which device programs account for the change of a variant?
Time per replay on one chip, with the idle gaps before each program. Only replays that every run recorded in full count. Do not add the chips: they work
at the same time. A variant is missing when its runs replayed other traces than the base, or too few replays were read in full. See health.';
