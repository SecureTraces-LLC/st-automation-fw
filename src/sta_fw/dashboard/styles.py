"""Typography, spacing and shared component styles for the dashboard."""

DASHBOARD_CSS = """
:root {
  --sta-sans: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  --sta-mono: ui-monospace, "Cascadia Mono", "SF Mono", Menlo, Consolas, monospace;
  --sta-small: .875rem;
  --sta-body: 1rem;
  --sta-heading: 1.125rem;
  --sta-section-heading: 1.375rem;
  --sta-page-heading: 1.75rem;
  --sta-space-1: 4px;
  --sta-space-2: 8px;
  --sta-space-3: 12px;
  --sta-space-4: 16px;
  --sta-space-5: 24px;
  --sta-space-6: 32px;
  --sta-ink: #111827;
  --sta-muted: #475569;
  --sta-edge: #cbd5e1;
  --sta-surface: #ffffff;
  --sta-background: #f8fafc;
  --sta-accent: #1e40af;
}

body, body #esm-fallback {
  font-family: var(--sta-sans);
  font-size: var(--sta-body);
  line-height: 1.5;
  color: var(--sta-ink);
  background: var(--sta-background);
}
button, input, select, textarea, option { font-family: inherit; }
.sta-mono, code, pre, kbd, samp { font-family: var(--sta-mono); }
.sta-detail {
  font-size: var(--sta-small);
  color: var(--sta-muted);
  overflow-wrap: anywhere;
}
body [role="heading"] {
  margin: 0;
  font-size: var(--sta-heading);
  line-height: 1.25;
  font-weight: 650;
  overflow-wrap: anywhere;
}
body [role="heading"][aria-level="2"] { font-size: var(--sta-page-heading); }
body [role="heading"][aria-level="3"] { font-size: var(--sta-section-heading); }
.sta-page-heading { gap: var(--sta-space-2); }
body [role="heading"].sta-folder-title { font-size: var(--sta-heading); }
.sta-page-heading p {
  margin: 0;
  max-width: 68ch;
  color: var(--sta-muted);
}

.nicegui-content { padding: 0; gap: 0; }
.sta-header {
  align-items: center;
  justify-content: space-between;
  padding: var(--sta-space-3) var(--sta-space-4);
  gap: var(--sta-space-2) var(--sta-space-5);
}
.sta-project { min-width: 0; }
.sta-nav {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sta-space-1);
  max-width: 100%;
}
.sta-nav-link, .sta-nav-link:visited {
  color: #ffffff;
  font-size: var(--sta-small);
  font-weight: 600;
  padding: var(--sta-space-2);
  border-radius: var(--sta-space-1);
  text-decoration: underline;
  text-underline-offset: var(--sta-space-1);
}
.sta-nav-link[aria-current="page"], .sta-nav-link:hover {
  background: var(--sta-surface);
  color: var(--sta-accent);
}

.sta-page {
  display: flex;
  flex-direction: column;
  gap: var(--sta-space-5);
  width: 100%;
  max-width: 64rem;
  margin-inline: auto;
  padding: var(--sta-space-5) var(--sta-space-4) var(--sta-space-6);
  min-width: 0;
}
.sta-section, .sta-panel {
  display: flex;
  flex-direction: column;
  gap: var(--sta-space-3);
  min-width: 0;
}
.sta-panel {
  padding: var(--sta-space-4);
  border: 1px solid var(--sta-edge);
  border-radius: var(--sta-space-2);
  background: var(--sta-surface);
  overflow-wrap: anywhere;
}
.sta-case-card {
  display: flex;
  align-self: stretch;
  flex-direction: column;
  gap: var(--sta-space-2);
  min-width: 0;
  padding-top: var(--sta-space-3);
  border-top: 1px solid var(--sta-edge);
  overflow-wrap: anywhere;
}
.sta-folders, .sta-filter-fields {
  display: grid;
  gap: var(--sta-space-3);
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 11rem), 1fr));
}
.sta-folders { grid-template-columns: repeat(auto-fit, minmax(min(100%, 22rem), 1fr)); }
.sta-run-options { grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 16rem)); }
.sta-folders .sta-panel { display: grid; grid-template-rows: auto 1fr auto; }
.sta-folders .q-btn { justify-self: start; }
.sta-insights-fields > .sta-field { flex: 1 1 10rem; }
.sta-custom-dates { flex-basis: 100%; }
.sta-custom-dates > .sta-field { flex: 1 1 10rem; }
.sta-empty-group:empty { display: none; }
.sta-run-notes { border-top: 1px solid var(--sta-edge); padding-top: var(--sta-space-3); }

.q-btn {
  font-size: var(--sta-small);
  line-height: 1.5;
  text-transform: none;
  padding: var(--sta-space-2) var(--sta-space-3);
  min-height: 40px;
  border-radius: 6px;
}
.q-btn--standard::before { box-shadow: none; }
.q-btn.sta-metric {
  min-width: 32px;
  min-height: 32px;
  padding: var(--sta-space-1) var(--sta-space-2);
}
.q-btn .q-btn__content { overflow-wrap: anywhere; }
.q-loading-bar { display: none !important; }

.sta-skip-link {
  position: absolute;
  left: -9999px;
  top: 0;
  z-index: 9999;
  padding: var(--sta-space-2) var(--sta-space-3);
  background: var(--sta-surface);
  color: var(--sta-accent);
  font-weight: 600;
  text-decoration: underline;
  border-radius: var(--sta-space-1);
}
.sta-skip-link:focus { left: var(--sta-space-2); top: var(--sta-space-2); }
/* NiceGUI buttons carry Quasar's no-outline class, an !important rule in a cascade layer. Only an
   !important rule in an earlier layer beats it, so the focus ring goes in the first one. */
@layer theme {
  :focus-visible {
    outline: 3px solid var(--sta-accent) !important;
    outline-offset: 2px !important;
  }
  header :focus-visible { outline-color: #ffffff !important; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    transition-duration: 0.01ms !important;
  }
}

.sta-table-wrap {
  width: 100%;
  max-width: 100%;
  overflow-x: auto;
  border: 1px solid var(--sta-edge);
  border-radius: var(--sta-space-2);
  background: var(--sta-surface);
}
.sta-table {
  width: 100%;
  min-width: 34rem;
  border-collapse: collapse;
  text-align: left;
  background: var(--sta-surface);
  color: var(--sta-ink);
}
.sta-table-caption {
  caption-side: top;
  text-align: left;
  font-weight: 650;
  padding: var(--sta-space-3) var(--sta-space-4);
  background: var(--sta-background);
  border-bottom: 1px solid var(--sta-edge);
}
.sta-table th, .sta-table td {
  padding: var(--sta-space-2) var(--sta-space-4);
  border-bottom: 1px solid #e2e8f0;
  vertical-align: middle;
}
.sta-table thead th { font-weight: 650; background: #f1f5f9; }
.sta-table tbody tr:last-child > * { border-bottom: 0; }
.sta-table time { font-variant-numeric: tabular-nums; }

.sta-status-ok { color: #166534; font-weight: 600; }
.sta-status-warning { color: #92400e; font-weight: 600; }
.sta-status-failed, .sta-error { color: #991b1b; font-weight: 600; }
.sta-field {
  display: flex;
  flex-direction: column;
  gap: var(--sta-space-1);
  min-width: 0;
}
.sta-field label, .sta-legend { font-weight: 600; }
.sta-control {
  min-height: 40px;
  min-width: 0;
  padding: var(--sta-space-1) var(--sta-space-2);
  border: 1px solid #64748b;
  border-radius: 6px;
  background: var(--sta-surface);
  color: var(--sta-ink);
  font: inherit;
}
.sta-fieldset {
  min-width: 0;
  border: 1px solid var(--sta-edge);
  border-radius: 6px;
  padding: 0 var(--sta-space-2) var(--sta-space-1);
}
.sta-legend { padding-inline: var(--sta-space-1); }
.sta-tree-children {
  padding-left: var(--sta-space-3);
  margin-left: var(--sta-space-2);
  border-left: 1px solid var(--sta-edge);
}
.sta-case-tree .q-checkbox { overflow-wrap: anywhere; }
.sta-case-tree .nicegui-expansion-content { padding: var(--sta-space-1) 0; }
.sta-case-tree .q-expansion-item .q-item {
  min-height: 40px;
  padding: var(--sta-space-1) var(--sta-space-2) var(--sta-space-1) 0;
}
.sta-case-tree .q-item__section--side { padding-left: var(--sta-space-1); }
.sta-case-tree .q-item__label { overflow-wrap: anywhere; line-height: 1.5 !important; }
.sta-list { list-style: disc; padding-left: var(--sta-space-5); }
/* The page styles hide the browser's own marker, so a section that opens looked like plain text.
   The empty alternative text keeps screen readers off the arrow; they announce the state. */
summary { list-style: none; }
summary::-webkit-details-marker { display: none; }
summary::before { content: "\\25B8" / ""; display: inline-block; width: 1.25em; }
details[open] > summary::before { content: "\\25BE" / ""; }
.sta-folder-list {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--sta-space-2);
  list-style: none;
  padding: 0;
  margin: 0;
}
.sta-folder-button { max-width: 100%; overflow-wrap: anywhere; text-align: left; }
.sta-cell-wrap { overflow-wrap: anywhere; }
.sta-link, .sta-link:visited { color: var(--sta-accent); }
.sta-waiting {
  display: flex;
  flex-direction: column;
  gap: var(--sta-space-3);
  margin: var(--sta-space-4) var(--sta-space-4) 0;
  padding: var(--sta-space-4);
  border: 3px solid #b45309;
  border-radius: 8px;
  background: #fffbeb;
  color: var(--sta-ink);
}
.sta-waiting-case {
  display: flex;
  flex-direction: column;
  gap: var(--sta-space-2);
  padding-top: var(--sta-space-3);
  border-top: 1px solid #d6a560;
}
.sta-waiting-case p { margin: 0; overflow-wrap: anywhere; }
.sta-waiting-shot {
  max-width: min(100%, 48rem);
  max-height: 24rem;
  object-fit: contain;
  object-position: left top;
  border: 1px solid #64748b;
  background: var(--sta-surface);
}
@media (max-width: 40rem) {
  .sta-nav-link { padding-inline: var(--sta-space-1); }
  .sta-tree-children { padding-left: var(--sta-space-1); margin-left: 0; }
  .sta-table th, .sta-table td { padding-inline: var(--sta-space-2); }
}
"""
