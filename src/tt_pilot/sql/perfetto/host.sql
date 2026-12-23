WITH event AS (
  SELECT s.name, p.name AS process, s.dur, s.dur - coalesce((SELECT sum(c.dur) FROM slice c WHERE c.parent_id = s.id), 0) AS own
  FROM slice s JOIN track t ON t.id = s.track_id JOIN track p ON p.id = t.parent_id WHERE t.name GLOB '*thread*')
SELECT process, name AS event, count(*) AS times, round(sum(own) / 1e6, 1) AS own_ms, round(sum(dur) / 1e6, 1) AS total_ms, round(max(dur) / 1e6, 1) AS longest_ms
FROM event GROUP BY 1, 2 ORDER BY own_ms DESC
