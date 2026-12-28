export type Flight = {
  flight: number;
  project: string;
  directory: string;
  repository: string | null;
  note: string | null;
  command: string;
  title: string;
  started: number;
  started_ns: number;
  seconds: number;
  status: string;
  recorded: boolean;
  hung: boolean;
  result: string;
  slowest: string;
  moments:
    | {
        chip: number | null;
        what: string;
        ms: number;
        usual_ms: number | null;
        start_ns: number;
        end_ns: number;
      }[]
    | null;
};
export type EventRow = {
  id: number;
  command_id: string;
  started: number;
  kind: string;
  source: string | null;
  agent: string | null;
  action: string | null;
  request: string | null;
  sql: string | null;
  error: string | null;
  exit_code: number | null;
  flight: string | null;
  elapsed_ms: number | null;
  row_count: number | null;
};
export type Result = { columns: string[]; rows: unknown[][]; more: boolean };
export type Query = Result & {
  view: string;
  warnings: { check: string; value: number; meaning: string; grade: string }[];
  catalog: { name: string; question: string; details: string; parameters: string[] }[];
  meanings: (string | null)[];
  started: number;
  headline: string;
};
export async function read<T>(path: string): Promise<T> {
  const response = await fetch(path);
  if (!response.ok) throw new Error((await response.text()) || response.statusText);
  return response.json();
}
export function interval(id: number, started: number, start: number, end: number) {
  const margin = Math.max(5e6, (end - start) / 2);
  const at = (ns: number) => Math.max(0, ns - started) / 1e9;
  return "/" + id + "?from=" + at(start - margin) + "&to=" + at(end + margin);
}
export function duration(ms: number) {
  if (ms >= 60000) return Math.floor(ms / 60000) + " min " + Math.floor((ms / 1000) % 60) + " s";
  return ms >= 1000 ? (ms / 1000).toFixed(1) + " s" : ms.toFixed(1) + " ms";
}
export function format(value: unknown) {
  if (value == null) return "NULL";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}
export const params = new URLSearchParams(location.search);
