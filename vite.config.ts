import { defineConfig } from "vite";
import { svelte } from "@sveltejs/vite-plugin-svelte";

export default defineConfig({
  root: "web",
  plugins: [svelte()],
  build: { outDir: "../src/tt_pilot/web/app", emptyOutDir: true },
});
