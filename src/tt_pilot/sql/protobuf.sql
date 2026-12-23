-- ---------------------------------------------------------------------------------------------------------------
-- The trace format of Perfetto. Its JSON format would add numbers of processes and threads to every name.
-- https://perfetto.dev/docs/reference/synthetic-track-event
-- ---------------------------------------------------------------------------------------------------------------

-- These build a message as text of hex digits, because DuckDB can join and measure text. A lambda takes its argument once,
-- where a macro would copy the whole expression at each use.
CREATE MACRO varint(v) AS list_transform([v], lambda n: CASE
  WHEN n < 1 << 7 THEN format('{:02x}', n)
  WHEN n < 1 << 14 THEN format('{:02x}{:02x}', n & 127 | 128, n >> 7)
  WHEN n < 1 << 21 THEN format('{:02x}{:02x}{:02x}', n & 127 | 128, (n >> 7) & 127 | 128, n >> 14)
  WHEN n < 1 << 28 THEN format('{:02x}{:02x}{:02x}{:02x}', n & 127 | 128, (n >> 7) & 127 | 128, (n >> 14) & 127 | 128, n >> 21)
  WHEN n < 1::BIGINT << 35 THEN format('{:02x}{:02x}{:02x}{:02x}{:02x}', n & 127 | 128, (n >> 7) & 127 | 128, (n >> 14) & 127 | 128, (n >> 21) & 127 | 128, n >> 28)
  WHEN n < 1::BIGINT << 42 THEN format('{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}', n & 127 | 128, (n >> 7) & 127 | 128, (n >> 14) & 127 | 128, (n >> 21) & 127 | 128, (n >> 28) & 127 | 128, n >> 35)
  WHEN n < 1::BIGINT << 49 THEN format('{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}', n & 127 | 128, (n >> 7) & 127 | 128, (n >> 14) & 127 | 128, (n >> 21) & 127 | 128, (n >> 28) & 127 | 128, (n >> 35) & 127 | 128, n >> 42)
  WHEN n IS NOT NULL THEN error('a number of a trace is above 2^49') END)[1];

CREATE MACRO number_field(field, v) AS varint(field * 8) || varint(v);
CREATE MACRO message_field(field, hexes) AS list_transform([hexes], lambda x: varint(field * 8 + 2) || varint(length(x) // 2) || x)[1];
CREATE MACRO text_field(field, v) AS message_field(field, hex(encode(v)));

-- Eight bytes, the least one first.
CREATE MACRO fixed_field(field, v) AS varint(field * 8 + 1) || list_transform([v], lambda b:
  format('{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}', b & 255, (b >> 8) & 255, (b >> 16) & 255, (b >> 24) & 255, (b >> 32) & 255, (b >> 40) & 255, (b >> 48) & 255, (b >> 56) & 255))[1];
-- The bits of a number from 0: its exponent, and what it has beyond that power of two.
CREATE MACRO double_field(field, v) AS fixed_field(field, list_transform([v], lambda x:
  if(x <= 0, 0, (floor(log2(x))::BIGINT + 1023) * (1::BIGINT << 52) + ((x / pow(2, floor(log2(x))) - 1) * pow(2, 52))::BIGINT))[1]);

CREATE MACRO track_packet(id, name, args) AS unhex(message_field(1, number_field(10, 1) || message_field(60, number_field(1, id) || text_field(2, name) || number_field(11, 3) || number_field(12, (args->>'rank')::BIGINT)
  || coalesce(number_field(5, (args->>'parent')::BIGINT), '') || coalesce(text_field(14, args->>'help'), '') || coalesce(message_field(8, text_field(6, args->>'unit')), ''))));
CREATE MACRO event_packet(at_ns, id, event) AS unhex(message_field(1, number_field(8, at_ns) || number_field(10, 1) || message_field(11, number_field(11, id) || event)));

-- This takes the name of a table and not the part, because DuckDB would read the rows of perfetto() with one processor.
CREATE MACRO packets(rows_of) AS TABLE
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
COMMENT ON MACRO TABLE packets IS
'What does Perfetto read?
The rows of perfetto(), which you save in a table first, in the format of Perfetto. The packets make a trace file when they follow each other.';
