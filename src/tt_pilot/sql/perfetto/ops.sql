WITH op AS (
  SELECT s.name, s.dur, extract_arg(s.arg_set_id, 'args.limit_by') AS limit_by, p.name AS chip, extract_arg(s.arg_set_id, 'args.own_us') AS own_us, extract_arg(s.arg_set_id, 'args.cycles') AS cycles, extract_arg(s.arg_set_id, 'args.fpu') AS fpu,
    extract_arg(s.arg_set_id, 'args.sfpu') AS sfpu, extract_arg(s.arg_set_id, 'args.cores') AS cores, extract_arg(s.arg_set_id, 'args.noc_read_bytes') AS bytes
  FROM slice s JOIN thread_track k ON k.id = s.track_id JOIN thread t USING (utid) JOIN process p USING (upid) WHERE t.name = 'ops'),
-- A bare column beside max() comes from the row with the maximum.
limits AS (SELECT chip, name, limit_by, max(own_us) FROM (SELECT chip, name, limit_by, sum(own_us) AS own_us FROM op GROUP BY 1, 2, 3) GROUP BY 1, 2)
SELECT chip, name AS op, count(*) AS runs, round(sum(own_us) / 1e3, 1) AS total_ms, round(100 * sum(own_us) / sum(sum(own_us)) OVER (PARTITION BY chip), 1) AS share_pct,
  round(avg(dur) / 1e3, 1) AS mean_us, round(max(dur) / 1e3, 1) AS longest_us, round(avg(cores), 1) AS tensix_cores, round(100.0 * sum(fpu) / sum(cycles), 1) AS fpu_pct,
  round(100.0 * sum(sfpu) / sum(cycles), 1) AS sfpu_pct, round(1.0 * sum(bytes) / sum(dur), 1) AS noc_read_gbps, mostly AS limit_by
FROM op JOIN (SELECT chip, name, limit_by AS mostly FROM limits) USING (chip, name) WHERE cycles IS NOT NULL GROUP BY 1, 2 ORDER BY chip, total_ms DESC
