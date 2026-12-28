# Maintenance recipes. Running and comparing workloads is the tt-pilot command.

set minimum-version := "1.58.0"

set unstable
set default-list
set ignore-comments

[unix]
set shell := ["bash", "-euo", "pipefail", "-c"]

# Format Python, the justfile, and everything oxfmt supports, including TOML
[group("verify")]
[parallel]
fmt: _oxfmt (_ruff "format") _just-fmt

# Format, then apply automatic lint fixes
[group("verify")]
fix: fmt (_ruff "check" "--fix")

# Build the browser bundled with tt-pilot
[group("web")]
build:
    bun run --bun vite build

# Typecheck Python and Svelte
[group("verify")]
typecheck:
    bun run --bun svelte-check --fail-on-warnings
    uv run pyrefly check --progress-bar=no --output-format=min-text

# Lint Python, TOML against its schemas, and the CI workflows
[group("verify")]
[parallel]
lint: (_ruff "check" "--output-format=concise") _actionlint (_zizmor "--offline" ".github/workflows") _stylelint
    bun run --bun eslint web --max-warnings 0
    tombi --quiet lint

# Run the unit tests, which need no device
[group("verify")]
test:
    uv run pytest --quiet --numprocesses 6

# Check browser layout with synthetic data in headless Chromium
[group("verify")]
layout:
    bun tests/layout.js

# Check formatting, types, lint and browser layout without changing files
[group("verify")]
[parallel]
check: (_oxfmt "--check") (_ruff "format" "--check") (_just-fmt "--check") typecheck lint layout

# Run every source-preserving gate
[group("verify")]
[parallel]
ci: check test

# Use the latest oxfmt release because formatting needs no project dependencies.
_oxfmt *args:
    bunx oxfmt@latest {{ args }}

_ruff *args:
    uv run ruff --quiet {{ args }}

# actionlint has no quiet flag and stays silent on a clean run.
_actionlint *args:
    actionlint {{ args }}

_zizmor *args:
    zizmor --quiet {{ args }}

_just-fmt *args:
    just --fmt {{ args }}

_stylelint:
    bun run --bun stylelint web/*.css
