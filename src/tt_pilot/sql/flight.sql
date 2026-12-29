-- What the recording of one flight says, as tables. database.py runs this file once for each flight and keeps the result in
-- the folder of the flight. $STREAM and $LINES stand for the files of the flight.
--
-- A table with a comment is public. The comment says what a row is, and columns.sql says what the columns mean.
-- Everything here is either a measurement with its unit, or needs knowledge that a reader of the measurements lacks, such as
-- how records are lost. Judgements about a workload belong into queries.

-- Level 1 writes no waits and no marks. tt-metal's files call a segment `stretch`.
CREATE VIEW records AS
SELECT * FROM (SELECT NULL::UTINYINT AS brisc0, NULL::UTINYINT AS brisc1, NULL::UTINYINT AS brisc2,
  NULL::UTINYINT AS ncrisc0, NULL::UTINYINT AS ncrisc1, NULL::UTINYINT AS ncrisc2,
  NULL::UTINYINT AS mark0, NULL::UTINYINT AS mark1, NULL::UTINYINT AS mark2, NULL::UTINYINT AS mark3, NULL::UTINYINT AS mark4,
  NULL::UTINYINT AS mark5, NULL::UTINYINT AS mark6, NULL::UTINYINT AS mark7, NULL::UTINYINT AS mark8, NULL::UTINYINT AS mark9 WHERE false)
UNION ALL BY NAME SELECT * RENAME (stretch AS segment, program AS call) FROM $STREAM(records);
CREATE VIEW raw_events AS SELECT * FROM $STREAM(events) UNION ALL BY NAME SELECT * FROM $STREAM(captures);
CREATE VIEW telemetry AS SELECT * FROM $STREAM(telemetry);
CREATE TEMP TABLE this AS SELECT started_ns, ended_ns, coalesce(process.pid, collector_pid) AS collector_pid, dropped
FROM read_json($FLIGHT, columns = {started_ns: 'BIGINT', ended_ns: 'BIGINT', process: 'STRUCT(pid BIGINT)', collector_pid: 'BIGINT',
  dropped: 'MAP(VARCHAR, BIGINT)'});
CREATE TEMP TABLE definitions AS
SELECT parse_filename(filename, true)::UINTEGER AS pid, * EXCLUDE (filename)
FROM read_ndjson($LINES(definitions/*.jsonl), filename = true, columns = {kind: 'VARCHAR', id: 'UINTEGER', text: 'VARCHAR',
  time_ns: 'BIGINT', opening: 'UTINYINT', chip: 'UTINYINT', cores: 'INTEGER', aiclk_mhz: 'INTEGER', program: 'UBIGINT',
  last_ns: 'BIGINT', name: 'VARCHAR', inputs: 'VARCHAR', outputs: 'VARCHAR', kernels: 'VARCHAR[][]', attributes: 'VARCHAR',
  "group": 'VARCHAR', period_ns: 'BIGINT', x: 'INTEGER', y: 'INTEGER', noc: 'INTEGER', channel: 'INTEGER', queue: 'INTEGER', bank: 'INTEGER',
  address: 'UBIGINT', words: 'VARCHAR[]'});

-- ---------------------------------------------------------------------------------------------------------------
-- What the host did
-- ---------------------------------------------------------------------------------------------------------------

CREATE TABLE chips AS
SELECT pid, opening, chip, aiclk_mhz, cores, time_ns, dense_rank() OVER (ORDER BY opened, pid) AS session
FROM (SELECT *, min(time_ns) OVER (PARTITION BY pid, opening) AS opened FROM definitions WHERE kind = 'chip');
COMMENT ON TABLE chips IS
'One chip that a process opened. A session is one opening of all chips by one process.';

CREATE TABLE programs AS
SELECT pid, program, regexp_replace(name, '(DeviceOperation|Operation)$', '') AS op, inputs, outputs, cores,
  -- TT-Metal lists the kernels in another order in each process.
  list_sort(list_transform(kernels, lambda k: k[1])) AS kernels,
  array_to_string(list_sort(list_distinct(list_filter(list_transform(kernels, lambda k: k[2]),
    lambda f: f NOT IN ('DM', 'COMPUTE')))), ',') AS fidelity, attributes,
  list_sort(list_distinct(list_transform(list_filter(kernels, lambda k: k[1] LIKE '%/%'), lambda k: parse_filename(k[1], true)))) AS stems,
  -- A generic op takes the names of its compute kernels.
  CASE WHEN op NOT ILIKE 'generic%' THEN op ELSE 'generic:' || coalesce(
    nullif(array_to_string(list_filter(stems, lambda s: s LIKE '%compute%'), '+'), ''),
    list_filter(stems, lambda s: s NOT LIKE '%reader%' AND s NOT LIKE '%writer%')[1], stems[1], 'inline') END AS label
FROM definitions WHERE kind = 'op';
COMMENT ON TABLE programs IS
'One program that an op created: its tensors, kernels and attributes.';

CREATE TEMP TABLE texts AS SELECT pid, id, text FROM definitions WHERE kind = 'string';
-- These events outnumber all others by far, so they have a table of their own, `calls`.
CREATE TEMP TABLE op_events AS SELECT pid, id AS name FROM texts WHERE text = 'op';

CREATE TABLE events AS
SELECT e.pid, e.thread, name.text AS name, e.start_ns::BIGINT AS start_ns, e.end_ns::BIGINT AS end_ns,
  e.args0::BIGINT AS a, e.args1::BIGINT AS b, e.args2::BIGINT AS c, e.args3::BIGINT AS d, body.text
FROM (FROM raw_events ANTI JOIN op_events USING (pid, name)) e JOIN texts name ON name.pid = e.pid AND name.id = e.name
JOIN texts body ON body.pid = e.pid AND body.id = e.text
UNION ALL BY NAME
SELECT parse_filename(filename, true)::UINTEGER AS pid, coalesce(thread, 0)::UINTEGER AS thread, name, start_ns,
  coalesce(end_ns, start_ns) AS end_ns, args[1] AS a, args[2] AS b, args[3] AS c, args[4] AS d, text
FROM read_ndjson($LINES(events/*.jsonl), filename = true, ignore_errors = true, columns = {name: 'VARCHAR',
  thread: 'BIGINT', start_ns: 'BIGINT', end_ns: 'BIGINT', args: 'BIGINT[]', text: 'VARCHAR'});
COMMENT ON TABLE events IS
'One event or span on the host, by TTNN or by the workload. What a, b, c, d and text mean depends on the name.
TTNN writes trace.submit (a = replay), trace.replay (a = trace), queue.write and queue.read (b = bytes), queue.finish and op.build.';

-- The collector saves the program of a process. Older recordings lack it, and a number says nothing to a reader.
CREATE TABLE processes AS
WITH found AS (SELECT pid FROM events WHERE name <> 'process' UNION SELECT pid FROM chips UNION SELECT a FROM events WHERE name = 'process'),
said AS (SELECT a AS pid, arg_max(text, start_ns) AS program FROM events WHERE name = 'process' AND text <> '' GROUP BY a),
named AS (SELECT pid, if(pid = (SELECT collector_pid FROM this), 'tt-pilot', concat_ws(' ', 'process', program)) AS name FROM found LEFT JOIN said USING (pid))
SELECT pid::UINTEGER AS pid, name || if(count(*) OVER (PARTITION BY name) > 1, ' ' || row_number() OVER (PARTITION BY name ORDER BY pid), '') AS name FROM named;
COMMENT ON TABLE processes IS
'One process that recorded something, or whose memory and CPU were measured. `counters` has the values.';

-- An op may create several programs, one for each range of chips. The widest one names it, and of equally wide ones the
-- lowest number, so that every build gives the same answer. In the recordings we checked, such programs had the same
-- label, tensors and attributes.
CREATE TEMP TABLE sent_calls AS
SELECT *, trace IS NOT NULL AND call = min(call) OVER (PARTITION BY pid, trace) AS opens_trace
FROM (
  SELECT e.pid, args0::UINTEGER AS call, nullif(any_value(args2), 0)::BIGINT - 1 AS trace, any_value(thread) AS thread,
    min(start_ns)::BIGINT AS start_ns, max(end_ns)::BIGINT AS end_ns, min(args3) = 1 AS cache_hit, arg_max(args1, if(cores IS NULL, NULL, [cores::BIGINT, -args1::BIGINT])) AS program, max(cores) AS cores
  FROM raw_events e SEMI JOIN op_events f ON f.pid = e.pid AND f.name = e.name
  LEFT JOIN programs p ON p.pid = e.pid AND p.program = e.args1 GROUP BY e.pid, args0);
-- The path of named scopes around each call.
CREATE TABLE calls AS
SELECT c.*, x.scope FROM sent_calls c LEFT JOIN (
  SELECT c.pid, c.call, string_agg(s.text, '/' ORDER BY s.start_ns, s.end_ns DESC) AS scope
  FROM sent_calls c JOIN events s ON s.name = 'scope' AND s.pid = c.pid AND s.thread = c.thread AND c.start_ns BETWEEN s.start_ns AND s.end_ns
  GROUP BY c.pid, c.call) x USING (pid, call);
COMMENT ON TABLE calls IS
'One call of an op by the host, sent to the chips or captured in a trace.';

-- Host submissions survive even when the chip loses the records for a replay.
CREATE TEMP VIEW submissions AS
SELECT s.pid, s.a AS replay, r.a AS trace, s.start_ns AS submit_ns
FROM (FROM events WHERE name = 'trace.submit') s
ASOF JOIN (FROM events WHERE name = 'trace.replay') r ON r.pid = s.pid AND r.thread = s.thread AND r.start_ns <= s.start_ns;

-- Straight lines from chip cycles to host time. A reading lies somewhere inside its register read, and between two
-- readings the chip may have run at full speed first and slowed down later, or the other way round. Both bound clock_error_ns.
-- Full speed is the fastest rate over ten lines, because the slow reads of chip 1 make single lines seem faster than the
-- clock. The median would be too slow for a chip that is throttled for most of a run.
CREATE TABLE clock AS
WITH readings AS (
  SELECT DISTINCT ON (session, chip, cycles) session, chip, cycles::BIGINT AS cycle, ((before_ns + after_ns) // 2)::BIGINT AS ns,
    (after_ns - before_ns)::BIGINT AS latency
  FROM $STREAM(clocks) JOIN chips USING (pid, opening, chip)),
good AS (FROM readings QUALIFY latency <= 2 * median(latency) OVER (PARTITION BY session, chip)),
lines AS (
  SELECT session, chip, cycle, ns, greatest(latency, lead(latency) OVER w) / 2 AS read_ns, lead(ns) OVER w - ns AS length,
    lead(cycle) OVER w - cycle AS ticks, length / ticks AS rate,
    (lead(ns, 10) OVER w - ns) / (lead(cycle, 10) OVER w - cycle) AS long_rate
  FROM good WINDOW w AS (PARTITION BY session, chip ORDER BY cycle))
SELECT session, chip, cycle, cycle + ticks AS last_cycle, ns AS start_ns, rate, length AS ns,
  (read_ns + greatest(0, length - ticks * coalesce(quantile_cont(long_rate, 0.01) OVER of_chip, min(rate) OVER of_chip)))::BIGINT AS clock_error_ns
FROM lines WHERE rate IS NOT NULL WINDOW of_chip AS (PARTITION BY session, chip);
COMMENT ON TABLE clock IS
'A line that maps cycles of a chip to host time: start_ns + (cycles - cycle) * rate, exact to clock_error_ns until last_cycle.';

-- Convert a cycle count with the clock interval that contains it.
CREATE MACRO host_time(tick, interval_row) AS interval_row.start_ns + ((tick - interval_row.cycle) * interval_row.rate)::BIGINT;

-- tt-metal's hostdev/flight_recorder.h describes the two exponents in `flags`.
CREATE VIEW cores AS
SELECT pid, opening, chip, x, y, segment, replay, call, start_hi::BIGINT << 32 | start_lo AS start_cycle, cycles::BIGINT << t AS cycles,
  (flags & 8) <> 0 AS compute, COLUMNS(['fpu', 'sfpu', 'unpacker', 'packer'])::BIGINT << t AS '\0',
  COLUMNS(['noc_read', 'noc_write'])::BIGINT << w AS '\0',
  brisc0::BIGINT << t AS brisc, brisc1::BIGINT << t AS brisc_buffer, brisc2::BIGINT << t AS brisc_semaphore,
  ncrisc0::BIGINT << t AS ncrisc, ncrisc1::BIGINT << t AS ncrisc_buffer, ncrisc2::BIGINT << t AS ncrisc_semaphore,
  list_transform([*COLUMNS('^mark[0-9]$')], lambda m: m::BIGINT << t) AS marks,
  1::BIGINT << t AS resolution_cycles
FROM (SELECT *, (flags >> 5 & 31)::INTEGER AS t, (flags >> 10 & 31)::INTEGER AS w FROM records);
COMMENT ON VIEW cores IS
'One Tensix core in one op. Times are in cycles of the chip, and end_cycle is start_cycle + cycles.';

CREATE TEMP TABLE folded AS
SELECT pid, opening, chip, replay, call, min(segment) AS segment, min(start_cycle) AS start, max(start_cycle) AS last_start,
  max(start_cycle + cycles) AS "end", min(start_cycle + cycles) AS first_end, count(*)::INTEGER AS cores,
  count_if(compute)::INTEGER AS compute_cores, max(resolution_cycles) AS resolution_cycles,
  sum(COLUMNS('^(cycles|fpu|sfpu|unpacker|packer|noc_read|noc_write|n?c?b?risc.*)$'))::BIGINT AS '\0'
FROM cores GROUP BY ALL;

-- own_ns is how far an op moved the chip's finish line and idle_before_ns the idle time before it, so both add up to a replay even
-- when ops overlap. An op under four later ones is a background op, such as a prefetcher, and owns no time. A segment is
-- an unbroken run of records. Its first ops own nothing, because nobody read what ran before them. Both are differences of
-- one chip's cycles, which are exact. Differences of start_ns and end_ns also hold the error of the clock readings.
--
-- buffer_share and sync_share describe the slower data movement kernel. When the Tensix engine is the slow stage, both
-- kernels wait on circular buffers, one for space and one for tiles. Otherwise the one that waits less on buffers is the
-- slow one: it waits for the semaphore of another core, or it moves data.
CREATE TABLE ops AS
WITH placed AS (
  -- The clock may change while an op runs, so each end has an error of its own. Without both, the error is unknown.
  SELECT h.session, f.* EXCLUDE (opening), k.rate, c.trace, c.program,
    CASE WHEN f.start <= k.last_cycle AND f."end" <= l.last_cycle THEN greatest(k.clock_error_ns, l.clock_error_ns) END AS clock_error_ns,
    coalesce(f.cores >= c.cores, true) AS whole, host_time(f.start, k) AS start_ns,
    host_time(f."end", l) AS end_ns, if(c.opens_trace, r.begin::BIGINT, NULL) AS arrived
  FROM folded f JOIN chips h USING (pid, opening, chip)
  LEFT JOIN calls c ON c.pid = f.pid AND c.call = f.call
  LEFT JOIN $STREAM(replays) r ON r.pid = f.pid AND r.opening = f.opening AND r.chip = f.chip AND r.replay = f.replay
  ASOF LEFT JOIN clock k ON k.session = h.session AND k.chip = f.chip AND k.cycle <= f.start
  ASOF LEFT JOIN clock l ON l.session = h.session AND l.chip = f.chip AND l.cycle <= f."end"),
marked AS (
  SELECT *, coalesce("end" > lead(start, 4) OVER w, false) AS background
  FROM placed WINDOW w AS (PARTITION BY session, chip, segment ORDER BY start, call)),
reached AS (
  SELECT *, greatest(arrived, if(bool_or(whole) OVER w, max(greatest(arrived, if(background, NULL, "end"))) OVER w, NULL)) AS frontier
  FROM marked WINDOW w AS (PARTITION BY session, chip, segment ORDER BY start, call
    ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)),
shares AS (
  SELECT *, brisc_buffer / nullif(brisc, 0) AS brisc_blocked, ncrisc_buffer / nullif(ncrisc, 0) AS ncrisc_blocked,
    coalesce(brisc_blocked <= ncrisc_blocked, ncrisc_blocked IS NULL) AS brisc_is_slow, least(brisc_blocked, ncrisc_blocked) AS buffer_share,
    if(brisc_is_slow, brisc_semaphore / nullif(brisc, 0), ncrisc_semaphore / ncrisc) AS sync_share
  FROM reached)
SELECT s.session, s.chip, s.trace, s.replay, s.segment, s.pid, s.call, s.program, coalesce(p.label, 'unknown') AS label, p.outputs,
  c.scope, s.start_ns, s.end_ns, s.end_ns - s.start_ns AS ns,
  -- greatest() skips NULL, so a missing frontier needs a CASE of its own.
  CASE WHEN background THEN 0 WHEN frontier IS NOT NULL THEN (greatest(0, "end" - greatest(start, frontier)) * rate)::BIGINT END AS own_ns,
  CASE WHEN background THEN 0 WHEN frontier IS NOT NULL THEN (greatest(0, start - frontier) * rate)::BIGINT END AS idle_before_ns,
  background,
  s.cores, s.compute_cores, s.whole, s."end" - s.start AS op_cycles, rate AS ns_per_cycle, clock_error_ns,
  s.start AS start_cycle, s."end" AS end_cycle, s.last_start - s.start AS start_skew, s."end" - s.first_end AS end_skew,
  s.cycles, fpu, sfpu, unpacker, packer, noc_read, noc_write, brisc, brisc_buffer, brisc_semaphore, ncrisc, ncrisc_buffer, ncrisc_semaphore,
  buffer_share, sync_share, resolution_cycles
FROM shares s LEFT JOIN programs p ON p.pid = s.pid AND p.program = s.program
LEFT JOIN calls c ON c.pid = s.pid AND c.call = s.call;
COMMENT ON TABLE ops IS
'One execution of an op on one chip, with the counters of its cores added up.
own_ns + idle_before_ns add up to the time of the replay even when ops overlap, so sum these and not ns. Divide fpu, sfpu, unpacker or packer by cycles for the share of the time in which the engine worked.
A share near 1 in buffer_share means that data movement waited for compute. All waits are NULL unless the flight recorded `waits`.';

-- A replay ends with its last op. Its row ends where the next replay begins, so it also covers ops that ran after the
-- trace. Its count of records shows that, because every replay of a trace writes the same number. The end of such a replay
-- is known only when its records were read.
CREATE TABLE replays AS
WITH sent AS (
  SELECT s.*, h.opening
  FROM submissions s ASOF JOIN (SELECT pid, opening, min(time_ns) AS time_ns FROM chips GROUP BY ALL) h
    ON h.pid = s.pid AND h.time_ns <= s.submit_ns),
seen AS (
  SELECT h.session, r.*, t.* EXCLUDE (pid, opening, replay),
    host_time(r.begin::BIGINT, k) AS start_ns,
    CASE WHEN r.begin <= k.last_cycle AND r."end" <= l.last_cycle THEN greatest(k.clock_error_ns, l.clock_error_ns) END AS clock_error_ns,
    host_time(r."end"::BIGINT, l) AS last_ns
  FROM $STREAM(replays) r JOIN chips h USING (pid, opening, chip)
  LEFT JOIN sent t ON t.pid = r.pid AND t.opening = r.opening AND t.replay = r.replay
  ASOF LEFT JOIN clock k ON k.session = h.session AND k.chip = r.chip AND k.cycle <= r.begin
  ASOF LEFT JOIN clock l ON l.session = h.session AND l.chip = r.chip AND l.cycle <= r."end"
  WHERE r."end" > r.begin),
read AS (
  SELECT session, chip, replay, sum(cores) AS records, sum(cores) FILTER (trace IS NOT NULL) AS traced,
    count(*) FILTER (trace IS NOT NULL) AS ops, max(end_ns) FILTER (trace IS NOT NULL) AS trace_end
  FROM ops GROUP BY ALL),
-- Eager work may follow every replay. Learn the trace size from complete reads before falling back to the shortest record count.
sizes AS (
  SELECT s.*, o.ops, o.trace_end, coalesce(o.records = s.records, false) AS complete,
    min(o.traced) FILTER (o.records = s.records) OVER w AS known_records, min(s.records) OVER w AS fewest
  FROM seen s LEFT JOIN read o USING (session, chip, replay)
  WINDOW w AS (PARTITION BY s.session, s.chip, s.trace)),
timed AS (
  SELECT *, CASE WHEN records = coalesce(known_records, fewest) THEN last_ns WHEN complete THEN trace_end END AS end_ns,
    lead(start_ns) OVER w AS next_start_ns, lead(replay) OVER w AS next_replay, lead(trace) OVER w AS next_trace,
    lead(submit_ns) OVER w AS next_submit_ns
  FROM sizes WINDOW w AS (PARTITION BY session, chip ORDER BY replay))
SELECT s.session, s.chip, s.trace, s.replay, s.start_ns, s."begin"::BIGINT AS start_cycle, s.end_ns,
  s.end_ns - s.start_ns AS ns, s.next_start_ns - s.start_ns AS period_ns,
  s.next_replay, s.next_trace, s.next_submit_ns,
  s.complete, s.ops, s.known_records IS NULL AS inferred_size, s.last_ns - s.end_ns AS after_last_op_ns,
  s.submit_ns, CASE WHEN s.start_ns IS NOT NULL AND s.submit_ns IS NOT NULL THEN greatest(s.start_ns - s.submit_ns, 0) END AS queued_ns,
  CASE WHEN s.next_replay = s.replay + 1 AND s.next_submit_ns IS NOT NULL AND s.end_ns IS NOT NULL
    THEN greatest(s.next_submit_ns - s.end_ns, 0) END AS wait_for_host_ns,
  CASE WHEN s.next_replay = s.replay + 1 AND s.next_submit_ns IS NOT NULL AND s.next_start_ns IS NOT NULL
    THEN greatest(s.next_start_ns - s.next_submit_ns, 0) END AS next_queued_ns, s.clock_error_ns
FROM timed s;
COMMENT ON TABLE replays IS
'One execution of a trace on one chip.
ns is the time of the trace. The chip then waits wait_for_host_ns until the host sends the next one. period_ns is from start to start. A NULL time is unknown, because records are missing.';

-- The only replays in which an op without a row took no time. In any other one, its record may be lost.
-- Which replays were read in full? Every op has all its cores and a time of its own, so an op that is not there did not
-- run.
CREATE TABLE whole_replays AS
SELECT s.session, s.chip, s.replay, s.trace, s.ns, s.submit_ns FROM replays s JOIN ops o USING (session, chip, replay)
WHERE s.complete AND o.trace = s.trace GROUP BY ALL HAVING bool_and(o.whole AND o.own_ns IS NOT NULL);

-- An op counts by its mean over the replays that were read, so lost records do not make it cheaper. Eager ops have no
-- replay to repeat, so each has one row.
CREATE TABLE trace_ops AS
SELECT o.chip, o.trace, o.call, any_value(o.label) AS label, any_value(o.outputs) AS outputs, any_value(o.scope) AS scope, count(*) AS samples,
  round(avg(o.start_ns - s.start_ns) / 1e3, 3) AS at_us, round(avg(o.ns) / 1e3, 3) AS run_us, round(avg(own_ns) / 1e3, 3) AS own_us,
  round(avg(idle_before_ns) / 1e3, 3) AS idle_before_us, round(stddev_samp(own_ns + idle_before_ns) / 1e3, 3) AS spread_us, bool_or(background) AS background,
  max(o.cores) AS cores, sum(o.cycles) / sum(o.cores * op_cycles) AS even,
  sum(fpu) / sum(o.cycles) AS fpu_share, sum(sfpu) / sum(o.cycles) AS sfpu_share, sum(unpacker) / sum(o.cycles) AS unpacker_share,
  sum(packer) / sum(o.cycles) AS packer_share, avg(buffer_share) AS buffer_share, avg(sync_share) AS sync_share,
  round(32 * sum(noc_read) / sum(o.ns), 3) AS read_gbps, round(32 * sum(noc_write) / sum(o.ns), 3) AS write_gbps
FROM ops o LEFT JOIN replays s USING (session, chip, replay) WHERE whole AND own_ns IS NOT NULL GROUP BY o.chip, o.trace, o.call, o.pid;
COMMENT ON TABLE trace_ops IS
'One op of a trace on one chip, as the mean over the replays that were read. Eager ops have trace NULL and one row per call.
The sum of own_us + idle_before_us over a trace is the mean time of a replay. Group by label, outputs or scope to rank them.
Traces replay a different number of times, so multiply by samples before you add several.';

-- A chip that nobody asked to read has no rows here. The words stay as the chip gave them, and everything below is
-- derived, so a wrong unit or name can be corrected later.
-- Which registers did the host read? Has the tile in NoC 0 coordinates, the address, the names of the words and the
-- time between reads that was asked for.
CREATE TEMP TABLE sources AS
SELECT session, s.pid, s.chip, s.id AS source, s."group" AS kind, s.x, s.y, s.noc, s.channel, s.queue, s.bank, s.address, s.words, r.period_ns
FROM (FROM definitions WHERE kind = 'source') s JOIN chips USING (pid, opening, chip)
JOIN (FROM definitions WHERE kind = 'reading') r ON r.pid = s.pid AND r.opening = s.opening AND r.chip = s.chip AND r."group" = s."group";

-- What did each register word say? Raw words. The chip sampled each at some moment between before_ns and after_ns.
CREATE TEMP TABLE readings AS
SELECT session, s.chip, s.kind, source, s.words[first + i + 1] AS metric, before_ns::BIGINT AS before_ns, after_ns::BIGINT AS after_ns, value::BIGINT AS value
FROM (
  SELECT pid, source, first, before_ns, after_ns, unnest(range(8)) AS i, unnest([word0, word1, word2, word3, word4, word5, word6, word7]) AS value
  FROM $STREAM(readings)) r JOIN sources s USING (pid, source) WHERE first + i < len(s.words);

-- Counters wrap at 32 bits. The fastest tile moves 32 bytes a cycle, so after 4 s a counter may have wrapped unseen.
CREATE TABLE flows AS
WITH pairs AS (
  SELECT *, lag(before_ns) OVER w AS before0, lag(after_ns) OVER w AS after0, lag(value) OVER w AS value0
  FROM readings WHERE kind IN ('dram', 'eth') WINDOW w AS (PARTITION BY session, source, metric ORDER BY before_ns))
SELECT p.session, p.chip, p.kind AS tile, p.metric, s.x AS noc_x, s.y AS noc_y, s.noc, s.channel, s.queue, s.bank, source, (before0 + after0) // 2 AS from_ns, (before_ns + after_ns) // 2 AS to_ns,
  (after0 - before0 + after_ns - before_ns) // 2 AS clock_error_ns, if(after_ns - before0 < 4e9, (value - value0 + 4294967296) % 4294967296, NULL) AS counted,
  if(p.metric IN ('read', 'write', 'write_posted', 'sent', 'received'), counted * if(p.kind = 'eth', 16, 32), NULL) AS bytes, to_ns - from_ns > 2 * period_ns AS late
FROM pairs p JOIN sources s USING (session, source) WHERE before0 IS NOT NULL;
COMMENT ON TABLE flows IS
'How much one register counter of a DRAM or Ethernet tile grew between two readings. Needs TT_METAL_FLIGHT_RECORDER_READ.
bytes is NULL for counters of requests, and when the counter may have wrapped.';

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
'One report of the firmware of a chip: clock, power, current and temperature. Needs TT_METAL_FLIGHT_RECORDER_READ.
When marker_at is not 0 the block has slipped, and only raw can be trusted.';

-- A round adds up the intervals of all banks or links, which the host reads one after the other. When one of them is
-- missing, or the rounds got out of step, the sum is unknown.
CREATE TABLE counters AS
WITH places AS (
  SELECT session, chip, tile, if(metric LIKE 'write%', 'write', metric) AS direction, f.from_ns AS begin_ns, f.to_ns AS end_ns, clock_error_ns, bytes / (f.to_ns - f.from_ns) AS rate,
    row_number() OVER (PARTITION BY session, source, metric ORDER BY f.from_ns) AS round, count(DISTINCT (source, metric)) OVER (PARTITION BY session, chip, tile, direction) AS places
  FROM flows f WHERE metric IN ('read', 'write', 'write_posted', 'sent', 'received') AND if(tile = 'eth', channel, bank) IS NOT NULL),
rounds AS (
  SELECT chip, tile, direction, min(p.begin_ns) AS start_ns, max(p.end_ns) AS last_ns, max(p.begin_ns) - min(p.begin_ns) + max(p.end_ns) - min(p.end_ns) AS spread,
    if(count(rate) = any_value(places) AND spread < 0.5 * (last_ns - start_ns), sum(rate), NULL) AS value, max(p.clock_error_ns) + spread AS clock_error_ns
  FROM places p GROUP BY session, chip, tile, direction, round),
used AS (SELECT p.name AS owner, start_ns, b, c, d, lag(start_ns) OVER w AS before_ns, c - lag(c) OVER w AS cpu_ns FROM events e JOIN processes p ON p.pid = e.a WHERE e.name = 'process' WINDOW w AS (PARTITION BY a ORDER BY start_ns))
SELECT 'chip ' || chip || ' ' || if(tile = 'eth', 'ethernet', tile) || ' ' || direction AS counter, start_ns, last_ns AS end_ns, value, 'GB/s' AS unit, clock_error_ns::BIGINT AS clock_error_ns FROM rounds
UNION ALL SELECT 'chip ' || chip || ' ' || unnest(['power', 'current', 'temperature', 'firmware clock']), before_ns, after_ns,
  unnest([power_w, current_a, asic_c, aiclk_mhz]::DOUBLE[]), unnest(['W', 'A', 'C', 'MHz']), NULL FROM firmware
UNION ALL SELECT 'chip ' || chip || ' clock', start_ns, start_ns + ns, 1000 / rate, 'MHz', clock_error_ns FROM clock
UNION ALL SELECT 'chip ' || chip || ' overwritten', time_ns::BIGINT, time_ns::BIGINT, overwritten::DOUBLE, 'records', 0 FROM telemetry
UNION ALL SELECT owner || ' memory', start_ns, start_ns, b / 1e9, 'GB', NULL FROM used
UNION ALL SELECT owner || ' cpu', before_ns, start_ns, if(cpu_ns >= 0, cpu_ns / (start_ns - before_ns), NULL), 'cores', NULL FROM used WHERE before_ns IS NOT NULL
UNION ALL SELECT DISTINCT 'host free memory', start_ns, start_ns, d / 1e9, 'GB', NULL FROM used;
COMMENT ON TABLE counters IS
'One value over time: memory and CPU of processes, chip clock, and with register readings also traffic, power and temperature.
A rate is the mean from start_ns to end_ns. A NULL value is unknown.';

-- Each core numbers its records from 0, so the newest one tells how many there must be. A warm worker may have opened the
-- chip for an earlier flight. Its cores and counters then go on from there.
CREATE TEMP TABLE core_records AS
SELECT session, chip, x, y, max("index")::BIGINT + 1 - if(any_value(time_ns < started_ns), min("index"), 0)::BIGINT AS written, count(*) AS stored, written - stored AS missing,
  if(any_value(time_ns < started_ns), 0, min("index"))::BIGINT AS first_index
FROM records JOIN chips USING (pid, opening, chip), this GROUP BY ALL;
-- Records that were lost came at the busiest moments, so averages without them lean towards quiet ones. Records that the
-- disk limit removed are the oldest ones, and averages over the rest stay fair.
CREATE TEMP MACRO grown(v, time_ns, opened_ns, started_ns) AS arg_max(v, time_ns)::BIGINT - if(any_value(opened_ns < started_ns), arg_min(v, time_ns), 0)::BIGINT;

CREATE TEMP TABLE reported AS
SELECT t.pid, t.opening, t.chip, any_value(greatest(c.time_ns, started_ns)) AS from_ns, max(t.time_ns)::BIGINT AS seen_ns, any_value(c.cores) AS cores, any_value(c.aiclk_mhz) AS mhz,
  grown(composed, t.time_ns, c.time_ns, started_ns) AS written, grown("read", t.time_ns, c.time_ns, started_ns) AS "read", grown(invalid, t.time_ns, c.time_ns, started_ns) AS invalid,
  grown(overwritten, t.time_ns, c.time_ns, started_ns) AS overwritten, grown(busy_cycles, t.time_ns, c.time_ns, started_ns) AS busy_cycles, grown(read_ns, t.time_ns, c.time_ns, started_ns) AS read_ns
FROM telemetry t JOIN chips c USING (pid, opening, chip), this GROUP BY t.pid, t.opening, t.chip;

CREATE TABLE coverage AS
WITH kept AS (SELECT chip, sum(stored)::BIGINT AS stored FROM core_records GROUP BY chip),
gone AS (SELECT chip, min(nullif(last_ns, 0)) AS last_ns, arg_min(text, time_ns) AS error FROM definitions WHERE kind = 'unreadable' GROUP BY chip),
partial AS (SELECT chip, count_if(NOT whole) AS partial_ops, round(quantile_cont(clock_error_ns, 0.99) / 1e3, 1) AS clock_error_us FROM ops GROUP BY chip),
-- The name of a file has the number of its first row. An empty file has the number where a part of the stream begins.
files AS (
  SELECT split_part(file_name, '/', -2) AS source, replace(parse_filename(file_name, true), 'empty-', '') AS file, split_part(file, '-', 1) AS pid,
    split_part(file, '-', 2)::BIGINT AS first, num_rows FROM $COUNTED),
holes AS (SELECT *, first - lag(first + num_rows) OVER (PARTITION BY source, pid ORDER BY first, num_rows) AS missing FROM files),
streams AS (
  SELECT source, sum(num_rows)::BIGINT AS stored, coalesce(dropped[source], 0) AS removed, (coalesce(sum(missing) FILTER (num_rows > 0), 0) - removed)::BIGINT AS lost
  FROM holes, this GROUP BY source, dropped)
SELECT 'ops' AS source, chip, sum(written)::BIGINT AS written, coalesce(any_value(stored), 0) AS stored,
  sum(overwritten + invalid)::BIGINT AS lost, round(100 * sum(overwritten + invalid) / nullif(sum(written), 0), 2) AS lost_pct,
  -- While a command runs, the newest records are read but not in a file yet.
  if((SELECT ended_ns IS NULL AND cardinality(dropped) = 0 FROM this), 0, sum("read")::BIGINT - coalesce(any_value(stored), 0)) AS removed,
  any_value(partial_ops) AS partial_ops, any_value(clock_error_us) AS clock_error_us,
  round(100 * sum(busy_cycles) / sum((seen_ns - from_ns) / 1e3 * mhz * reported.cores), 3) AS recorder_pct, any_value(last_ns) AS unreadable_since_ns, any_value(error) AS error
FROM chips c LEFT JOIN reported USING (pid, opening, chip) LEFT JOIN kept USING (chip) LEFT JOIN gone USING (chip) LEFT JOIN partial USING (chip) GROUP BY chip
UNION ALL BY NAME SELECT source, stored + lost + removed AS written, stored, lost, round(100 * lost / nullif(written, 0), 2) AS lost_pct, removed FROM streams WHERE source <> 'records'
ORDER BY source <> 'ops', source, chip;
COMMENT ON TABLE coverage IS
'What each part of the recording stored and lost. Read this before you trust a mean.
Records are lost at the busiest moments, so means over the rest lean towards quiet ones. Records that the disk limit removed are the oldest.
recorder_pct is the share of the time of the cores that recording took.';

-- Where the chip may have worked although no op is shown. A reader that fell behind skips to the oldest records that all
-- cores still have, so nothing is known between two segments. Records are numbered from 0, so a first one with a higher
-- number follows others.
CREATE TABLE unread AS
WITH segments AS (
  SELECT session, chip, segment, min(start_ns) AS first_ns, max(end_ns) AS last_ns, arg_min(clock_error_ns, start_ns) AS first_error, arg_max(clock_error_ns, end_ns) AS last_error
  FROM ops GROUP BY ALL),
pairs AS (
  SELECT session, chip, lag(last_ns) OVER w AS last_ns, lag(last_error) OVER w AS last_error, first_ns, first_error
  FROM segments WINDOW w AS (PARTITION BY session, chip ORDER BY segment)),
late AS (SELECT DISTINCT session, chip FROM core_records WHERE first_index > 0)
SELECT chip, least(last_ns, first_ns) AS start_ns, first_ns AS end_ns, if(last_error IS NULL OR first_error IS NULL, NULL, greatest(last_error, first_error)) AS clock_error_ns,
  'op records skipped' AS reason FROM pairs WHERE last_ns IS NOT NULL
UNION ALL SELECT chip, c.time_ns, first_ns, first_error, 'first op records missing' FROM pairs p JOIN chips c USING (session, chip) SEMI JOIN late USING (session, chip) WHERE last_ns IS NULL
UNION ALL SELECT chip, coalesce(unreadable_since_ns, opened_ns), ended_ns, 0, 'chip stopped answering'
  FROM (FROM coverage WHERE source = 'ops') JOIN (SELECT chip, max(time_ns) AS opened_ns FROM chips GROUP BY chip) USING (chip), this WHERE error IS NOT NULL;
COMMENT ON TABLE unread IS
'A time in which a chip may have worked although no op shows it.';

CREATE TABLE stuck AS
SELECT split_part(core, ':', 1)::INTEGER AS chip, split_part(core, ':', 2) AS core, kernel, risc, "where" AS place, line
FROM (SELECT unnest(waits, recursive := true) FROM read_json($LINES(hang/report.json), format = 'unstructured',
  columns = {waits: 'STRUCT(kernel VARCHAR, risc VARCHAR, "where" VARCHAR, line VARCHAR, cores VARCHAR[])[]'})), unnest(cores) AS c(core);
COMMENT ON TABLE stuck IS
'Where one processor of a core waited when the program hung.';
