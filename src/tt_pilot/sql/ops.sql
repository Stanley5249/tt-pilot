-- ---------------------------------------------------------------------------------------------------------------
-- What the chips did
-- ---------------------------------------------------------------------------------------------------------------

-- Straight lines from chip cycles to host time. A reading lies somewhere inside its register read, and between two
-- readings the chip may have run at full speed first and slowed down later, or the other way round. Both bound clock_error_ns.
-- Full speed is the fastest rate over ten lines, because the slow reads of chip 1 make single lines seem faster than the
-- clock. The median would be too slow for a chip that is throttled for most of a run.
CREATE TABLE clock AS
WITH readings AS (
  SELECT DISTINCT ON (session, chip, cycles) session, chip, cycles::BIGINT AS cycle, ((before_ns + after_ns) // 2)::BIGINT AS ns,
    (after_ns - before_ns)::BIGINT AS latency
  FROM read_parquet('$RUN/clocks/*.parquet') JOIN chips USING (pid, opening, chip)),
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
'How do chip cycles map to host time?
Each row is a line: start_ns + (cycles - cycle) * rate, exact to clock_error_ns until last_cycle. Nothing bounds the error after it.';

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
'What did each core do in each op?
Times are in chip cycles. noc_read and noc_write are in words of 32 bytes.';

CREATE TEMP TABLE folded AS
SELECT pid, opening, chip, replay, call, min(segment) AS segment, min(start_cycle) AS start, max(start_cycle) AS last_start,
  max(start_cycle + cycles) AS "end", min(start_cycle + cycles) AS first_end, count(*)::INTEGER AS cores,
  count_if(compute)::INTEGER AS compute_cores, max(resolution_cycles) AS resolution_cycles,
  sum(COLUMNS('^(cycles|fpu|sfpu|unpacker|packer|noc_read|noc_write|n?c?b?risc.*)$'))::BIGINT AS '\0'
FROM cores GROUP BY ALL;

-- The path of named scopes around each call.
CREATE TABLE scopes AS
SELECT c.pid, c.call, string_agg(s.text, '/' ORDER BY s.start_ns, s.end_ns DESC) AS scope
FROM calls c JOIN events s ON s.name = 'scope' AND s.pid = c.pid AND s.thread = c.thread AND c.start_ns BETWEEN s.start_ns AND s.end_ns
GROUP BY c.pid, c.call;

-- own_ns is how far an op moved the chip's finish line and idle_before_ns the idle time before it, so both add up to a replay even
-- when ops overlap. An op under four later ones is a background op, such as a prefetcher, and owns no time. A segment is
-- an unbroken run of records. Its first ops own nothing, because nobody read what ran before them. Both are differences of
-- one chip's cycles, which are exact. Differences of start_ns and end_ns also hold the error of the clock readings.
--
-- The limit: when the Tensix engine is the slow stage, both data movement kernels end up waiting on circular buffers,
-- one for space and one for tiles. Otherwise the kernel that waits less on buffers is the slow one: it waits for another
-- core's semaphore, or it moves data. The FPU and SFPU count only cycles with an instruction in flight, and most kernels
-- use them in turn, so their times add up. An unpacker also counts as busy while it waits for the math stage to free its
-- registers, so it is named only when the math stage is mostly free. Level 1 times no waits, so it can only name a busy
-- engine.
--
-- The thresholds are shares from 0 to 1. `ops` uses the defaults and limits() takes others. Two rules are fixed. Math that
-- is busy half as long as the unpacker and packer counts as the slow engine. An op under four later ones is a background
-- op, which also decides own_ns and idle_before_ns.
CREATE MACRO limit_of(background, compute_cores, cycles, fpu, sfpu, unpacker, packer, buffer_share, sync_share,
  math_min := 0.5, pack_min := 0.6, idle_max := 0.1, wait_min := 0.3, sync_min := 0.3, buffer_min := 0.5) AS
  CASE
    WHEN background THEN 'background'
    WHEN fpu + sfpu >= math_min * cycles
      OR compute_cores > 0 AND buffer_share >= wait_min AND fpu + sfpu >= 0.5 * greatest(unpacker, packer, idle_max * cycles)
      THEN if(fpu >= sfpu, 'compute: fpu', 'compute: sfpu')
    WHEN compute_cores > 0 AND (buffer_share >= wait_min OR greatest(unpacker, packer) >= pack_min * cycles) THEN CASE
      WHEN greatest(unpacker, packer) < idle_max * cycles THEN 'compute: code'
      WHEN unpacker >= packer THEN 'compute: unpack'
      ELSE 'compute: pack' END
    WHEN buffer_share IS NULL THEN 'data'
    WHEN sync_share >= sync_min AND sync_share >= 1 - buffer_share - sync_share THEN 'data: sync'
    WHEN buffer_share >= buffer_min THEN 'data: buffer'
    ELSE 'data: move'
  END;

CREATE TABLE ops AS
WITH placed AS (
  -- The clock may change while an op runs, so each end has an error of its own. Without both, the error is unknown.
  SELECT h.session, f.* EXCLUDE (opening), k.rate, c.trace, c.program,
    CASE WHEN f.start <= k.last_cycle AND f."end" <= l.last_cycle THEN greatest(k.clock_error_ns, l.clock_error_ns) END AS clock_error_ns,
    coalesce(f.cores >= c.cores, true) AS whole, host_time(f.start, k) AS start_ns,
    host_time(f."end", l) AS end_ns, if(c.opens_trace, r.begin::BIGINT, NULL) AS arrived
  FROM folded f JOIN chips h USING (pid, opening, chip)
  LEFT JOIN calls c ON c.pid = f.pid AND c.call = f.call
  LEFT JOIN read_parquet('$RUN/replays/*.parquet') r ON r.pid = f.pid AND r.opening = f.opening AND r.chip = f.chip AND r.replay = f.replay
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
  x.scope, s.start_ns, s.end_ns, s.end_ns - s.start_ns AS ns,
  -- greatest() skips NULL, so a missing frontier needs a CASE of its own.
  CASE WHEN background THEN 0 WHEN frontier IS NOT NULL THEN (greatest(0, "end" - greatest(start, frontier)) * rate)::BIGINT END AS own_ns,
  CASE WHEN background THEN 0 WHEN frontier IS NOT NULL THEN (greatest(0, start - frontier) * rate)::BIGINT END AS idle_before_ns,
  limit_of(background, compute_cores, s.cycles, fpu, sfpu, unpacker, packer, buffer_share, sync_share) AS limited_by,
  s.cores, s.compute_cores, s.whole, s."end" - s.start AS op_cycles, rate AS ns_per_cycle, clock_error_ns,
  s.start AS start_cycle, s."end" AS end_cycle, s.last_start - s.start AS start_skew, s."end" - s.first_end AS end_skew,
  s.cycles, fpu, sfpu, unpacker, packer, noc_read, noc_write, brisc, brisc_buffer, brisc_semaphore, ncrisc, ncrisc_buffer, ncrisc_semaphore,
  buffer_share, sync_share, resolution_cycles
FROM shares s LEFT JOIN programs p ON p.pid = s.pid AND p.program = s.program
LEFT JOIN scopes x ON x.pid = s.pid AND x.call = s.call;
COMMENT ON TABLE ops IS
'When did each op run on each chip, and what did its cores do?
Counters are sums over the cores. own_ns and idle_before_ns add up to the replay, even when ops overlap.
clock_error_ns bounds the error of start_ns and end_ns. It is NULL when the clock was not read after the op.
limited_by is a label from the default thresholds of limits(). The columns beside it have the numbers that it compares.
buffer_share and sync_share are the waits of the slower data movement kernel, NULL at level 1.
A core rounds each time down to a multiple of resolution_cycles or less, so a wait of 0 may be a shorter one.';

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
  FROM read_parquet('$RUN/replays/*.parquet') r JOIN chips h USING (pid, opening, chip)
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
'How long did each trace replay take on each chip?
after_last_op_ns is the time after the trace, which ns leaves out. period_ns ends when next_replay starts on this chip.
queued_ns precedes this replay. next_queued_ns can overlap this replay. Do not add it to ns.
wait_for_host_ns measures the gap to submission, which can include other work. It does not identify the cause.
inferred_size marks a trace size that was guessed, because no replay was read in full.';

-- The only replays in which an op without a row took no time. In any other one, its record may be lost.
-- Which replays were read in full? Every op has all its cores and a time of its own, so an op that is not there did not
-- run.
CREATE TABLE whole_replays AS
SELECT s.session, s.chip, s.replay, s.trace, s.ns, s.submit_ns FROM replays s JOIN ops o USING (session, chip, replay)
WHERE s.complete AND o.trace = s.trace GROUP BY ALL HAVING bool_and(o.whole AND o.own_ns IS NOT NULL);

CREATE VIEW traces AS
SELECT trace, chip, count(*) AS replays, count(ns) AS timed_replays, round(median(ns) / 1e6, 3) AS median_ms, round(avg(ns) / 1e6, 3) AS mean_ms,
  round(1.96 * stddev_samp(ns) / sqrt(count(ns)) / 1e6, 3) AS ci95_ms, round(quantile_cont(ns, 0.95) / 1e6, 3) AS p95_ms,
  round(median(period_ns) / 1e6, 3) AS period_ms, round(median(wait_for_host_ns) / 1e6, 3) AS wait_for_host_ms, count_if(complete) AS complete_replays,
  round(100 * sum(ns) / sum(sum(ns)) OVER (PARTITION BY chip), 1) AS chip_pct
FROM replays GROUP BY trace, chip ORDER BY chip_pct DESC, chip;
COMMENT ON VIEW traces IS
'How long does a replay of each trace take, and how long does the chip wait for the host?';

