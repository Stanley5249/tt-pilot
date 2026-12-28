import { read } from "./api";

export class LazyRequest<T> {
  data = $state.raw<T>();
  busy = $state(false);
  error = $state("");

  async load(path: string) {
    if (this.busy || this.data !== undefined) return;
    this.busy = true;
    this.error = "";
    try {
      this.data = await read<T>(path);
    } catch (e) {
      this.error = e instanceof Error ? e.message : String(e);
    } finally {
      this.busy = false;
    }
  }
}
