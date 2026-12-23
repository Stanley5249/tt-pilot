SELECT replace(p.name, ' Tensix cores', '') AS chip, k.name AS tensix_core, round(avg(c.value), 1) AS in_use_pct, round(max(c.value), 1) AS highest_pct
FROM counter c JOIN track k ON k.id = c.track_id JOIN track p ON p.id = k.parent_id WHERE p.name GLOB '*Tensix cores' GROUP BY 1, 2 ORDER BY in_use_pct DESC
