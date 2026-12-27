// The look of every Mermaid diagram; its colours are the --md-mermaid-* and --clabe-diagram-* variables of allen.css.
// The theme loads Mermaid into `window.mermaid` and configures it: this adds to what it passes to `initialize`.

(() => {
  const css = `
    .node rect, .node polygon, .node path, .node circle, .statediagram-state rect.basic {
      stroke-width: 1px;
    }
    .node rect, .statediagram-state rect.basic, .cluster rect {
      rx: 10px;
      ry: 10px;
    }
    .nodeLabel {
      font-weight: 600;
    }
    .nodeLabel small {
      font-weight: 400;
      font-size: 0.8em;
      color: var(--clabe-diagram-muted);
    }
    .edgeLabel, .edgeLabel p {
      font-size: 13px;
      color: var(--clabe-diagram-muted) !important;
    }
    .labelBkg {
      background-color: transparent !important;
    }
    .flowchart-link, .transition {
      stroke-width: 1.5px;
    }
    .cluster rect {
      fill: none !important;
      stroke: var(--clabe-diagram-frame) !important;
    }
    .cluster .nodeLabel, .cluster-label span {
      font-weight: 400;
      color: var(--clabe-diagram-muted) !important;
    }
    rect.actor {
      rx: 10px;
      ry: 10px;
    }
    /* A circle is a run. */
    .node.default > circle {
      fill: var(--clabe-diagram-run) !important;
      stroke: var(--clabe-lime) !important;
      stroke-width: 2px;
    }
    .node.default:has(> circle) .nodeLabel {
      color: #f3f0e9 !important;
    }
  `;

  let mermaid;
  Object.defineProperty(window, "mermaid", {
    configurable: true,
    get: () => mermaid,
    set(loaded) {
      const initialize = loaded.initialize;
      loaded.initialize = (config) =>
        initialize({
          ...config,
          themeCSS: (config.themeCSS ?? "") + css,
          flowchart: { curve: "basis", nodeSpacing: 36, rankSpacing: 44, padding: 14, wrappingWidth: 320 },
        });
      mermaid = loaded;
    },
  });
})();
