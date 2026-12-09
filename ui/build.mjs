import * as esbuild from 'esbuild';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const uiDir = path.dirname(fileURLToPath(import.meta.url));
const res = await esbuild.build({
  entryPoints: [path.join(uiDir, 'src/app.ts')],
  bundle: true,
  minify: true,
  format: 'iife',
  target: ['es2020'],
  write: false,
});

const js = res.outputFiles[0].text.replace(/<\/script>/gi, '<\\/script>');

const css = `
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 6px;
  background: var(--color-background-primary, #111318);
  color: var(--color-text-primary, #e6e8ec);
  font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif);
  font-size: 12.5px;
  line-height: 1.45;
}
.card {
  background: var(--color-background-secondary, #181b22);
  border: 1px solid var(--color-border-primary, rgba(128,128,128,0.22));
  border-radius: 10px;
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.title, .actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  display: inline-block;
  background: var(--color-text-secondary, #9aa0aa);
}
.dot.ok { background: var(--color-text-success, #22c55e); }
.dot.run { background: var(--color-text-info, #3b82f6); }
.dot.err { background: var(--color-text-danger, #ef4444); }
.dot.muted { background: var(--color-text-secondary, #9aa0aa); }
.pulse { animation: pulse 1.3s ease-in-out infinite; }
@keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.35; } }
.badge {
  font-size: 10.5px;
  font-weight: 600;
  padding: 2px 6px;
  border-radius: 5px;
  letter-spacing: 0.03em;
}
.badge.ok { background: var(--color-background-success, rgba(34,197,94,0.16)); color: var(--color-text-success, #22c55e); }
.badge.run { background: var(--color-background-info, rgba(59,130,246,0.16)); color: var(--color-text-info, #60a5fa); }
.badge.err { background: var(--color-background-danger, rgba(239,68,68,0.16)); color: var(--color-text-danger, #f87171); }
.badge.muted { background: var(--color-background-tertiary, rgba(128,128,128,0.18)); color: var(--color-text-secondary, #9aa0aa); }
.pill {
  font-size: 11px;
  padding: 2px 6px;
  border-radius: 5px;
  background: var(--color-background-tertiary, rgba(128,128,128,0.14));
  color: var(--color-text-secondary, #b0b6c2);
}
.mono, code { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, monospace; font-size: 11.5px; }
.meta { font-size: 11px; color: var(--color-text-secondary, #9aa0aa); }
.subline { font-size: 11.5px; color: var(--color-text-secondary, #9aa0aa); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.prompt-preview {
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--color-background-tertiary, rgba(128,128,128,0.1));
  color: var(--color-text-primary, #e6e8ec);
  font-size: 12px;
}
.btn {
  border: 1px solid var(--color-border-primary, rgba(128,128,128,0.28));
  background: var(--color-background-tertiary, rgba(128,128,128,0.12));
  color: var(--color-text-primary, #e6e8ec);
  border-radius: 6px;
  padding: 2px 8px;
  font-size: 11px;
  cursor: pointer;
}
.btn.danger {
  border-color: var(--color-border-danger, rgba(239,68,68,0.45));
  color: var(--color-text-danger, #f87171);
}
.run-tabs { display: flex; gap: 6px; overflow-x: auto; padding-bottom: 2px; }
.tab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid var(--color-border-primary, rgba(128,128,128,0.22));
  background: transparent;
  color: var(--color-text-secondary, #9aa0aa);
  font-size: 11px;
  cursor: pointer;
}
.tab.active {
  background: var(--color-background-tertiary, rgba(128,128,128,0.18));
  color: var(--color-text-primary, #e6e8ec);
}
.tab-meta { opacity: 0.7; }
.section { display: flex; flex-direction: column; gap: 5px; }
.sec-title {
  font-size: 11px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--color-text-secondary, #9aa0aa);
  cursor: pointer;
}
.timeline {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 240px;
  overflow-y: auto;
}
.ev {
  display: flex;
  gap: 6px;
  padding: 4px 6px;
  border-radius: 6px;
  background: var(--color-background-primary, rgba(0,0,0,0.14));
  border-left: 2px solid var(--color-border-primary, rgba(128,128,128,0.28));
}
.ev.run { border-left-color: var(--color-text-info, #3b82f6); }
.ev.err { border-left-color: var(--color-text-danger, #ef4444); }
.ev-icon { width: 14px; text-align: center; flex-shrink: 0; opacity: 0.85; }
.ev-body { flex: 1; min-width: 0; }
.ev-summary { display: flex; align-items: center; justify-content: space-between; gap: 6px; word-break: break-word; }
.exit { font-size: 10px; padding: 1px 5px; border-radius: 4px; flex-shrink: 0; }
.exit.ok { background: var(--color-background-success, rgba(34,197,94,0.14)); color: var(--color-text-success, #22c55e); }
.exit.err { background: var(--color-background-danger, rgba(239,68,68,0.16)); color: var(--color-text-danger, #f87171); }
.ev-detail summary { font-size: 11px; color: var(--color-text-secondary, #9aa0aa); cursor: pointer; margin-top: 2px; }
.ev-detail pre, .code-box, .response-box {
  margin: 4px 0 0;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--color-background-primary, rgba(0,0,0,0.22));
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, monospace;
  font-size: 11px;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 200px;
  overflow: auto;
}
.response-box { font-family: inherit; font-size: 12px; max-height: 260px; }
.chips { display: flex; flex-wrap: wrap; gap: 5px; }
.chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 7px;
  border-radius: 6px;
  border: 1px solid var(--color-border-primary, rgba(128,128,128,0.25));
  background: var(--color-background-primary, rgba(0,0,0,0.14));
  color: var(--color-text-primary, #e6e8ec);
  font-size: 11px;
  cursor: pointer;
}
.chip:hover { border-color: var(--color-text-info, #60a5fa); }
.chip-kind { font-size: 10px; opacity: 0.7; }
.todos { margin: 0; padding-left: 4px; list-style: none; display: flex; flex-direction: column; gap: 2px; font-size: 12px; }
.todos li.done { opacity: 0.65; text-decoration: line-through; }
.err-box {
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--color-background-danger, rgba(239,68,68,0.12));
  color: var(--color-text-danger, #f87171);
  font-size: 11.5px;
}
.notice {
  padding: 4px 8px;
  border-radius: 6px;
  background: var(--color-background-warning, rgba(245,158,11,0.14));
  color: var(--color-text-warning, #fbbf24);
  font-size: 11.5px;
}
.empty { color: var(--color-text-secondary, #9aa0aa); padding: 8px 2px; }
`;

const html = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Codex Executor Monitor</title>
<style>${css}</style>
</head>
<body>
<div id="root"></div>
<script>${js}</script>
</body>
</html>
`;

const outPath = path.join(uiDir, 'codex_app.html');
fs.writeFileSync(outPath, html, 'utf8');
console.log(`Built ${outPath} (${Buffer.byteLength(html, 'utf8')} bytes)`);
