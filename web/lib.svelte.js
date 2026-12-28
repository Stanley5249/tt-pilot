// What all pages share: the address, the server and how values look.

/** The address is the only state that a page must not lose, so back, forward and a sent link all work. */
export const address = $state(read());

function read() {
  const [names = "", tab = ""] = location.pathname.slice(1).split("/");
  return { names: decodeURIComponent(names), tab, query: location.search };
}

/** The colors, as the button on top chose them. index.html sets them before the first paint. */
export const colors = $state({ theme: document.documentElement.dataset.theme });

/** Perfetto is another page of this server. It gets the same colors when it opens, and no banner about cookies it never sets. */
function share() {
  const settings = JSON.parse(localStorage.getItem("perfettoSettings") ?? "{}");
  localStorage.setItem("perfettoSettings", JSON.stringify({ ...settings, theme: colors.theme }));
  localStorage.setItem("cookieAck", "true");
}
share();

export function turn() {
  colors.theme = colors.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = colors.theme;
  localStorage.setItem("theme", colors.theme);
  share();
}

// Another browser tab of ours changed the colors.
addEventListener(
  "storage",
  ({ key, newValue }) => key === "theme" && newValue && newValue !== colors.theme && turn(),
);

addEventListener("popstate", () => Object.assign(address, read()));

/** Go to a page. `replace` changes the present one, so that back leaves it. */
export function go(path, { replace = false } = {}) {
  if (path !== location.pathname + location.search)
    history[replace ? "replaceState" : "pushState"](null, "", path);
  Object.assign(address, read());
}

/** Follow links of our own pages without loading the page again. */
export function follow(event) {
  const link = event.target.closest?.("a[href^='/']");
  if (!link || link.target || event.button || event.ctrlKey || event.metaKey || event.shiftKey)
    return;
  event.preventDefault();
  go(link.getAttribute("href"));
}

export function link(names, tab = "", query = {}) {
  const text = new URLSearchParams(
    Object.entries(query).filter(([, value]) => value != null && value !== ""),
  ).toString();
  return `/${names}${tab && `/${tab}`}${text && `?${text}`}`;
}

export async function get(path, options) {
  const answer = await fetch(`/api/${path}`, options);
  if (!answer.ok) throw new Error(await answer.text());
  const json = answer.headers.get("content-type")?.includes("json");
  return json ? answer.json() : answer.text();
}

export function duration(seconds) {
  if (seconds == null) return "";
  if (seconds < 60) return `${seconds.toFixed(1)} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min ${String(Math.floor(seconds % 60)).padStart(2, "0")} s`;
  return `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, "0")} min`;
}

const OURS =
  /^(?:run|record)\s+((?:(?:--cold|--(?:timeout|record|disk-mb|tree)[ =]\S+)\s+)*)(?:--\s+)?/;
/** What a command runs, and how: from its first long option on, then our own options. Folders would hide both. */
export function brief(command) {
  const ours = OURS.exec(command)?.[1].trim();
  const text = command.replace(OURS, "").replace(/(^|\s|')\/[^\s']*\/(?=[^\s'/])/g, "$1.../");
  const at = text.search(/\s--[a-z]/);
  const [what, how] = at < 0 ? [text, ""] : [text.slice(0, at), text.slice(at)];
  return [what, ours ? `${how} (${ours})` : how];
}

/** A short local time, with the year only when it is another one. */
export function moment(text) {
  if (!text) return "";
  const [day, clock] = text.split(" ");
  const year = String(new Date().getFullYear());
  return `${day.startsWith(year) ? day.slice(5) : day} ${clock.slice(0, 8)}`;
}

const NUMBER = /^(TINYINT|SMALLINT|INTEGER|BIGINT|HUGEINT|U\w*INT\w*|FLOAT|DOUBLE|DECIMAL.*)$/;
export const isNumber = (type) => NUMBER.test(type ?? "");

/** Show a value of a query as DuckDB gave it, except that a long fraction ends after six digits. */
export function show(value) {
  if (value == null) return "NULL";
  if (typeof value === "number" && !Number.isInteger(value))
    return Math.abs(value) >= 1e-3 && Math.abs(value) < 1e9
      ? value
          .toFixed(Math.max(0, 5 - Math.floor(Math.log10(Math.abs(value)))).toString())
          .replace(/\.?0+$/, "")
      : String(value);
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}
