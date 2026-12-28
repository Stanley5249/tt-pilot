<script>
  import { autocompletion } from "@codemirror/autocomplete";
  import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
  import { PostgreSQL, sql } from "@codemirror/lang-sql";
  import { HighlightStyle, syntaxHighlighting } from "@codemirror/language";
  import { Compartment, EditorState } from "@codemirror/state";
  import { EditorView, keymap, placeholder } from "@codemirror/view";
  import { tags } from "@lezer/highlight";
  import { onMount } from "svelte";

  let { value = $bindable(""), schema, onrun } = $props();
  let box;
  let view = $state.raw();
  const language = new Compartment();

  const colors = HighlightStyle.define([
    { tag: [tags.keyword, tags.operatorKeyword], color: "var(--accent)" },
    { tag: tags.string, color: "var(--green)" },
    { tag: [tags.number, tags.bool, tags.null], color: "var(--peach)" },
    { tag: tags.comment, color: "var(--quiet)" },
    { tag: [tags.typeName, tags.standard(tags.name)], color: "var(--blue)" },
  ]);

  onMount(() => {
    view = new EditorView({
      parent: box,
      state: EditorState.create({
        doc: value,
        extensions: [
          keymap.of([{ key: "Mod-Enter", run: () => (onrun(), true) }, ...historyKeymap, ...defaultKeymap]),
          history(),
          language.of(sql({ dialect: PostgreSQL })),
          autocompletion(),
          syntaxHighlighting(colors),
          placeholder("SELECT ..."),
          EditorView.lineWrapping,
          EditorView.contentAttributes.of({ "aria-label": "SQL" }),
          EditorView.updateListener.of((update) => update.docChanged && (value = update.state.doc.toString())),
        ],
      }),
    });
    return () => view.destroy();
  });
  $effect(() => {
    if (view && value !== view.state.doc.toString())
      view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: value } });
  });
  $effect(() => {
    view?.dispatch({ effects: language.reconfigure(sql({ dialect: PostgreSQL, schema, upperCaseKeywords: true })) });
  });
</script>

<div class="editor" bind:this={box}></div>
