import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import { svelte } from "@sveltejs/vite-plugin-svelte";
export default defineConfig({
  root: "web",
  plugins: [svelte()],
  server: {
    proxy: {
      "/api": "http://127.0.0.1:9003",
      "/static": "http://127.0.0.1:9003",
      "/perfetto": "http://127.0.0.1:9003",
      "^/\\d+/timeline": "http://127.0.0.1:9003",
    },
  },
  build: {
    outDir: "../src/tt_pilot/web",
    emptyOutDir: false,
    rolldownOptions: {
      input: fileURLToPath(new URL("./web/main.js", import.meta.url)),
      output: { entryFileNames: "app.js" },
    },
  },
});
