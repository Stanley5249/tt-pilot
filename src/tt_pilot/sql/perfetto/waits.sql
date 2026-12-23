SELECT s.name AS waiting_for, count(*) AS times, round(sum(s.dur) / 1e6, 1) AS total_ms, round(100.0 * sum(s.dur) / sum(sum(s.dur)) OVER (), 1) AS share_pct,
  round(avg(s.dur) / 1e6, 2) AS mean_ms, round(max(s.dur) / 1e6, 1) AS longest_ms
FROM slice s JOIN slice r ON r.id = s.parent_id JOIN thread_track k ON k.id = s.track_id JOIN thread t USING (utid) WHERE t.name GLOB 'request *' AND r.depth = 0 GROUP BY 1 ORDER BY total_ms DESC
