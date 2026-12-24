-- ---------------------------------------------------------------------------------------------------------------
-- What the host read from the chips' registers
-- ---------------------------------------------------------------------------------------------------------------

-- A chip that nobody asked to read has no rows here. The words stay as the chip gave them, and everything below is
-- derived, so a wrong unit or name can be corrected later.
CREATE TABLE sources AS
SELECT session, s.pid, s.chip, s.id AS source, s."group" AS kind, s.x, s.y, s.noc, s.channel, s.queue, s.bank, s.address, s.words, r.period_ns
FROM (FROM definitions WHERE kind = 'source') s JOIN chips USING (pid, opening, chip)
JOIN (FROM definitions WHERE kind = 'reading') r ON r.pid = s.pid AND r.opening = s.opening AND r.chip = s.chip AND r."group" = s."group";
COMMENT ON TABLE sources IS
'Which registers did the host read?
Has the tile in NoC 0 coordinates, the address, the names of the words and the time between reads that was asked for.';

CREATE TABLE readings AS
SELECT session, s.chip, s.kind, source, s.words[first + i + 1] AS metric, before_ns::BIGINT AS before_ns, after_ns::BIGINT AS after_ns, value::BIGINT AS value
FROM (
  SELECT pid, source, first, before_ns, after_ns, unnest(range(8)) AS i, unnest([word0, word1, word2, word3, word4, word5, word6, word7]) AS value
  FROM register_rows) r JOIN sources s USING (pid, source) WHERE first + i < len(s.words);
COMMENT ON TABLE readings IS
'What did each register word say?
Raw words. The chip sampled each at some moment between before_ns and after_ns.';

-- Counters wrap at 32 bits. The fastest tile moves 32 bytes a cycle, so after 4 s a counter may have wrapped unseen.
CREATE TABLE flows AS
WITH pairs AS (
  SELECT *, lag(before_ns) OVER w AS before0, lag(after_ns) OVER w AS after0, lag(value) OVER w AS value0
  FROM readings WHERE kind IN ('dram', 'eth') WINDOW w AS (PARTITION BY session, source, metric ORDER BY before_ns))
SELECT p.session, p.chip, p.kind, p.metric, s.x, s.y, s.noc, s.channel, s.queue, s.bank, source, (before0 + after0) // 2 AS from_ns, (before_ns + after_ns) // 2 AS to_ns,
  (after0 - before0 + after_ns - before_ns) // 2 AS clock_error_ns, if(after_ns - before0 < 4e9, (value - value0 + 4294967296) % 4294967296, NULL) AS counted,
  if(p.metric IN ('read', 'write', 'write_posted', 'sent', 'received'), counted * if(p.kind = 'eth', 16, 32), NULL) AS bytes, to_ns - from_ns > 2 * period_ns AS late
FROM pairs p JOIN sources s USING (session, source) WHERE before0 IS NOT NULL;
COMMENT ON TABLE flows IS
'How much did each counter count between two readings?
Exact for the interval, whose ends are known to clock_error_ns in total. bytes is NULL for counters of requests, and when a
counter may have wrapped. late marks intervals of more than twice the asked time.';

-- The block starts with a marker. Once, after a reset, a chip gave a block that had slipped by one word, and the voltage
-- then passed for a plausible temperature. So no value counts unless the marker is in its place.
CREATE TABLE firmware AS
WITH blocks AS (
  SELECT session, chip, before_ns, after_ns, map_from_entries(list((metric, value))) AS raw,
    list_position(list(value ORDER BY list_position(s.words, metric)), 3126722561) - 1 AS marker_at
  FROM readings r JOIN sources s USING (session, chip, kind, source) WHERE kind = 'firmware' GROUP BY ALL),
checked AS (SELECT *, if(marker_at = 0, raw, NULL) AS ok FROM blocks)
SELECT session, chip, before_ns, after_ns, marker_at, ok['AICLK'] & 65535 AS aiclk_mhz, ok['TDP'] & 65535 AS power_w, ok['TDP'] >> 16 AS power_limit_w,
  ok['TDC'] & 65535 AS current_a, ok['TDC'] >> 16 AS current_limit_a, ok['VCORE'] AS core_mv, (ok['ASIC_TEMPERATURE'] & 65535) / 16 AS asic_c,
  ok['THM_LIMITS'] & 65535 AS throttle_c, ok['THROTTLER'] AS throttler, ok['FAULTS'] AS faults, ok['ARC3_HEALTH'] AS heartbeat, raw
FROM checked;
COMMENT ON TABLE firmware IS
'What did the firmware of each chip report?
It writes a new block about every 100 ms. When marker_at is not 0 the block has slipped, and only raw can be trusted.
aiclk_mhz is about 14 MHz more than the cycle counter shows, so take the clock from conditions or ops.
throttler and faults are undecoded words that are 0 while nothing happens.';

CREATE MACRO readings_at(ns) AS TABLE
WITH spans AS (
  SELECT DISTINCT session, chip, kind, source, before_ns, after_ns, lead(before_ns) OVER w AS next_before, lead(after_ns) OVER w AS next_after
  FROM (SELECT DISTINCT session, chip, kind, source, before_ns, after_ns FROM readings) WINDOW w AS (PARTITION BY session, source ORDER BY before_ns)),
covering AS (FROM spans WHERE before_ns <= ns AND next_after > ns)
SELECT s.chip, s.kind, s.x, s.y, s.noc, s.channel, s.queue, s.bank, r.metric, c.before_ns, c.next_after AS after_ns,
  CASE WHEN c.source IS NULL THEN 'gap: no reading on both sides' WHEN c.next_before - c.after_ns > 2 * s.period_ns THEN 'gap: the next reading came late' ELSE 'covered' END AS state,
  r.value, n.value AS next_value
FROM sources s LEFT JOIN covering c USING (session, source) LEFT JOIN readings r ON r.session = c.session AND r.source = c.source AND r.before_ns = c.before_ns
LEFT JOIN readings n ON n.session = c.session AND n.source = c.source AND n.before_ns = c.next_before AND n.metric = r.metric ORDER BY ALL;
COMMENT ON MACRO TABLE readings_at IS
'What did the registers say around one moment, or is there a gap?
Give the host time in ns, such as readings_at(437553508021714).';

-- A window is a phase of a command, or else the command, or else the whole recording.
CREATE VIEW windows AS
WITH command AS (
  SELECT pid, start_ns, end_ns, text->>'variant' AS variant, (text->>'round')::INTEGER AS round FROM events WHERE name = 'tt-pilot.command' AND text LIKE '{%'),
phase AS (SELECT pid, start_ns, end_ns, text AS phase FROM events WHERE name = 'tt-pilot.phase'),
parts AS (
  SELECT c.variant, c.round, p.phase, coalesce(p.pid, c.pid) AS pid, greatest(p.start_ns, c.start_ns) AS from_ns, least(p.end_ns, coalesce(c.end_ns, p.end_ns)) AS to_ns
  FROM phase p LEFT JOIN command c ON c.pid = p.pid AND p.start_ns BETWEEN c.start_ns AND c.end_ns
  UNION ALL SELECT variant, round, NULL, pid, start_ns, end_ns FROM command c WHERE NOT EXISTS (FROM phase p WHERE p.pid = c.pid AND p.start_ns BETWEEN c.start_ns AND c.end_ns))
FROM parts UNION ALL SELECT NULL, NULL, 'recording', pid, min(time_ns), (SELECT max(after_ns) FROM readings) FROM chips WHERE NOT EXISTS (FROM parts) GROUP BY pid;
COMMENT ON VIEW windows IS
'Which parts of the recording do conditions and traffic report?';

-- Steps count in full, from the start of the first one to the start of the last one. Work outside traces has no steps.
CREATE VIEW window_steps AS
WITH n AS (
  SELECT w.*, c.session, c.chip, count(s.start_ns) - 1 AS steps, min(s.start_ns) AS first_ns, max(s.start_ns) AS last_ns
  FROM windows w JOIN chips c USING (pid) LEFT JOIN steps s ON s.session = c.session AND s.chip = c.chip AND s.start_ns BETWEEN w.from_ns AND w.to_ns GROUP BY ALL)
SELECT * REPLACE (if(steps > 0, steps, NULL) AS steps, if(steps > 0, first_ns, from_ns) AS first_ns, if(steps > 0, last_ns, to_ns) AS last_ns) FROM n;
COMMENT ON VIEW window_steps IS
'How many trace replays did each chip start in a window?
Counts from the first start to the last one. Without replays, steps is NULL and the span is the whole window.';

CREATE VIEW conditions AS
WITH r AS (
  SELECT w.variant, w.round, w.phase, w.from_ns, c.chip, count(f.before_ns) AS readings, count_if(f.marker_at IS DISTINCT FROM 0 AND f.before_ns IS NOT NULL) AS bad_readings,
    min(f.aiclk_mhz) AS lowest_mhz, avg(power_w) AS power_w, max(power_w) AS peak_w, max(power_limit_w) AS limit_w, max(current_a) AS peak_a, max(current_limit_a) AS limit_a,
    max(asic_c) AS peak_c, max(throttle_c) AS throttle_c, count_if(throttler <> 0) AS throttled, max(faults) AS faults
  FROM windows w JOIN chips c USING (pid) LEFT JOIN firmware f ON f.session = c.session AND f.chip = c.chip AND f.before_ns BETWEEN w.from_ns AND w.to_ns GROUP BY ALL),
k AS (
  SELECT w.from_ns, w.phase, c.chip, sum(k.ticks) * 1e3 / sum(k.length) AS mhz, sum(k.length) / 1e6 AS clocked_ms FROM windows w JOIN chips c USING (pid)
  JOIN (SELECT *, round(length / rate) AS ticks FROM clock) k ON k.session = c.session AND k.chip = c.chip AND k.ns BETWEEN w.from_ns AND w.to_ns GROUP BY ALL)
SELECT r.variant, r.round, r.phase, r.chip, round(mhz, 1) AS mean_mhz, lowest_mhz, round(power_w, 1) AS power_w, peak_w, limit_w, peak_a, limit_a, round(peak_c, 1) AS peak_c, throttle_c,
  throttled, faults, readings, bad_readings
FROM r LEFT JOIN k ON k.from_ns = r.from_ns AND k.phase IS NOT DISTINCT FROM r.phase AND k.chip = r.chip ORDER BY r.from_ns, chip;
COMMENT ON VIEW conditions IS
'Did the chips run at the same clock, power and temperature in every variant?
mean_mhz comes from the cycle counter and covers every moment. The other columns are what the firmware reported at the
moments when it was read, so they can miss a short dip.';

CREATE VIEW traffic AS
WITH f AS (
  SELECT w.from_ns, w.variant, w.round, w.phase, w.chip, any_value(w.steps) / any_value(w.last_ns - w.first_ns) AS steps_per_ns, f.source, f.metric, f.kind, f.noc, f.bank, f.channel,
    if(count(f.bytes) = count(*), sum(f.bytes), NULL) AS bytes, sum(f.to_ns - f.from_ns) AS ns, count(*) AS intervals, count_if(f.bytes IS NULL OR late) AS gaps
  FROM window_steps w JOIN flows f ON f.session = w.session AND f.chip = w.chip AND f.from_ns >= w.first_ns AND f.to_ns <= w.last_ns
  WHERE f.metric IN ('read', 'write', 'write_posted', 'sent', 'received') GROUP BY ALL),
place AS (
  SELECT from_ns, variant, round, phase, chip, kind, if(metric LIKE 'write%', 'write', metric) AS way, if(kind = 'eth', channel, bank) AS place, any_value(steps_per_ns) AS steps_per_ns,
    if(count(bytes) = count(*), sum(bytes / ns), NULL) AS measured_rate, min(ns) AS ns, min(intervals) AS intervals, sum(gaps) AS gaps FROM f GROUP BY ALL),
complete AS (
  SELECT *, if(bool_and(measured_rate IS NOT NULL) OVER (PARTITION BY from_ns, variant, round, phase, chip, kind, way), measured_rate, NULL) AS rate
  FROM place WHERE place IS NOT NULL)
SELECT variant, round, phase, chip, kind, way, round(sum(rate), 3) AS gb_per_s, round(sum(rate) / any_value(steps_per_ns) / 1e6, 3) AS mb_per_step, round(max(rate), 3) AS busiest_gb_per_s,
  arg_max(place, rate) AS busiest, round(max(rate) / avg(rate), 3) AS unevenness, round(min(ns) / 1e6) AS covered_ms, min(intervals) AS intervals, sum(gaps)::BIGINT AS gaps
FROM complete GROUP BY from_ns, variant, round, phase, chip, kind, way ORDER BY from_ns, chip, kind, way;
COMMENT ON VIEW traffic IS
'How many bytes did DRAM and the Ethernet links move per window and step, and was one bank busier?
Rates and bank or link comparisons are NULL if any included interval has an unknown byte count.
Covers whole intervals only, covered_ms of the window. mb_per_step is NULL without replays.
It cannot say which op moved the bytes, because an interval holds many ops.';

