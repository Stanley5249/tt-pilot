-- How do the variants in `sides` differ from the first one? compare.py puts a column of trace_ops in place of BY.
WITH busiest AS (
  SELECT flight, arg_max(trace, us) AS trace, chip FROM (
    SELECT flight, chip, coalesce(trace, -1) AS trace, sum((own_us + idle_before_us) * samples) AS us
    FROM trace_ops t WHERE chip = (SELECT min(chip) FROM trace_ops WHERE flight = t.flight) GROUP BY ALL) GROUP BY flight, chip),
measured AS (
  SELECT flight, 1 AS rank, coalesce(r ->> 'name', '') AS name, list_avg(from_json(r -> 'ms', '["DOUBLE"]')) * 1e3 AS us, r ->> 'output' AS output
  FROM (SELECT flight, to_json(report) AS r FROM report)
  UNION ALL
  SELECT flight, 2, 'replay', avg(ns) / 1e3, NULL FROM replays JOIN busiest USING (flight, chip, trace) GROUP BY flight
  UNION ALL
  SELECT t.flight, 3, coalesce($BY, ''), sum(own_us + idle_before_us), NULL
  FROM trace_ops t JOIN busiest b ON b.flight = t.flight AND b.chip = t.chip AND b.trace = coalesce(t.trace, -1) GROUP BY ALL),
-- An op without a row took no time only when every record of the flight was read. Otherwise nobody knows.
whole AS (SELECT flight FROM coverage JOIN busiest USING (flight, chip) WHERE source = 'ops' AND lost + removed + partial_ops = 0),
filled AS (
  SELECT s.variant, s.place, rank, name, coalesce(m.us, if(rank = 3 AND s.flight IN (FROM whole), 0, NULL)) AS us, m.output
  FROM sides s CROSS JOIN (SELECT DISTINCT rank, name FROM measured) k LEFT JOIN measured m USING (flight, rank, name)),
means AS (
  SELECT variant, place, rank, name, avg(us) AS us, if(count(us) > 1, max(us) - min(us), NULL) AS spread,
    if(count(output) = count(*), list_sort(list(DISTINCT output)), NULL) AS outputs
  FROM filled GROUP BY ALL),
paired AS (
  SELECT n.variant, n.place, n.rank, n.name, b.us AS base_us, n.us AS new_us, n.us - b.us AS change_us,
    -- greatest() skips NULL, and the spread of one side is better than none.
    greatest(b.spread, n.spread) AS spread_us,
    CASE WHEN len(b.outputs) > 1 THEN 'base varies' WHEN b.outputs = n.outputs THEN 'same' WHEN b.outputs <> n.outputs THEN 'different' END AS output
  FROM means n JOIN means b USING (rank, name) WHERE b.place = 0 AND n.place > 0)
SELECT variant, ['report', 'trace', 'op'][rank] AS kind, name, base_us, new_us, change_us, 100 * change_us / nullif(base_us, 0) AS change_pct, spread_us, output
-- Without a recording on either side there is no trace to compare.
FROM paired QUALIFY rank = 1 OR least(count(base_us) OVER (PARTITION BY place, rank), count(new_us) OVER (PARTITION BY place, rank)) > 0
ORDER BY place, rank, abs(change_us) DESC NULLS LAST, name
