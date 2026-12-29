-- What Perfetto draws for one flight, and the bytes of the trace. perfetto.py runs this file on the tables of a flight and puts
-- the tables of the workload where SLICES and VALUES stand behind a dollar sign.

-- Where Perfetto shows a thread. The main thread has the number of its process, and the others count from 1.
CREATE TEMP VIEW threads AS
SELECT pid, thread, p.name AS owner, if(thread = pid, 'main thread', 'thread ' || row_number() OVER (PARTITION BY pid, thread = pid ORDER BY first_ns, thread)) AS track
FROM (SELECT pid, thread, min(start_ns) AS first_ns FROM (SELECT pid, thread, start_ns FROM events WHERE name <> 'process' UNION ALL SELECT pid, thread, start_ns FROM calls) GROUP BY ALL) JOIN processes p USING (pid);

-- One row per slice. Slices of a track nest, because a viewer stacks what overlaps. More digits of the shares would make a
-- long trace 70% larger, and `ops` has them.
CREATE TEMP VIEW timeline AS
WITH islands AS ( -- ops that follow each other in one scope, such as a layer of the model
  SELECT *, row_number() OVER (PARTITION BY session, chip ORDER BY start_ns, call) - row_number() OVER (PARTITION BY session, chip, replay, scope ORDER BY start_ns, call) AS island
  FROM ops WHERE NOT background),
scoped AS (
  SELECT chip, scope, replay, min(start_ns) AS start_ns, max(end_ns) AS end_ns, count(*) AS ops, sum(own_ns) AS own_ns, sum(idle_before_ns) AS idle_before_ns
  FROM islands WHERE scope IS NOT NULL GROUP BY session, chip, replay, scope, island),
-- The host can send other ops after a replay, so the wait starts at the end of the last op of any kind.
last_op AS (SELECT session, chip, replay, max(end_ns) AS last_ns FROM ops WHERE NOT background GROUP BY ALL),
late AS (
  SELECT chip, CASE WHEN s.end_ns IS NOT NULL THEN greatest(s.end_ns, last_ns) END AS start_ns,
    CASE WHEN wait_for_host_ns > 0 AND period_ns IS NOT NULL THEN least(next_submit_ns, s.start_ns + period_ns) END AS end_ns
  FROM replays s LEFT JOIN last_op USING (session, chip, replay))
SELECT 'chip ' || chip AS owner, 'replays' AS track, 'trace ' || coalesce(trace::VARCHAR, '?') AS name, start_ns, end_ns,
  struct_pack(replay, trace, complete, period_us := period_ns / 1e3, queued_us := queued_ns / 1e3, wait_for_host_us := wait_for_host_ns / 1e3, clock_error_us := clock_error_ns / 1e3)::JSON AS detail
FROM replays
UNION ALL SELECT 'chip ' || chip, 'replays', 'wait for host', start_ns, end_ns, NULL FROM late WHERE end_ns > start_ns
UNION ALL SELECT 'chip ' || chip, if(background, 'background ops', 'ops'), o.label, start_ns, end_ns,
  struct_pack(call, replay, scope, p.inputs, o.outputs, kernels := p.stems, p.fidelity, o.cores, own_us := own_ns / 1e3, idle_before_us := idle_before_ns / 1e3,
    fpu_share := round(fpu / cycles, 4), sfpu_share := round(sfpu / cycles, 4), unpacker_share := round(unpacker / cycles, 4),
    packer_share := round(packer / cycles, 4), buffer_share := round(buffer_share, 4), sync_share := round(sync_share, 4),
    noc_read_bytes := 32 * noc_read, noc_write_bytes := 32 * noc_write, clock_mhz := round(1e3 / ns_per_cycle), whole, clock_error_us := clock_error_ns / 1e3)::JSON
  FROM ops o LEFT JOIN programs p USING (pid, program)
UNION ALL SELECT 'chip ' || chip, 'ops', scope, start_ns, end_ns, struct_pack(replay, ops, own_us := own_ns / 1e3, idle_before_us := idle_before_ns / 1e3)::JSON FROM scoped
UNION ALL SELECT 'chip ' || chip, 'missing records', reason, start_ns, least(end_ns, lead(start_ns) OVER (PARTITION BY chip ORDER BY start_ns)), NULL FROM unread
UNION ALL SELECT owner, track, if(name = 'scope', text, name), start_ns, end_ns, struct_pack(a, b, c, d, text, pid, thread)::JSON
  FROM events JOIN threads USING (pid, thread) WHERE name <> 'process'
UNION ALL SELECT owner, track, coalesce(p.label, 'unknown'), start_ns, end_ns,
  struct_pack(call, trace, cache_hit, p.inputs, p.outputs, p.kernels, p.attributes, pid, thread)::JSON
  FROM calls c JOIN threads USING (pid, thread) LEFT JOIN programs p USING (pid, program)
$SLICES;

-- An arrow leaves and arrives inside a slice. The clocks of a chip and the host may disagree by clock_error_ns, so work that
-- seems to start before it was sent arrives at the moment of sending.
CREATE TEMP VIEW arrows AS
SELECT 'submit' AS kind, t.owner, t.track, e.start_ns, 'chip ' || s.chip AS to_owner, 'replays' AS to_track,
  greatest(s.start_ns, e.start_ns) AS end_ns
FROM replays s JOIN (SELECT DISTINCT session, pid FROM chips) h USING (session) JOIN events e ON e.pid = h.pid AND e.name = 'trace.submit' AND e.a = s.replay AND e.start_ns = s.submit_ns JOIN threads t ON t.pid = e.pid AND t.thread = e.thread
UNION ALL
SELECT 'send', t.owner, t.track, c.start_ns, 'chip ' || o.chip, if(o.background, 'background ops', 'ops'), greatest(o.start_ns, c.start_ns)
FROM calls c JOIN ops o USING (pid, call) JOIN threads t ON t.pid = c.pid AND t.thread = c.thread WHERE c.trace IS NULL;

-- One core runs one op at a time, so the cores of a track never overlap. Both ends use the lines of `clock`, which meet.
-- from_replay and to_replay are the replays of the part. DuckDB skips the files of all others only when it knows these numbers before it
-- reads, and a join tells it too late: 54 ms of a recording with 26 million records took 18 s and now take 0.1 s.
CREATE TEMP MACRO core_times(from_ns, to_ns, from_replay, to_replay) AS TABLE
WITH near AS (SELECT session, pid, chip, segment, replay, call, label FROM ops WHERE end_ns >= from_ns AND start_ns <= to_ns),
placed AS (
  SELECT n.session, n.label, c.*, c.start_cycle + c.cycles AS stop FROM cores c JOIN chips h USING (pid, opening, chip)
  JOIN near n ON n.session = h.session AND n.pid = c.pid AND n.chip = c.chip AND n.segment = c.segment AND n.replay IS NOT DISTINCT FROM c.replay AND n.call = c.call
  WHERE c.replay BETWEEN from_replay AND to_replay OR c.replay IS NULL)
SELECT p.chip, p.x, p.y, p.call, p.replay, p.label, flight_0.host_time(p.start_cycle, k) AS start_ns, flight_0.host_time(p.stop, l) AS end_ns,
  p.session, p.segment, p.compute, p.cycles, p.fpu, p.sfpu, p.unpacker, p.packer, p.noc_read, p.noc_write, p.brisc, p.brisc_buffer, p.brisc_semaphore, p.ncrisc, p.ncrisc_buffer, p.ncrisc_semaphore, p.marks
FROM placed p ASOF JOIN clock k ON k.session = p.session AND k.chip = p.chip AND k.cycle <= p.start_cycle
ASOF JOIN clock l ON l.session = p.session AND l.chip = p.chip AND l.cycle <= p.stop;
-- An op adds its share of the chip when it starts and takes it away when it ends, so ops that overlap add up.
-- How much of each chip did the ops use at each moment? Each op counts with its mean from its start to its end. 100%
-- means all Tensix cores of the chip for the whole time. The NoC rates count what the kernels of the ops read and
-- wrote.
CREATE TEMP VIEW op_use AS
WITH size AS (SELECT session, chip, count(*) AS cores FROM (SELECT DISTINCT session, chip, x, y FROM (SELECT DISTINCT pid, opening, chip, x, y FROM cores) JOIN chips USING (pid, opening, chip)) GROUP BY ALL)
SELECT chip, start_ns, end_ns, unnest(['Tensix cores in use', 'FPU use', 'SFPU use', 'NoC read', 'NoC write']) AS counter, unnest(['%', '%', '%', 'GB/s', 'GB/s']) AS unit,
  unnest([100 * o.cycles / op_cycles / s.cores, 100 * fpu / op_cycles / s.cores, 100 * sfpu / op_cycles / s.cores, 32 * noc_read / ns, 32 * noc_write / ns]) AS value
FROM ops o JOIN size s USING (session, chip) WHERE ns > 0;

-- An op adds and takes away the same, so only those that reach into the part matter.
CREATE TEMP MACRO chip_use(from_ns, to_ns) AS TABLE
WITH changes AS (
  SELECT chip, counter, unit, unnest([start_ns, end_ns]) AS at_ns, unnest([value, -value]) AS value FROM op_use WHERE value > 0 AND end_ns >= from_ns AND start_ns <= to_ns)
SELECT chip, counter, unit, at_ns AS start_ns, greatest(0, round(sum(sum(value)) OVER (PARTITION BY chip, counter ORDER BY at_ns), 3)) AS value
FROM changes GROUP BY chip, counter, unit, at_ns;

-- The same as the mean of each millisecond, for a long recording. A browser needs most of its time for millions of values.
CREATE TEMP VIEW chip_use_ms AS
WITH pieces AS (
  SELECT *, unnest(range(start_ns // 1000000, end_ns // 1000000 + 1)) AS ms FROM op_use WHERE value > 0),
means AS (
  SELECT chip, counter, unit, ms, sum(value * (least(end_ns, (ms + 1) * 1000000) - greatest(start_ns, ms * 1000000))) / 1e6 AS value FROM pieces GROUP BY ALL)
SELECT chip, counter || ', mean of 1 ms' AS counter, unit, ms * 1000000 AS start_ns, round(value, 3) AS value FROM means
UNION ALL (SELECT chip, counter || ', mean of 1 ms', unit, (ms + 1) * 1000000, 0 FROM means QUALIFY lead(ms) OVER (PARTITION BY chip, counter ORDER BY ms) IS DISTINCT FROM ms + 1);

-- One row per track, slice, value or end of an arrow, with times that count from the start of the flight. track is the number
-- of the track, and both ends of an arrow have its number. Perfetto draws a counter until its next value, so look at the
-- track of missing records before you trust a flat line. Without the cores, a replay and an engine step have a link to their
-- own part, which has them. link is the page of the timeline, and a saved file has none.
CREATE TEMP MACRO perfetto(from_ns, to_ns, with_cores, from_replay, to_replay, link := '') AS TABLE
WITH shown AS (
  -- A slice that crosses the ends of the part is cut there. Its details still describe all of it.
  SELECT owner, track, replace(name, 'generic:', '') AS name, greatest(start_ns, from_ns) AS start_ns,
    least(coalesce(end_ns, if(track LIKE 'missing%', to_ns, start_ns)), to_ns) AS end_ns, detail FROM timeline
  WHERE coalesce(end_ns, if(track LIKE 'missing%', to_ns, start_ns)) >= from_ns AND start_ns <= to_ns
  UNION ALL SELECT DISTINCT 'chip ' || chip, 'Tensix cores', 'left out by tt-pilot, ' || if(link = '', 'open a shorter part to see them', 'click a replay and then its open_this_part'), from_ns, to_ns, NULL::JSON FROM ops WHERE NOT with_cores),
used AS (
  SELECT * REPLACE (greatest(start_ns, from_ns) AS start_ns, least(end_ns, to_ns) AS end_ns), 'chip ' || chip || ' Tensix cores' AS owner, 'core ' || x || ',' || y AS track,
    struct_pack(call, replay, cycles, fpu, sfpu, unpacker, packer, noc_read_bytes := 32 * noc_read, noc_write_bytes := 32 * noc_write) AS activity,
    -- The core that finished last decided when the op ended.
    row_number() OVER (PARTITION BY session, chip, segment, replay, call ORDER BY end_ns DESC, x, y) = 1 AS last
  -- An op can reach into the part while some of its cores ran only outside it.
  FROM core_times(from_ns, to_ns, from_replay, to_replay) WHERE with_cores AND end_ns >= from_ns AND start_ns <= to_ns),
values AS (
  SELECT coalesce(nullif(regexp_extract(counter, '^(chip \d+|process.*) (.+)$', 1), ''), 'host') AS owner, coalesce(nullif(regexp_extract(counter, '^(chip \d+|process.*) (.+)$', 2), ''), counter) AS name,
    greatest(start_ns, from_ns) AS start_ns, coalesce(unit, '') AS unit, value FROM counters WHERE value IS NOT NULL AND end_ns >= from_ns AND start_ns <= to_ns
  UNION ALL SELECT 'chip ' || chip, counter, greatest(start_ns, from_ns), unit, value FROM (
    FROM (SELECT * FROM chip_use(from_ns, to_ns) WHERE with_cores UNION ALL SELECT * FROM chip_use_ms WHERE NOT with_cores) WHERE start_ns <= to_ns QUALIFY coalesce(lead(start_ns) OVER (PARTITION BY chip, counter ORDER BY start_ns), to_ns) >= from_ns)
  UNION ALL SELECT owner, name, start_ns, '', value FROM ($VALUES) WHERE start_ns BETWEEN from_ns AND to_ns),
found AS (
  SELECT owner, track, NULL AS unit FROM shown UNION SELECT DISTINCT owner, track, NULL FROM used UNION SELECT DISTINCT owner, name, unit FROM values),
-- The tables of the workload come first, because it knows best what the work was.
groups AS (
  SELECT owner, row_number() OVER (ORDER BY list_position(['flight', '', 'process', 'chip', 'host'], CASE WHEN owner IN ('flight', 'host') THEN owner WHEN owner IN (SELECT name FROM processes) THEN 'process' WHEN regexp_matches(owner, '^chip \d') THEN 'chip' ELSE '' END),
    owner LIKE '%cores', try_cast(regexp_extract(owner, '\d+') AS BIGINT), owner) AS id
  FROM (SELECT 'flight' AS owner UNION SELECT owner FROM found)),
tracks AS (
  SELECT id AS parent, owner, track, unit, 1000 + row_number() OVER (ORDER BY id, unit IS NOT NULL AND owner NOT LIKE '%cores', track = 'replays' DESC, track = 'ops' DESC, track = 'background ops' DESC,
    try_cast(regexp_extract(track, '\d+') AS BIGINT), try_cast(regexp_extract(track, ',(\d+)$', 1) AS BIGINT), track) AS id
  FROM found JOIN groups USING (owner)),
linked AS (
  SELECT kind, owner, track, start_ns, to_owner, to_track, end_ns FROM arrows
  UNION ALL SELECT 'last core', 'chip ' || o.chip, if(o.background, 'background ops', 'ops'), o.start_ns, c.owner, c.track, greatest(c.start_ns, o.start_ns)
  FROM used c JOIN ops o ON o.session = c.session AND o.chip = c.chip AND o.segment = c.segment AND o.replay IS NOT DISTINCT FROM c.replay AND o.call = c.call WHERE c.last),
joined AS (
  SELECT a.*, row_number() OVER () AS arrow, f.id, t.id AS to_id
  FROM linked a JOIN tracks f USING (owner, track) JOIN tracks t ON t.owner = a.to_owner AND t.track = a.to_track WHERE a.start_ns >= from_ns AND a.end_ns <= to_ns),
drawn AS (
  -- Perfetto orders only what is inside another track, so the flight holds all groups.
  SELECT 'track' AS kind, id AS track, owner AS name, NULL::BIGINT AS at_ns, NULL::BIGINT AS dur_ns, NULL::DOUBLE AS value, NULL::BIGINT AS arrow, {parent: if(owner = 'flight', NULL, 1), rank: id}::JSON AS args FROM groups
  UNION ALL SELECT 'track', id, track, NULL, NULL, NULL, NULL, {parent: parent, rank: id, unit: unit}::JSON FROM tracks
  -- The slice of the flight begins with the flight in every part, so that a time has the same place on the ruler. It ends
  -- at the cut, or Perfetto extends the last value of a counter past the data.
  UNION ALL SELECT 'slice', id, if(length(label) > 64, left(label, 61) || '...', label), started, to_ns - started, NULL, NULL, {command: line, note: note}::JSON
    FROM (SELECT started_ns AS started, note, command AS line, coalesce(nullif(trim(note), ''), title) AS label FROM flights) JOIN groups ON owner = 'flight'
  UNION ALL SELECT 'slice', id, name, start_ns, end_ns - start_ns, NULL, NULL,
    if(link <> '' AND NOT with_cores AND track IN ('replays', 'engine_steps'), json_merge_patch(coalesce(detail, '{}'), json_object('open_this_part',
      format('{}?from={:.4f}&to={:.4f}', link, greatest(0, (start_ns - started_ns) / 1e9 - 0.005), (end_ns - started_ns) / 1e9 + 0.005))), detail)
    FROM shown JOIN tracks USING (owner, track), (SELECT started_ns FROM flights)
  UNION ALL SELECT 'slice', id, replace(label, 'generic:', ''), start_ns, end_ns - start_ns, NULL, NULL,
    -- Without waits, millions of empty fields would double the size.
    if(brisc IS NULL, activity::JSON, struct_concat(activity, struct_pack(brisc, brisc_buffer, brisc_semaphore, ncrisc, ncrisc_buffer,
      ncrisc_semaphore, marks := if(list_max(marks) > 0, marks, NULL)))::JSON) FROM used JOIN tracks USING (owner, track)
  UNION ALL SELECT 'value', id, name, start_ns, NULL, value, NULL, NULL FROM values v JOIN tracks t ON t.owner = v.owner AND t.track = v.name AND t.unit = v.unit
  UNION ALL SELECT 'arrow', id, kind, start_ns, NULL, NULL, arrow, NULL FROM joined
  UNION ALL SELECT 'arrow', to_id, kind, end_ns, NULL, NULL, arrow, NULL FROM joined)
SELECT d.kind, track, name, at_ns - started_ns AS at_ns, dur_ns, value, arrow, args FROM drawn d, (SELECT started_ns FROM flights);

-- The trace format of Perfetto. Its JSON format would add numbers of processes and threads to every name.
-- https://perfetto.dev/docs/reference/synthetic-track-event

-- These build a message as text of hex digits, because DuckDB can join and measure text. A lambda takes its argument once,
-- where a macro would copy the whole expression at each use.
CREATE TEMP MACRO byte_hex(v) AS lpad(hex(v), 2, '0');

-- Take seven bits at a time, low bits first. Bit 7 says another byte follows.
CREATE TEMP MACRO varint(v) AS list_transform([v], lambda n: CASE
  WHEN n >= 1::BIGINT << 49 THEN error('a number of a trace is above 2^49')
  WHEN n < 128 THEN byte_hex(n)
  ELSE array_to_string(list_transform(range(0, len(bin(n)), 7), lambda shift:
    byte_hex((n >> shift) & 127 | if((n >> shift) >= 128, 128, 0))), '') END)[1];

CREATE TEMP MACRO number_field(field, v) AS varint(field * 8) || varint(v);
CREATE TEMP MACRO message_field(field, hexes) AS list_transform([hexes], lambda x: varint(field * 8 + 2) || varint(length(x) // 2) || x)[1];
CREATE TEMP MACRO text_field(field, v) AS message_field(field, hex(encode(v)));

-- Eight bytes, the least one first.
CREATE TEMP MACRO fixed_field(field, v) AS varint(field * 8 + 1) || list_transform([v], lambda b:
  array_to_string(list_transform(range(0, 64, 8), lambda shift: byte_hex((b >> shift) & 255)), ''))[1];
-- The bits of a number from 0: its exponent, and what it has beyond that power of two.
CREATE TEMP MACRO double_field(field, v) AS fixed_field(field, list_transform([v], lambda x:
  if(x <= 0, 0, (floor(log2(x))::BIGINT + 1023) * (1::BIGINT << 52) + ((x / pow(2, floor(log2(x))) - 1) * pow(2, 52))::BIGINT))[1]);

CREATE TEMP MACRO track_packet(id, name, args) AS unhex(message_field(1, number_field(10, 1) || message_field(60, number_field(1, id) || text_field(2, name) || number_field(11, 3) || number_field(12, (args->>'rank')::BIGINT)
  || coalesce(number_field(5, (args->>'parent')::BIGINT), '') || coalesce(message_field(8, text_field(6, args->>'unit')), ''))));
CREATE TEMP MACRO event_packet(at_ns, id, event) AS unhex(message_field(1, number_field(8, at_ns) || number_field(10, 1) || message_field(11, number_field(11, id) || event)));

-- This takes the name of a table and not the part, because DuckDB would read the rows of perfetto() with one processor.
-- What does Perfetto read? The rows of perfetto(), which you save in a table first, in the format of Perfetto. The
-- packets make a trace file when they follow each other.
CREATE TEMP MACRO packets(rows_of) AS TABLE
WITH shown AS (FROM query_table(rows_of)),
-- An arrow connects two slices. Each end belongs to the last slice that began at its time or before, and to the shortest
-- one of those that began together.
slices AS (SELECT track, at_ns, dur_ns, (at_ns::HUGEINT << 48) - dur_ns AS place FROM shown WHERE kind = 'slice'),
arrows AS (
  SELECT s.track, s.at_ns, s.dur_ns, string_agg(fixed_field(47, a.arrow), '') AS ids
  FROM (FROM shown WHERE kind = 'arrow') a ASOF JOIN slices s ON s.track = a.track AND s.place <= (a.at_ns::HUGEINT << 48) GROUP BY ALL),
parts AS (SELECT *, unnest(if(kind = 'slice', ['begin', 'end'], [kind])) AS part FROM shown LEFT JOIN arrows USING (track, at_ns, dur_ns) WHERE kind <> 'arrow')
SELECT CASE part
    WHEN 'track' THEN track_packet(track, name, args)
    WHEN 'begin' THEN event_packet(at_ns, track, number_field(9, 1) || text_field(23, name) || coalesce(ids, '') || coalesce(message_field(4, text_field(10, 'args') || text_field(9, args::VARCHAR)), ''))
    WHEN 'end' THEN event_packet(at_ns + dur_ns, track, number_field(9, 2))
    ELSE event_packet(at_ns, track, number_field(9, 4) || double_field(44, value)) END AS packet
FROM parts
-- At one moment, slices end from the inner to the outer one and others begin from the outer to the inner one. A slice
-- without a length ends after it began.
ORDER BY if(part = 'track', -1, if(part = 'end', at_ns + dur_ns, at_ns)), if(part = 'end', if(dur_ns > 0, 0, 2), 1), if(part = 'end', dur_ns, -dur_ns), track;
