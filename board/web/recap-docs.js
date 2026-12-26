// Zero-build ES module for modern Recap (Standup) dialog & 5-tab Docs (with AI Chief-of-Staff guide).

import { esc, fmtCompactAge, fmtAbsTime, renderMarkdown } from '/ui-utils.js';
import { laneDisplayName } from '/card-ui.js';

const STARTER_PROMPTS = [
  {
    title: 'Morning Check-In',
    text: 'Check Agent Board for Today and tell me what needs my approval or answer, most urgent first.',
  },
  {
    title: 'Turn an Idea into a Gated Task',
    text: 'Add a Sales task to draft our spring price list email, mark it Needs Approval (gate), and pause before sending anything.',
  },
  {
    title: 'Answer a Blocked Question',
    text: 'Show me the blocked question on my board, post my answer as a comment, and requeue it so the helper continues.',
  },
  {
    title: 'Delegate a Project',
    text: 'Break this goal into 3–4 small tasks across the right departments on Agent Board and link any steps that depend on each other.',
  },
  {
    title: 'End-of-Day Recap',
    text: 'Summarize what finished today on Agent Board, what is waiting for review, and anything stuck overnight.',
  },
];

const CHIEF_OF_STAFF_INSTRUCTIONS = `You are my Chief of Staff connected to Agent Board via MCP.

1. Start check-ins by calling board_today and summarizing at most 5 items needing me, most urgent first.
2. When I share an idea or decision, create or update clear tasks in the right department lane. Use tier="gate" for anything involving money, customer emails, contracts, or publishing.
3. Never try to approve gate tasks yourself. Instead, give me the task link (#task/<id>) and explain the decision in two plain-English sentences.
4. Before posting comments, never include passwords, API keys, or secrets—tell me to store them in ~/.config/agent-board/secrets.env (chmod 600).
5. When a task is done, verify its deliverables or findings and tell me clearly if anything still needs my tap.`;

export function initRecapAndDocs({
  api,
  showToast,
  openTaskDetail,
  getCurrentLanes,
  getWorkspace,
  getViewMode,
  openWizard,
}) {
  const $ = (id) => document.getElementById(id);
  let activeHours = 24;
  let lastRecapMd = '';
  let activeDocTab = 'ai';

  function copyText(text, label = 'Copied') {
    if (!navigator.clipboard?.writeText) {
      showToast('Copy unavailable — select text manually');
      return;
    }
    navigator.clipboard.writeText(text).then(
      () => showToast(label),
      () => showToast('Copy failed — select text manually'),
    );
  }

  function buildRecapMarkdown(s) {
    const lanes = getCurrentLanes();
    const sec = (title, items) => {
      if (!items.length) return `## ${title}\n- None\n`;
      return `## ${title}\n${items.map((t) => `- ${t.title} (${laneDisplayName(t.role, lanes)})`).join('\n')}\n`;
    };
    return [
      `# Agent Board Recap (Last ${s.window_hours}h)`,
      `- Completed: ${s.completed_recent.length}`,
      `- Needs Review: ${s.in_review.length}`,
      `- Waiting / Blocked: ${s.blocked.length}`,
      `- Helpers Online: ${s.workers.online}/${s.workers.total}`,
      '',
      sec('Completed', s.completed_recent),
      sec('Needs Your Review', s.in_review),
      sec('Waiting / Blocked', s.blocked),
    ].join('\n');
  }

  function renderRecapRows(items, emptyMsg, mode = '') {
    const lanes = getCurrentLanes();
    if (!items.length) return `<p class="desc" style="margin:0.2rem 0 0">${esc(emptyMsg)}</p>`;
    return `<div class="recap-list">${items.map((t) => {
      const dept = laneDisplayName(t.role, lanes);
      let badge = '';
      if (mode === 'review') badge = `In review ${fmtCompactAge(t.in_status_sec)}`;
      else if (mode === 'blocked') badge = `Waiting ${t.days_idle ?? 0}d`;
      else badge = `Done`;
      const tone = (t.stale_level === 'danger' || t.stale_level === 'warn') ? t.stale_level : (mode === 'done' ? 'ok' : '');
      return `<button type="button" class="recap-row" data-recap-task="${esc(t.id)}" title="${esc(fmtAbsTime(t.last_activity_at))}">
        <span class="recap-row-title">${esc(t.title)}</span>
        <span class="recap-row-meta">
          <span class="pill">${esc(dept)}</span>
          <span class="pill"${tone ? ` data-tone="${esc(tone)}"` : ''}>${esc(badge)}</span>
        </span>
      </button>`;
    }).join('')}</div>`;
  }

  async function loadRecap(hours = activeHours) {
    activeHours = hours;
    const dlg = $('standup-dialog');
    const body = $('standup-body');
    const titleEl = $('st-title');
    if (titleEl) {
      const label = hours === 168 ? 'Last 7 Days' : `Last ${hours}h`;
      titleEl.textContent = getViewMode() === 'engineer' ? `Daily Standup Digest (${label})` : `Recap (${label})`;
    }
    if (!body || !dlg) return;
    body.innerHTML = '<p class="desc" style="margin:0">Loading recap…</p>';
    if (!dlg.open) dlg.showModal();
    try {
      const ws = getWorkspace();
      const url = `/api/standup?hours=${hours}${ws ? `&workspace=${encodeURIComponent(ws)}` : ''}`;
      const s = await api('GET', url);
      lastRecapMd = buildRecapMarkdown(s);
      const c = s.counts || {};
      const w = s.workers || {};
      const chips = [[24, '24h'], [72, '72h'], [168, '7d']].map(([h, lbl]) =>
        `<button type="button" class="chip" data-recap-hours="${h}" aria-pressed="${h === hours}">${lbl}</button>`
      ).join('');
      body.innerHTML = `
        <div class="recap-head-bar">
          <div class="chip-group" role="group" aria-label="Recap timeframe">${chips}</div>
          <button type="button" class="btn btn-sm" id="btn-copy-recap">Copy Recap</button>
        </div>
        <div class="recap-kpis">
          <div class="recap-kpi" data-tone="ok"><strong>${esc(s.completed_recent.length)}</strong><span>Done</span></div>
          <div class="recap-kpi" data-tone="${c.review ? 'warn' : ''}"><strong>${esc(c.review ?? 0)}</strong><span>Needs Review</span></div>
          <div class="recap-kpi" data-tone="${c.blocked ? 'danger' : ''}"><strong>${esc(c.blocked ?? 0)}</strong><span>Waiting</span></div>
          <div class="recap-kpi"><strong>${esc(c.running ?? 0)}</strong><span>In Progress</span></div>
          <div class="recap-kpi"><strong>${esc(w.online ?? 0)}/${esc(w.total ?? 0)}</strong><span>Helpers Online</span></div>
        </div>
        <div><strong>Completed (${s.completed_recent.length})</strong>${renderRecapRows(s.completed_recent, 'Nothing completed in this window.', 'done')}</div>
        <div><strong>Needs Your Review (${s.in_review.length})</strong>${renderRecapRows(s.in_review, 'Nothing waiting for review.', 'review')}</div>
        <div><strong>Waiting / Blocked (${s.blocked.length})</strong>${renderRecapRows(s.blocked, 'Nothing stuck right now.', 'blocked')}</div>
      `;
      body.querySelectorAll('[data-recap-hours]').forEach((btn) => {
        btn.addEventListener('click', () => loadRecap(Number(btn.dataset.recapHours)));
      });
      body.querySelector('#btn-copy-recap')?.addEventListener('click', () => copyText(lastRecapMd, 'Recap copied'));
      body.querySelectorAll('[data-recap-task]').forEach((btn) => {
        btn.addEventListener('click', () => {
          dlg.close();
          openTaskDetail(btn.dataset.recapTask);
        });
      });
    } catch (err) {
      body.innerHTML = `<p style="margin:0;color:var(--danger)">Could not load recap: ${esc(err.message)}</p>`;
    }
  }

  function renderDocs() {
    const body = $('help-body');
    if (!body) return;
    const tabs = [
      ['ai', 'Using via AI'],
      ['workflow', 'How It Works'],
      ['agents', 'Connecting Tools'],
      ['security', 'Safety & Access'],
      ['shortcuts', 'Shortcuts & Views'],
    ];
    const nav = `<div class="docs-tabs" role="tablist" aria-label="Documentation sections">${
      tabs.map(([id, lbl]) => `<button type="button" class="chip" data-doc-tab="${id}" aria-pressed="${activeDocTab === id}">${esc(lbl)}</button>`).join('')
    }</div>`;

    let panel = '';
    if (activeDocTab === 'ai') {
      const prompts = STARTER_PROMPTS.map((p, idx) => `
        <div class="prompt-card">
          <div><strong>${esc(p.title)}</strong><p>${esc(p.text)}</p></div>
          <button type="button" class="btn btn-sm" data-copy-prompt="${idx}">Copy</button>
        </div>`).join('');
      panel = `
        <div class="docs-section">
          <p class="desc" style="margin:0">You do not have to live inside this board. Once a Lead Assistant (like <strong>Claude Duet</strong>, <strong>Dot</strong>, or <strong>ChatGPT</strong>) is connected over <code>/mcp</code>, run your day right inside your chat app.</p>
          <div class="prompt-list">${prompts}</div>
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.35rem;gap:0.5rem;flex-wrap:wrap">
              <strong style="font-size:0.84rem">Chief of Staff Instructions (paste into Claude Projects, Custom GPT, or Dot)</strong>
              <button type="button" class="btn btn-sm btn-primary" id="btn-copy-cos">Copy Instructions</button>
            </div>
            <pre class="codebox" style="margin:0;white-space:pre-wrap;font-size:0.78rem">${esc(CHIEF_OF_STAFF_INSTRUCTIONS)}</pre>
          </div>
        </div>`;
    } else if (activeDocTab === 'workflow') {
      panel = `
        <div class="docs-section">
          <p style="margin:0"><strong>Today</strong> shows at most 5 things that actually need a person, most urgent first—approvals, questions, decisions, and health warnings.</p>
          <ul class="docs-list">
            <li><strong>Needs Approval (<code>gate</code>):</strong> Nothing starts or finishes until a person holding a Human Approver key taps <strong>Approve</strong>. AI assistants cannot approve their own work.</li>
            <li><strong>Double-Check (<code>pair</code>):</strong> One AI helper does the work and a second, different helper checks it before it counts as done. After 3 rounds of changes, it comes to you.</li>
            <li><strong>Auto (<code>notify</code>) &amp; Quiet (<code>silent</code>):</strong> Routine work a helper finishes on its own—showing up in your <strong>Recap</strong>.</li>
            <li><strong>Departments (Lanes):</strong> Group tasks by area (like Operations, Sales, Bookkeeping, or Backend) so the right helper picks up the right work.</li>
            <li><strong>Automatic Safety Nets:</strong> Background helpers check in while working. If a computer sleeps or crashes, the task moves to <strong>Waiting / Blocked</strong> so nothing disappears silently.</li>
          </ul>
        </div>`;
    } else if (activeDocTab === 'agents') {
      panel = `
        <div class="docs-section">
          <p style="margin:0">Mix and match the AI accounts you already pay for—no single vendor lock-in.</p>
          <ul class="docs-list">
            <li><strong>Phone &amp; Cloud Assistants:</strong> <strong>Claude Duet / Web / Mobile</strong>, <strong>ChatGPT / Codex Web</strong>, <strong>Dot</strong>, <strong>Grok Bot</strong>, and <strong>Instinct</strong> <em>(Connected Apps or direct prompt depending on tier)</em> connect over HTTPS <code>/mcp</code>.</li>
            <li><strong>Background Helpers (CLI):</strong> <strong>Antigravity (<code>agy-headless</code>, included with Google AI Pro/Ultra)</strong>, <strong>Meta Muse</strong> <em>(generous weekly free tier + paid tiers)</em>, <strong>Claude Code</strong>, <strong>Codex</strong>, <strong>Grok</strong>, <strong>Gemini CLI</strong>, <strong>Hermes</strong>, <strong>OpenClaw</strong>, and <strong>BYOK / OpenRouter</strong> (<code>opencode</code> / <code>aider</code>).</li>
            <li><strong>Desktop &amp; Browser Workspaces:</strong> <strong>Cursor</strong>, <strong>Antigravity IDE / <code>agy --hub</code> / <code>agy agentview</code></strong> <em>(browser UI &amp; persistent terminal cockpit)</em>, <strong>Claude Desktop</strong>, <strong>Windsurf</strong>, <strong>Cline</strong>, and <strong>T3 Code</strong> connect privately via local <code>agent-board-mcp</code>.</li>
          </ul>
          <div><button type="button" class="btn btn-sm btn-primary" id="btn-docs-wizard">Open Guided Setup Wizard</button></div>
        </div>`;
    } else if (activeDocTab === 'security') {
      panel = `
        <div class="docs-section">
          <ul class="docs-list">
            <li><strong>Human Approver Keys:</strong> Only a human approver token can approve <code>gate</code> cards—and you can restrict a co-owner or manager to specific departments.</li>
            <li><strong>Read-Only Advisor Keys:</strong> Share a view-only + comment key with a bookkeeper, consultant, or advisory AI without granting edit rights.</li>
            <li><strong>Zero Raw Secrets Stored:</strong> Only SHA-256 hashes of access keys are saved on disk (<code>0600</code>). API keys belong in <code>~/.config/agent-board/secrets.env</code> (<code>chmod 600</code>), never in task comments.</li>
            <li><strong>Self-Hosted &amp; Backed Up:</strong> Desk installs run as their own OS user with nightly backups and weekly restore drills—any overdue check appears at the top of <strong>Today</strong>.</li>
          </ul>
        </div>`;
    } else {
      panel = `
        <div class="docs-section">
          <p style="margin:0"><strong>Owner View vs. Engineer View:</strong> Use the pill in the top bar anytime. <strong>Owner View</strong> keeps cards, dropdowns, and Recap calm and plain-English. <strong>Engineer View</strong> reveals exact lane slugs, priorities (<code>p0</code>–<code>p5</code>), swarms, playbooks, RAM telemetry, and routing options.</p>
          <ul class="docs-list">
            <li><strong><code>n</code></strong> — Create a new task</li>
            <li><strong><code>1</code> / <code>2</code> / <code>3</code></strong> — Switch between Board, Workers, and Setup &amp; DNS</li>
            <li><strong><code>r</code></strong> — Refresh board and helper status</li>
            <li><strong><code>?</code></strong> — Open this guide</li>
            <li><strong><code>Esc</code></strong> — Close any open dialog</li>
          </ul>
        </div>`;
    }

    body.innerHTML = `${nav}${panel}`;
    body.querySelectorAll('[data-doc-tab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        activeDocTab = btn.dataset.docTab;
        renderDocs();
      });
    });
    body.querySelectorAll('[data-copy-prompt]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const p = STARTER_PROMPTS[Number(btn.dataset.copyPrompt)];
        if (p) copyText(p.text, `Copied: ${p.title}`);
      });
    });
    body.querySelector('#btn-copy-cos')?.addEventListener('click', () => {
      copyText(CHIEF_OF_STAFF_INSTRUCTIONS, 'Chief of Staff instructions copied');
    });
    body.querySelector('#btn-docs-wizard')?.addEventListener('click', () => {
      $('help-dialog')?.close();
      openWizard();
    });
  }

  function openDocs(tab = 'ai') {
    activeDocTab = tab;
    renderDocs();
    $('help-dialog')?.showModal();
  }

  function openUpdateDialog(info) {
    const dlg = $('update-dialog');
    const body = $('update-dialog-body');
    if (!dlg || !body || !info) return;
    const latest = info.latest ? `v${String(info.latest).replace(/^v/i, '')}` : 'Latest';
    const current = info.current ? `v${String(info.current).replace(/^v/i, '')}` : 'Current';
    const relName = info.release_name || latest;
    const cmd = info.update_command || 'agent-board update --tagged';
    const modeLabel = info.install_label || info.install_mode || 'Git Checkout';
    const releaseUrl = /^https?:\/\//i.test(info.url || '') ? info.url : '';
    const notesHtml = info.notes
      ? `<div class="md-prose" style="max-block-size:260px;overflow:auto;padding:0.55rem 0.7rem;border:1px solid var(--border);border-radius:8px;background:var(--surface-2)">${renderMarkdown(info.notes)}</div>`
      : `<p class="desc" style="margin:0">A newer release is available. View full release highlights on GitHub.</p>`;

    body.innerHTML = `
      <div style="display:grid;gap:0.75rem">
        <div style="display:flex;flex-wrap:wrap;gap:0.4rem;align-items:center">
          <span class="pill">Running ${esc(current)}</span>
          <span class="pill" data-tone="warn">Available ${esc(latest)}</span>
          <span class="pill" data-tone="ok">${esc(modeLabel)}</span>
        </div>
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;margin-bottom:0.35rem;flex-wrap:wrap">
            <strong>Recommended update command</strong>
            <button type="button" class="btn btn-sm btn-primary" id="btn-copy-update-cmd">Copy Command</button>
          </div>
          <pre class="codebox" style="margin:0">${esc(cmd)}</pre>
        </div>
        <div>
          <strong style="display:block;margin-bottom:0.35rem">${esc(relName)}</strong>
          ${notesHtml}
        </div>
        ${releaseUrl ? `<div><a href="${esc(releaseUrl)}" target="_blank" rel="noopener noreferrer" style="font-size:0.82rem">Open full release notes on GitHub &rarr;</a></div>` : ''}
        <details class="eng-details">
          <summary>Other install &amp; auto-update options</summary>
          <div class="eng-details-body" style="font-size:0.8rem">
            <div><strong>Git checkout (latest release tag):</strong><pre class="codebox" style="margin:0.25rem 0 0">agent-board update --tagged</pre></div>
            <div><strong>Git checkout (latest main):</strong><pre class="codebox" style="margin:0.25rem 0 0">agent-board update</pre></div>
            <div><strong>Desk server install:</strong><pre class="codebox" style="margin:0.25rem 0 0">git pull --ff-only &amp;&amp; sudo bash install.sh --profile desk</pre></div>
            <div><strong>Docker Compose:</strong><pre class="codebox" style="margin:0.25rem 0 0">docker compose pull &amp;&amp; docker compose up -d</pre></div>
            <div><strong>Packaged CLI (pipx):</strong><pre class="codebox" style="margin:0.25rem 0 0">pipx upgrade agent-board</pre></div>
            <div><strong>Opt-in weekly auto-update timer:</strong><pre class="codebox" style="margin:0.25rem 0 0">bash scripts/autoupdate.sh enable --schedule weekly</pre></div>
          </div>
        </details>
      </div>`;
    body.querySelector('#btn-copy-update-cmd')?.addEventListener('click', () => copyText(cmd, 'Update command copied'));
    dlg.showModal();
  }

  return { openRecap: loadRecap, openDocs, openUpdateDialog };
}
