"""Say which programs make a step slower or faster, between two recordings or the runs of a comparison."""

import itertools
import statistics
from collections.abc import Collection, Mapping
from typing import Any

import duckdb

from tt_pilot import PHASE

FEWEST_BASES = 2  # runs of the base, so that the table shows how much they differ

type Side = list[dict[str, float | None]]
"""The time of each row in every recording. None is a row whose time is not known, because no record of some op arrived."""

NAMES = {
    "op": "concat_ws(' ', p.label, p.outputs)",
    "label": "p.label",
    "scope": "coalesce(x.scope, '')",
}


def _measure(runs: list[duckdb.DuckDBPyConnection], chip: int, by: str) -> Side:
    side: Side = []
    for recording in runs:
        rows = recording.execute(f"""
SELECT 'step', avg(ns) / 1e3 FROM steps WHERE chip = {chip} AND trace = busiest({chip}, NULL)
UNION ALL SELECT what, us + gap_us FROM costs(on_chip := {chip}, per := '{by}')""").fetchall()
        found: dict[str, float | None] = dict(rows)
        if found["step"] is None:
            raise LookupError("no timed steps on this chip")
        # A recording may have lost an op that ran. One complete step shows all that did.
        for (name,) in recording.execute(f"""
SELECT DISTINCT {NAMES[by]} FROM calls c JOIN programs p USING (pid, number) LEFT JOIN scopes x USING (pid, program)
WHERE c.trace = busiest({chip}, NULL) AND c.program NOT IN (SELECT program FROM step_ops(on_chip := {chip}))
  AND NOT EXISTS (FROM steps WHERE chip = {chip} AND trace = busiest({chip}, NULL) AND complete)""").fetchall():
            found[name] = None
        side.append(found)
    return side


def compare(
    base: list[duckdb.DuckDBPyConnection],
    new: list[duckdb.DuckDBPyConnection],
    *,
    chip: int = 0,
    by: str = "op",
) -> list[dict[str, Any]]:
    """Return the step and then its parts, the largest difference first. What the recordings cannot tell is None.

    No two runs of a server take the same steps, so this is no verdict. With several recordings on a side, `spread_us`
    is how far apart those of one side are.
    """
    old, now = (_measure(side, chip, by) for side in (base, new))
    rows: list[dict[str, Any]] = []
    for name in dict.fromkeys(name for found in (*old, *now) for name in found):
        # An op that did not run took no time.
        times = [
            [us for found in side if (us := found.get(name, 0.0)) is not None]
            for side in (old, now)
        ]
        before, after = (statistics.fmean(side) if side else None for side in times)
        change = None if before is None or after is None else after - before
        spreads = [max(side) - min(side) for side in times if len(side) > 1]
        rows.append(
            {
                "base_us": _rounded(before),
                "new_us": _rounded(after),
                "change_us": _rounded(change),
                "change_pct": _rounded(
                    100 * change / before if before and change is not None else None
                ),
                "spread_us": _rounded(max(spreads, default=None)),
                "name": name,
            }
        )
    return sorted(rows, key=lambda row: (row["name"] != "step", -abs(row["change_us"] or 0)))


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


# -- the commands of a warm worker -------------------------------------------------------------

# The host's events always arrive, so they say which replay is which, whatever the recorder read of it. Traces are
# captured again in every command, so each gets a number in the order of its first replay in the phase.
SENT = f"""
CREATE TEMP TABLE sent AS
WITH command AS (
  SELECT pid, start_ns, end_ns, text->>'variant' AS variant, (text->>'round')::INTEGER AS round
  FROM events WHERE name = 'tt-pilot.command' AND start_ns >= $since AND (text->>'comparison') = '$since' AND (text->>'code')::INTEGER = 0),
submitted AS (
  SELECT c.variant, c.round, e.pid, e.thread, e.start_ns FROM events e
  JOIN command c ON e.pid = c.pid AND e.start_ns >= c.start_ns AND e.start_ns < c.end_ns WHERE e.name = 'trace.submit'),
named AS (
  SELECT s.*, r.a AS trace, if(s.start_ns < p.end_ns, p.text, '') AS phase FROM submitted s
  ASOF JOIN (FROM events WHERE name = 'trace.replay') r ON r.pid = s.pid AND r.thread = s.thread AND r.start_ns <= s.start_ns
  ASOF LEFT JOIN (FROM events WHERE name = '{PHASE}') p ON p.pid = s.pid AND p.start_ns <= s.start_ns),
placed AS (
  SELECT * REPLACE (coalesce(phase, '') AS phase), row_number() OVER (PARTITION BY variant, round, coalesce(phase, '') ORDER BY start_ns) AS position
  FROM named),
first AS (SELECT *, min(position) OVER (PARTITION BY variant, round, phase, trace) AS first FROM placed)
SELECT variant, round, phase, pid, start_ns AS submit_ns, position,
  dense_rank() OVER (PARTITION BY variant, round, phase ORDER BY first) AS k FROM first"""

ORDER = "SELECT variant, round, phase, list(k ORDER BY position) FROM sent GROUP BY ALL ORDER BY min(submit_ns)"

TIMES = """
WITH read AS (
  SELECT s.* EXCLUDE (pid, submit_ns), r.* FROM sent s JOIN chips h ON h.pid = s.pid
  JOIN whole_replays r ON r.session = h.session AND r.chip = h.chip AND r.submit_ns = s.submit_ns)
SELECT r.variant, r.round, r.phase, r.k, r.chip, r.position, o.label, sum(o.own_ns + o.gap_ns) / 1e3
FROM read r JOIN ops o USING (session, chip, replay) WHERE o.trace = r.trace GROUP BY ALL
UNION ALL SELECT variant, round, phase, k, chip, position, 'step', ns / 1e3 FROM read"""

# Cycles of every op over its time, so this is the clock while the compared programs ran.
CLOCKS = """
SELECT s.variant, s.round, s.phase, s.k, r.chip, 1e3 * sum(o.op_cycles) / sum(o.op_cycles * o.ns_per_cycle)
FROM sent s JOIN chips h ON h.pid = s.pid JOIN whole_replays r ON r.session = h.session AND r.chip = h.chip AND r.submit_ns = s.submit_ns
JOIN ops o ON o.session = r.session AND o.chip = r.chip AND o.replay = r.replay GROUP BY ALL"""

type Run = tuple[str, int]
"""A variant and the number of its run."""
type Replays = dict[int, dict[str, float]]
"""The time of the step and its programs in every replay of one trace that was read in full, by position."""


def by_command(
    db: duckdb.DuckDBPyConnection,
    since_ns: int,
    base_rounds: Mapping[str, Collection[int]],
    base: str = "base",
) -> tuple[list[dict[str, Any]], list[str]]:
    """Explain how the steps of every variant that `tt-pilot compare` ran differ from those of its base.

    ``base_rounds`` has the runs of the base that each variant is compared with. Return one breakdown for each trace
    and chip, and what could not be compared with the reason. ``clock_pct`` says how much faster the chip's clock ran.
    """
    db.execute(SENT.replace("$since", str(since_ns)))
    order: dict[Run, dict[str, list[int]]] = {}
    for variant, number, phase, ks in db.execute(ORDER).fetchall():
        order.setdefault((variant, number), {})[phase] = ks
    times: dict[tuple[Run, str, int, int], Replays] = {}
    for variant, number, phase, k, chip, position, name, us in db.execute(TIMES).fetchall():
        replays = times.setdefault(((variant, number), phase, k, chip), {})
        replays.setdefault(position, {})[name] = us
    clocks = {
        ((variant, number), phase, k, chip): mhz
        for variant, number, phase, k, chip, mhz in db.execute(CLOCKS).fetchall()
    }
    chips = [
        chip for (chip,) in db.execute("SELECT DISTINCT chip FROM chips ORDER BY 1").fetchall()
    ]
    db.execute("DROP TABLE sent")
    removed = db.execute("SELECT cardinality(dropped) > 0 FROM run").fetchone()
    hint = ", because the disk limit removed the oldest ones. Compare fewer variants at once"
    why = hint if removed and removed[0] else ""
    gone = ", or the disk limit removed some replays" if why else ""

    rows: list[dict[str, Any]] = []
    withheld: list[str] = []
    for variant, rounds in base_rounds.items():
        old = [run for run in order if run[0] == base and run[1] in rounds]
        new = [run for run in order if run[0] == variant]
        if not old or not new:
            withheld.append(f"{variant}: no replay of a trace was recorded in both versions{why}")
            continue
        for phase, ks in order[old[0]].items():
            where = " ".join(filter(None, [variant, phase]))
            if any(order[run].get(phase) != ks for run in (*old, *new)):
                withheld.append(
                    f"{where}: the runs did not replay the same traces in the same order{gone}"
                )
                continue
            for k, chip in itertools.product(sorted(set(ks)), chips):
                # The disk limit removes whole runs, the oldest first. The others still say what changed.
                before, after = (
                    [read for run in side if (read := times.get((run, phase, k, chip)))]
                    for side in (old, new)
                )
                found = _explain(before, after)
                if found is None:
                    withheld.append(
                        f"{where}: too few runs have a full record of trace {k} on chip {chip}{why}"
                    )
                    continue
                usual, now = (
                    statistics.fmean(
                        clocks[key] for run in side if (key := (run, phase, k, chip)) in clocks
                    )
                    for side in (old, new)
                )
                place = {"variant": variant, "phase": phase, "trace": k, "chip": chip}
                place["clock_pct"] = round(100 * (now / usual - 1), 2)
                rows += [place | row for row in found]
    return rows, withheld


def _explain(old: list[Replays], new: list[Replays]) -> list[dict[str, Any]] | None:
    """Report every program label, including unchanged programs.

    Only replays that were read in full in all these runs count, so a program without a time did not run. The fastest and
    the slowest run of each side show how much a program varies between runs.
    """
    if len(old) < FEWEST_BASES or not new:
        return None
    shared = sorted(set.intersection(*(set(run) for run in (*old, *new))))
    if not shared:
        return None
    rows: list[dict[str, Any]] = []
    for name in dict.fromkeys(name for run in (*old, *new) for p in shared for name in run[p]):
        before, after = (
            [statistics.fmean(run[p].get(name, 0.0) for p in shared) for run in side]
            for side in (old, new)
        )
        usual, now = statistics.fmean(before), statistics.fmean(after)
        times = {
            "base_us": usual,
            "base_fastest_run_us": min(before),
            "base_slowest_run_us": max(before),
            "fastest_run_us": min(after),
            "slowest_run_us": max(after),
            "change_us": now - usual,
        }
        rows.append({"program": name} | {key: round(us, 3) for key, us in times.items()})
    return sorted(rows, key=lambda row: (row["program"] != "step", -abs(row["change_us"])))
