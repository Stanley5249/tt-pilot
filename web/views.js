const el = (tag, props = {}, ...children) => {
  const made = Object.assign(document.createElement(tag), props);
  made.append(...children.flat().filter((child) => child != null && child !== false));
  return made;
};

export async function get(path, options) {
  const found = await fetch(path, options);
  if (!found.ok) throw new Error(await found.text());
  const json = found.headers.get("content-type").startsWith("application/json");
  return json ? found.json() : found.text();
}

/** Shorten a number of a column with fractions. The panel of the row has every digit. */
function shown(value, fractions) {
  if (value == null) return "";
  if (typeof value === "object") return JSON.stringify(value);
  if (!fractions || typeof value !== "number") return String(value);
  return value === 0 || Math.abs(value) >= 0.001 ? value.toFixed(3) : value.toExponential(2);
}

// -- tables and charts ---------------------------------------------------------------------------

export function grid(place, rows, options = {}) {
  const box = place.appendChild(el("div"));
  const columns = Object.keys(rows[0] ?? {}).map((name) => {
    const numbers = rows.map((row) => row[name]).filter((value) => typeof value === "number");
    const fractions = !numbers.every(Number.isInteger);
    return {
      title: name,
      titleFormatter: () => document.createTextNode(name),
      field: name,
      hozAlign: numbers.length ? "right" : "left",
      formatter: (cell) => document.createTextNode(shown(cell.getValue(), fractions)),
    };
  });
  return new Tabulator(box, {
    data: rows,
    columns,
    layout: "fitDataFill",
    placeholder: "0 rows",
    nestedFieldSeparator: false,
    columnDefaults: { maxInitialWidth: 420, headerHozAlign: "left" },
    ...options,
  });
}

const theme = getComputedStyle(document.documentElement);
const INK = Object.fromEntries(
  "compute data other slower faster accent teal pink ink line"
    .split(" ")
    .map((name) => [name, theme.getPropertyValue(`--${name}`)]),
);
const inkOf = (limit) => INK[limit.split(":")[0]] ?? INK.other;

export function duration(ms, sign = "") {
  if (ms == null) return "–";
  const [value, unit] =
    Math.abs(ms) >= 1000
      ? [ms / 1000, "s"]
      : Math.abs(ms) >= 1 || !ms
        ? [ms, "ms"]
        : [ms * 1000, "µs"];
  return `${value > 0 ? sign : ""}${Number(value.toPrecision(3))} ${unit}`;
}

/** A panel of the dashboard. */
function card(place, title, wide = false) {
  const box = el(
    "section",
    { className: wide ? "card wide" : "card" },
    title && el("h2", {}, title),
  );
  place.append(box);
  return box;
}

function figure(place, label, value, more, href, tone = "") {
  place.append(
    el(
      "a",
      { className: "card figure", href },
      label,
      el("strong", { className: tone }, value),
      el("small", {}, more),
    ),
  );
}

function chart(place, traces, layout = {}) {
  const box = place.appendChild(el("div"));
  const axis = {
    gridcolor: INK.line,
    zerolinecolor: INK.other,
    automargin: true,
  };
  Plotly.newPlot(
    box,
    traces,
    {
      height: 240,
      margin: { l: 8, r: 8, t: 8, b: 8 },
      font: {
        family: "Inter, system-ui, sans-serif",
        size: 12,
        color: INK.ink,
      },
      paper_bgcolor: "transparent",
      plot_bgcolor: "transparent",
      colorway: [INK.accent, INK.data, INK.teal, INK.pink, INK.compute, INK.faster],
      barcornerradius: 5,
      bargap: 0.35,
      showlegend: false,
      legend: { orientation: "h", y: 1.12 },
      hoverlabel: { bordercolor: "transparent" },
      ...layout,
      xaxis: { ...axis, ...layout.xaxis },
      yaxis: { ...axis, ...layout.yaxis },
    },
    { responsive: true, displayModeBar: false },
  );
  return box;
}

/** One bar per row with its value beside it. */
function bars(place, rows, color, label) {
  const text = rows.map(label);
  return chart(
    place,
    [
      {
        type: "bar",
        orientation: "h",
        x: rows.map((row) => row.x),
        y: rows.map((row) => row.name),
        marker: { color: rows.map(color) },
        text,
        textposition: "outside",
        cliponaxis: false,
        hovertemplate: "%{y}<br>%{text}<extra></extra>",
      },
    ],
    {
      height: 40 + 30 * rows.length,
      margin: { l: 8, r: 90, t: 0, b: 0 },
      xaxis: { showticklabels: false, showgrid: false },
      yaxis: { autorange: "reversed", ticksuffix: "   ", showgrid: false },
    },
  );
}

/** The change of each variant with the range of its runs, and the range of the base around zero. */
function changes(place, rows, unit) {
  const base = rows[0][`base_${unit}`];
  const [low, high] = ["fastest", "slowest"].map(
    (end) => rows[0][`base_${end}_run_${unit}`] - base,
  );
  const x = rows.map((row) => row[`change_${unit}`]);
  chart(
    place,
    [
      {
        type: "scatter",
        mode: "markers",
        marker: { size: 11, color: rows.map((_, i) => toneOf(x[i], high - low, INK)) },
        x,
        y: rows.map((row) => row.variant),
        error_x: {
          type: "data",
          symmetric: false,
          thickness: 1.5,
          width: 5,
          color: INK.other,
          array: rows.map((row, i) => row[`slowest_run_${unit}`] - row[`base_${unit}`] - x[i]),
          arrayminus: rows.map((row, i) => x[i] - row[`fastest_run_${unit}`] + row[`base_${unit}`]),
        },
      },
    ],
    {
      height: 80 + 34 * rows.length,
      shapes: [
        {
          type: "rect",
          yref: "paper",
          x0: low,
          x1: high,
          y0: 0,
          y1: 1,
          fillcolor: INK.compute,
          opacity: 0.12,
          line: { width: 0 },
        },
      ],
      xaxis: { ticksuffix: unit === "ms" ? " ms" : " µs" },
      yaxis: { range: [rows.length - 0.5, -0.5], ticksuffix: "   ", showgrid: false },
    },
  );
}
/** Whether a change is larger than the runs of the base are apart. */
const toneOf = (change, spread, tones) =>
  Math.abs(change) <= spread ? tones.other : change > 0 ? tones.slower : tones.faster;

export const address = (flight, params = {}) =>
  `/${flight}?${new URLSearchParams(params)}`.replace(/\?$/, "");

export function render(work, { open, at, flights, go, keep }) {
  const asks = (sql, name = open.name) => address(name, { view: "data", sql });
  const main = work.parentElement;
  const views = { summary, output, data, compare, details };
  const quoted = (value) =>
    typeof value === "number" ? value : `'${String(value).replaceAll("'", "''")}'`;

  const query = (sql, keep = false) =>
    get(`/api/${open.name}/query?${new URLSearchParams({ sql, ...(keep && { keep: 1 }) })}`);
  const records = ({ columns, rows }) =>
    rows.map((row) => Object.fromEntries(columns.map((name, i) => [name, row[i]])));

  // The replays of the busiest trace, in at most 240 points that keep the slowest.
  const TREND = `SELECT min(start_ns) AS start_ns, median(ns) / 1e6 AS median, max(ns) / 1e6 AS slowest FROM (
  SELECT start_ns, ns, ntile(240) OVER (ORDER BY start_ns) AS part FROM replays JOIN (FROM facts WHERE measure = 'replay') f
  ON f.of = format('trace {}, chip {}', trace, chip) WHERE ns IS NOT NULL) GROUP BY part ORDER BY part`;

  async function summary(work) {
    const { about } = open;
    const found = await get(`/api/${open.name}/summary`);
    const ask = async (sql) => records(await query(sql));
    work.className = "board";
    const problem = about.hang || (about.state !== "done" && about.result);
    if (problem) card(work, about.state, true).append(el("pre", {}, problem));
    if (found.failures) grid(card(work, "Failed runs", true), found.failures);

    const steps = found.changes ? await ask("FROM changes ORDER BY variant") : [];
    const replays = found.program_changes
      ? await ask(
          "FROM program_changes WHERE program = 'replay' QUALIFY base_us = max(base_us) OVER (PARTITION BY variant) ORDER BY variant",
        )
      : [];
    const figures = work.appendChild(el("div", { className: "figures" }));
    const change = (row, unit, scale, href) => {
      const spread = row[`base_slowest_run_${unit}`] - row[`base_fastest_run_${unit}`];
      const value = row[`change_${unit}`];
      const pct = (100 * value) / row[`base_${unit}`];
      const tone = toneOf(value, spread, { slower: "slower", faster: "faster", other: "" });
      figure(
        figures,
        row.variant,
        duration(value * scale, "+"),
        `${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`,
        href,
        tone,
      );
    };
    if (replays.length) for (const row of replays) change(row, "us", 1e-3, asks("program_changes"));
    else for (const row of steps) change(row, "ms", 1, asks("changes"));
    for (const { measure, n, median_ms, max_ms, see } of found.facts ?? []) {
      const wait = measure === "longest wait";
      const more = wait ? `median ${duration(median_ms)}` : `max ${duration(max_ms)} · n ${n}`;
      figure(figures, measure, duration(wait ? max_ms : median_ms), more, asks(see));
    }

    if (replays.length) changes(card(work, "Replay change on the chip"), replays, "us");
    for (const [name, rows] of Map.groupBy(steps, (row) => row.case))
      changes(card(work, `Step change ${name}`), rows, "ms");
    if (found.costs) {
      const place = card(work, "Time per replay");
      const limits = new Set(found.costs.map((row) => row.limited_by.split(":")[0]));
      place.firstChild.append(
        ...[...limits].map((limit) => el("small", { style: `--dot: ${inkOf(limit)}` }, limit)),
      );
      const costs = found.costs.map((row) => ({
        ...row,
        name: row.what.replace("generic:", ""),
        x: row.us,
      }));
      bars(
        place,
        costs,
        (row) => inkOf(row.limited_by),
        (row) => `${duration(row.us / 1000)}  ${row.pct.toFixed(0)}%`,
      ).on("plotly_click", () => go(asks("costs(per := 'op')")));
      const saved = costs.filter((row) => row.over_least_us != null);
      if (saved.length)
        bars(
          card(work, "Estimated saving"),
          saved.map((row) => ({ ...row, x: row.over_least_us })),
          () => INK.faster,
          (row) => duration(row.over_least_us / 1000),
        ).on("plotly_click", () => go(asks("costs(per := 'op')")));
      const trend = await ask(TREND);
      const trace = (name, color) => ({
        name,
        x: trend.map((row) => (row.start_ns - about.started_ns) / 1e9),
        y: trend.map((row) => row[name]),
        mode: "markers",
        marker: { size: 5, color },
      });
      const packed = trend.some((row) => row.slowest !== row.median);
      if (trend.length > 2)
        chart(
          card(work, "Replay time", true),
          [...(packed ? [trace("slowest", INK.data)] : []), trace("median", INK.compute)],
          {
            showlegend: packed,
            xaxis: { ticksuffix: " s", showgrid: false },
            yaxis: { ticksuffix: " ms" },
          },
        );
    }
    const bad = (found.health ?? []).filter((row) => row.grade === "bad");
    if (bad.length) grid(card(work, "Health", true), bad);
    if (!figures.childElementCount) figures.remove();
    if (!work.childElementCount) await output(work, {});
  }

  async function output(work, { trial }) {
    const found = await get(`/api/${open.name}/output${trial ? `?trial=${trial}` : ""}`);
    card(work, "", true).append(el("pre", {}, found || "no output"));
    if (work.isConnected) main.scrollTo(0, main.scrollHeight);
  }

  function details(work) {
    const rows = Object.entries(open.about).map(([name, value]) => ({ name, value }));
    grid(card(work), rows, { layout: "fitDataStretch" });
  }

  async function compare(work, { base = "", by = "label", chip = "0" }) {
    const choose = (name, value, options) => {
      const onchange = (event) =>
        go(address(open.name, { view: "compare", base, by, chip, [name]: event.target.value }));
      const box = el(
        "select",
        { ariaLabel: name, onchange },
        options.map(([key, label]) => el("option", { value: key }, label)),
      );
      box.value = value;
      return box;
    };
    const others = flights
      .filter((row) => row.recorded && String(row.flight) !== open.name)
      .filter((row) => row.project === open.about.project)
      .map((row) => [row.flight, `${row.flight} ${row.note || row.command}`.slice(0, 80)]);
    work.append(
      el(
        "form",
        {},
        choose("base", base, [["", "base"], ...others]),
        choose(
          "by",
          by,
          [["label"], ["op"], ["scope"]].map(([name]) => [name, name]),
        ),
        choose(
          "chip",
          chip,
          [0, 1].map((number) => [number, `chip ${number}`]),
        ),
      ),
    );
    if (!base) return;
    const rows = await get(`/api/${open.name}/compare?${new URLSearchParams({ base, by, chip })}`);
    bars(
      card(work, `Replay change since ${base}`),
      rows
        .slice(0, 16)
        .map((row) => ({ ...row, name: row.name.replace("generic:", ""), x: row.change_us })),
      (row) => (row.change_us > 0 ? INK.slower : INK.faster),
      (row) => duration(row.change_us && row.change_us / 1000, "+"),
    );
    grid(card(work), rows);
  }

  // -- data ----------------------------------------------------------------------------------------

  async function data(work, { sql, row }) {
    open.tables ??= await get(`/api/${open.name}/tables`);
    if (!sql) {
      const rows = open.tables
        .filter((table) => !table.empty)
        .map(({ topic, name, columns, parameters }) => ({
          topic,
          table: parameters.length ? `${name}()` : name,
          columns: (columns.length ? columns : parameters).join(", "),
        }));
      grid(card(work), rows, {
        layout: "fitDataStretch",
        initialSort: [{ column: "topic", dir: "asc" }],
      }).on("rowClick", (_, line) => go(asks(line.getData().table)));
      return;
    }
    const found = await query(sql, keep);
    if (found.more) work.append(el("small", {}, "First " + found.rows.length + " rows"));
    const rows = records(found);
    plot(work, rows);
    const side = el("div", { className: "row" });
    const left = el("div");
    card(work).append(el("div", { className: "rows" }, left, side));
    const table = grid(left, rows, { maxHeight: "70vh", selectableRows: 1 });
    table.on("rowSelected", (line) => inspect(side, found, line.getData(), sql, rows));
    table.on("tableBuilt", () => {
      found.columns.forEach((name, i) =>
        table.updateColumnDefinition(name, { headerTooltip: found.meanings[i] ?? name }),
      );
      if (row != null) table.getRows()[row]?.select();
    });
    open.table = table;
  }

  function move(event) {
    if (event.target.closest("input, textarea, select")) return;
    const step = { ArrowDown: "getNextRow", ArrowUp: "getPrevRow" }[event.key];
    const next = step && open.table?.getSelectedRows()[0]?.[step]();
    if (!next) return;
    event.preventDefault();
    next.select();
    next.scrollTo("nearest", false);
  }

  // Names of things that a row belongs to mean the same in every table, so they lead from one table to another. A column
  // that a command brought leads on as well when another table has it.
  const PLACES = ["session", "pid", "chip"];
  const KEYS = [
    ...PLACES,
    ...["trace", "replay", "call", "program", "engine_step", "request"],
    ...["scope", "label", "trial", "variant", "round", "case"],
  ];
  const isKey = (name) =>
    KEYS.includes(name) ||
    (!/_(ns|ms|us|s|pct)$/.test(name) &&
      open.tables.some((one) => one.topic === "command" && one.columns.includes(name)) &&
      open.tables.filter((one) => one.columns.includes(name)).length > 1);

  /** Every digit of a row, and the tables with rows of the same things or the same time. */
  function inspect(side, { columns, meanings }, row, sql, rows) {
    history.replaceState(
      null,
      "",
      address(open.name, { view: "data", sql, row: rows.indexOf(row) }),
    );
    const links = [];
    const link = (href, label, target = "") =>
      links.push(el("a", { href, target }, label), el("br"));
    if (open.name === "all") {
      if (row.flight) link(address(row.flight), `flight ${row.flight}`);
    } else {
      if (row.trial) link(address(open.name, { view: "output", trial: row.trial }), "output");
      if (row.sql) link(asks(row.sql), "run");
      const begin = row.start_ns ?? row.time_ns;
      const end = row.end_ns ?? begin;
      if (begin != null && open.about.recorded) {
        const second = (ns) => Math.max(0, (ns - open.about.started_ns) / 1e9).toFixed(6);
        const margin = (end - begin) * 0.2 + 1e6;
        const range = `from=${second(begin - margin)}&to=${second(end + margin)}`;
        link(`/${open.name}/timeline?${range}`, "timeline", "_blank");
      }
      const known = columns.filter((name) => isKey(name) && row[name] != null);
      for (const table of open.tables.filter((one) => !one.empty && !one.parameters.length)) {
        const shared = known.filter((name) => table.columns.includes(name));
        const where = shared.map((name) => `"${name}" = ${quoted(row[name])}`);
        if (shared.some((name) => !PLACES.includes(name)))
          link(
            asks(`FROM "${table.name}" WHERE ${where.join(" AND ")}`),
            `${table.name} of ${shared.at(-1)}`,
          );
        if (begin != null && table.columns.includes("start_ns") && table.columns.includes("end_ns"))
          link(
            asks(
              `FROM "${table.name}" WHERE start_ns <= ${end} AND end_ns >= ${begin} ORDER BY start_ns`,
            ),
            `${table.name} at this time`,
          );
      }
    }
    side.replaceChildren();
    const values = columns.map((name) => ({ name, value: row[name] }));
    grid(side, values, {
      columns: [
        {
          title: "",
          field: "name",
          tooltip: (_, cell) => meanings[columns.indexOf(cell.getValue())],
        },
        {
          title: "",
          field: "value",
          formatter: (cell) => document.createTextNode(String(cell.getValue() ?? "")),
        },
      ],
      headerVisible: false,
      layout: "fitDataStretch",
    });
    side.append(...links);
  }

  const AXES = [
    "step",
    "at_s",
    "start_ns",
    "time_ns",
    "submit_ns",
    "before_ns",
    "replay",
    "engine_step",
    "round",
  ];

  /** Draw a measurement over time or steps, one color per chip or variant. */
  function plot(work, rows) {
    const varies = (name) => new Set(rows.map((row) => row[name])).size > 2;
    const numbers = Object.keys(rows[0] ?? {}).filter(
      (name) =>
        rows.every((row) => row[name] == null || typeof row[name] === "number") && varies(name),
    );
    const xs = numbers.filter(
      (name) => AXES.includes(name) || /(step|round|epoch|iteration)$/.test(name),
    );
    const ys = numbers.filter(
      (name) => !xs.includes(name) && !KEYS.includes(name) && !/_ns$|_cycle$|^next_/.test(name),
    );
    if (!xs.length || !ys.length) return;
    const box = el("div");
    const choose = (names, first) => {
      const select = el(
        "select",
        { onchange: () => draw() },
        names.map((name) => el("option", {}, name)),
      );
      select.value = first ?? names[0];
      return select;
    };
    const x = choose(
      xs,
      AXES.find((name) => xs.includes(name)),
    );
    const y = choose(
      ys,
      ys.find((name) => /^(ms|ns|us|loss|total_ms|step_ms)$/.test(name)),
    );
    card(work).append(el("form", {}, y, x), box);
    function draw() {
      const moment = x.value.endsWith("_ns") && open.about?.started_ns;
      const groups = Map.groupBy(
        rows,
        (row) => row.variant ?? (row.chip == null ? "" : `chip ${row.chip}`),
      );
      const traces = [...groups].map(([name, some]) => ({
        type: "scatter",
        mode: "markers",
        name,
        x: some.map((row) => (moment ? (row[x.value] - moment) / 1e9 : row[x.value])),
        y: some.map((row) => row[y.value]),
      }));
      box.replaceChildren();
      chart(box, traces, {
        showlegend: groups.size > 1,
        xaxis: { title: { text: moment ? "s" : x.value }, showgrid: false },
        yaxis: { title: { text: y.value } },
      });
    }
    draw();
  }

  document.addEventListener("keydown", move);
  Promise.resolve()
    .then(() => views[at.view](work, at))
    .catch((error) => work.append(el("pre", { className: "bad" }, error.message)));
  return () => {
    document.removeEventListener("keydown", move);
    for (const plot of work.querySelectorAll(".js-plotly-plot")) Plotly.purge(plot);
    for (const table of work.querySelectorAll(".tabulator"))
      Tabulator.findTable(table)[0]?.destroy();
  };
}
