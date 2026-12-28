import js from "@eslint/js";
import svelte from "eslint-plugin-svelte";
import ts from "typescript-eslint";
import { defineConfig } from "eslint/config";
export default defineConfig(
  js.configs.recommended,
  ts.configs.recommended,
  svelte.configs.recommended,
  {
    files: ["**/*.svelte", "**/*.svelte.ts"],
    rules: { "no-undef": "off" },
    languageOptions: { parserOptions: { parser: ts.parser } },
  },
);
