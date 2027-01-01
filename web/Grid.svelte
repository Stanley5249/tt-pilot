<script module>
  import {
    CellStyleModule,
    ClientSideRowModelModule,
    ColumnApiModule,
    ColumnAutoSizeModule,
    createGrid,
    ModuleRegistry,
    NumberFilterModule,
    QuickFilterModule,
    RowApiModule,
    RowSelectionModule,
    ScrollApiModule,
    TextFilterModule,
    themeQuartz,
  } from "ag-grid-community";

  ModuleRegistry.registerModules([
    CellStyleModule,
    ClientSideRowModelModule,
    ColumnApiModule,
    ColumnAutoSizeModule,
    NumberFilterModule,
    QuickFilterModule,
    RowApiModule,
    RowSelectionModule,
    ScrollApiModule,
    TextFilterModule,
  ]);

  const theme = themeQuartz.withParams({
    accentColor: "var(--accent)",
    backgroundColor: "var(--page)",
    foregroundColor: "var(--ink)",
    borderColor: "var(--line)",
    browserColorScheme: "inherit",
    fontFamily: "inherit",
    fontSize: 13,
    headerBackgroundColor: "var(--page)",
    headerTextColor: "var(--quiet)",
    cellFontWeight: 500,
    headerFontWeight: 600,
    rowHeight: 28,
    rowHoverColor: "var(--hover)",
    selectedRowBackgroundColor: "var(--selected)",
    spacing: 6,
    cellHorizontalPadding: 9,
    wrapperBorder: false,
    wrapperBorderRadius: 0,
    columnBorder: false,
    headerColumnResizeHandleColor: "var(--line)",
  });
</script>

<script>
  import { onMount } from "svelte";

  /**
   * columns: AG Grid column definitions. A long text takes the free width with `flex`, and needs `suppressAutoSize` to keep it. id: the column that names a row. A row stays selected while its id exists.
   * plain: without filters, for a short list. whole: as high as its rows, on a page that scrolls. several: whether check boxes select many rows. onopen: called with a row on click or Enter.
   */
  let {
    columns,
    rows,
    id,
    filter = "",
    selected = null,
    several = false,
    plain = false,
    whole = false,
    onopen = undefined,
    onselect = undefined,
    label,
    context = null,
  } = $props();
  let box;
  let grid = $state.raw();

  onMount(() => {
    grid = createGrid(box, {
      theme,
      columnDefs: columns,
      rowData: rows,
      context,
      getRowId: id ? ({ data }) => String(data[id]) : undefined,
      defaultColDef: { resizable: true, sortable: true, filter: !plain, autoHeaderHeight: true, suppressHeaderMenuButton: false },
      enableCellTextSelection: true,
      suppressCellFocus: false,
      suppressFieldDotNotation: true,
      suppressDragLeaveHidesColumns: true,
      domLayout: whole ? "autoHeight" : "normal",
      autoSizeStrategy: { type: "fitCellContents", defaultMaxWidth: 420 },
      rowSelection: several
        ? { mode: "multiRow", checkboxes: true, headerCheckbox: false, enableClickSelection: false }
        : { mode: "singleRow", checkboxes: false, enableClickSelection: false },
      selectionColumnDef: { width: 40, pinned: "left", resizable: false },
      onRowClicked: ({ data, event }) => {
        if (event?.target instanceof Element && getSelection()?.isCollapsed && !event.target.closest("a, input")) {
          onopen?.(data, event);
        }
      },
      onCellKeyDown: ({ data, event }) => {
        if (event instanceof KeyboardEvent && event.key === "Enter") onopen?.(data, event);
      },
      onSelectionChanged: ({ api, source }) => source !== "api" && onselect?.(api.getSelectedRows()),
      headerHeight: 32,
      overlayNoRowsTemplate: "No rows",
    });
    return () => grid.destroy();
  });

  // Set only what changed, because new columns would forget their widths and the scroll position.
  let before = {};
  $effect(() => {
    if (grid && before.columns && before.columns !== columns) {
      grid.setGridOption("context", context);
      grid.setGridOption("columnDefs", columns);
      grid.setGridOption("rowData", rows);
      requestAnimationFrame(() => grid.autoSizeAllColumns());
      grid.ensureIndexVisible?.(0);
    } else if (grid && before.rows && before.rows !== rows) {
      grid.setGridOption("context", context); // the scale of what cells draw
      grid.setGridOption("rowData", rows);
      grid.refreshCells({ force: true });
    }
    before = { columns, rows };
  });
  $effect(() => grid?.setGridOption("quickFilterText", filter));
  $effect(() => {
    const row = selected;
    if (!grid || several) return;
    rows;
    grid.deselectAll();
    const node = row == null ? null : grid.getRowNode(String(row));
    node?.setSelected(true);
    if (node) grid.ensureNodeVisible(node);
  });

  export function clear() {
    grid?.deselectAll();
  }
</script>

<div class="grid" bind:this={box} role="region" aria-label={label}></div>
