-- ---------------------------------------------------------------------------------------------------------------
-- Where a replay's time goes
-- ---------------------------------------------------------------------------------------------------------------

-- The trace that a question means: the given one, or the one that the chip spent most time on.
CREATE MACRO busiest(on_chip, of_trace) AS coalesce(of_trace, (
  SELECT trace FROM replays WHERE chip = on_chip AND ops IS NOT NULL AND trace IS NOT NULL GROUP BY trace ORDER BY sum(ns) DESC LIMIT 1));

-- least_us estimates an op at its average math load and the best read rate observed in this replay.
CREATE MACRO trace_ops(on_chip := 0, of_trace := NULL) AS TABLE
WITH means AS (
  SELECT o.call, avg(o.start_ns - s.start_ns) / 1e3 AS at_us, min_by(o.label, o.start_ns) AS label, any_value(outputs) AS outputs, any_value(scope) AS scope, count(*) AS samples,
    avg(own_ns) / 1e3 AS us, avg(idle_before_ns) / 1e3 AS idle_before_us, var_samp(own_ns + idle_before_ns) / 1e6 / count(*) AS variance, mode(limited_by) AS limited_by,
    avg(o.cores) AS cores, avg(ns) / 1e3 AS run_us, sum(o.cycles) / sum(o.cores * op_cycles) AS even, sum(fpu) / sum(o.cycles) AS fpu_share,
    sum(sfpu) / sum(o.cycles) AS sfpu_share, sum(unpacker) / sum(o.cycles) AS unpacker_share, avg(buffer_share) AS buffer_share,
    avg(sync_share) AS sync_share, 32 * sum(noc_read) / sum(ns) AS read_gbps,
    32 * sum(noc_write) / sum(ns) AS write_gbps, 32 * avg(noc_read) AS read_bytes,
    avg(greatest(fpu, sfpu) / nullif(compute_cores, 0) * ns_per_cycle) / 1e3 AS math_us
  FROM ops o JOIN (SELECT session, chip, replay, start_ns FROM replays) s USING (session, chip, replay)
  WHERE chip = on_chip AND trace = busiest(on_chip, of_trace) AND whole AND own_ns IS NOT NULL GROUP BY o.call)
SELECT m.*, l.sent_bytes, max(read_gbps) FILTER (run_us > 5) OVER () AS best_read_gbps,
  least(us, greatest(coalesce(math_us, 0), coalesce(read_bytes / nullif(best_read_gbps, 0) / 1e3, 0))) AS least_us
FROM means m LEFT JOIN (SELECT a AS call, any_value(b) AS sent_bytes FROM events WHERE name = 'trace.launch' GROUP BY a) l USING (call)
ORDER BY at_us;
COMMENT ON MACRO TABLE trace_ops IS
'In what order do the ops of a replay run, and when does each start?
Averages over the samples that were read. An op starts at at_us, runs for run_us and moves the end of the replay by us.';

-- A capture between replay starts is setup, even when the next trace has the same number.
CREATE VIEW steady_replays AS
SELECT r.* FROM replays r JOIN chips c USING (session, chip)
ASOF LEFT JOIN (SELECT pid, start_ns FROM events WHERE name = 'trace.begin') b
  ON c.pid = b.pid AND r.start_ns < b.start_ns
WHERE b.start_ns IS NULL OR r.period_ns IS NULL OR b.start_ns >= r.start_ns + r.period_ns;

-- What a token waits for: the time from one replay to the next. Other ops, such as a prefill pass, may run before the next replay.
CREATE MACRO slow_replays(factor := 1.25) AS TABLE
WITH usual AS (SELECT session, chip, trace, median(period_ns) AS period, median(ns) AS ns FROM steady_replays WHERE trace IS NOT NULL GROUP BY ALL HAVING count(*) >= 8),
slow AS (
  SELECT s.*, u.period AS usual_period, u.ns AS usual_ns FROM steady_replays s JOIN usual u USING (session, chip, trace) WHERE s.period_ns > factor * u.period),
beside AS (
  SELECT session, chip, replay, count(*) AS n, sum(own_ns) AS ns FROM ops WHERE trace IS NULL GROUP BY ALL),
longest AS (
  SELECT session, chip, replay, arg_max(label, ns) AS op, max(ns) AS ns
  FROM (SELECT session, chip, replay, label, sum(own_ns) AS ns FROM ops WHERE trace IS NULL GROUP BY ALL) GROUP BY ALL)
SELECT s.session, s.chip, s.trace, s.replay, s.start_ns, round(s.period_ns / 1e6, 2) AS period_ms, round(s.usual_period / 1e6, 2) AS usual_period_ms, s.complete,
  round((s.ns - s.usual_ns) / 1e6, 2) AS replay_extra_ms, b.n AS other_ops, round(b.ns / 1e6, 2) AS other_ops_ms,
  if(s.complete, round((s.period_ns - s.ns - coalesce(b.ns, 0)) / 1e6, 2), NULL) AS idle_ms, l.op AS longest_op, round(l.ns / 1e6, 2) AS longest_op_ms
FROM slow s LEFT JOIN beside b USING (session, chip, replay) LEFT JOIN longest l USING (session, chip, replay) ORDER BY s.start_ns, s.chip;
COMMENT ON MACRO TABLE slow_replays IS
'Which replays had a late next replay, and why?
Late is more than factor (1.25) times the usual period of the trace. The columns tell apart a slow replay, other ops such
as a prefill, and an idle chip.';

CREATE MACRO group_name(per, label, outputs, scope, call) AS
  CASE per WHEN 'label' THEN label WHEN 'scope' THEN coalesce(scope, '') WHEN 'call' THEN call || ' ' || label
    WHEN 'op' THEN concat_ws(' ', label, outputs) ELSE error('per is op, label, scope or call') END;

CREATE MACRO costs(on_chip := 0, of_trace := NULL, per := 'op') AS TABLE
WITH grouped AS (
  SELECT *, group_name(per, label, outputs, scope, call) AS what
  FROM trace_ops(on_chip := on_chip, of_trace := of_trace))
SELECT what, count(*) AS ops, round(sum(us), 1) AS us, round(sum(idle_before_us), 1) AS idle_before_us,
  round(100 * sum(us + idle_before_us) / sum(sum(us + idle_before_us)) OVER (), 1) AS pct, -- An op that was read once has no variance, and sum() would skip it.
  if(count(variance) = count(*), round(1.96 * sqrt(sum(variance)), 1), NULL) AS ci95_us,
  round(avg(cores))::INTEGER AS cores, mode(limited_by) AS limited_by, round(sum(us * (1 - even)), 1) AS uneven_us,
  round(sum(us) - count(*) * min(us), 1) AS over_best_us, round(sum(us - least_us), 1) AS over_least_us,
  round(sum(fpu_share * us) / sum(us), 2) AS fpu_share, round(sum(sfpu_share * us) / sum(us), 2) AS sfpu_share, round(sum(unpacker_share * us) / sum(us), 2) AS unpacker_share,
  round(sum(buffer_share * us) / sum(us), 2) AS buffer_share, round(sum(sync_share * us) / sum(us), 2) AS sync_share,
  round(sum(read_gbps * run_us) / sum(run_us), 1) AS read_gbps, round(sum(write_gbps * run_us) / sum(run_us), 1) AS write_gbps, min(samples) AS samples
FROM grouped GROUP BY what ORDER BY us DESC;
COMMENT ON MACRO TABLE costs IS
'Which ops own the replay, and how much could a fix save?
Group with per := ''op'', ''label'', ''scope'' or ''call'', and `what` names the group. The savings overlap:
uneven_us spreads the work evenly over the cores, over_best_us makes every op as fast as its best sibling,
and over_least_us leaves only math and reads.
limited_by is the most common label. limits() has all of them with their numbers.';

-- An op counts by its share of the samples of its call, so the rows of a group add up to its us in costs().
CREATE MACRO limits(on_chip := 0, of_trace := NULL, per := 'op',
  math_min := 0.5, pack_min := 0.6, idle_max := 0.1, wait_min := 0.3, sync_min := 0.3, buffer_min := 0.5) AS TABLE
WITH judged AS (
  SELECT group_name(per, p.label, p.outputs, p.scope, p.call) AS what, o.own_ns / p.samples / 1e3 AS us,
    limit_of(o.limited_by = 'background', o.compute_cores, o.cycles, o.fpu, o.sfpu, o.unpacker, o.packer, o.buffer_share, o.sync_share,
      math_min := math_min, pack_min := pack_min, idle_max := idle_max, wait_min := wait_min, sync_min := sync_min, buffer_min := buffer_min) AS verdict,
    (o.fpu + o.sfpu) / o.cycles AS math_share, greatest(o.unpacker, o.packer) / o.cycles AS pack_share, o.buffer_share, o.sync_share
  FROM ops o SEMI JOIN replays s USING (session, chip, replay)
  JOIN trace_ops(on_chip := on_chip, of_trace := of_trace) p ON p.call = o.call
  WHERE o.chip = on_chip AND o.trace = busiest(on_chip, of_trace) AND o.whole AND o.own_ns IS NOT NULL)
SELECT what, verdict AS limited_by, count(*) AS samples, round(sum(us), 1) AS us,
  round(100 * sum(us) / nullif(sum(sum(us)) OVER (PARTITION BY what), 0), 1) AS label_pct,
  round(avg(math_share), 3) AS math_share, round(avg(pack_share), 3) AS pack_share, round(avg(buffer_share), 3) AS buffer_share, round(avg(sync_share), 3) AS sync_share
FROM judged GROUP BY what, verdict ORDER BY sum(sum(us)) OVER (PARTITION BY what) DESC, what, sum(us) DESC, verdict;
COMMENT ON MACRO TABLE limits IS
'What limits each op, and would another threshold say something else?
Each label of a row in costs() has its part of the time (label_pct) and the average shares that decided it.
Pass a threshold to change the labels of this query only, such as limits(per := ''label'', math_min := 0.4):
math_min (0.5): from this math_share on, the FPU or SFPU is the limit.
pack_min (0.6): from this pack_share on, the unpacker or packer is.
idle_max (0.1): below this pack_share, both count as idle.
wait_min (0.3): from this buffer_share on, compute is the slow stage.
sync_min (0.3): from this sync_share on, the op can be data: sync.
buffer_min (0.5): from this buffer_share on, an op that compute does not limit is data: buffer.
A share is NULL when nobody measured it. The label `data` says only that no engine was busy: level 1 does not record why.';

CREATE MACRO bounds(on_chip := 0, of_trace := NULL) AS TABLE
WITH s AS (SELECT * FROM replays WHERE trace = busiest(on_chip, of_trace)), o AS (FROM trace_ops(on_chip := on_chip, of_trace := of_trace))
SELECT round((SELECT avg(period_ns) FROM s WHERE chip = on_chip AND period_ns < 1.5 * (SELECT median(period_ns) FROM s)) / 1e3) AS period_us,
  round((SELECT median(wait_for_host_ns) FROM s WHERE chip = on_chip) / 1e3) AS wait_for_host_us, round((SELECT avg(ns) FROM s WHERE chip = on_chip) / 1e3) AS replay_us,
  round((SELECT avg(ns) FROM s WHERE chip <> on_chip) / 1e3) AS other_chip_us, round(sum(us)) AS ops_us, round(sum(idle_before_us)) AS idle_us, count(*) AS ops,
  round(sum(math_us)) AS math_us, round(sum(read_bytes) / 1e6) AS read_mb, round(any_value(best_read_gbps), 1) AS best_read_gbps,
  round(sum(least_us)) AS least_us
FROM o;
COMMENT ON MACRO TABLE bounds IS
'Can a replay reach a target?
least_us is the replay with no gaps and with every op at its math or at the best read rate.';

CREATE MACRO op_cores(of_call, on_chip := 0) AS TABLE
WITH c AS (SELECT *, start_cycle - min(start_cycle) OVER (PARTITION BY pid, opening, replay, segment) AS late FROM cores WHERE call = of_call AND chip = on_chip)
SELECT x, y, count(*) AS samples, round(avg(late)) AS start, round(avg(cycles)) AS cycles, round(avg(late + cycles)) AS "end",
  round(avg(fpu)) AS fpu, round(avg(sfpu)) AS sfpu, round(avg(unpacker)) AS unpacker, round(avg(packer)) AS packer, 32 * round(avg(noc_read)) AS read_bytes,
  32 * round(avg(noc_write)) AS write_bytes, round(avg(brisc)) AS brisc, round(avg(brisc_buffer)) AS brisc_buffer, round(avg(brisc_semaphore)) AS brisc_semaphore,
  round(avg(ncrisc)) AS ncrisc, round(avg(ncrisc_buffer)) AS ncrisc_buffer, round(avg(ncrisc_semaphore)) AS ncrisc_semaphore
FROM c GROUP BY x, y ORDER BY "end" DESC;
COMMENT ON MACRO TABLE op_cores IS
'What did each core do for one call of an op?
In cycles, last core to finish first.';

CREATE MACRO marks(on_chip := 0, of_trace := NULL, per := 'label') AS TABLE
WITH each AS (
  SELECT o.call, CASE per WHEN 'label' THEN o.label WHEN 'scope' THEN concat_ws(' ', o.label, o.scope) WHEN 'call' THEN o.call || ' ' || o.label ELSE error('per is label, scope or call') END AS what,
    unnest(range(10)) AS mark, unnest(c.marks) * o.ns_per_cycle / 1e3 AS us, o.replay
  FROM cores c JOIN chips h USING (pid, opening, chip) JOIN ops o USING (session, chip, segment, replay, call)
  WHERE o.chip = on_chip AND o.trace = busiest(on_chip, of_trace)),
spread AS (SELECT what, call, replay, mark, count(*) AS cores, min(us) AS least, avg(us) AS mean, max(us) AS most FROM each WHERE us > 0 GROUP BY ALL)
SELECT what, mark, round(avg(cores), 1) AS cores, round(avg(least), 2) AS min_us, round(avg(mean), 2) AS mean_us, round(avg(most), 2) AS max_us,
  round(stddev_samp(mean), 2) AS spread_us, count(*) AS samples
FROM spread GROUP BY what, mark ORDER BY what, mark;
COMMENT ON MACRO TABLE marks IS
'How long did the marked parts of a kernel take?
FLIGHT_SPAN and FLIGHT_POINT set the marks at level 2. Has the least, mean and most of the cores, averaged over ops.';
