CREATE VIEW history AS
SELECT id, meta->>'command_id' AS command_id, meta->>'kind' AS kind,
       meta->>'source' AS source, meta->>'agent' AS agent,
       make_timestamp_ns((meta->>'started')::BIGINT) AS started,
       meta->>'project' AS project, meta->>'revision' AS revision, meta->>'cwd' AS cwd,
       (meta->>'dirty')::BOOLEAN AS dirty, meta->'argv' AS argv,
       (meta->>'flight_started')::BIGINT AS flight_started, meta->>'flight' AS flight,
       coalesce(meta->>'flight_project', meta->'run'->>'repository') AS flight_project,
       coalesce(meta->>'flight_directory', meta->'run'->>'directory') AS flight_directory,
       meta->>'request' AS request, meta->>'method' AS method, meta->>'sql' AS sql,
       CASE WHEN kind = 'query' THEN (meta->>'error') IS NULL END AS query_ok,
       (meta->>'fully_read')::BOOLEAN AS fully_read,
       (meta->>'parent_id')::BIGINT AS parent_id,
       meta->'parameters' AS parameters, meta->'columns' AS result_columns,
       ((meta->>'elapsed_ns')::BIGINT + coalesce((meta->>'fetch_ns')::BIGINT,0)) / 1e6 AS elapsed_ms,
       (meta->>'row_count')::BIGINT AS row_count, meta->>'error' AS error,
       coalesce(meta->>'exit_code', meta->'run'->>'exit_code')::INTEGER AS exit_code, meta
FROM events;

COMMENT ON VIEW history IS 'Which commands, flights and queries ran here?
Row counts cover fetched rows only. Only fully_read=true confirms the end of the result.
Use command_id to group one invocation. A query error says nothing about benchmark correctness.';

CREATE MACRO result(event_id) AS payload(event_id)::JSON;
COMMENT ON MACRO result IS 'What did this query or comparison return?
Query rows follow result_columns in order. A compare flight holds the original reports.json.';

CREATE VIEW comparisons AS
SELECT history.id, command_id, flight, flight_started, entry.value->>'variant' AS variant,
       entry.value->>'case' AS benchmark, entry.value->>'output' AS output,
       (entry.value->>'base_ms')::DOUBLE AS base_ms, entry.value->'base_rounds' AS base_rounds,
       (entry.value->>'change_ms')::DOUBLE AS change_ms,
       (entry.value->>'margin_ms')::DOUBLE AS margin_ms,
       entry.value AS measurement,
       CASE WHEN entry.value->>'status' = 'failed' OR (entry.value->>'failure') IS NOT NULL THEN false
            WHEN output = 'unchecked' THEN NULL
            WHEN output IS NOT NULL THEN output IN ('same','close') END AS valid,
       change_ms < -margin_ms AS faster_than_noise
FROM history, LATERAL json_each(meta->'measurements') entry WHERE kind = 'flight';
COMMENT ON VIEW comparisons IS 'How did each benchmark case change against its base?
Valid means the reported outputs matched within tolerance and both runs succeeded.
Check inputs and timing boundaries separately. Faster_than_noise compares the time saved with the margin.
Neither check establishes why a time changed.';
