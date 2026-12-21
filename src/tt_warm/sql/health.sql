-- ---------------------------------------------------------------------------------------------------------------
-- Can this be trusted?
-- ---------------------------------------------------------------------------------------------------------------

CREATE MACRO ns_per_cycle() AS (SELECT median(rate) FROM clock);

CREATE MACRO grade(v, note, bad) AS CASE WHEN v > bad THEN 'bad' WHEN v > note THEN 'note' ELSE 'ok' END;

-- Each core numbers its records from 0, so the newest one tells how many there must be.
CREATE TABLE core_records AS
SELECT session, chip, x, y, max("index")::BIGINT + 1 AS written, count(*) AS stored, written - stored AS missing, min("index")::BIGINT AS first_index
FROM records JOIN chips USING (pid, opening, chip) GROUP BY ALL;
COMMENT ON TABLE core_records IS
'Which cores lost records?
Counts up to the newest record of each core. A first_index above 0 means that the ones before are gone.';

-- Records that were lost came at the busiest moments, so averages without them lean towards quiet ones. Records that the
-- disk limit removed are the oldest ones, and averages over the rest stay fair.
CREATE TABLE coverage AS
WITH last AS (
  SELECT pid, opening, chip, max(time_ns)::BIGINT AS seen_ns, arg_max(composed, time_ns) AS written, arg_max("read", time_ns) AS "read",
    arg_max(overwritten, time_ns) + arg_max(invalid, time_ns) AS lost FROM telemetry GROUP BY ALL),
kept AS (SELECT chip, sum(stored)::BIGINT AS stored FROM core_records GROUP BY chip),
gone AS (SELECT chip, min(nullif(last_ns, 0)) AS last_ns, arg_min(text, time_ns) AS error FROM definitions WHERE kind = 'unreadable' GROUP BY chip)
SELECT chip, round(sum(seen_ns - c.time_ns) / 1e9, 1) AS seconds, sum(written)::BIGINT AS written, coalesce(any_value(stored), 0) AS stored,
  sum(lost)::BIGINT AS lost, round(100 * sum(lost) / nullif(sum(written), 0), 2) AS lost_pct,
  -- While a command runs, the newest records are read but not in a file yet.
  if((SELECT ended_ns IS NULL AND cardinality(dropped) = 0 FROM run), 0, sum("read")::BIGINT - coalesce(any_value(stored), 0)) AS removed, any_value(last_ns) AS unreadable_since_ns, any_value(error) AS error
FROM chips c LEFT JOIN last USING (pid, opening, chip) LEFT JOIN kept USING (chip) LEFT JOIN gone USING (chip) GROUP BY chip ORDER BY chip;
COMMENT ON TABLE coverage IS
'How many op records of each chip arrived, were lost or were removed?
Cores overwrite records before they are read (lost), and the disk limit or a late collector removes others (removed).
Counts are unknown before the first telemetry report. unreadable_since_ns is when a chip that stopped answering was last
read.';

CREATE VIEW health AS
WITH last AS (
  SELECT t.pid, t.opening, t.chip, arg_max(t, t.time_ns) AS t, max(t.time_ns)::BIGINT - any_value(c.time_ns) AS ns, any_value(c.cores) AS cores, any_value(c.aiclk_mhz) AS mhz
  FROM telemetry t JOIN chips c USING (pid, opening, chip) GROUP BY ALL),
chip AS (
  SELECT chip, greatest(sum(t.composed), 1) AS composed, sum(t.invalid) AS invalid,
    sum(t.busy_cycles) AS busy, sum(t.read_ns) AS read_ns, sum(ns) AS ns, sum(ns / 1e3 * mhz * cores) AS core_cycles FROM last GROUP BY chip),
files AS (
  SELECT split_part(file_name, '/', -2) AS stream, split_part(parse_filename(file_name, true), '-', 1) AS pid,
    try_cast(split_part(parse_filename(file_name, true), '-', 2) AS BIGINT) + num_rows AS next, num_rows FROM parquet_file_metadata('$RUN/*/*.parquet')),
missing AS (SELECT sum(n) AS n FROM (SELECT max(next) - sum(num_rows) AS n FROM files GROUP BY stream, pid)),
-- A chip at its power limit can be slow for most of a run, so compare with its fastest readings and not with the median.
speed AS (SELECT chip, 1e3 / rate AS mhz, length AS ns, quantile_cont(1e3 / rate, 0.99) OVER (PARTITION BY chip) AS full_mhz FROM clock WHERE length > 4e6),
checks AS (
  SELECT 0 AS rank, 'exit_code' AS "check", exit_code AS value, if(exit_code <> 0, 'note', 'ok') AS level, coalesce('expected: ' || nullif(note, ''), '') AS meaning FROM run
  UNION ALL SELECT 1, 'rows_lost', n - coalesce(list_sum(map_values(dropped)), 0), grade(n - coalesce(list_sum(map_values(dropped)), 0), 0, 0), 'rows whose files were gone before the collector came' FROM missing, run
  UNION ALL SELECT 2, unnest(map_keys(dropped)) || '_removed', unnest(map_values(dropped)), 'note', 'rows that the disk limit removed, the oldest first' FROM run
  UNION ALL SELECT 3, 'chip' || chip || '_unreadable_s', round((unreadable_since_ns - started_ns) / 1e9, 1), 'bad', 'seconds into the recording at which the chip was last read: ' || error
    FROM coverage, run WHERE unreadable_since_ns IS NOT NULL
  UNION ALL SELECT 3, 'chip' || chip || '_unreadable', 1, 'bad', 'chip failed before its first clock reading: ' || error
    FROM coverage WHERE error IS NOT NULL AND unreadable_since_ns IS NULL
  UNION ALL SELECT 4, 'chip' || chip || '_lost_pct', lost_pct, grade(lost_pct, 0, 5), 'op records lost, most of them at busy moments, so averages lean towards quiet ones; core_records has the cores' FROM coverage
  UNION ALL SELECT 5, 'chip' || chip || '_partial_ops', count_if(NOT whole), grade(count_if(NOT whole), 0, 0.05 * count(*)), 'ops without the records of some of their cores, of ' || count(*) || '; costs() leaves them out' FROM ops GROUP BY chip
  UNION ALL SELECT 6, 'chip' || chip || '_invalid', invalid, grade(invalid, 0, 0), 'of these, records that failed their check' FROM chip
  UNION ALL SELECT 7, 'chip' || chip || '_clock_error_us', round(quantile_cont(error_ns, 0.99) / 1e3, 1), grade(quantile_cont(error_ns, 0.99) / 1e3, 100, 1000), 'bound on chip times against host times, for 99% of ops; a changing clock widens it, but does not affect times on one chip much' FROM ops GROUP BY chip
  UNION ALL SELECT 8, 'chip' || chip || '_throttled_pct', round(100 * coalesce(sum(ns) FILTER (mhz < 0.97 * full_mhz), 0) / sum(ns), 2), grade(100 * sum(ns) FILTER (mhz < 0.97 * full_mhz) / sum(ns), 2, 100), 'time more than 3% below the fastest rate, ' || round(any_value(full_mhz))::INTEGER || ' MHz' FROM speed GROUP BY chip
  UNION ALL SELECT 8, 'chip' || chip || '_slipped_blocks', count_if(marker_at IS DISTINCT FROM 0), grade(count_if(marker_at IS DISTINCT FROM 0), 0, 0), 'firmware blocks without their marker in place, of ' || count(*) || '; their values are NULL' FROM firmware GROUP BY chip
  UNION ALL SELECT 8, 'chip' || chip || '_late_reads_pct', round(100 * avg(late::INTEGER), 2), grade(100 * avg(late::INTEGER), 1, 100), 'intervals between counter reads of more than twice the asked time' FROM flows GROUP BY chip
  UNION ALL SELECT 9, 'steps_before_submit', count_if(start_ns + error_ns < submit_ns), grade(count_if(start_ns + error_ns < submit_ns), 0, 0), 'steps that seem to run before the host sent them, of ' || count(submit_ns) FROM steps
  UNION ALL SELECT 10, 'unnamed_op_time_pct', round(100 * sum(ns) FILTER (label = 'unknown') / sum(ns), 2), grade(100 * sum(ns) FILTER (label = 'unknown') / sum(ns), 0.5, 10), 'op time without a definition' FROM ops
  UNION ALL SELECT 11, 'chip' || chip || '_recorder_pct', round(100 * busy / core_cycles, 3), grade(100 * busy / core_cycles, 2, 10), 'core time spent on records, ' || round(busy / composed)::INTEGER || ' cycles each; most of it while the core would wait' FROM chip
  UNION ALL SELECT 12, 'chip' || chip || '_reader_pct', round(100 * read_ns / ns, 1), 'ok', 'time that a host thread spent reading this chip' FROM chip
  UNION ALL SELECT 13, 'collector_cpu_pct', round(1e11 * collector_cpu_s / (ended_ns - started_ns), 1), grade(1e11 * collector_cpu_s / (ended_ns - started_ns), 25, 80), 'of one host core; peak memory ' || collector_peak_mb || ' MB' FROM run WHERE ended_ns IS NOT NULL
  UNION ALL SELECT 14, 'host_free_gb', round(min(d) / 1e9, 1), grade(-min(d) / 1e9, -4, -1), 'least available host memory; largest process ' || round(max(b) / 1e9, 1) || ' GB' FROM events WHERE name = 'process')
SELECT "check", value, level, meaning FROM checks WHERE value IS NOT NULL ORDER BY rank, "check";
COMMENT ON VIEW health IS
'Can this recording be trusted?
Says what is missing, how exact the clock is and what recording cost. level is a label for value.';

