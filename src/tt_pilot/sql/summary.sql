-- ---------------------------------------------------------------------------------------------------------------
-- What to know first
-- ---------------------------------------------------------------------------------------------------------------

CREATE VIEW facts AS
SELECT 'first token' AS measure, NULL AS "of", count(ttft_ms) AS n, median(ttft_ms) AS median_ms, max(ttft_ms) AS max_ms, 'requests' AS see FROM requests HAVING n > 0
UNION ALL SELECT 'next token', NULL, count(token_ms) AS n, median(token_ms), max(token_ms), 'requests' FROM requests HAVING n > 0
UNION ALL FROM (SELECT 'replay', format('trace {}, chip {}', trace, chip), timed_replays, median_ms, (SELECT max(ns) / 1e6 FROM replays r WHERE r.chip = t.chip AND r.trace = t.trace), 'traces' FROM traces t ORDER BY chip, chip_pct DESC LIMIT 1)
UNION ALL FROM (SELECT 'longest wait', concat_ws(' of ', what, nullif(track, 'replays')), NULL, usual_ms, ms, 'moments' FROM moments LIMIT 1);
COMMENT ON VIEW facts IS
'What should I know first?
see is the table with the rest.';
