-- One step of the engine: what it scheduled, and from when to when the chips worked on it.
-- The schedule columns are NULL when no schedule names the step. The model columns are NULL when it did not run or finish.
WITH model AS (SELECT *, a AS engine_step FROM events WHERE name = 'model.execute'),
-- scheduler.schedule has the step + 1 in d. Async scheduling overlaps steps, so neither order nor time can replace it.
plan AS (SELECT *, d - 1 AS engine_step FROM events WHERE name = 'scheduler.schedule' AND d > 0),
work AS (SELECT flight, pid, engine_step, min(start_ns) AS first_ns, max(end_ns) AS last_ns, count(DISTINCT replay) AS replays FROM step_work GROUP BY ALL)
SELECT flight, pid, engine_step, if(model.c = 0, 'decode', if(model.b = 0, 'prefill', 'decode + prefill chunk')) AS name,
  -- Two steps can overlap a little, because the clocks of the chips differ.
  greatest(first_ns, max(last_ns) OVER (PARTITION BY flight, pid ORDER BY engine_step ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW)) AS start_ns, last_ns AS end_ns,
  plan.start_ns AS schedule_ns, round((plan.end_ns - plan.start_ns) / 1e6, 3) AS schedule_ms, plan.a AS running, plan.b AS waiting, round(plan.c / 1e4, 2) AS kv_pct,
  model.start_ns AS model_ns, round((model.end_ns - model.start_ns) / 1e6, 3) AS model_ms, model.b AS decode_rows, model.c AS prefill_rows, model.d AS prefill_tokens, replays
FROM model FULL JOIN plan USING (flight, pid, engine_step) LEFT JOIN work USING (flight, pid, engine_step)
