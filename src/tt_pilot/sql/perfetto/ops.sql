WITH op AS (
  SELECT s.name, coalesce(extract_arg(s.arg_set_id, 'debug.args.outputs'), '') AS outputs, s.dur, extract_arg(s.arg_set_id, 'debug.args.limited_by') AS limited_by, p.name AS chip, extract_arg(s.arg_set_id, 'debug.args.own_us') AS own_us, extract_arg(s.arg_set_id, 'debug.args.idle_before_us') AS idle_before_us, extract_arg(s.arg_set_id, 'debug.args.clock_mhz') AS mhz,
    extract_arg(s.arg_set_id, 'debug.args.core_cycles.total') AS cycles, extract_arg(s.arg_set_id, 'debug.args.core_cycles.fpu') AS fpu, extract_arg(s.arg_set_id, 'debug.args.core_cycles.sfpu') AS sfpu, extract_arg(s.arg_set_id, 'debug.args.cores') AS cores, extract_arg(s.arg_set_id, 'debug.args.noc_read_bytes') AS bytes
  FROM slice s JOIN track t ON t.id = s.track_id JOIN track p ON p.id = t.parent_id WHERE t.name = 'ops'),
-- A bare column beside max() comes from the row with the maximum.
limits AS (SELECT chip, name, outputs, limited_by, max(own_us) FROM (SELECT chip, name, outputs, limited_by, sum(own_us) AS own_us FROM op GROUP BY 1, 2, 3, 4) GROUP BY 1, 2, 3),
-- The mean of the gaps would show the one wait of a first run, in which the host builds the program.
gaps AS (SELECT chip, name, outputs, idle_before_us AS median_idle_before_us FROM (
  SELECT chip, name, outputs, idle_before_us, row_number() OVER (PARTITION BY chip, name, outputs ORDER BY idle_before_us) AS n, count(*) OVER (PARTITION BY chip, name, outputs) AS runs FROM op WHERE idle_before_us IS NOT NULL) WHERE n = (runs + 1) / 2)
SELECT chip, name AS op, outputs, count(*) AS runs, round(sum(own_us) / 1e3, 1) AS total_ms, round(100 * sum(own_us) / sum(sum(own_us)) OVER (PARTITION BY chip), 1) AS share_pct, mostly AS limited_by,
  round(avg(dur) / 1e3, 1) AS mean_us, round(max(dur) / 1e3, 1) AS longest_us, round(median_idle_before_us, 2) AS median_idle_before_us,
  round(avg(cores), 1) AS tensix_cores, round(avg(mhz)) AS clock_mhz, round(100.0 * sum(fpu) / sum(cycles), 1) AS fpu_pct,
  round(100.0 * sum(sfpu) / sum(cycles), 1) AS sfpu_pct, round(1.0 * sum(bytes) / sum(dur), 1) AS noc_read_gbps
FROM op JOIN (SELECT chip, name, outputs, limited_by AS mostly FROM limits) USING (chip, name, outputs) LEFT JOIN gaps USING (chip, name, outputs) WHERE cycles IS NOT NULL GROUP BY 1, 2, 3 ORDER BY chip, sum(own_us) DESC
