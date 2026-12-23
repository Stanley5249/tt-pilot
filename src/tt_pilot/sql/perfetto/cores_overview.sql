SELECT replace(p.name, ' Tensix cores', '') AS chip, replace(k.name, ' in use %', '') AS tensix_core, round(avg(c.value), 1) AS in_use_pct, round(max(c.value), 1) AS highest_pct
FROM counter c JOIN process_counter_track k ON k.id = c.track_id JOIN process p USING (upid) WHERE p.name GLOB '*Tensix cores' GROUP BY 1, 2 ORDER BY in_use_pct DESC
