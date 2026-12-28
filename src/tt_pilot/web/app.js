// One page: the flights on the left, and one of them. The address holds the flight, the view and the question, so Back
// returns to the last one and a link shows a colleague the same thing.

/**
 * Make an element from HTML. A value becomes text, an attribute, a listener (`onclick=${f}`), or children (elements and
 * lists of them), so nothing from a flight can become markup. null and false leave nothing.
 */
function html(strings, ...values) {
  let text = strings[0];
  values.forEach((_, i) => {
    const inTag = text.lastIndexOf("<") > text.lastIndexOf(">");
    text += (inTag ? `"@${i}@"` : `<!--${i}-->`) + strings[i + 1];
  });
  const made = Object.assign(document.createElement("template"), { innerHTML: text }).content;
  for (const element of made.querySelectorAll("*"))
    for (const { name, value } of [...element.attributes]) {
      if (!/^@\d+@$/.test(value)) continue;
      const wanted = values[value.slice(1, -1)];
      element.removeAttribute(name);
      if (name.startsWith("on")) element.addEventListener(name.slice(2), wanted);
      else if (name === "value") element.value = wanted;
      else if (wanted != null && wanted !== false)
        element.setAttribute(name, wanted === true ? "" : wanted);
    }
  const walk = document.createTreeWalker(made, NodeFilter.SHOW_COMMENT);
  const holes = [];
  while (walk.nextNode()) holes.push(walk.currentNode);
  for (const hole of holes)
    hole.replaceWith(
      ...[values[hole.data]].flat(9).filter((child) => child != null && child !== false),
    );
  return made.childElementCount === 1 ? made.firstElementChild : made;
}

const $ = (selector, within = document) => within.querySelector(selector);

async function get(path, options) {
  const found = await fetch(path, options);
  if (!found.ok) throw new Error(await found.text());
  const json = found.headers.get("content-type").startsWith("application/json");
  return json ? found.json() : found.text();
}

// -- how values look -----------------------------------------------------------------------------

const time = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit" });
const day = new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short" });

function seconds(value) {
  if (value == null) return "";
  if (value < 59.5) return `${value.toFixed(value < 10 ? 1 : 0)} s`;
  const minutes = Math.floor(Math.round(value) / 60);
  if (minutes < 60) return `${minutes} min ${Math.round(value) % 60} s`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function duration(ms) {
  if (ms == null) return "unknown";
  if (ms >= 10_000) return `${(ms / 1000).toFixed(1)} s`;
  return ms >= 1 ? `${ms.toPrecision(ms >= 1000 ? 4 : 3)} ms` : `${(ms * 1000).toPrecision(3)} µs`;
}

/** Shorten a number for a table. The panel of the row has every digit. */
function shown(value) {
  if (value == null) return "–";
  if (typeof value === "object") return JSON.stringify(value);
  if (typeof value !== "number" || Number.isInteger(value)) return String(value);
  return Math.abs(value) >= 0.001 ? value.toFixed(3).replace(/\.?0+$/, "") : value.toPrecision(2);
}

// Columns that hold a moment on the host's clock. A table shows them as seconds of the flight.
const isMoment = (name) =>
  /^(time|start|end|submit|before|after|begin|from|to)_ns$/.test(name) && open.about?.started_ns;
const moment = (value, digits = 6) =>
  `+${((value - open.about.started_ns) / 1e9).toFixed(digits)} s`;

const WORDS = {
  failed: "bad",
  hung: "bad",
  lost: "bad",
  running: "good",
  "outside the queue": "bad",
};
const state = (name) => html`<span class=${WORDS[name] ?? "quiet"}>${name}</span>`;
const COLORS = ["#6f5cf0", "#d9822b", "#2a9d6f", "#c2437a", "#3b8fd0", "#8a8f2a"];

// -- the flights ---------------------------------------------------------------------------------

let flights = [];
const search = $("#search");
const project = $("#project");
const list = $("#flights");
search.addEventListener("input", listFlights);
project.addEventListener("change", listFlights);

async function loadFlights() {
  const found = await get("/api/flights");
  flights = found.flights;
  const busy = found.card.map(
    (row) => html`<div>
      ${state(row.state === "no turn" ? "outside the queue" : row.state)} ${seconds(row.seconds)} · ${row.project}
      <a href=${row.flight && `/${row.flight}`} title=${row.command}>${row.flight} <code>${row.command}</code></a>
    </div>`,
  );
  $("#card").replaceChildren(
    ...(busy.length ? busy : [html`<span class="quiet">The card is free</span>`]),
  );
  const names = [...new Set(flights.map((flight) => flight.project))].sort();
  const chosen = names.includes(project.value) ? project.value : "";
  project.replaceChildren(
    html`<option value="">All projects</option>`,
    ...names.map((name) => html`<option>${name}</option>`),
  );
  project.value = chosen;
  listFlights();
}

function listFlights() {
  const words = search.value.toLowerCase().split(/\s+/);
  const fits = (flight) =>
    words.every((word) => Object.values(flight).join(" ").toLowerCase().includes(word));
  const rows = flights.filter(
    (flight) => (!project.value || flight.project === project.value) && fits(flight),
  );
  const days = Map.groupBy(rows, (flight) => day.format(new Date(flight.submitted * 1000)));
  const top = list.scrollTop;
  list.replaceChildren(
    ...[...days].flatMap(([date, those]) => [html`<h3>${date}</h3>`, ...those.map(flightRow)]),
    ...(rows.length
      ? []
      : [
          html`<p class="quiet">${flights.length ? "No flight matches." : "No flights yet. Start one with tt-pilot run."}</p>`,
        ]),
  );
  list.scrollTop = top;
}

function flightRow(flight) {
  const about =
    flight.note ||
    flight.result ||
    [flight.project, flight.branch, flight.by].filter(Boolean).join(" · ");
  return html`<a class="flight" href=${`/${flight.flight}`} title=${flight.command} aria-current=${String(flight.flight) === place().flight && "page"}>
    <b>${flight.flight}</b>
    <code>${flight.command.replace(/^(run|record) (--record \d )?/, "")}</code>
    <span class="quiet">${flight.state === "done" ? seconds(flight.seconds) : state(flight.state)}</span>
    <span class="sub">${time.format(new Date(flight.submitted * 1000))}  ${about}</span>
  </a>`;
}

// -- where we are --------------------------------------------------------------------------------

function place() {
  const params = Object.fromEntries(new URLSearchParams(location.search));
  const flight = location.pathname.slice(1) || String(flights[0]?.flight ?? "all");
  return { flight, view: flight === "all" ? "data" : "summary", ...params };
}

const address = (flight, params = {}) =>
  `/${flight}?${new URLSearchParams(params)}`.replace(/\?$/, "");
const asks = (sql, flight = open.name) => address(flight, { view: "data", sql });
const quoted = (value) =>
  typeof value === "number" ? value : `'${String(value).replaceAll("'", "''")}'`;

function go(href) {
  history.pushState(null, "", href);
  return route();
}

document.addEventListener("click", (event) => {
  const link = event.target.closest("a[href^='/']");
  if (!link || link.target || event.metaKey || event.ctrlKey || event.shiftKey || event.button)
    return;
  event.preventDefault();
  go(link.getAttribute("href"));
});
addEventListener("popstate", () => route());

// -- one flight ----------------------------------------------------------------------------------

let open = {}; // the flight on the page: { name, about, tables, work, side }
let turn = 0; // counts the routes, so a slow answer cannot replace a newer one
const VIEWS = { summary, output, data, compare };

async function route() {
  const mine = ++turn;
  const at = place();
  const main = $("main");
  if (!open.work || open.name !== at.flight) {
    main.replaceChildren(
      html`<p class="work quiet">Reading the flight. The first time can take a minute.</p>`,
    );
    open = { name: at.flight };
    listFlights();
    try {
      const about = at.flight === "all" ? null : await get(`/api/${at.flight}`);
      if (mine !== turn) return;
      open = {
        name: at.flight,
        about,
        work: html`<div class="work"></div>`,
        side: html`<div class="inspect"></div>`,
      };
    } catch (error) {
      if (mine === turn) main.replaceChildren(html`<p class="work bad">${error.message}</p>`);
      open = {};
      return;
    }
  }
  document.title = `${open.about ? `Flight ${at.flight}` : "All flights"} · tt-pilot`;
  open.side.hidden = true;
  open.work.replaceChildren(html`<p class="quiet">Reading…</p>`);
  main.replaceChildren(head(at.view), html`<div class="bench">${open.work}${open.side}</div>`);
  let parts;
  try {
    parts = await VIEWS[at.view](at);
  } catch (error) {
    parts = [at.sql && askBox(at.sql), html`<pre class="bad">${error.message}</pre>`];
  }
  if (mine !== turn) return;
  open.work.replaceChildren(...parts.flat().filter(Boolean));
  open.shown?.();
  open.shown = null;
}

function head(view) {
  const { about, name } = open;
  if (!about) return html`<header class="head"><h1>All flights</h1></header>`;
  const tab = (title) => {
    const to = title.toLowerCase();
    return html`<a href=${address(name, to === "summary" ? {} : { view: to })} aria-current=${view === to && "page"}>${title}</a>`;
  };
  const commit = about.commit && about.commit + (about.dirty ? " with edits" : "");
  const where = [seconds(about.seconds), about.project, about.branch, commit, about.by]
    .filter(Boolean)
    .join(" · ");
  const ended = !["running", "waiting"].includes(about.state);
  const save = (event) =>
    get(`/api/${name}/note`, { method: "PUT", body: event.target.value }).then(
      loadFlights,
      (error) => alert(error.message),
    );
  const variables = Object.entries(about.environment).map(([key, value]) => `${key}=${value}\n`);
  return html`<header class="head">
    <div class="row">
      <h1>Flight ${name}</h1>
      ${state(about.state + (about.exit_code ? ` ${about.exit_code}` : ""))}
      <span class="quiet">${where}</span>
    </div>
    <details>
      <summary><code>${about.title}</code></summary>
      <pre>cd ${about.directory}\ntt-pilot ${about.command.join(" ")}\n${variables}files in ${about.path}</pre>
    </details>
    <input class="note" aria-label="Note" value=${about.note} disabled=${!ended} onchange=${save}
      placeholder=${ended ? "Add a note: what did you find?" : "You can add a note when it ended"} />
    <nav class="row tabs" aria-label="Views">
      ${tab("Summary")} ${tab("Output")} ${tab("Data")} ${about.recorded && tab("Compare")}
      ${about.recorded && html`<a href=${`/${name}/timeline`} target="_blank">Timeline ↗</a>`}
    </nav>
  </header>`;
}

const section = (title, ...children) => html`<section><h2>${title}</h2>${children}</section>`;

// -- the summary: a few figures, one picture, and what went wrong --------------------------------

async function summary() {
  const { about } = open;
  const found = await get(`/api/${open.name}/summary`);
  const costs = found["where a replay goes"];
  const [bad, notes] = ["bad", "note"].map((grade) =>
    (found.health ?? []).filter((row) => row.grade === grade),
  );
  const parts = [
    about.hang && section("Where it hung", html`<pre class="panel output">${about.hang}</pre>`),
    found.facts && html`<section class="facts">${found.facts.map(fact)}</section>`,
    ...[...Map.groupBy(found.changes ?? [], (row) => row.case)].map(([name, rows]) =>
      variants(name, rows),
    ),
    found.program_changes && replays(found.program_changes),
    found["failed trials"] &&
      section(
        "Runs that failed",
        found["failed trials"].map(
          (row) => html`<p class="bad">
            <b>${row.variant}</b> ${row.error} <a href=${address(open.name, { view: "output", trial: row.trial })}>see its output</a>
          </p>`,
        ),
      ),
    bad.length &&
      section(
        "Do not trust this recording yet",
        bad.map(
          (row) => html`<p class="bad"><b>${row.check} ${shown(row.value)}</b> ${row.meaning}</p>`,
        ),
      ),
    costs &&
      section(
        "Where the time of one replay goes",
        costBars(costs),
        html`<a href=${asks("costs(per := 'op')")}>Every op, and what could be saved</a>`,
      ),
    found["tables of the command"] &&
      section(
        "The command measured",
        html`<p class="chips">${found["tables of the command"].map((row) => html`<a href=${asks(row.name)}>${row.name}</a>`)}</p>`,
      ),
    about.expired &&
      html`<p class="quiet">The device records expired, because nobody opened the flight for some days. The rest stays.</p>`,
    notes.length > 0 && html`<p><a href=${asks("health")}>How exact the recording is</a></p>`,
  ].filter(Boolean);
  if (parts.length) return parts;
  return [
    html`<p class="quiet">Nothing was measured. Use --record 1 to see what the chips do.</p>`,
    ...(await output({})),
  ];
}

const fact = (row) =>
  html`<a href=${asks(row.read_more)}><span>${row.fact}</span><b>${duration(row.ms)}</b><small>${row.context}</small></a>`;

/** Two colors say whether an op computes or waits for data. */
function costBars(rows) {
  const color = (row) =>
    ({ compute: COLORS[0], data: COLORS[1] })[row.limited_by.split(":")[0]] ?? COLORS[5];
  const bar = (row) => html`<div title=${`${row.ops} ops, limited by ${row.limited_by}`}>
    <span>${row.what}</span>
    <i><i style=${`width:${(100 * row.us) / rows[0].us}%;background:${color(row)}`}></i></i>
    <b>${duration(row.us / 1000)}</b>
    <small>${row.pct.toFixed(0)}%</small>
  </div>`;
  const kinds = new Map(rows.map((row) => [row.limited_by.split(":")[0], color(row)]));
  return html`<div class="panel bars">${rows.map(bar)}${legend([...kinds].map(([kind, paint]) => [`limited by ${kind}`, paint]))}</div>`;
}

const legend = (items) =>
  html`<p class="legend">${items.map(([text, paint]) => html`<span>${paint && html`<i style=${`background:${paint}`}></i>`}${text}</span>`)}</p>`;

/** Changes to the left when faster and to the right when slower, over how far apart equal runs are. */
function changeBars(rows, spread, ...items) {
  const most = Math.max(spread, ...rows.map((row) => Math.abs(row.ms))) || 1;
  const at = (ms) => 50 + (46 * ms) / most;
  const bar = ({ name, ms, pct, more, href, title }) => {
    const sign = ms > 0 ? "+" : "−";
    const kind = Math.abs(ms) <= spread ? "even" : ms > 0 ? "slower" : "faster";
    const [from, to] = [at(Math.min(0, ms)), at(Math.max(0, ms))];
    return html`<a href=${href} title=${title}>
      <span>${name}</span>
      <i>
        <em style=${`left:${at(-spread)}%;width:${at(spread) - at(-spread)}%`}></em>
        <i class=${kind} style=${`left:${from}%;width:${Math.max(0.4, to - from)}%`}></i>
      </i>
      <b class=${kind}>${ms ? sign + duration(Math.abs(ms)) : "0"}</b>
      <small>${[pct && `${sign}${Math.abs(pct).toFixed(1)}%`, more].filter(Boolean).join(", ")}</small>
    </a>`;
  };
  return html`<div class="panel bars changes">${rows.map(bar)}${legend([["Left is faster, right is slower."], ...items])}</div>`;
}

function variants(name, rows) {
  const { base_ms, base_spread_ms: spread } = rows[0];
  const line = (row) => ({
    name: row.variant,
    ms: row.change_ms,
    pct: row.change_pct,
    more: row.output !== "same" && `output ${row.output}`,
    title: "The time of every step",
    href: asks(
      `FROM steps WHERE "case" = ${quoted(name)} AND variant IN ('base', ${quoted(row.variant)})`,
    ),
  });
  return section(
    `A step takes ${duration(base_ms)}${name ? ` with ${name}` : ""}. Each variant changes that by`,
    changeBars(rows.map(line), spread, [
      `Runs of the same base are ${duration(spread)} apart.`,
      "var(--bar)",
    ]),
  );
}

/** The replay that each variant changed most. The chip's own clock leaves out the noise of the host. */
function replays(changes) {
  const most = Map.groupBy(
    changes.filter((row) => row.program === "replay"),
    (row) => row.variant,
  );
  const rows = [...most.values()].map(([row]) => row);
  const spread = Math.max(...rows.map((row) => row.base_spread_us)) / 1e3;
  const line = (row) => ({
    name: row.variant,
    ms: row.change_us / 1e3,
    pct: (100 * row.change_us) / row.base_us,
    more: `chip ${row.chip}`,
    title: "The programs that changed",
    href: asks(`FROM program_changes WHERE variant = ${quoted(row.variant)}`),
  });
  return (
    rows.length > 0 &&
    section(
      "On the card, one replay changes by",
      changeBars(rows.map(line), spread, [
        `Runs of the same base are ${duration(spread)} apart.`,
        "var(--bar)",
      ]),
    )
  );
}

async function output({ trial }) {
  const text = await get(`/api/${open.name}/output${trial ? `?trial=${trial}` : ""}`);
  if (!text)
    return [
      html`<p class="quiet">No output was kept, because the command printed to a terminal or printed nothing.</p>`,
    ];
  const command = `tt-pilot logs ${open.name}${trial ? ` --trial ${trial}` : ""}`;
  open.shown = () => open.work.scrollTo(0, open.work.scrollHeight);
  return [
    html`<pre class="panel output">${text}</pre>`,
    html`<code class="quiet">${command}</code>`,
  ];
}

/** The busiest trace of two flights, and its parts. */
async function compare({ base, by = "label", chip = "0" }) {
  const choose = (name, value, title, options) => {
    const change = (event) =>
      go(
        address(open.name, {
          view: "compare",
          ...(base && { base }),
          by,
          chip,
          [name]: event.target.value,
        }),
      );
    const box = html`<select aria-label=${title} onchange=${change}>${options.map(([key, text]) => html`<option value=${key}>${text}</option>`)}</select>`;
    box.value = value;
    return box;
  };
  const others = flights.filter(
    (flight) =>
      flight.recorded &&
      String(flight.flight) !== open.name &&
      flight.project === open.about.project,
  );
  const first = others.length
    ? "Choose a flight to compare with"
    : "No other recorded flight of this project";
  const names = others.map((flight) => [
    flight.flight,
    `${flight.flight}  ${(flight.note || flight.command).slice(0, 70)}`,
  ]);
  const top = html`<div class="row">
    ${choose("base", base ?? "", "Compare with", [["", first], ...names])}
    ${choose("by", by, "Rows", [
      ["label", "by kind of op"],
      ["op", "by op"],
      ["scope", "by layer"],
    ])}
    ${choose("chip", chip, "Chip", [
      ["0", "chip 0"],
      ["1", "chip 1"],
    ])}
  </div>`;
  if (!base) return [top];
  let rows;
  try {
    rows = await get(`/api/${open.name}/compare?${new URLSearchParams({ base, by, chip })}`);
  } catch (error) {
    return [top, html`<p class="bad">${error.message}</p>`];
  }
  const [whole, ...changed] = rows;
  const slower = whole.change_us > 0;
  const more = (row) => {
    if (row.change_us == null) return "unknown";
    if (row.base_us === row.new_us) return "";
    return row.base_us === 0 ? "new" : row.new_us === 0 ? "gone" : "";
  };
  const line = (row) => ({
    name: row.name,
    ms: (row.change_us ?? 0) / 1000,
    pct: row.change_pct,
    more: more(row),
    title: `${shown(row.base_us)} µs before, ${shown(row.new_us)} µs now`,
  });
  return [
    top,
    html`<h2>
      One replay takes ${duration(whole.new_us / 1000)}, ${duration(Math.abs(whole.change_us) / 1000)} ${slower ? "more" : "less"} than in flight
      ${base} (${slower ? "+" : "−"}${Math.abs(whole.change_pct).toFixed(1)}%)
    </h2>`,
    changeBars(changed.map(line), 0),
    html`<p class="quiet">
      This compares the busiest trace of each flight. Two runs of the same code differ too, so look at the difference between equal flights first.
    </p>`,
    html`<code class="quiet">tt-pilot compare ${base} ${open.name} --by ${by} --chip ${chip}</code>`,
  ];
}

// -- the data: the questions that a flight can answer, or the answer to one ----------------------

const TOPICS = {
  command: "Measured by the command",
  flights: "All flights",
  compare: "Comparison",
  costs: "Where time goes",
  serving: "Requests",
  ops: "On the chips",
  host: "On the host",
  registers: "Power and traffic",
  health: "Can I trust it?",
  timeline: "Timeline",
  summary: "Summary",
  columns: "Reference",
};
const titleOf = (table) => (table.topic === "command" ? table.name : table.question);

async function data({ sql, row }) {
  open.tables ??= await get(`/api/${open.name}/tables`);
  return sql ? answer(sql, row) : questions();
}

async function questions() {
  const lists = html`<div class="questions"></div>`;
  const link = (table) => html`<a href=${asks(table.name + (table.parameters.length ? "()" : ""))}>
    ${titleOf(table)} ${table.topic !== "command" && html`<code>${table.name}</code>`}
  </a>`;
  const show = (text) => {
    const fits = (table) =>
      [table.name, table.question, ...table.columns]
        .join(" ")
        .toLowerCase()
        .includes(text.toLowerCase());
    const topics = Map.groupBy(
      open.tables.filter((table) => !table.empty && fits(table)),
      (table) => table.topic,
    );
    const known = Object.entries(TOPICS).filter(([topic]) => topics.has(topic));
    lists.replaceChildren(
      ...known.map(([topic, title]) => section(title, topics.get(topic).map(link))),
    );
  };
  show("");
  const missing = open.tables.filter((table) => table.empty).map((table) => table.name);
  return [
    html`<div class="row">
      <input type="search" placeholder="Find a question, table or column" aria-label="Find a question, table or column" oninput=${(event) => show(event.target.value)} />
      <details class="sql"><summary>Ask with SQL</summary>${askBox("")}</details>
    </div>`,
    lists,
    await trail(),
    missing.length && html`<p class="quiet">Nothing here for ${missing.join(", ")}</p>`,
  ];
}

const query = (sql, keep = false) =>
  get(`/api/${open.name}/query?${new URLSearchParams({ sql, ...(keep && { keep: 1 }) })}`);

/** The questions that people and agents asked, to follow an investigation or go on with it. */
async function trail() {
  if (open.tables.find((table) => table.name === "queries").empty) return null;
  const all = open.name === "all";
  const found = await query(
    `SELECT asked_realtime_ns, "by", sql, row_count, error, ${all ? "flight" : "NULL"} FROM queries ORDER BY asked_realtime_ns DESC LIMIT 20`,
  );
  const line = ([asked, by, sql, count, error, flight]) => html`<tr>
    <td class="quiet">${time.format(new Date(Number(asked) / 1e6))}</td>
    <td>${by || "you"}${all && `, flight ${flight}`}</td>
    <td class="wide"><a href=${asks(sql, flight ?? open.name)}><code>${sql}</code></a></td>
    <td class=${error ? "bad" : "quiet"}>${error ? "failed" : `${count} rows`}</td>
  </tr>`;
  return section(
    "Asked before",
    html`<div class="panel"><table>${found.rows.map(line)}</table></div>`,
  );
}

function askBox(sql) {
  const run = () => {
    open.typed = true;
    go(asks($("textarea", box).value.trim()));
  };
  const key = (event) => event.key === "Enter" && (event.ctrlKey || event.metaKey) && run();
  const box = html`<div class="ask">
    <textarea aria-label="SQL" placeholder="SELECT …" spellcheck="false" rows=${Math.min(12, Math.max(3, sql.split("\n").length))} value=${sql} onkeydown=${key}></textarea>
    <button class="primary" onclick=${run}>Ask</button>
    <small class="quiet">or Ctrl+Enter</small>
  </div>`;
  return box;
}

async function answer(sql, row) {
  const table = open.tables.find((item) => sql === item.name || sql === `${item.name}()`);
  const command = `tt-pilot query ${open.name} ${/^\w+$/.test(sql) ? sql : `'${sql.replaceAll("'", `'\\''`)}'`}`;
  const keep = open.typed;
  open.typed = false;
  const found = await query(sql, keep);
  const copy = (event) =>
    navigator.clipboard.writeText(command).then(() => (event.target.textContent = "Copied"));
  if (row != null && found.rows[row]) open.shown = () => inspect(found, Number(row), sql);
  return [
    html`<a href=${address(open.name, { view: "data" })}>← All questions</a>`,
    table && html`<h2>${table.question}</h2>`,
    table && html`<p class="quiet">${table.details}</p>`,
    html`<div class="row">
      <details class="sql" open=${!table}><summary>SQL</summary>${askBox(sql)}</details>
      <span class="push quiet">${found.more && "The first "}${found.rows.length} row${found.rows.length !== 1 && "s"}</span>
      <button onclick=${copy}>Copy command</button>
    </div>`,
    result(found, sql),
  ];
}

// -- a result ------------------------------------------------------------------------------------

// Names of things that a row belongs to. The same name means the same thing in every table, so they lead from one table to
// another. A column that a command brought leads on as well when another table has it.
const PLACES = ["session", "pid", "chip"];
const KEYS = [
  ...PLACES,
  "trace",
  "replay",
  "call",
  "program",
  "engine_step",
  "request",
  "scope",
  "label",
  "trial",
  "variant",
  "round",
  "case",
  "flight",
];
const isKey = (name) =>
  KEYS.includes(name) ||
  open.tables.some(
    (table) =>
      table.topic === "command" &&
      table.columns.includes(name) &&
      open.tables.some((other) => other !== table && other.columns.includes(name)) &&
      !/(_ns|_ms|_us|_s|_pct)$/.test(name),
  );

function result(found, sql) {
  if (!found.rows.length) return [html`<p class="quiet">No rows.</p>`];
  const { rows } = found;
  const columns = found.columns.map((name, i) => {
    const numeric =
      rows.some((row) => typeof row[i] === "number") &&
      rows.every((row) => row[i] == null || typeof row[i] === "number");
    const moments = numeric && isMoment(name);
    const measures =
      numeric &&
      !moments &&
      /_(ms|us|pct|ns|s|share)$|^(ms|us|ns|seconds)$/.test(name) &&
      !/submitted_ns|realtime_ns|^at_/.test(name);
    const largest = measures && Math.max(...rows.map((row) => Math.abs(row[i] ?? 0)));
    return { name, numeric, moments, largest };
  });
  const cell = (
    value,
    { numeric, moments, largest },
  ) => html`<td class=${numeric && "num"} title=${(typeof value === "string" || moments) && value}
    style=${largest && `--share:${(100 * Math.abs(value ?? 0)) / largest}%`}>${moments && value != null ? moment(value) : shown(value)}</td>`;
  const lines = rows.map(
    (row, number) => html`<tr aria-selected="false" data-row=${number} tabindex="0"
      onclick=${() => inspect(found, number, sql)}
      onkeydown=${(event) => event.key === "Enter" && inspect(found, number, sql)}>${row.map((value, i) => cell(value, columns[i]))}</tr>`,
  );
  const sort = (i) => (event) => {
    const head = event.target.closest("th");
    const before = head.getAttribute("aria-sort");
    const down = before ? before === "ascending" : columns[i].numeric;
    for (const other of head.parentNode.children) other.removeAttribute("aria-sort");
    head.setAttribute("aria-sort", down ? "descending" : "ascending");
    lines.sort((a, b) => {
      const [x, y] = [a, b].map((line) => rows[line.dataset.row][i]);
      if (x == null || y == null) return (x == null) - (y == null); // unknown stays last
      return (x < y ? -1 : x > y ? 1 : 0) * (down ? -1 : 1);
    });
    head.closest("table").tBodies[0].replaceChildren(...lines);
  };
  const heads = columns.map(
    ({ name, numeric }, i) => html`<th class=${numeric && "num"}>
      <button title=${found.meanings[i] ?? "The SQL names this column"} onclick=${sort(i)}>${name}</button>
    </th>`,
  );
  return [
    plot(found, columns),
    html`<div class="panel result"><table><thead><tr>${heads}</tr></thead><tbody>${lines}</tbody></table></div>`,
  ];
}

/** Everything about one row, and where it leads. */
function inspect({ columns, meanings, rows }, number, sql) {
  const row = rows[number];
  const value = (name) => row[columns.indexOf(name)];
  for (const line of open.work.querySelectorAll(".result tbody tr"))
    line.setAttribute("aria-selected", line.dataset.row === String(number));
  history.replaceState(null, "", address(open.name, { view: "data", sql, row: number }));

  const all = open.name === "all";
  const [flight, trial] = [all && value("flight"), !all && value("trial")];
  const others = all ? [] : open.tables.filter((table) => !table.empty && !table.parameters.length);
  const known = all
    ? []
    : columns.filter(
        (name) => isKey(name) && value(name) != null && typeof value(name) !== "object",
      );
  const related = others
    .map((table) => ({ table, shared: known.filter((name) => table.columns.includes(name)) }))
    .filter(({ shared }) => shared.some((name) => !PLACES.includes(name)))
    .sort((a, b) => b.shared.length - a.shared.length)
    .map(({ table, shared }) => {
      const where = shared.map((name) => `"${name}" = ${quoted(value(name))}`).join(" AND ");
      return html`<li><a href=${asks(`SELECT * FROM "${table.name}" WHERE ${where}`)} title=${`${table.name}, same ${shared.join(", ")}`}>${titleOf(table)}</a></li>`;
    });

  const begin = value("start_ns") ?? value("time_ns");
  const end = value("end_ns") ?? begin;
  const during = (table) => {
    if (table.columns.includes("start_ns") && table.columns.includes("end_ns"))
      return `start_ns <= ${end} AND end_ns >= ${begin} ORDER BY start_ns`;
    return (
      table.columns.includes("time_ns") && `time_ns BETWEEN ${begin} AND ${end} ORDER BY time_ns`
    );
  };
  const meanwhile = (begin == null ? [] : others)
    .filter(during)
    .map(
      (table) =>
        html`<li><a href=${asks(`SELECT * FROM "${table.name}" WHERE ${during(table)}`)} title=${table.name}>${titleOf(table)}</a></li>`,
    );
  const second = (ns) => Math.max(0, (ns - open.about.started_ns) / 1e9).toFixed(6);
  const margin = (end - begin) * 0.2 + 1e6;
  const timeline =
    begin != null &&
    open.about?.recorded &&
    `/${open.name}/timeline?from=${second(begin - margin)}&to=${second(end + margin)}`;

  const detail = (name, i) => html`<div>
    <dt>${name}</dt>
    <dd>${row[i] == null ? "unknown" : typeof row[i] === "object" ? JSON.stringify(row[i], null, 1) : String(row[i])}${isMoment(name) && row[i] != null && html`<span class="quiet">  ${moment(row[i])}</span>`}</dd>
    ${meanings[i] && html`<dd class="means">${meanings[i]}</dd>`}
  </div>`;
  open.side.hidden = false;
  open.side.replaceChildren(
    html`<div class="row"><h2>Row ${number + 1}</h2><button class="link push" onclick=${() => (open.side.hidden = true)}>Close</button></div>`,
    ...[
      flight && html`<a href=${`/${flight}`}>Open flight ${flight}</a>`,
      trial &&
        html`<a href=${address(open.name, { view: "output", trial })}>Output of trial ${trial}</a>`,
      timeline && html`<a href=${timeline} target="_blank">Open this moment in the timeline ↗</a>`,
      related.length > 0 &&
        html`<section><h3>The same ${known.filter((name) => !PLACES.includes(name)).join(", ")}</h3><ul>${related}</ul></section>`,
      meanwhile.length > 0 &&
        html`<section><h3>At the same time</h3><ul>${meanwhile}</ul></section>`,
    ].filter(Boolean),
    html`<dl>${columns.map(detail)}</dl>`,
  );
}

// -- a plot --------------------------------------------------------------------------------------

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

/** Draw a measurement over time or steps, with one color per chip or variant. */
function plot(found, columns) {
  const names = found.columns;
  const varies = (name, least) =>
    new Set(found.rows.map((row) => row[names.indexOf(name)])).size >= least;
  const numbers = columns.filter((column) => column.numeric).map((column) => column.name);
  const xs = numbers.filter(
    (name) => (AXES.includes(name) || /step|round|epoch|iteration/.test(name)) && varies(name, 3),
  );
  const ys = numbers.filter(
    (name) =>
      !AXES.includes(name) &&
      !KEYS.includes(name) &&
      !/_ns$|_cycle$|^next_/.test(name) &&
      varies(name, 2),
  );
  if (!ys.length || !xs.length) return null;
  const choose = (options, label, preferred) => {
    const box = html`<select aria-label=${label} onchange=${draw}>${options.map((name) => html`<option>${name}</option>`)}</select>`;
    box.value = preferred ?? options[0];
    return box;
  };
  const y = choose(
    ys,
    "Vertical axis",
    ys.find((name) => /^(ms|ns|us|loss|total_ms|step_ms)$/.test(name)),
  );
  const x = choose(
    xs,
    "Horizontal axis",
    AXES.find((name) => xs.includes(name)),
  );
  const groups = ["variant", "chip"].filter((name) => names.includes(name));
  const picture = html`<div></div>`;
  function draw() {
    const [xi, yi] = [names.indexOf(x.value), names.indexOf(y.value)];
    const points = found.rows.filter((row) => row[xi] != null && row[yi] != null);
    const series = Map.groupBy(points, (row) =>
      groups.map((name) => `${name} ${row[names.indexOf(name)]}`).join(", "),
    );
    const kinds = [...series.keys()].sort();
    const [width, height, left] = [Math.max(360, picture.clientWidth), 200, 70];
    const scale = (i, from, to) => {
      const values = points.map((row) => row[i]);
      const [low, high] = [Math.min(...values), Math.max(...values)];
      return { low, high, at: (value) => from + ((value - low) / (high - low || 1)) * (to - from) };
    };
    const [across, up] = [scale(xi, left, width - 12), scale(yi, height - 24, 16)];
    const label = (value) => (isMoment(x.value) ? moment(value, 3) : shown(value));
    const line = (value) =>
      html`<svg><line x1=${left} x2=${width - 12} y1=${up.at(value)} y2=${up.at(value)} /><text x=${left - 6} y=${up.at(value) + 4} text-anchor="end">${shown(value)}</text></svg>`;
    const dot = (row) => {
      const color = COLORS[kinds.findIndex((kind) => series.get(kind).includes(row))];
      return (
        color &&
        html`<svg><circle cx=${across.at(row[xi])} cy=${up.at(row[yi])} r="2.4" fill=${color} fill-opacity=".75" onclick=${() => inspect(found, found.rows.indexOf(row), place().sql)}><title>${x.value} ${label(row[xi])}, ${y.value} ${shown(row[yi])}</title></circle></svg>`
      );
    };
    const parts = [...[up.low, (up.low + up.high) / 2, up.high].map(line), ...points.map(dot)]
      .filter(Boolean)
      .flatMap((svg) => [...svg.childNodes]);
    const more = kinds.length > COLORS.length && [
      `and ${kinds.length - COLORS.length} more in the table`,
    ];
    picture.replaceChildren(
      html`<svg class="plot" viewBox=${`0 0 ${width} ${height}`} role="img" aria-label=${`${y.value} over ${x.value}`}>
        ${parts}
        <text x=${left} y=${height - 6}>${label(across.low)}</text>
        <text x=${width - 12} y=${height - 6} text-anchor="end">${label(across.high)}</text>
      </svg>`,
      groups.length
        ? legend(
            [...kinds.slice(0, COLORS.length).map((kind, i) => [kind, COLORS[i]]), more].filter(
              Boolean,
            ),
          )
        : "",
    );
  }
  new ResizeObserver(() => requestAnimationFrame(draw)).observe(picture);
  return html`<section class="panel draw"><div class="row quiet">${y} over ${x}</div>${picture}</section>`;
}

// -- keep up with the card -----------------------------------------------------------------------

async function refresh() {
  if (document.hidden) return;
  try {
    await loadFlights();
  } catch (error) {
    $("#card").replaceChildren(
      html`<span class="bad">The server does not answer: ${error.message}</span>`,
    );
  }
  const now = flights.find((flight) => String(flight.flight) === open.name);
  if (open.about && now && now.state !== open.about.state) {
    open = {}; // it started or ended, so it has new tables
    route();
  } else if (now?.state === "running" && !open.about?.hang && $(".output", open.work)) {
    $(".output", open.work).textContent = await get(`/api/${open.name}/output`);
  }
}

// Arrow keys go through the rows while the panel shows each of them. Slash goes to the search.
document.addEventListener("keydown", (event) => {
  if (event.target.closest("input, textarea, select")) return;
  const step = { ArrowDown: "nextElementSibling", ArrowUp: "previousElementSibling" }[event.key];
  const row = step && $("tr[aria-selected=true]", open.work)?.[step];
  if (row) {
    row.click();
    row.scrollIntoView({ block: "nearest" });
  } else if (event.key === "/") search.focus();
  else if (event.key === "Escape" && open.side) open.side.hidden = true;
  else return;
  event.preventDefault();
});

setInterval(refresh, 3000);
await loadFlights();
await route();
