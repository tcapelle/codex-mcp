import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import { z } from 'zod';

type TimelineEvent = {
  seq: number;
  ts: number;
  kind: string;
  status: string;
  summary: string;
  detail?: string;
  exit_code?: number;
  path?: string;
};

type CommandEntry = {
  command: string;
  exit_code?: number | null;
  status?: string;
  output_tail?: string;
};

type FileChange = {
  path: string;
  kind: string;
};

type RunData = {
  run_id: string;
  kind: string;
  status: string;
  model: string;
  cwd: string;
  sandbox: string;
  session_id?: string | null;
  prompt_preview?: string;
  elapsed_s?: number;
  exit_code?: number | null;
  active_command?: string | null;
  usage?: {
    input_tokens?: number;
    cached_input_tokens?: number;
    output_tokens?: number;
    reasoning_output_tokens?: number;
  } | null;
  reasoning?: string[];
  commands_run?: CommandEntry[];
  total_commands?: number;
  failed_commands?: number;
  file_changes?: FileChange[];
  total_file_changes?: number;
  todo_items?: { text: string; completed: boolean }[];
  git_diff_stat?: string | null;
  timeline?: TimelineEvent[];
  errors?: string[];
  final_message?: string;
  stderr_tail?: string;
};

type RunSummary = {
  run_id: string;
  status: string;
  model: string;
  cwd: string;
  prompt_preview: string;
  elapsed_s: number;
  total_commands: number;
  total_file_changes: number;
};

const app = new App({ name: 'Astra Executor Monitor', version: '1.2.0' }, {});
const root = document.getElementById('root')!;

let currentRun: RunData | null = null;
let allRuns: RunSummary[] = [];
let lockedRunId: string | null = null;
let pendingCwdHint: string | null = null;
let pendingInputArgs: Record<string, unknown> | null = null;
let pollTimer: number | null = null;
let inFlightPoll = false;
let isMonitorMode = false;

function esc(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function fmtNum(n?: number): string {
  if (typeof n !== 'number') return '0';
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

function statusClass(status: string): string {
  if (status === 'success') return 'ok';
  if (status === 'running' || status === 'queued') return 'run';
  if (status === 'cancelled') return 'muted';
  return 'err';
}

function kindIcon(kind: string): string {
  switch (kind) {
    case 'command': return '⌘';
    case 'file_change': return '✎';
    case 'reasoning': return '✦';
    case 'message': return '💬';
    case 'plan': return '☑';
    case 'error': return '✕';
    case 'web_search': return '⌕';
    default: return '•';
  }
}

function resolveFileUri(cwd: string, relOrAbs: string): string | null {
  if (!relOrAbs) return null;
  const full = relOrAbs.startsWith('/') ? relOrAbs : `${cwd.replace(/\/$/, '')}/${relOrAbs}`;
  return `file://${encodeURI(full)}`;
}

async function openFileInPane(uri: string): Promise<void> {
  try {
    await app.request(
      {
        method: 'com.google.antigravity/toggle-aux-pane',
        params: { tabType: 'fileView', uri },
      },
      z.object({ isError: z.boolean().optional() }).passthrough(),
    );
  } catch {
    // Ignore on hosts without aux-pane support
  }
}

async function cancelRun(runId: string): Promise<void> {
  try {
    await app.callServerTool({
      name: 'astra_app_cancel',
      arguments: { run_id: runId },
    });
    await pollSnapshot();
  } catch {
    // Best-effort cancel
  }
}

async function pollSnapshot(): Promise<void> {
  if (inFlightPoll) return;
  inFlightPoll = true;
  try {
    const args: Record<string, string> = {};
    if (lockedRunId) args.run_id = lockedRunId;
    else if (pendingCwdHint) args.cwd = pendingCwdHint;

    const res = await app.callServerTool({
      name: 'astra_app_snapshot',
      arguments: args,
    });
    const sc = (res as { structuredContent?: { runs?: RunSummary[]; active_run?: RunData | null } }).structuredContent;
    if (sc) {
      if (Array.isArray(sc.runs)) allRuns = sc.runs;
      if (sc.active_run) {
        currentRun = sc.active_run;
        if (!lockedRunId && pendingCwdHint) {
          lockedRunId = sc.active_run.run_id;
        }
      }
      render();
      const anyActive =
        (currentRun && (currentRun.status === 'running' || currentRun.status === 'queued')) ||
        (isMonitorMode && allRuns.some((r) => r.status === 'running' || r.status === 'queued'));
      if (!anyActive && !pendingInputArgs) {
        stopPolling();
      }
    }
  } catch {
    // Ignore transient poll errors
  } finally {
    inFlightPoll = false;
  }
}

function startPolling(): void {
  if (pollTimer !== null) return;
  pollTimer = window.setInterval(() => {
    void pollSnapshot();
  }, 1200);
}

function stopPolling(): void {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer);
    pollTimer = null;
  }
}

function renderEmpty(): void {
  root.innerHTML = `
    <div class="card">
      <div class="header">
        <div class="title">
          <span class="dot muted"></span>
          <span>Astra Executor Monitor</span>
        </div>
        <button class="btn" id="refresh-btn">Refresh</button>
      </div>
      <div class="empty">No Astra runs recorded in this server session yet.</div>
    </div>
  `;
  document.getElementById('refresh-btn')?.addEventListener('click', () => void pollSnapshot());
}

function renderPending(): void {
  const args = pendingInputArgs || {};
  const model = typeof args.model === 'string' ? args.model : 'gpt-6.2-astra';
  const sandbox = typeof args.sandbox === 'string' ? args.sandbox : 'workspace-write';
  const cwd = typeof args.cwd === 'string' ? args.cwd : '';
  const prompt = typeof args.prompt === 'string' ? args.prompt.split('\n')[0].slice(0, 180) : 'Starting Astra run…';

  root.innerHTML = `
    <div class="card">
      <div class="header">
        <div class="title">
          <span class="dot run pulse"></span>
          <span class="badge run">RUNNING</span>
          <span class="pill">${esc(model)}</span>
          <span class="pill">${esc(sandbox)}</span>
        </div>
        <span class="meta">connecting to stream…</span>
      </div>
      ${cwd ? `<div class="subline">cwd: <code>${esc(cwd)}</code></div>` : ''}
      <div class="prompt-preview">${esc(prompt)}</div>
    </div>
  `;
}

function render(): void {
  if (!currentRun) {
    if (pendingInputArgs) {
      renderPending();
      return;
    }
    renderEmpty();
    return;
  }

  const run = currentRun;
  const stCls = statusClass(run.status);
  const isRunning = run.status === 'running' || run.status === 'queued';
  const usage = run.usage;
  const usageStr = usage
    ? `in ${fmtNum(usage.input_tokens)} · cache ${fmtNum(usage.cached_input_tokens)} · out ${fmtNum(usage.output_tokens)}`
    : '';

  const runsBar =
    allRuns.length > 1
      ? `<div class="run-tabs">
          ${allRuns
            .slice(0, 8)
            .map(
              (r) => `
            <button class="tab ${r.run_id === run.run_id ? 'active' : ''}" data-run-id="${esc(r.run_id)}">
              <span class="dot ${statusClass(r.status)}"></span>
              <span>${esc(r.run_id.slice(0, 6))}</span>
              <span class="tab-meta">${r.elapsed_s.toFixed(0)}s</span>
            </button>`,
            )
            .join('')}
        </div>`
      : '';

  const timeline = (run.timeline || []).slice(-30);
  const timelineHtml = timeline.length
    ? `<div class="section">
        <div class="sec-title">Activity Timeline (${timeline.length}${run.total_commands ? ` · ${run.total_commands} cmds` : ''})</div>
        <div class="timeline">
          ${timeline
            .map((ev) => {
              const evCls = ev.status === 'failed' ? 'err' : ev.status === 'in_progress' ? 'run' : '';
              const detailBlock = ev.detail
                ? `<details class="ev-detail"><summary>output</summary><pre>${esc(ev.detail)}</pre></details>`
                : '';
              const exitTag =
                typeof ev.exit_code === 'number'
                  ? `<span class="exit ${ev.exit_code === 0 ? 'ok' : 'err'}">exit ${ev.exit_code}</span>`
                  : '';
              return `<div class="ev ${evCls}">
                <span class="ev-icon">${kindIcon(ev.kind)}</span>
                <div class="ev-body">
                  <div class="ev-summary"><span>${esc(ev.summary)}</span>${exitTag}</div>
                  ${detailBlock}
                </div>
              </div>`;
            })
            .join('')}
        </div>
      </div>`
    : '';

  const files = run.file_changes || [];
  const uniqueFiles = Array.from(new Map(files.filter((f) => f.path).map((f) => [f.path, f])).values());
  const filesHtml = uniqueFiles.length
    ? `<div class="section">
        <div class="sec-title">Files Touched (${uniqueFiles.length})</div>
        <div class="chips">
          ${uniqueFiles
            .map((f) => {
              const uri = resolveFileUri(run.cwd, f.path);
              return `<button class="chip" data-file-uri="${esc(uri || '')}" title="${esc(f.path)}">
                <span class="chip-kind">${esc(f.kind)}</span>
                <span>${esc(f.path)}</span>
              </button>`;
            })
            .join('')}
        </div>
      </div>`
    : '';

  const diffHtml = run.git_diff_stat
    ? `<div class="section">
        <details open>
          <summary class="sec-title">Git Diff Stat</summary>
          <pre class="code-box">${esc(run.git_diff_stat)}</pre>
        </details>
      </div>`
    : '';

  const todos = run.todo_items || [];
  const todoHtml = todos.length
    ? `<div class="section">
        <div class="sec-title">Plan Checklist</div>
        <ul class="todos">
          ${todos.map((t) => `<li class="${t.completed ? 'done' : ''}">${t.completed ? '✓' : '○'} ${esc(t.text)}</li>`).join('')}
        </ul>
      </div>`
    : '';

  const errors = run.errors || [];
  const errorsHtml = errors.length
    ? `<div class="section err-box">
        <div class="sec-title">Errors</div>
        ${errors.map((e) => `<div>• ${esc(e)}</div>`).join('')}
      </div>`
    : '';

  const finalHtml = run.final_message
    ? `<div class="section">
        <details ${isRunning ? '' : 'open'}>
          <summary class="sec-title">Astra Response</summary>
          <pre class="response-box">${esc(run.final_message)}</pre>
        </details>
      </div>`
    : '';

  root.innerHTML = `
    <div class="card">
      ${runsBar}
      <div class="header">
        <div class="title">
          <span class="dot ${stCls} ${isRunning ? 'pulse' : ''}"></span>
          <span class="badge ${stCls}">${esc(run.status.toUpperCase())}</span>
          <span class="pill">${esc(run.model)}</span>
          <span class="pill">${esc(run.sandbox)}</span>
          ${run.session_id ? `<span class="pill mono" title="${esc(run.session_id)}">sid:${esc(run.session_id.slice(0, 8))}</span>` : ''}
        </div>
        <div class="actions">
          <span class="meta">${(run.elapsed_s ?? 0).toFixed(1)}s${usageStr ? ` · ${esc(usageStr)}` : ''}</span>
          ${isRunning ? `<button class="btn danger" id="cancel-btn">Cancel</button>` : `<button class="btn" id="refresh-btn">Refresh</button>`}
        </div>
      </div>
      <div class="subline">cwd: <code>${esc(run.cwd)}</code>${run.active_command ? ` · running: <code>${esc(run.active_command.slice(0, 80))}</code>` : ''}</div>
      ${run.prompt_preview ? `<div class="prompt-preview">${esc(run.prompt_preview)}</div>` : ''}
      ${todoHtml}
      ${filesHtml}
      ${diffHtml}
      ${timelineHtml}
      ${errorsHtml}
      ${finalHtml}
    </div>
  `;

  document.getElementById('cancel-btn')?.addEventListener('click', () => void cancelRun(run.run_id));
  document.getElementById('refresh-btn')?.addEventListener('click', () => void pollSnapshot());
  root.querySelectorAll<HTMLButtonElement>('[data-run-id]').forEach((btn) => {
    btn.addEventListener('click', () => {
      lockedRunId = btn.dataset.runId || null;
      void pollSnapshot();
    });
  });
  root.querySelectorAll<HTMLButtonElement>('[data-file-uri]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const uri = btn.dataset.fileUri;
      if (uri) void openFileInPane(uri);
    });
  });
}

// Register handlers BEFORE connect() so no host notification is missed
app.ontoolinput = ({ arguments: args }) => {
  pendingInputArgs = (args || {}) as Record<string, unknown>;
  if (typeof pendingInputArgs.run_id === 'string') {
    lockedRunId = pendingInputArgs.run_id;
  } else if (typeof pendingInputArgs.cwd === 'string') {
    pendingCwdHint = pendingInputArgs.cwd;
  }
  render();
  startPolling();
  void pollSnapshot();
};

app.ontoolresult = (result) => {
  pendingInputArgs = null;
  const sc = (result as { structuredContent?: Record<string, unknown> }).structuredContent;
  if (sc) {
    if (sc.mode === 'monitor') {
      isMonitorMode = true;
      allRuns = (sc.runs as RunSummary[]) || [];
      currentRun = (sc.active_run as RunData | null) || null;
      lockedRunId = currentRun?.run_id || null;
      render();
      if (allRuns.some((r) => r.status === 'running' || r.status === 'queued')) {
        startPolling();
      } else {
        stopPolling();
      }
      return;
    }
    if (typeof sc.run_id === 'string') {
      currentRun = sc as unknown as RunData;
      lockedRunId = currentRun.run_id;
      render();
      if (currentRun.status === 'running' || currentRun.status === 'queued') {
        startPolling();
      } else {
        stopPolling();
      }
      return;
    }
  }
  stopPolling();
  render();
};

app.ontoolcancelled = () => {
  pendingInputArgs = null;
  void pollSnapshot();
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init(): Promise<void> {
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  render();
}

void init();
