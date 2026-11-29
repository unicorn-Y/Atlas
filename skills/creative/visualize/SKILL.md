---
name: visualize
description: "Author in-conversation Gen UI visuals (::visualize HTML fragments) that render as sandboxed cards."
version: 1.0.0
category: creative
triggers:
  - pattern: "visualize|可视化|图表|dashboard|信息图|infographic|gen.?ui|画一个|做成图"
  - command: "/visualize"
author: Atlas
tags: [visualize, gen-ui, charts, dashboard, html-fragment, d3]
related_skills: []
---

# Visualize

Create a self-contained HTML **fragment** in the workspace and point at it with
one `::visualize` directive. Atlas renders the fragment in a sandboxed card in
the conversation; the card measures its own height between 240 px and 10 000 px,
supports inline/expanded modes, copy-image and standalone export.

## Hard contract

1. The file must live **inside the active workspace** and be named with
   lowercase ASCII words joined by hyphens: `.atlas/visualize/<slug>.html`.
2. The file is a **fragment**, not a page. Do **not** emit `<!doctype>`, `<html>`,
   `<head>`, `<body>` or `<base>`; atlas rejects the file with a visible error.
3. Inline `<style>` and `<script>` are allowed. External scripts/styles are
   limited to the whitelist below; every other origin is blocked by the CSP.
4. Keep it under 5 MB. Use CSS variables for theming; the host injects light and
   dark tokens (`--background`, `--foreground`, `--card`, `--muted`,
   `--border`, `--viz-series-1..6`).
5. Reference it exactly once per reply at the point the visual belongs:

```text
::visualize{"path":"C:/work/.atlas/visualize/revenue-2024.html","title":"2024 Revenue"}
```

Optional `"mode":"wide"` requests the wide card. Repeat references to the same
path collapse to one card. Never place the directive inside a code fence; fenced
examples stay literal.

## Allowed static origins

`cdnjs.cloudflare.com`, `esm.sh`, `cdn.jsdelivr.net`, `unpkg.com`,
`fonts.googleapis.com`, `fonts.gstatic.com`, `fonts.bunny.net`, `zcode.z.ai`.

Prefer no dependency at all: inline SVG, CSS grid and a small `<script>` are
enough for charts, flows and dashboards.

## Offline runtime assets

The skill bundles pinned copies of the three libraries authors reach for:

| Library | Version | Local file |
|---|---|---|
| D3 | 7.9.0 | `assets/vendor/d3-7.9.0.min.js` |
| Floating UI core / dom | 1.7.3 / 1.7.4 | `assets/vendor/floating-ui-*.min.js` |
| Lucide | 1.17.0 | `assets/vendor/lucide-1.17.0.js` |

Write the normal CDN URL in the fragment; the host rewrites a known URL to the
bundled copy before rendering, so the card works offline. Licenses sit beside
each file and the SHA-256 manifest is `assets/vendor/manifest.json`. The
standalone export uses `assets/visualize.css`, `assets/visualize.html`,
`assets/standalone-shell.js` and `assets/standalone-host-bridge.js` to produce a
fully self-contained two-layer document. `GET /api/gen-ui/assets` reports the
pack and `GET /api/gen-ui/assets/<file>` serves the top-level shell files when a
client wants to cache them itself.

## Page → widget state

The fragment may persist two JSON snapshots via the injected bridge:

```html
<script>
  // modelContent is attached to the next user turn as context;
  // privateContent only restores the UI.
  zcode.setWidgetState({ modelContent: { range: "2024", metric: "revenue" }, privateContent: { scroll: 120 } });
</script>
```

`zcode.sendFollowUpMessage("...")` asks the conversation for a follow-up only
after the card shows a confirmation dialog. `zcode.openExternal(href)` opens an
https link after the host validates it.

## Tweak panel

Register adjustable design tokens so the card shows the TweakPanel:

```html
<script>
  atlasGenUi.registerTweaks([
    { title: "Theme", controls: [
      { id: "accent", label: "Accent", type: "color", value: "#2563eb" },
      { id: "density", label: "Density", type: "slider", value: 2, min: 1, max: 4, step: 1 }
    ]}
  ]);
</script>
```

Values are applied as `--gen-ui-<id>` custom properties on `:root`. Submitting a
tweak sends one bounded design-change message; it never rewrites the fragment
silently.

## Workflow

1. Decide the chart/flow and the single question it answers.
2. Build the fragment with real data passed in the prompt (never invent values;
   label estimates).
3. Write it under `.atlas/visualize/<slug>.html`.
4. Reply with prose plus exactly one `::visualize` directive.
5. To revise, edit the **same** path so the existing card updates and saved
   widget state stays valid.

For the built-in bar/line/donut/radar charts, prefer the
`visualization_artifact` tool: it writes both the fragment and a standalone
artifact and returns the directive to paste.