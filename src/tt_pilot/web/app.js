// The flights, and one of them. The address holds the flight, the view and the question. Tabulator draws every table and
// Plotly every chart.

const el = (tag, props = {}, ...children) => {
  const made = Object.assign(document.createElement(tag), props);
  made.append(...children.flat().filter((child) => child != null && child !== false));
  return made;
};

async function get(path, options) {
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

function grid(place, rows, options = {}) {
  const box = place.appendChild(el("div"));
  const columns = Object.keys(rows[0] ?? {}).map((name) => {
    const numbers = rows.map((row) => row[name]).filter((value) => typeof value === "number");
    const fractions = !numbers.every(Number.isInteger);
    return {
      title: name,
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

function chart(place, traces, x, layout = {}) {
  const box = place.appendChild(el("div"));
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const line = dark ? "#444" : "#e5e5e5";
  const axis = { gridcolor: line, zerolinecolor: dark ? "#999" : "#444", automargin: true };
  const rows = new Set(traces.flatMap((trace) => trace.y)).size;
  Plotly.newPlot(
    box,
    traces,
    {
      height: 90 + 24 * rows,
      margin: { l: 10, r: 10, t: 10, b: 40 },
      font: { family: "system-ui", size: 12, color: dark ? "#ddd" : "#222" },
      paper_bgcolor: "transparent",
      plot_bgcolor: "transparent",
      ...layout,
      xaxis: { ...axis, title: { text: x } },
      yaxis: { ...axis, autorange: "reversed", ticksuffix: "  ", ...layout.yaxis },
    },
    { responsive: true, displaylogo: false },
  );
  return box;
}

/** The change of each variant with the range of its runs, and the range of the base around zero. */
function changes(place, rows, unit, title) {
  const base = `base_${unit}`;
  const range = (row, prefix, zero) => [
    row[`${prefix}fastest_run_${unit}`] - zero,
    row[`${prefix}slowest_run_${unit}`] - zero,
  ];
  const points = [
    { name: "base", x: 0, range: range(rows[0], "base_", rows[0][base]) },
    ...rows.map((row) => ({
      name: row.variant,
      x: row[`change_${unit}`],
      range: range(row, "", row[base]),
    })),
  ];
  chart(
    place,
    [
      {
        type: "scatter",
        mode: "markers",
        marker: { size: 9 },
        x: points.map((point) => point.x),
        y: points.map((point) => point.name),
        error_x: {
          type: "data",
          symmetric: false,
          array: points.map((point) => point.range[1] - point.x),
          arrayminus: points.map((point) => point.x - point.range[0]),
        },
      },
    ],
    title,
  );
}

// -- the flights ---------------------------------------------------------------------------------

const clock = new Intl.DateTimeFormat("sv-SE", { dateStyle: "short", timeStyle: "short" });
const BAD = ["failed", "hung", "lost", "no turn"];
const flights = new Tabulator(document.querySelector("aside"), {
  index: "flight",
  height: "100%",
  layout: "fitColumns",
  placeholder: "0 flights",
  selectableRows: 1,
  columns: [
    { title: "#", field: "flight", width: 48, hozAlign: "right" },
    {
      title: "submitted",
      field: "submitted",
      width: 88,
      formatter: (cell) => clock.format(new Date(cell.getValue() * 1000)).slice(5),
    },
    {
      title: "project",
      field: "project",
      width: 92,
      headerFilter: "list",
      headerFilterParams: { valuesLookup: true, clearable: true },
    },
    {
      title: "note or command",
      field: "command",
      headerFilter: "input",
      headerFilterFunc: (words, _, row) =>
        words
          .toLowerCase()
          .split(/\s+/)
          .every((word) => JSON.stringify(row).toLowerCase().includes(word)),
      formatter: (cell) => {
        const { note, result, command } = cell.getData();
        return document.createTextNode(note || result || command);
      },
      tooltip: (_, cell) => cell.getValue(),
    },
    {
      title: "state",
      field: "state",
      width: 68,
      formatter: (cell) =>
        el("span", { className: BAD.includes(cell.getValue()) ? "bad" : "" }, cell.getValue()),
    },
  ],
});
flights.on("rowClick", (_, row) => go(address(row.getData().flight)));
await new Promise((built) => flights.on("tableBuilt", built));

async function refresh() {
  if (document.hidden) return;
  const found = await get("/api/flights");
  const strangers = found.card.filter((row) => row.state === "no turn");
  await flights.replaceData([...strangers, ...found.flights]);
  mark();
  const now = found.flights.find((flight) => String(flight.flight) === open.name);
  if (open.about && now && now.state !== open.about.state) {
    open = {}; // it started or ended, so it has new tables
    await route();
  } else if (now?.state === "running" && place().view === "output") await route();
}

function mark() {
  flights.deselectRow();
  if (flights.getRow(open.name)) flights.selectRow(open.name);
}

// -- one flight ----------------------------------------------------------------------------------

let open = {}; // { name, about, tables }
const main = document.querySelector("main");
const VIEWS = { summary, output, data, compare, details };

function place() {
  const name = location.pathname.slice(1) || String(flights.getData()[0]?.flight ?? "all");
  return {
    name,
    view: name === "all" ? "data" : "summary",
    ...Object.fromEntries(new URLSearchParams(location.search)),
  };
}
const address = (flight, params = {}) =>
  `/${flight}?${new URLSearchParams(params)}`.replace(/\?$/, "");
const asks = (sql, name = open.name) => address(name, { view: "data", sql });
const quoted = (value) =>
  typeof value === "number" ? value : `'${String(value).replaceAll("'", "''")}'`;

function go(href) {
  history.pushState(null, "", href);
  return route();
}
addEventListener("popstate", () => route());

async function route() {
  const at = place();
  const work = el("section"); // a slow answer to an older click writes into a section that is gone
  try {
    if (open.name !== at.name) {
      main.replaceChildren(work);
      const about = at.name === "all" ? null : await get(`/api/${at.name}`);
      if (place().name !== at.name) return;
      open = { name: at.name, about };
    }
    document.title = `${at.name} · tt-pilot`;
    mark();
    main.replaceChildren(...(open.about ? head(at.view) : []), work);
    await VIEWS[at.view](work, at);
  } catch (error) {
    work.append(el("pre", { className: "bad" }, error.message));
  }
}

function head(current) {
  const { about, name } = open;
  const views = ["summary", "output", "data", ...(about.recorded ? ["compare"] : []), "details"];
  const tabs = views.map((view) =>
    el("a", { href: address(name, { view }), ariaCurrent: view === current ? "page" : null }, view),
  );
  if (about.recorded)
    tabs.push(el("a", { href: `/${name}/timeline`, target: "_blank" }, "timeline"));
  const state = about.exit_code ? `${about.state} ${about.exit_code}` : about.state;
  const save = (event) =>
    get(`/api/${name}/note`, { method: "PUT", body: event.target.value }).then(refresh, (error) =>
      alert(error.message),
    );
  return [
    el(
      "header",
      {},
      el("h1", {}, name),
      el("span", { className: BAD.includes(about.state) ? "bad" : "" }, state),
      el("span", { className: "quiet" }, `${about.seconds ?? 0} s`),
      el("code", { title: about.title }, about.title),
      el("input", {
        ariaLabel: "note",
        placeholder: "note",
        value: about.note,
        disabled: ["running", "waiting"].includes(about.state),
        onchange: save,
      }),
    ),
    el("nav", {}, tabs),
  ];
}

document.addEventListener("click", (event) => {
  const link = event.target.closest("a[href^='/']");
  if (!link || link.target || event.metaKey || event.ctrlKey || event.shiftKey) return;
  event.preventDefault();
  go(link.getAttribute("href"));
});

const query = (sql, keep = false) =>
  get(`/api/${open.name}/query?${new URLSearchParams({ sql, ...(keep && { keep: 1 }) })}`);
const records = ({ columns, rows }) =>
  rows.map((row) => Object.fromEntries(columns.map((name, i) => [name, row[i]])));

async function summary(work) {
  const { about } = open;
  const found = await get(`/api/${open.name}/summary`);
  const problem = about.hang || (about.state !== "done" && about.result);
  if (problem) work.append(el("pre", { className: "bad" }, problem));
  if (found["failed trials"]) grid(work, found["failed trials"]);
  if (found.facts) grid(work, found.facts).on("rowClick", (_, row) => go(asks(row.getData().see)));
  if (found.changes) {
    const steps = records(await query("FROM changes"));
    for (const [name, rows] of Map.groupBy(steps, (row) => row.case))
      changes(work, rows, "ms", `change of a step, ms  ${name}`);
  }
  if (found.program_changes) {
    const replays = records(
      await query(
        "FROM program_changes WHERE program = 'replay' QUALIFY base_us = max(base_us) OVER (PARTITION BY variant) ORDER BY variant",
      ),
    );
    changes(work, replays, "us", "change of a replay on the chip, µs");
  }
  const costs = found["where a replay goes"];
  if (costs) {
    const kinds = Map.groupBy(costs, (row) => row.limited_by);
    const bars = [...kinds].map(([name, rows]) => ({
      type: "bar",
      orientation: "h",
      name,
      marker: { color: { compute: "#1f77b4", data: "#ff7f0e" }[name.split(":")[0]] ?? "#7f7f7f" },
      x: rows.map((row) => row.us),
      y: rows.map((row) => row.what),
    }));
    chart(work, bars, "time in a replay, µs", {
      showlegend: true,
      legend: { title: { text: "limited by" } },
      yaxis: { categoryorder: "array", categoryarray: costs.map((row) => row.what) },
    }).on("plotly_click", () => go(asks("costs(per := 'op')")));
  }
  const bad = (found.health ?? []).filter((row) => row.grade === "bad");
  if (bad.length) grid(work, bad);
  if (!work.childElementCount) await output(work, {});
}

async function output(work, { trial }) {
  const found = await get(`/api/${open.name}/output${trial ? `?trial=${trial}` : ""}`);
  work.append(el("pre", {}, found || "no output"));
  main.scrollTo(0, main.scrollHeight);
}

function details(work) {
  const rows = Object.entries(open.about).map(([name, value]) => ({ name, value }));
  grid(work, rows, { layout: "fitDataStretch" });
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
    .getData()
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
  const largest = rows.slice(0, 16);
  const bars = {
    type: "bar",
    orientation: "h",
    x: largest.map((row) => row.change_us),
    y: largest.map((row) => row.name),
  };
  chart(work, [bars], "change of a replay, µs");
  grid(work, rows);
}

// -- data ----------------------------------------------------------------------------------------

async function data(work, { sql, row }) {
  open.tables ??= await get(`/api/${open.name}/tables`);
  const box = el("textarea", { ariaLabel: "SQL", value: sql ?? "", placeholder: "SQL", rows: 2 });
  const run = (event) => {
    event.preventDefault();
    open.typed = true;
    go(asks(box.value.trim()));
  };
  box.onkeydown = (event) =>
    event.key === "Enter" && (event.ctrlKey || event.metaKey) && run(event);
  work.append(el("form", { onsubmit: run }, box, el("button", {}, "Run")));
  if (!sql) {
    const rows = open.tables
      .filter((table) => !table.empty)
      .map(({ topic, name, columns, parameters }) => ({
        topic,
        table: parameters.length ? `${name}()` : name,
        columns: (columns.length ? columns : parameters).join(", "),
      }));
    grid(work, rows, {
      layout: "fitDataStretch",
      initialSort: [{ column: "topic", dir: "asc" }],
    }).on("rowClick", (_, line) => go(asks(line.getData().table)));
    return;
  }
  const found = await query(sql, open.typed);
  open.typed = false;
  const rows = records(found);
  plot(work, rows);
  const side = el("div", { className: "row" });
  const left = el("div");
  work.append(el("div", { className: "rows" }, left, side));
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

document.addEventListener("keydown", (event) => {
  if (event.target.closest("input, textarea, select")) return;
  const step = { ArrowDown: "getNextRow", ArrowUp: "getPrevRow" }[event.key];
  const next = step && open.table?.getSelectedRows()[0]?.[step]();
  if (!next) return;
  event.preventDefault();
  next.select();
  next.scrollTo("nearest", false);
});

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
  history.replaceState(null, "", address(open.name, { view: "data", sql, row: rows.indexOf(row) }));
  const links = [];
  const link = (href, label, target = "") => links.push(el("a", { href, target }, label), el("br"));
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
  work.append(el("form", {}, y, x), box);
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
    chart(box, traces, moment ? "s" : x.value, {
      height: 260,
      yaxis: { autorange: true, title: { text: y.value } },
    });
  }
  draw();
}

await refresh();
await route();
setInterval(() => refresh().catch(() => {}), 3000);
