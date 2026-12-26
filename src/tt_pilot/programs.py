"""Say which programs make a replay slower or faster, between two recordings or the runs of a comparison."""

import itertools
import statistics
from collections.abc import Collection, Mapping
from typing import Any

import duckdb

FEWEST_BASES = 2  # runs of the base, so that the table shows how much they differ

type Side = list[dict[str, float | None]]
"""The time of each row in every recording. None is a row whose time is not known, because no record of some op arrived."""

# An absent op is unknown unless a complete replay proves it did not run.
MEASURE = """
WITH chosen AS (FROM replays WHERE chip = $1 AND trace = busiest($1, NULL))
SELECT 'replay', avg(ns) / 1e3 FROM chosen
UNION ALL SELECT what, us + idle_before_us FROM costs(on_chip := $1, per := $2)
UNION ALL
SELECT DISTINCT group_name($2, p.label, p.outputs, x.scope, c.call), NULL
FROM calls c JOIN programs p USING (pid, program) LEFT JOIN scopes x USING (pid, call)
WHERE c.trace = busiest($1, NULL) AND c.call NOT IN (SELECT call FROM trace_ops(on_chip := $1))
  AND NOT EXISTS (FROM chosen WHERE complete)"""


def _measure(runs: list[duckdb.DuckDBPyConnection], chip: int, by: str) -> Side:
    side: Side = [dict(db.execute(MEASURE, [chip, by]).fetchall()) for db in runs]
    if any(row["replay"] is None for row in side):
        raise LookupError("no timed replays on this chip")
    return side


def compare(
    base: list[duckdb.DuckDBPyConnection],
    new: list[duckdb.DuckDBPyConnection],
    *,
    chip: int = 0,
    by: str = "op",
) -> list[dict[str, Any]]:
    """Return the replay and then its parts, the largest difference first. What the recordings cannot tell is None.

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
    return sorted(rows, key=lambda row: (row["name"] != "replay", -abs(row["change_us"] or 0)))


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


# -- the commands of a warm worker -------------------------------------------------------------

# The host's events always arrive, so they say which replay is which, whatever the recorder read of it. Traces are
# captured again in every command, so each gets a number in the order of its first replay in the phase.
RUNS = """
WITH named AS (
  SELECT c.variant, c.round, s.pid, s.submit_ns, s.trace, coalesce(if(s.submit_ns < p.end_ns, p.text, ''), '') AS phase
  FROM submissions s JOIN commands c ON c.pid = s.pid AND s.submit_ns >= c.start_ns AND s.submit_ns < c.end_ns
  ASOF LEFT JOIN (FROM events WHERE name = 'tt-pilot.phase') p ON p.pid = s.pid AND p.start_ns <= s.submit_ns
  WHERE c.code = 0),
placed AS (
  SELECT *, row_number() OVER (PARTITION BY variant, round, phase ORDER BY submit_ns) AS position FROM named),
first AS (SELECT *, min(position) OVER (PARTITION BY variant, round, phase, trace) AS first FROM placed),
sent AS (
  SELECT *, dense_rank() OVER (PARTITION BY variant, round, phase ORDER BY first) AS k FROM first),
-- Keep the submission order even when a replay is missing. Use only complete replays for times.
measured AS (
  SELECT r.session, r.chip, r.submit_ns, r.ns / 1e3 AS replay_us, o.label,
    sum(o.own_ns + o.idle_before_ns) FILTER (o.trace = r.trace) / 1e3 AS us,
    sum(o.op_cycles) AS cycles, sum(o.op_cycles * o.ns_per_cycle) AS elapsed
  FROM whole_replays r JOIN ops o USING (session, chip, replay) GROUP BY ALL),
positions AS (
  SELECT s.variant, s.round, s.phase, s.k, s.position, s.submit_ns, h.chip, m.replay_us,
    map_from_entries(list((m.label, m.us)) FILTER (m.us IS NOT NULL)) AS programs,
    sum(m.cycles) AS cycles, sum(m.elapsed) AS elapsed
  FROM sent s JOIN chips h USING (pid) LEFT JOIN measured m USING (session, chip, submit_ns)
  GROUP BY ALL)
SELECT variant, round, phase, k, chip, position, replay_us, programs,
  1e3 * sum(cycles) OVER w / sum(elapsed) OVER w AS mhz
FROM positions WINDOW w AS (PARTITION BY variant, round, phase, k, chip)
ORDER BY submit_ns, chip"""

type Run = tuple[str, int]
"""A variant and the number of its run."""
type Replays = dict[int, dict[str, float]]
"""The time of the replay and its programs, for every replay of one trace that was read in full, by position."""


def by_command(
    db: duckdb.DuckDBPyConnection,
    base_rounds: Mapping[str, Collection[int]],
    base: str = "base",
) -> tuple[list[dict[str, Any]], list[str]]:
    """Explain how the replays of every variant that `tt-pilot compare` ran differ from those of its base.

    ``base_rounds`` has the runs of the base that each variant is compared with. Return one breakdown for each trace
    and chip, and what could not be compared with the reason. ``clock_pct`` says how much faster the chip's clock ran.
    """
    order: dict[Run, dict[str, dict[int, int]]] = {}
    times: dict[tuple[Run, str, int, int], Replays] = {}
    clocks = {}
    for variant, number, phase, k, chip, pos, duration, programs, mhz in db.execute(
        RUNS
    ).fetchall():
        run = (variant, number)
        order.setdefault(run, {}).setdefault(phase, {})[pos] = k
        if duration is not None:
            key = (run, phase, k, chip)
            times.setdefault(key, {})[pos] = {"replay": duration, **programs}
            clocks[key] = mhz
    chips = [
        chip for (chip,) in db.execute("SELECT DISTINCT chip FROM chips ORDER BY 1").fetchall()
    ]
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
            for k, chip in itertools.product(sorted(set(ks.values())), chips):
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
    return sorted(rows, key=lambda row: (row["program"] != "replay", -abs(row["change_us"])))
