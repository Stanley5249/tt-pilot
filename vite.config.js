import { svelte } from "@sveltejs/vite-plugin-svelte";
import { defineConfig } from "vite";

// The result is committed, so that tt-pilot installs without a JavaScript toolchain. The Perfetto viewer beside it stays.
const server = "http://127.0.0.1:9002";

export default defineConfig({
  root: "web",
  plugins: [svelte()],
  server: { proxy: { "/api": server, "/perfetto/": server } },
  build: {
    outDir: "../src/tt_pilot/web",
    emptyOutDir: false,
    chunkSizeWarningLimit: 2000,
    rolldownOptions: {
      output: {
        entryFileNames: "assets/app.js",
        assetFileNames: ({ names }) =>
          names[0].endsWith(".css") ? "assets/app.css" : "assets/[name][extname]",
      },
    },
  },
});
