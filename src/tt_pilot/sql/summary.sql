-- ---------------------------------------------------------------------------------------------------------------
-- What to know first
-- ---------------------------------------------------------------------------------------------------------------

CREATE VIEW facts AS
SELECT * EXCLUDE (place) FROM (
  SELECT 1 AS place, 'First token' AS fact, median(ttft_ms) AS ms, format('median of {} requests; the slowest took {:.0f} ms', count(ttft_ms), max(ttft_ms)) AS context, 'requests' AS read_more
  FROM requests HAVING count(ttft_ms) > 0
  UNION ALL SELECT 2, 'Every next token', median(token_ms), format('median of {} requests; the slowest had {:.1f} ms', count(token_ms), max(token_ms)), 'requests' FROM requests HAVING count(token_ms) > 0
  UNION ALL SELECT 3, 'One replay', median_ms, concat('median of ', timed_replays, ' replays of trace ', trace, ', which cost chip 0 the most time', format('; one starts every {:.2f} ms', period_ms)), 'traces'
  FROM traces WHERE chip = 0 AND trace = busiest(0, NULL)
  UNION ALL SELECT 4, 'Longest wait', ms, format('{} at {:.3f} s{}', concat_ws(' of ', what, nullif(track, 'replays')), at_s, coalesce(format('; usually {:.1f} ms', usual_ms), '')), 'moments' FROM (FROM moments LIMIT 1))
ORDER BY place;
COMMENT ON VIEW facts IS
'What should I know first?
read_more is the table with the rest.';
