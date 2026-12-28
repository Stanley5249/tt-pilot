# Flight browser

Run `uv run tt-pilot serve` to inspect flights. The wheel includes the built browser and Perfetto. Only developers changing the browser need Bun.

## Build

Edit [web](../web), run `bun install` and `bun run --bun playwright install chromium --only-shell` once, then run `just build` after changes. Refresh the page. Include the generated [app](../src/tt_pilot/web/app) in the same change so a Git install works offline after installation. CI rebuilds the app and checks for differences. Keep the Svelte and Lucide licenses beside it.

[Starlette](../src/tt_pilot/server.py) serves the same entry point for Flights, History and individual flights. Use ordinary links and preserve the selected query in the URL. Perfetto needs a separate tab because timeline navigation changes browser history.

## Design

Flights and History share a toolbar and a compact table. Use native controls and Lucide icons with text. Expand SQL and saved results in place. Keep wide tables inside their own scrolling area.

Keep the measurements in DuckDB. Start a flight with the longest wait for a first token when available, then show the work and counters for each chip separately. Otherwise show the longest waits from `moments`. Include the CLI query and a link to the measured interval. Keep missing values distinct from zero.

Use [theme.css](../web/theme.css) for tokens, [base.css](../web/base.css) for native elements, [layout.css](../web/layout.css) for page geometry and [components.css](../web/components.css) for shared components. Name classes for their role. Use `data-type="number"` for numeric cells and `aria-current` for navigation.

- Follow the system theme. Use graphite for actions and neutral text for measurements. Reserve violet for focus, active navigation and selection. Pair error colors with text.
- Use system type at 12, 13, 14, 16 or 20 px and weights 400, 500 or 600. Use monospace for commands, SQL and identifiers. Right-align numbers with tabular digits.
- Space elements by 4, 8, 12, 16, 24 or 32 px. Controls are 32 px high. Use 1 px dividers and square, 4 px or 8 px corners.

Use the `--space-*` tokens for padding, margins and gaps. Use [DataBar](../web/DataBar.svelte) for relative values and keep the number visible. Anchor popovers to their buttons where supported.

Use `disabled` for unavailable actions. To keep focus during a request, use `aria-disabled` and ignore repeat clicks in the handler. Announce progress with `role="status"` and failures with `role="alert"`. [LazyRequest](../web/LazyRequest.svelte.ts) caches a successful response for one saved result or download range. Create a new instance when the range changes.

## Prevent layout shifts

- Keep controls the same size across states. Use color or an inset shadow for selection. Keep the Refresh label while loading so the button cannot push the toolbar onto a second line.
- Let the parent grid allocate the space left after the toolbar and footer wrap. A fixed offset from the viewport height assumes both stay the same height.
- Choose how each column handles long values. Truncate commands with an ellipsis, keep the full command available in the flight, and wrap notes.
- Give each region one scroll container per axis. On Flights and History, scroll the listing and keep the page header in place.

[Stylelint](../.stylelintrc.json) checks state selectors for font, padding and border width changes and rejects explicit heights on `.listing`. Review dynamic labels and column widths in the Svelte source, then check the rendered layout.

## Check an interaction

Run `just layout` for the [Chromium regression tests](../tests/layout.js). The tests build the current source in memory and check every width from 320 to 1920 px with synthetic data. Both `just check` and CI run them.

Check light and dark themes at desktop and narrow widths. Filter flights, expand SQL with the keyboard and refresh History. Keep focus, filters and expanded rows when the same items remain. Try a long command, an empty search and a query with missing values. Open a timed row in Perfetto and prepare a download.

Search All queries by name and question. Check that Enter opens the first match and Escape returns focus to the button when the search is empty. Set To equal to From and verify that both interval actions stop before sending a request.

Simulate a failed download and a failed saved result. Retry each without changing the inputs. Reopen a successful saved result and check that it makes no new request.

## Update Perfetto

Replace [perfetto-ui.zip](../src/tt_pilot/web/perfetto-ui.zip) with the unmodified [release archive](https://github.com/google/perfetto/releases/download/v60.0/perfetto-ui.zip) and update the [license](../src/tt_pilot/web/perfetto-LICENSE) from the same tag. Verify the SHA-256 against the release metadata. For v60.0 it is `394469790515812bf18f7aab2fa155dff529336e812a498d43257e13e9ed7469`.

The server reads assets directly from the archive. Keep the content security policy on the viewer and its workers because the upstream build loads analytics. Verify a local trace opens with the built-in WASM engine and the expected SQL tabs.
