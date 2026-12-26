import { initNotifications } from '/notifications.js';
import { initFederation } from '/federation.js';
import { initSwarms } from '/swarms.js';
import { initInitiatives, isTaskInInitiative } from '/initiatives.js';
import { initDeliverables } from '/deliverables.js';
import { initPlaybooks } from '/playbooks.js';
import { initPwa } from '/pwa.js';
import {
  esc, fmtDur, fmtCompactAge, fmtAbsTime, renderInlineMd, renderMarkdown,
  needsSignoff, tierToneOf, describeReviewer, pairChip,
  describeAssignment, assignmentChip, parseLaneList,
} from '/ui-utils.js';
import { initWorkersUI } from '/workers-ui.js';
import { initTokensUI } from '/tokens-ui.js';
import { initByok } from '/byok.js';
import { initOnboarding } from '/onboarding.js';
import { initRecapAndDocs } from '/recap-docs.js';
import {
  getViewMode, setViewMode, applyViewMode, laneDisplayName, formatStatus,
  formatTier, formatPriority, stripSetupDirective, extractCardPreview,
  formatCardTiming, partitionLanes, buildLaneSelectHtml,
  buildSmartHarnessSelectHtml, renderDependencyChips,
  renderAntigravityInspectHelper, bindAntigravityInspectHelper,
} from '/card-ui.js';
const COLUMNS = [
  ['ready', 'Ready'],
  ['running', 'Running'],
  ['review', 'Review'],
  ['blocked', 'Blocked'],
  ['done', 'Done'],
];

const AGENT_CATALOG = [
  // CLI Pull-Workers
  { id: 'claude', name: 'Claude Code (CLI)', type: 'cli', desc: 'Anthropic terminal agent. Runs autonomously via worker-install.sh + adapters/claude.sh.' },
  { id: 'agy', name: 'Google Antigravity CLI (agy)', type: 'cli', desc: 'Antigravity terminal CLI (uses agy-headless automatically if installed). Pulls tasks via adapters/agy.sh.' },
  { id: 'agy-headless', name: 'Google Antigravity Headless (agy-headless)', type: 'cli', desc: 'Memory-isolated autonomous Antigravity pull-worker. Pairs with agy --hub (browser diffs) and agy agentview (terminal cockpit).' },
  { id: 'codex', name: 'OpenAI Codex (CLI)', type: 'cli', desc: 'OpenAI terminal coding agent. Pulls tasks via adapters/codex.sh or connects via codex mcp add.' },
  { id: 'aider', name: 'Aider (CLI)', type: 'cli', desc: 'Open-source git-native terminal pair programmer. Pulls tasks via adapters/aider.sh.' },
  { id: 'opencode', name: 'OpenCode (CLI)', type: 'cli', desc: 'Open-source BYO-key terminal coding agent. Pulls tasks via adapters/opencode.sh.' },
  { id: 'muse', name: 'Meta Muse (CLI / Autonomous)', type: 'cli', desc: 'Meta Muse (strong Free tier + Paid/CLI tiers). Connects as a background worker via adapters/muse.sh or direct CLI.' },
  { id: 'grok', name: 'Grok Build (CLI)', type: 'cli', desc: 'xAI terminal coding agent. Pulls tasks via adapters/grok.sh with model/effort tier routing.' },
  { id: 'openclaw', name: 'OpenClaw (CLI / Autonomous)', type: 'cli', desc: 'Multi-model autonomous workflow runtime connecting via adapters/custom.sh or MCP.' },
  { id: 'hermes', name: 'Hermes Agent (CLI)', type: 'cli', desc: 'Autonomous terminal coding and research agent running via custom adapter or CLI.' },
  { id: 'gemini-cli', name: 'Google Gemini CLI (gemini)', type: 'cli', desc: 'Google Gemini terminal CLI (free tier or Google AI Pro/Ultra). Pulls tasks via adapters/custom.sh.' },
  { id: 'custom', name: 'Custom CLI / Script', type: 'cli', desc: 'Any executable CLI agent or shell script via CUSTOM_AGENT_CMD in adapters/custom.sh.' },
  // GUI / IDE Agents
  { id: 'claude-gui', name: 'Claude Code (GUI) / Claude Desktop', type: 'gui', desc: 'Desktop app supporting local stdio MCP (100% private via agent-board-mcp) or Streamable HTTP.' },
  { id: 'cursor', name: 'Cursor (IDE)', type: 'gui', desc: 'AI-native IDE. Add to .cursor/mcp.json using local agent-board-mcp or Streamable HTTP.' },
  { id: 'windsurf', name: 'Windsurf (IDE)', type: 'gui', desc: 'Collaborative AI IDE. Connects via local stdio MCP bridge or Streamable HTTP.' },
  { id: 'cline', name: 'Cline / Roo Code (VS Code / JetBrains)', type: 'gui', desc: 'Open-source editor agent extension. Connects via local stdio MCP or Streamable HTTP.' },
  { id: 'copilot-ide', name: 'GitHub Copilot (IDE)', type: 'gui', desc: 'VS Code / JetBrains agent mode via .vscode/mcp.json (local stdio or Streamable HTTP).' },
  { id: 'agy-ide', name: 'Antigravity IDE / App / --hub / agentview', type: 'gui', desc: 'Antigravity desktop App, browser Web UI (agy --hub on localhost:4400), or persistent split-terminal cockpit (agy agentview / agy server) via local stdio MCP or Streamable HTTP.' },
  { id: 't3-code', name: 'T3 Code (GUI / Orchestrator)', type: 'gui', desc: 'Open-source multi-CLI control plane connecting via local stdio MCP or Streamable HTTP.' },
  // Cloud / Hosted Agents
  { id: 'claude-duet', name: 'Claude Duet / Web / Mobile (claude.ai)', type: 'cloud', desc: 'Cloud-hosted Claude surface. Requires HTTPS /mcp endpoint (Cloudflare Tunnel / Funnel) using OAuth 2.1.' },
  { id: 'devin', name: 'Devin (Cognition Cloud)', type: 'cloud', desc: 'Cloud autonomous software engineer. Connects over HTTPS to /mcp with a scoped Bearer token.' },
  { id: 'codex-web', name: 'OpenAI Codex Web / ChatGPT', type: 'cloud', desc: 'Hosted OpenAI agent surface. Connects over HTTPS to /mcp with OAuth 2.1 or Bearer auth.' },
  { id: 'copilot-cloud', name: 'GitHub Copilot Coding Agent (Cloud)', type: 'cloud', desc: 'Cloud GitHub agent. Connects over HTTPS to /mcp with a scoped Bearer token.' },
  { id: 'grokbot', name: 'Grok Bot (Cloud VM)', type: 'cloud', desc: 'Persistent cloud agent VM connecting over HTTPS to /mcp with a scoped Bearer token.' },
  { id: 'dot', name: 'Dot (Personal AI Assistant)', type: 'cloud', desc: 'Personal AI assistant connecting over HTTPS /mcp via OAuth 2.1 or a scoped Bearer token.' },
  { id: 'instinct', name: 'Instinct (Personal AI — iMessage / RCS)', type: 'cloud', desc: 'Personal AI assistant. Connects over HTTPS /mcp via Connected Apps (where enabled) or direct prompt with a scoped Bearer token.' },
];

let authToken = sessionStorage.getItem('agent_board_token') || localStorage.getItem('agent_board_token') || '';
function syncSignoutBtn() {
  const btn = document.getElementById('btn-signout');
  if (btn) btn.hidden = !authToken;
}
syncSignoutBtn();
let publicUrl = window.location.origin;
let currentTasks = [];
let currentWorkers = [];
let currentTokens = [];
let currentLanes = [];
let currentHarnesses = [];
let isAdmin = false;
let isHuman = false;
let isAdvisor = false;
let myApproverRoles = null;
let currentWorkspace = '';
let federatedTodayMode = false;
let fedTodayData = null;
let todayData = null;
let todayError = '';
let todayExpanded = false;
let toastTimer = null;
let activeMobileCol = null;
let userPickedMobileCol = false;
let doneLimit = 15;
let archiveLimit = 15;
let showArchived = false;
let showInitiativesOnly = false;
let archiveDays = 7;
let serverVersion = '';
let lastUpdateInfo = null;

function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 2600);
}

function switchTab(target) {
  document.querySelectorAll('.tab-btn').forEach((b) => b.setAttribute('aria-selected', String(b.dataset.tab === target)));
  ['board', 'workers', 'setup'].forEach((name) => {
    document.getElementById(`panel-${name}`).hidden = name !== target;
  });
}

function getHarnessCatalog() {
  if (currentHarnesses.length) {
    return currentHarnesses.map((h) => ({
      id: h.id,
      name: h.name,
      type: h.agent_type || 'cli',
      adapter: h.adapter || 'custom',
      default_cmd: h.default_cmd || '',
      desc: h.description || '',
      builtin: Boolean(h.builtin),
      online: Number(h.online_workers || 0),
      idle: Number(h.idle_workers || 0),
      waiting: Number(h.waiting_cards || 0),
    }));
  }
  return AGENT_CATALOG;
}

function syncLanesDatalist() {
  const dl = document.getElementById('lanes-datalist');
  if (dl) {
    const { active } = partitionLanes(currentLanes, currentTasks, currentWorkers);
    dl.innerHTML = active.map((ln) => {
      const lbl = laneDisplayName(ln.name, currentLanes);
      return `<option value="${esc(ln.name)}" label="${esc(lbl)}"></option>`;
    }).join('');
  }
  const filterSel = document.getElementById('filter-role');
  if (filterSel && filterSel.tagName === 'SELECT') {
    const prev = filterSel.value || '';
    filterSel.innerHTML = buildLaneSelectHtml(currentLanes, currentTasks, currentWorkers, prev, {
      includeAllOption: true,
      allLabel: 'All departments',
      showUnused: false,
    });
    filterSel.value = prev;
  }
  const ntRole = document.getElementById('nt-role');
  if (ntRole && ntRole.tagName === 'SELECT') {
    const prevRole = ntRole.value || 'general';
    ntRole.innerHTML = buildLaneSelectHtml(currentLanes, currentTasks, currentWorkers, prevRole, {
      allowCustom: true,
      showUnused: true,
    });
    if (prevRole && prevRole !== '__custom__' && [...ntRole.options].some((o) => o.value === prevRole)) {
      ntRole.value = prevRole;
    }
  }
}

function getLanePickerValues(inputId) {
  const inp = document.getElementById(inputId);
  return parseLaneList(inp ? inp.value : '');
}

function renderLanePicker(inputId, selectedList) {
  const inp = document.getElementById(inputId);
  const wrap = document.querySelector(`[data-lane-picker="${inputId}"]`);
  if (!inp || !wrap) return;
  const allowWildcard = wrap.dataset.allowWildcard === '1';
  let selected = parseLaneList(selectedList !== undefined ? selectedList : inp.value);
  if (allowWildcard && selected.includes('*')) {
    selected = ['*'];
  }
  inp.value = selected.join(', ');

  const known = ['general'];
  const seen = new Set(known);
  for (const ln of currentLanes) {
    const n = String(ln.name || '').trim();
    if (n && !seen.has(n)) {
      seen.add(n);
      known.push(n);
    }
  }
  for (const s of selected) {
    if (s !== '*' && !seen.has(s)) {
      seen.add(s);
      known.push(s);
    }
  }

  const selLower = new Set(selected.map((s) => s.toLowerCase()));
  const chips = [];
  if (allowWildcard) {
    const isAll = selLower.has('*');
    chips.push(`<button type="button" class="lane-pick-chip" data-lane-choice="*" aria-pressed="${isAll ? 'true' : 'false'}">* All lanes</button>`);
  }
  for (const name of known) {
    const pressed = selLower.has(name.toLowerCase());
    const laneObj = currentLanes.find((x) => x.name.toLowerCase() === name.toLowerCase());
    const tip = laneObj && laneObj.description ? ` title="${esc(laneObj.description)}"` : '';
    chips.push(`<button type="button" class="lane-pick-chip" data-lane-choice="${esc(name)}" aria-pressed="${pressed ? 'true' : 'false'}"${tip}>${esc(name)}</button>`);
  }

  wrap.innerHTML = `
    <div class="lane-chip-grid">${chips.join('')}</div>
    <div class="lane-custom-row">
      <input type="text" id="${esc(inputId)}-custom" placeholder="+ add custom lane" aria-label="Add custom lane for ${esc(inputId)}">
      <button type="button" class="btn btn-sm" data-lane-add-btn="${esc(inputId)}">Add</button>
    </div>
  `;
}

function syncAllLanePickers() {
  document.querySelectorAll('[data-lane-picker]').forEach((wrap) => {
    if (wrap.closest('dialog[open]')) return;
    const id = wrap.dataset.lanePicker;
    if (id) renderLanePicker(id);
  });
}

document.addEventListener('click', (e) => {
  const chip = e.target.closest('.lane-pick-chip[data-lane-choice]');
  if (chip) {
    const wrap = chip.closest('[data-lane-picker]');
    if (!wrap) return;
    const inputId = wrap.dataset.lanePicker;
    const choice = chip.dataset.laneChoice;
    const allowWildcard = wrap.dataset.allowWildcard === '1';
    let cur = getLanePickerValues(inputId);
    if (choice === '*') {
      cur = cur.includes('*') ? [] : ['*'];
    } else {
      if (allowWildcard) cur = cur.filter((x) => x !== '*');
      const exists = cur.some((x) => x.toLowerCase() === choice.toLowerCase());
      if (exists) {
        cur = cur.filter((x) => x.toLowerCase() !== choice.toLowerCase());
      } else {
        cur.push(choice);
      }
    }
    renderLanePicker(inputId, cur);
    return;
  }

  const addBtn = e.target.closest('[data-lane-add-btn]');
  if (addBtn) {
    const inputId = addBtn.dataset.laneAddBtn;
    const wrap = addBtn.closest('[data-lane-picker]');
    const txtEl = document.getElementById(`${inputId}-custom`);
    if (!wrap || !txtEl) return;
    const parts = txtEl.value.split(',').map((s) => s.trim().toLowerCase()).filter(Boolean);
    if (!parts.length) return;
    const allowWildcard = wrap.dataset.allowWildcard === '1';
    let cur = getLanePickerValues(inputId);
    if (allowWildcard && !parts.includes('*')) cur = cur.filter((x) => x !== '*');
    for (const p of parts) {
      if (p === '*' && allowWildcard) {
        cur = ['*'];
        break;
      }
      if (!cur.some((x) => x.toLowerCase() === p)) cur.push(p);
    }
    txtEl.value = '';
    renderLanePicker(inputId, cur);
  }
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && e.target.matches('.lane-custom-row input')) {
    e.preventDefault();
    const btn = e.target.closest('.lane-custom-row')?.querySelector('[data-lane-add-btn]');
    if (btn) btn.click();
  }
});

function reviewerOptions(selected) {
  const opts = [
    `<option value=""${selected ? '' : ' selected'}>Any agent other than the builder</option>`,
    `<option value="other-type"${selected === 'other-type' ? ' selected' : ''}>A different agent type than the builder</option>`,
  ];
  for (const h of getHarnessCatalog()) {
    const sel = h.id === selected ? ' selected' : '';
    const avail = h.online ? ` · ${h.online} online` : '';
    opts.push(`<option value="${esc(h.id)}"${sel}>Only ${esc(h.id)} agents${esc(avail)}</option>`);
  }
  return opts.join('');
}

function syncReviewerField() {
  const isPair = document.getElementById('nt-tier').value === 'pair';
  const field = document.getElementById('nt-reviewer-field');
  field.style.display = isPair ? '' : 'none';
  if (isPair) {
    const sel = document.getElementById('nt-reviewer-type');
    sel.innerHTML = reviewerOptions(sel.value);
  }
}

function agentTypeOptions(selected) {
  return buildSmartHarnessSelectHtml(getHarnessCatalog(), currentWorkers, currentTasks, selected, getViewMode());
}

function workerOptions(harness, selected) {
  const opts = [`<option value="">${harness ? `Any ${esc(harness)} worker` : 'Any worker'}</option>`];
  for (const w of currentWorkers) {
    if (harness && String(w.harness || '').toLowerCase() !== harness.toLowerCase()) continue;
    const sel = w.id === selected ? ' selected' : '';
    opts.push(`<option value="${esc(w.id)}"${sel}>${esc(w.id)} (${esc(w.harness)}${w.online ? '' : ', offline'})</option>`);
  }
  if (selected && !currentWorkers.some((w) => w.id === selected)) {
    opts.push(`<option value="${esc(selected)}" selected>${esc(selected)} (not registered)</option>`);
  }
  return opts.join('');
}

function populateAssignmentSelects() {
  const typeSel = document.getElementById('nt-agent-type');
  const workerSel = document.getElementById('nt-worker');
  if (!typeSel || !workerSel) return;
  const prevType = typeSel.value;
  const prevWorker = workerSel.value;
  typeSel.innerHTML = agentTypeOptions(prevType);
  workerSel.innerHTML = workerOptions(typeSel.value, prevWorker);
}

async function approveWithToken(taskId, token) {
  const res = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/approve`, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify({ note: 'Approved from Web UI' }),
    cache: 'no-store',
  });
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, error: data.error || `HTTP ${res.status}` };
}

function setAuthUiState(signedOut) {
  document.body.dataset.auth = signedOut ? 'out' : 'in';
  const banner = document.getElementById('auth-banner');
  if (banner) banner.hidden = !signedOut;
}

async function api(method, path, body = null) {
  const headers = { Accept: 'application/json' };
  if (authToken) headers.Authorization = `Bearer ${authToken}`;
  if (body !== null) headers['Content-Type'] = 'application/json';
  const res = await fetch(path, { method, headers, body: body !== null ? JSON.stringify(body) : undefined, cache: 'no-store' });
  if (typeof pwaUI !== 'undefined' && pwaUI) pwaUI.notifyResponse(res);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    if (typeof pwaUI !== 'undefined' && pwaUI) pwaUI.clearOfflineCache();
    setAuthUiState(true);
    throw new Error('Unauthorized');
  }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  setAuthUiState(false);
  return data;
}

function renderBoard() {
  const filter = (document.getElementById('filter-role').value || '').trim().toLowerCase();
  const roleFiltered = filter ? currentTasks.filter((t) => (t.role || '').toLowerCase().includes(filter)) : currentTasks;
  const filtered = showInitiativesOnly ? roleFiltered.filter(isTaskInInitiative) : roleFiltered;
  initiativesUI.renderInitiativesOverview(filtered, showInitiativesOnly);
  const activeColumns = showArchived ? [...COLUMNS, ['archived', 'Archived']] : COLUMNS;

  const byStatus = Object.fromEntries(activeColumns.map(([status]) => [status, []]));
  for (const t of filtered) {
    if (byStatus[t.status]) byStatus[t.status].push(t);
  }

  if (!showArchived && activeMobileCol === 'archived') {
    activeMobileCol = null;
  }
  if (!userPickedMobileCol && activeMobileCol === null && filtered.length > 0) {
    const preferredOrder = ['running', 'review', 'blocked', 'ready', 'done', 'archived'];
    activeMobileCol = preferredOrder.find((s) => (byStatus[s] || []).length > 0) || 'ready';
  }
  const selectedCol = activeMobileCol || 'ready';

  const mobileBar = document.getElementById('mobile-col-bar');
  mobileBar.innerHTML = activeColumns.map(([status, label]) => {
    const count = byStatus[status].length;
    const pressed = status === selectedCol ? 'true' : 'false';
    return `<button type="button" class="mobile-col-btn" data-mobile-col="${status}" aria-pressed="${pressed}">${label} (${count})</button>`;
  }).join('');

  const laneColors = Object.fromEntries(currentLanes.filter((l) => l.color).map((l) => [l.name, l.color]));
  const grid = document.getElementById('kanban-grid');
  grid.dataset.cols = String(activeColumns.length);
  grid.innerHTML = activeColumns.map(([status, label]) => {
    const items = byStatus[status];
    const colLimit = status === 'done' ? doneLimit : (status === 'archived' ? archiveLimit : items.length);
    const visibleItems = items.slice(0, colLimit);
    const cards = visibleItems.map((t) => {
      const mode = getViewMode();
      const tierFmt = formatTier(t.tier, mode);
      const prioFmt = formatPriority(t.priority, mode);
      const laneLabel = laneDisplayName(t.role, currentLanes);
      const laneColor = laneColors[t.role] || '';
      const safeColor = /^#[0-9a-fA-F]{3,8}$/.test(laneColor) ? laneColor : '';
      const swatch = safeColor ? `<span class="lane-swatch" style="background:${safeColor}"></span>` : '';

      const previewTxt = extractCardPreview(t);
      const previewHtml = previewTxt ? `<p class="task-preview" title="${esc(previewTxt)}">${esc(previewTxt)}</p>` : '';
      const timingTxt = formatCardTiming(t, mode);

      const lastActTitle = `Last activity: ${fmtAbsTime(t.last_activity_at)}`;
      const stalePill = (t.stale_level === 'warn' || t.stale_level === 'danger')
        ? `<span class="pill" data-tone="${esc(t.stale_level)}" title="${esc(lastActTitle)}">${
          t.status === 'running' ? (mode === 'owner' ? 'Check-in overdue' : 'hb stale') : `idle ${esc(t.days_idle ?? 0)}d`
        }</span>`
        : '';
      const cCnt = Number(t.comment_count || 0);
      const hCnt = Number(t.handoff_count || 0);
      const countsHtml = (cCnt || hCnt)
        ? `<span class="task-foot-counts">${cCnt ? `<span title="${cCnt} comment(s)">💬 ${cCnt}</span>` : ''}${hCnt && mode === 'engineer' ? `<span title="${hCnt} handoff(s)">⇄ ${hCnt}</span>` : ''}</span>`
        : '';
      const depCount = Array.isArray(t.unmet_dependencies) ? t.unmet_dependencies.length : 0;
      const depPill = (t.status === 'ready' && depCount)
        ? `<span class="pill" data-tone="warn" title="Waiting on ${depCount} earlier task(s)">${mode === 'owner' ? `After ${depCount} step${depCount === 1 ? '' : 's'}` : `waiting on ${depCount} dep${depCount === 1 ? '' : 's'}`}</span>`
        : '';

      return `<button type="button" class="task-card" data-task-id="${esc(t.id)}">
        <p class="task-title">${esc(t.title)}</p>
        ${previewHtml}
        <div class="task-meta">
          <span class="pill">${swatch}${esc(laneLabel)}</span>
          ${tierFmt.showOnCard ? `<span class="pill" data-tone="${esc(tierFmt.tone)}">${esc(tierFmt.label)}</span>` : ''}
          ${prioFmt.showOnCard ? `<span class="pill"${prioFmt.tone ? ` data-tone="${esc(prioFmt.tone)}"` : ''}>${esc(prioFmt.label)}</span>` : ''}
          ${mode === 'engineer' ? assignmentChip(t, currentHarnesses) : ''}
          ${mode === 'engineer' ? pairChip(t) : ''}
          ${mode === 'engineer' ? swarmsUI.renderTierBadge(t) : ''}
          ${deliverablesUI.renderDoneCardBadge(t)}
          ${(t.subtasks_summary && Number(t.subtasks_summary.total || 0) > 0)
            ? `<span class="pill" data-tone="${t.subtasks_summary.done === t.subtasks_summary.total ? 'ok' : ''}">${esc(t.subtasks_summary.done)}/${esc(t.subtasks_summary.total)} steps</span>`
            : ''}
          ${depPill}
          ${mode === 'engineer' && t.harness ? `<span>@${esc(t.harness)}</span>` : ''}
        </div>
        <div class="task-foot" title="${esc(lastActTitle)}">
          <span>${esc(timingTxt)}</span>
          ${stalePill}
          ${countsHtml}
        </div>
      </button>`;
    }).join('') || `<div style="font-size:0.78rem;color:var(--muted);padding:0.4rem">Empty</div>`;
    const moreAttr = status === 'done' ? 'data-done-more="1"' : 'data-archived-more="1"';
    const showMore = (status === 'done' || status === 'archived') && items.length > colLimit
      ? `<button type="button" class="btn btn-show-more" ${moreAttr}>Show 25 more (${items.length - colLimit} remaining)</button>`
      : '';
    const mobileHidden = status !== selectedCol ? 'true' : 'false';
    return `<section class="col" data-col-status="${status}" data-mobile-hidden="${mobileHidden}">
      <div class="col-head"><h2>${label}</h2><span class="pill">${items.length}</span></div>
      <div class="col-cards">
        ${cards}
        ${showMore}
      </div>
    </section>`;
  }).join('');
  document.getElementById('board-summary').textContent = `${filtered.length} task(s)`;
  const showCleanEmpty = currentTasks.length === 0 && isAdmin && !showArchived && !currentWorkspace;
  document.getElementById('welcome-box').hidden = !showCleanEmpty;
  ['today-panel', 'board-toolbar', 'mobile-col-bar', 'kanban-grid'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.hidden = showCleanEmpty;
  });
  onboardingUI.syncBanners(currentTasks);

  const staleBtn = document.getElementById('btn-stale-sweep');
  if (staleBtn) {
    const staleTasks = currentTasks.filter((t) => t.stale_level === 'warn' || t.stale_level === 'danger');
    if (staleTasks.length > 0) {
      const hasDanger = staleTasks.some((t) => t.stale_level === 'danger');
      staleBtn.dataset.tone = hasDanger ? 'danger' : 'warn';
      staleBtn.textContent = `Stale: ${staleTasks.length}${isAdmin ? ' · Sweep' : ''}`;
      staleBtn.hidden = false;
    } else {
      staleBtn.hidden = true;
    }
  }
}

const TODAY_LABELS = {
  blind: ['Can\'t tell', 'danger'],
  check_failed: ['Check failed', 'danger'],
  check_overdue: ['Check overdue', 'danger'],
  approve_start: ['Approve to start', 'warn'],
  approve_result: ['Approve result', 'warn'],
  decision: ['Decide', 'warn'],
  awaiting_ship: ['Awaiting Ship', 'warn'],
  input: ['Answer', 'warn'],
};

function todayLabel(it) {
  if (TODAY_LABELS[it.kind]) return TODAY_LABELS[it.kind];
  if (it.tier === 'uncovered') return ['Nobody on it', ''];
  if (it.tier === 'stale') return ['Stale', ''];
  return [it.tier, ''];
}

function renderRemoteRefChip(ref) {
  const raw = String(ref || '').trim();
  if (!raw) return '';
  const sep = raw.indexOf('|');
  const label = sep >= 0 ? raw.slice(0, sep).trim() : raw;
  const url = sep >= 0 ? raw.slice(sep + 1).trim() : '';
  if (/^https?:\/\//i.test(url)) {
    return `<a class="deliv-chip deliv-pr" href="${esc(url)}" target="_blank" rel="noopener noreferrer">↗ ${esc(label || url)}</a>`;
  }
  return `<span class="pill" data-tone="pair">${esc(raw)}</span>`;
}

function renderWorkspaceFilter(workspaces) {
  const sel = document.getElementById('filter-workspace');
  if (!sel) return;
  const prev = currentWorkspace;
  const opts = ['<option value="">All workspaces</option>'];
  let hasPrev = !prev;
  for (const w of workspaces || []) {
    const name = typeof w === 'string' ? w : String(w?.name || '').trim();
    if (!name) continue;
    if (name === prev) hasPrev = true;
    const meta = typeof w === 'object' && w.open_count != null ? ` (${w.open_count} open)` : (w?.source === 'remote' ? ' (remote)' : '');
    opts.push(`<option value="${esc(name)}"${name === prev ? ' selected' : ''}>${esc(name)}${esc(meta)}</option>`);
  }
  if (prev && !hasPrev) opts.push(`<option value="${esc(prev)}" selected>${esc(prev)}</option>`);
  sel.innerHTML = opts.join('');
  sel.value = prev;
  sel.hidden = opts.length <= 2 && !prev;
}

function canApproveLane(lane) {
  if (!isHuman) return false;
  if (!Array.isArray(myApproverRoles) || !myApproverRoles.length) return true;
  const low = myApproverRoles.map((r) => String(r || '').trim().toLowerCase());
  return low.includes('*') || low.includes(String(lane || '').trim().toLowerCase());
}

function renderToday() {
  const list = document.getElementById('today-list');
  const more = document.getElementById('btn-today-more');
  const sub = document.getElementById('today-sub');
  if (todayError) {
    list.innerHTML = `<li><p class="today-error">Could not load Today (${esc(todayError)}). Until it loads, nobody can tell what needs you.</p></li>`;
    more.hidden = true;
    return;
  }
  if (federatedTodayMode && (isAdmin || isHuman) && fedTodayData) {
    federationUI.renderFederatedToday(fedTodayData, list);
    more.hidden = true;
    return;
  }
  if (!todayData) {
    list.innerHTML = '';
    more.hidden = true;
    return;
  }
  const top = todayData.top || [];
  const rest = todayData.more || [];
  const items = todayExpanded ? top.concat(rest) : top;
  sub.textContent = todayData.total
    ? `${todayData.total} thing${todayData.total === 1 ? '' : 's'} need${todayData.total === 1 ? 's' : ''} a person, most important first.`
    : 'What needs you, most important first.';
  if (!items.length) {
    list.innerHTML = `<li><p class="today-empty">${esc(todayData.message || 'Nothing needs you right now.')}</p></li>`;
  } else {
    list.innerHTML = items.map((it) => {
      const [label, tone] = todayLabel(it);
      const ids = it.task_ids || [];
      const target = ids.length === 1
        ? `data-today-task="${esc(ids[0])}"`
        : (it.lane ? `data-today-lane="${esc(it.lane)}"` : (ids.length ? `data-today-task="${esc(ids[0])}"` : ''));
      const action = it.action && it.action.label ? ` ${esc(it.action.label)}.` : '';
      const outOfScope = it.can_approve === false;
      const scopePill = outOfScope
        ? `<span class="pill" data-tone="warn" title="Your human token is scoped to other lanes">Not your lane</span> `
        : '';
      return `<li class="today-item" data-tier="${esc(it.tier)}" data-kind="${esc(it.kind)}"${outOfScope ? ' data-can-approve="false"' : ''}>
        <button type="button" ${target} title="${esc(it.action?.label || '')}">
          <span class="pill"${tone ? ` data-tone="${tone}"` : ''}>${esc(outOfScope ? `${label} (other lane)` : label)}</span>
          <span class="today-title">${scopePill}${esc(it.title)}</span>
          <span class="today-why">${esc(it.why)}${action}</span>
        </button>
        ${deliverablesUI.renderTodayShipExtras(it)}
      </li>`;
    }).join('');
  }
  more.hidden = !rest.length;
  more.textContent = todayExpanded ? 'Show fewer' : `Show ${rest.length} more`;
  more.setAttribute('aria-expanded', String(todayExpanded));
}

let currentDetailTaskId = '';

async function openTaskDetail(taskId) {
  currentDetailTaskId = taskId;
  const d = await api('GET', `/api/tasks/${encodeURIComponent(taskId)}`);
  const t = d.task;
  const mode = getViewMode();
  const tierFmt = formatTier(t.tier, mode);
  const prioFmt = formatPriority(t.priority, mode);
  const laneLabel = laneDisplayName(t.role, currentLanes);
  document.getElementById('td-title').textContent = t.title;

  const auditRe = /^\[(Completed|Blocked|Approved|Requeued|Archived|Unarchived|stale-sweep)\b/i;
  const redactedRe = /^\[Redacted by\b/i;
  const commentsHtml = (d.comments || []).map((c) => {
    const bodyTxt = (c.body || '').trim();
    const isRedacted = redactedRe.test(bodyTxt);
    const isAudit = isRedacted || auditRe.test(bodyTxt);
    const tsStr = fmtAbsTime(c.created_at);
    const redactBtn = initiativesUI.renderCommentRedactButton(c, isAdmin);
    return `<div class="comment-item${isAudit ? ' comment-audit' : ''}${isRedacted ? ' comment-redacted' : ''}">
      <div class="comment-head">
        <span>${esc(c.author)}</span>
        <span style="display:inline-flex;align-items:center;gap:0.4rem"><span title="${esc(tsStr)}">${esc(tsStr)}</span>${redactBtn}</span>
      </div>
      <div class="comment-body" style="font-size:${isAudit ? '0.77rem' : '0.84rem'};line-height:1.45">${isAudit ? esc(c.body) : renderMarkdown(c.body)}</div>
    </div>`;
  }).join('') || '<p style="font-size:0.8rem;color:var(--muted)">No comments yet.</p>';

  const handoffsHtml = (d.handoffs || []).map((h) => {
    const verifiedLine = h.verified_at
      ? `<p style="font-size:0.74rem;color:var(--ok)"><strong>Verified (${esc(h.verify_outcome || 'approved')}):</strong> by ${esc(h.verified_by || 'admin')} at ${esc(fmtAbsTime(h.verified_at))}${h.verify_notes ? ` — ${esc(h.verify_notes)}` : ''}</p>`
      : '';
    return `<div class="handoff-card">
      <div class="handoff-head">
        <strong>Handoff by ${esc(h.author)} (${esc(h.harness)})</strong>
        <span class="mono" style="font-size:0.72rem;color:var(--muted)">${esc(fmtAbsTime(h.created_at))}</span>
      </div>
      <p><strong>Findings:</strong> ${renderInlineMd(esc(h.observation))}</p>
      <p><strong>Recommendation:</strong> ${renderInlineMd(esc(h.conclusion))}</p>
      ${h.verification_method ? `<p><strong>Verification:</strong> ${renderInlineMd(esc(h.verification_method))}</p>` : ''}
      ${h.caveats ? `<p><strong>Caveats:</strong> ${renderInlineMd(esc(h.caveats))}</p>` : ''}
      ${h.artifacts ? `<p><strong>Artifacts:</strong> ${renderInlineMd(esc(h.artifacts))}</p>` : ''}
      ${h.logic_chain ? `<p><strong>Logic Chain:</strong> ${renderInlineMd(esc(h.logic_chain))}</p>` : ''}
      ${verifiedLine}
    </div>`;
  }).join('');

  const calloutHtml = deliverablesUI.renderStatusBanner(d);

  const nowSec = Math.floor(Date.now() / 1000);
  const timingParts = [
    `<span title="${esc(fmtAbsTime(t.created_at))}">Opened: <strong>${esc(fmtCompactAge(t.age_sec))} ago</strong></span>`,
    `<span>In ${esc(t.status)}: <strong>${esc(fmtCompactAge(t.in_status_sec))}</strong></span>`,
    `<span title="Last activity: ${esc(fmtAbsTime(t.last_activity_at))}">Idle: <strong>${esc(t.days_idle ?? 0)}d</strong>${t.stale_level && t.stale_level !== 'ok' ? ` <span class="pill" data-tone="${esc(t.stale_level)}" style="padding:0.05rem 0.4rem;font-size:0.66rem">${esc(t.stale_level)}</span>` : ''}</span>`,
  ];
  if (t.status === 'running' && t.lease_expires_at) {
    const rem = Number(t.lease_expires_at) - nowSec;
    timingParts.push(`<span title="Lease expires: ${esc(fmtAbsTime(t.lease_expires_at))}">Lease: <strong>${rem > 0 ? `${esc(fmtDur(rem))} left` : 'expired'}</strong></span>`);
  }
  if (t.completed_at) {
    timingParts.push(`<span title="${esc(fmtAbsTime(t.completed_at))}">Completed: <strong>${esc(new Date(Number(t.completed_at) * 1000).toLocaleDateString())}</strong></span>`);
  }
  if (t.archived_at) {
    timingParts.push(`<span title="${esc(fmtAbsTime(t.archived_at))}">Archived: <strong>${esc(new Date(Number(t.archived_at) * 1000).toLocaleDateString())}</strong></span>`);
  }

  const runs = d.runs || [];
  const runsHtml = runs.length
    ? `<details class="tip-box">
        <summary>Execution Runs (${runs.length})</summary>
        <div style="display:grid;grid-template-columns:minmax(0,1fr);gap:0.35rem;margin-block-start:0.5rem;min-inline-size:0">
          ${runs.map((r) => `<div class="mono" style="font-size:0.74rem;padding:0.35rem 0.5rem;border:1px solid var(--border);border-radius:6px;min-inline-size:0;overflow-wrap:anywhere">
            #${esc(r.id)} · ${esc(r.worker_id || 'worker')} (${esc(r.harness || '?')}) · <strong>${esc(r.outcome || 'running')}</strong>
            · started ${esc(fmtAbsTime(r.started_at))}${r.ended_at ? ` · ended ${esc(fmtAbsTime(r.ended_at))}` : ''}
            ${r.notes ? `<div style="color:var(--muted);margin-top:0.2rem">${esc(r.notes)}</div>` : ''}
          </div>`).join('')}
        </div>
      </details>`
    : '';

  const deadEnds = d.dead_ends || [];
  const deadEndsHtml = deadEnds.length
    ? `<details class="tip-box">
        <summary>Dead Ends (${deadEnds.length})</summary>
        <div style="display:grid;grid-template-columns:minmax(0,1fr);gap:0.35rem;margin-block-start:0.5rem;min-inline-size:0">
          ${deadEnds.map((de) => `<div style="font-size:0.78rem;padding:0.4rem 0.55rem;border:1px solid var(--border);border-radius:6px;min-inline-size:0;overflow-wrap:anywhere">
            <div class="mono" style="font-size:0.7rem;color:var(--muted)">${esc(de.author || 'agent')} (${esc(de.harness || '?')}) · ${esc(fmtAbsTime(de.created_at))}</div>
            <div><strong>Approach:</strong> ${esc(de.approach)}</div>
            <div><strong>Why failed:</strong> ${esc(de.why_failed)}</div>
            ${de.evidence ? `<div style="color:var(--muted)"><strong>Evidence:</strong> ${esc(de.evidence)}</div>` : ''}
          </div>`).join('')}
        </div>
      </details>`
    : '';

  const depsHtml = renderDependencyChips(t, currentTasks);
  const moveLaneOpts = buildLaneSelectHtml(currentLanes, currentTasks, currentWorkers, t.role, { showUnused: true });
  const moveLaneHtml = (!isAdvisor && t.status !== 'done' && t.status !== 'archived')
    ? `<div style="display:flex;flex-wrap:wrap;gap:0.4rem;align-items:center;font-size:0.82rem"><strong>Department:</strong><select id="td-lane-sel" aria-label="Move to department">${moveLaneOpts}</select><button type="button" class="btn btn-sm" id="td-move-lane">Move</button></div>`
    : '';
  const cleanBody = stripSetupDirective(t.body);

  document.getElementById('td-body').innerHTML = `
    ${onboardingUI.renderTaskSetupBar(t)}
    ${calloutHtml}
    ${initiativesUI.renderInitiativeStrip(d)}
    <div class="td-summary-strip">
      <span class="pill">${esc(formatStatus(t.status))}</span>
      <span class="pill">${esc(laneLabel)}</span>
      <span class="pill" data-tone="${esc(tierFmt.tone)}">${esc(tierFmt.label)}</span>
      <span class="pill"${prioFmt.tone ? ` data-tone="${esc(prioFmt.tone)}"` : ''}>${esc(prioFmt.label)}</span>
      ${t.approved_by ? `<span class="pill" data-tone="ok">Approved by ${esc(t.approved_by)}</span>` : ''}
      ${t.workspace ? `<span class="pill">${esc(t.workspace)}</span>` : ''}
      ${t.remote_ref ? renderRemoteRefChip(t.remote_ref) : ''}
      <span class="td-summary-for">For: <strong>${esc(describeAssignment(t))}</strong></span>
    </div>
    ${depsHtml}
    ${cleanBody ? `<div class="md-prose">${renderMarkdown(cleanBody)}</div>` : ''}
    ${t.acceptance ? `<p style="margin:0;font-size:0.85rem"><strong>Done when:</strong> ${renderInlineMd(esc(t.acceptance))}</p>` : ''}
    ${handoffsHtml}
    <details class="eng-details" id="td-eng-details"${mode === 'engineer' ? ' open' : ''}>
      <summary>Manage Department, Helper &amp; Engineering Details</summary>
      <div class="eng-details-body">
        ${moveLaneHtml}
        <div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.45rem;font-size:0.82rem">
          <strong>Helper:</strong>
          ${(t.status === 'ready' || t.status === 'blocked') ? `
            <select id="td-assign-type" aria-label="Agent type">${agentTypeOptions(t.assigned_harness || '')}</select>
            <select id="td-assign-worker" aria-label="Specific worker">${workerOptions(t.assigned_harness || '', t.assigned_worker || '')}</select>
            <button type="button" class="btn btn-sm" id="td-assign">Reassign</button>` : `<span>${esc(describeAssignment(t))}</span>`}
        </div>
        ${t.repo ? `<div style="font-size:0.8rem;color:var(--muted)"><strong>Repo:</strong> <code>${esc(t.repo)}</code></div>` : ''}
        ${renderAntigravityInspectHelper(t)}
        <div class="timing-strip">${timingParts.join('')}</div>
        ${t.tier === 'pair' ? `<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.45rem;font-size:0.82rem">
          <strong>Pair:</strong>
          <span>builder ${esc(t.builder_worker || (t.status === 'running' ? t.worker_id : '') || 'not yet')}${t.builder_harness ? ` (${esc(t.builder_harness)})` : ''}</span>
          <span>· reviewer ${esc(t.reviewer_worker || (t.status === 'review' ? 'waiting for one' : 'not yet'))}${t.reviewer_harness ? ` (${esc(t.reviewer_harness)})` : ''}</span>
          <span>· ${esc(describeReviewer(t.reviewer_type))}</span>
          ${Number(t.review_round || 0) ? `<span class="pill" data-tone="warn">changes requested ${esc(t.review_round)}×</span>` : ''}
        </div>` : ''}
        ${swarmsUI.renderTaskSwarmSection(d)}
        ${runsHtml}
        ${deadEndsHtml}
      </div>
    </details>
    <div style="min-inline-size:0"><strong style="font-size:0.84rem">Comments (${(d.comments || []).length})</strong><div style="display:grid;grid-template-columns:minmax(0,1fr);gap:0.45rem;margin-top:0.4rem;min-inline-size:0">${commentsHtml}</div></div>
    <div class="field">
      <label for="td-comment-input">Add Comment</label>
      ${initiativesUI.renderSecretGuardBanner(d)}
      <div class="comment-compose">
        <input id="td-comment-input" placeholder="${d.secret_input_warning?.warn ? `Do not paste secrets here — add to ${esc(d.secret_input_warning.recommended_path || '~/.config/agent-board/secrets.env')} and confirm...` : 'Write a note or answer for helpers...'}">
        <button type="button" class="btn btn-primary" id="td-add-comment">Post</button>
      </div>
    </div>`;

  const actions = [];
  if (t.status === 'review' || (t.tier === 'gate' && !t.approved_by && t.status !== 'archived')) {
    const base = t.tier === 'pair' ? 'Approve as human' : 'Approve';
    const laneOk = !isHuman || canApproveLane(t.role);
    const lbl = !isHuman ? `${base} (human token)` : (laneOk ? base : `${base} (lane restricted)`);
    const tip = !laneOk
      ? `Your human token is scoped to: ${(myApproverRoles || []).join(', ')}`
      : (t.tier === 'pair'
        ? 'A second agent normally reviews pair cards; a human approval overrides that'
        : 'Approvals need a human approver');
    actions.push(`<button type="button" class="btn ${laneOk ? 'btn-primary' : ''}" id="td-approve"${laneOk ? '' : ' disabled'} title="${esc(tip)}">${lbl}</button>`);
  }
  if (t.status === 'blocked' || t.status === 'review') {
    actions.push(`<button type="button" class="btn" id="td-unblock">Requeue to Ready</button>`);
  }
  if (t.status === 'archived') {
    if (!needsSignoff(t.tier) || t.approved_by) {
      actions.push(`<button type="button" class="btn" id="td-unarchive-done">Restore to Done</button>`);
    }
    actions.push(`<button type="button" class="btn" id="td-unarchive-ready">Reopen to Ready</button>`);
  } else if (!needsSignoff(t.tier) || isAdmin || t.approved_by) {
    actions.push(`<button type="button" class="btn" id="td-archive">Archive</button>`);
  }
  document.getElementById('td-foot').innerHTML = `<div class="td-foot-meta"><span>Added by ${esc(t.created_by)}</span><button type="button" class="td-id-pill" id="td-copy-id" title="Copy task ID">${esc(t.id)}</button></div><div style="display:flex;gap:0.5rem;flex-wrap:wrap">${actions.join('')}</div>`;
  document.getElementById('td-copy-id')?.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(t.id); showToast(`Copied ${t.id}`); } catch (_) { showToast(t.id); }
  });
  document.getElementById('td-body').querySelectorAll('[data-open-task]').forEach((btn) => {
    btn.addEventListener('click', () => openTaskDetail(btn.dataset.openTask));
  });
  swarmsUI.bindTaskSwarmEvents(document.getElementById('td-body'), d);
  initiativesUI.bindTaskInitiativeAndSecretEvents(document.getElementById('td-body'), d);
  onboardingUI.bindTaskSetupBar(document.getElementById('td-body'), t);
  bindAntigravityInspectHelper(document.getElementById('td-body'), showToast);

  document.getElementById('td-add-comment').onclick = async () => {
    const val = document.getElementById('td-comment-input').value.trim();
    if (!val) return;
    if (!initiativesUI.canSubmitComment(document.getElementById('td-body'), d, val)) return;
    try {
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/comment`, { body: val });
      await openTaskDetail(taskId);
    } catch (err) {
      showToast(err.message);
    }
  };
  document.getElementById('td-move-lane')?.addEventListener('click', async () => {
    const newRole = document.getElementById('td-lane-sel')?.value || '';
    if (!newRole || newRole === t.role) return;
    try {
      await api('PATCH', `/api/tasks/${encodeURIComponent(taskId)}`, { role: newRole });
      showToast(`Moved ${taskId} to ${newRole}`);
      await openTaskDetail(taskId);
      await refreshAll();
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById('td-approve')?.addEventListener('click', async () => {
    if (isHuman) {
      try {
        await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/approve`, { note: 'Approved from Web UI' });
        document.getElementById('task-detail-dialog').close();
        await refreshAll();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const remembered = sessionStorage.getItem('agent_board_approver_token');
    if (remembered) {
      const res = await approveWithToken(taskId, remembered);
      if (res.ok) {
        document.getElementById('task-detail-dialog').close();
        showToast('Approved');
        await refreshAll();
        return;
      }
      sessionStorage.removeItem('agent_board_approver_token');
    }
    document.getElementById('ap-task-id').value = taskId;
    document.getElementById('ap-token').value = '';
    document.getElementById('ap-status').textContent = 'Admin tokens cannot approve gate cards. Paste a human approver token, or create one with: agent-board token invite';
    document.getElementById('approve-dialog').showModal();
  });
  document.getElementById('td-assign-type')?.addEventListener('change', (ev) => {
    document.getElementById('td-assign-worker').innerHTML = workerOptions(ev.target.value, '');
  });
  document.getElementById('td-assign')?.addEventListener('click', async () => {
    try {
      const res = await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/assign`, {
        assigned_harness: document.getElementById('td-assign-type').value,
        assigned_worker: document.getElementById('td-assign-worker').value,
      });
      showToast((res.warnings && res.warnings[0]) || `Now for ${describeAssignment(res.task)}`);
      await refreshAll();
      await openTaskDetail(taskId);
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById('td-unblock')?.addEventListener('click', async () => {
    try {
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/unblock`, { note: 'Requeued from Web UI' });
      document.getElementById('task-detail-dialog').close();
      await refreshAll();
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById('td-archive')?.addEventListener('click', async () => {
    try {
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/archive`, { reason: 'Archived from Web UI' });
      document.getElementById('task-detail-dialog').close();
      showToast('Task archived');
      await refreshAll();
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById('td-unarchive-done')?.addEventListener('click', async () => {
    try {
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/unarchive`, { status: 'done', note: 'Restored from Web UI' });
      document.getElementById('task-detail-dialog').close();
      showToast('Restored to Done');
      await refreshAll();
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById('td-unarchive-ready')?.addEventListener('click', async () => {
    try {
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/unarchive`, { status: 'ready', note: 'Reopened from Web UI' });
      document.getElementById('task-detail-dialog').close();
      showToast('Reopened to Ready');
      await refreshAll();
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById('task-detail-dialog').showModal();
}

async function refreshAll(surfaceError = false) {
  try {
    const me = await api('GET', '/api/me');
    isAdmin = Boolean(me.identity?.admin);
    isHuman = Boolean(me.identity?.human);
    isAdvisor = Boolean(me.identity?.advisor);
    myApproverRoles = Array.isArray(me.identity?.approver_roles) ? me.identity.approver_roles : null;
    document.getElementById('btn-add-human').hidden = !isHuman;
    document.getElementById('btn-add-advisor').hidden = !isAdmin;
    document.getElementById('advisor-pill').hidden = !isAdvisor;
    document.getElementById('btn-new-task').hidden = isAdvisor;
    const newSwarmBtn = document.getElementById('btn-new-swarm');
    if (newSwarmBtn) newSwarmBtn.hidden = isAdvisor;
    publicUrl = me.public_url || window.location.origin;
    serverVersion = String(me.version || '');
    lastUpdateInfo = me.update || null;
    workersUI.updateSetupSnippets();
    archiveDays = me.archive_days ?? 7;
    const policyPill = document.getElementById('archive-policy-pill');
    if (policyPill) {
      policyPill.textContent = archiveDays > 0 ? `Auto-archive: ${archiveDays}d` : 'Auto-archive: Off';
    }
    document.getElementById('tokens-card').hidden = !isAdmin;
    document.getElementById('notifications-card').hidden = !isAdmin;
    const fedCard = document.getElementById('federation-card');
    if (fedCard) fedCard.hidden = !isAdmin;
    const auditBtn = document.getElementById('btn-audit-log');
    if (auditBtn) auditBtn.hidden = !isAdmin;
    document.getElementById('btn-add-worker').hidden = !isAdmin;
    document.getElementById('btn-add-lane').hidden = !isAdmin;
    document.getElementById('btn-add-harness').hidden = !isAdmin;
    const updatePill = document.getElementById('update-pill');
    if (me.update && me.update.update_available) {
      updatePill.textContent = `Update ${me.update.latest} available`;
      updatePill.hidden = false;
    } else {
      updatePill.hidden = true;
    }

    const wsQs = currentWorkspace ? `workspace=${encodeURIComponent(currentWorkspace)}` : '';
    const tasksParams = [showArchived ? 'include_archived=1&limit=500' : '', wsQs].filter(Boolean).join('&');
    const tasksUrl = tasksParams ? `/api/tasks?${tasksParams}` : '/api/tasks';
    const todayUrl = `/api/today?visible=5${wsQs ? `&${wsQs}` : ''}`;
    const useFedToday = federatedTodayMode && (isAdmin || isHuman);
    const [tRes, wRes, lRes, hRes, sRes, wsRes, todayRes] = await Promise.all([
      api('GET', tasksUrl),
      api('GET', '/api/workers'),
      api('GET', '/api/lanes').catch(() => ({ lanes: [] })),
      api('GET', '/api/harnesses').catch(() => ({ harnesses: [] })),
      api('GET', '/api/schedules').catch(() => ({ schedules: [] })),
      api('GET', '/api/workspaces').catch(() => ({ workspaces: [] })),
      (useFedToday ? federationUI.loadFederatedToday(currentWorkspace) : api('GET', todayUrl))
        .then((d) => ({ ok: d }), (err) => ({ err: err.message || String(err) })),
    ]);
    renderWorkspaceFilter(wsRes.workspaces || []);
    fedTodayData = useFedToday ? (todayRes.ok || null) : null;
    todayData = useFedToday ? null : (todayRes.ok || null);
    todayError = todayRes.err || '';
    await federationUI.loadBoards();
    renderToday();
    currentTasks = tRes.tasks || [];
    workersUI.renderLanes(lRes.lanes || []);
    workersUI.renderHarnesses(hRes.harnesses || []);
    workersUI.renderSchedules(sRes.schedules || []);
    renderBoard();
    workersUI.renderWorkers(wRes.workers || []);
    const schBtn = document.getElementById('btn-add-schedule');
    if (schBtn) schBtn.hidden = !isAdmin;
    const jcBtn = document.getElementById('btn-worker-join-code');
    if (jcBtn) jcBtn.hidden = !isAdmin;
    if (isAdmin) {
      const [tokRes, pendRes, notifRes] = await Promise.all([
        api('GET', '/api/tokens'),
        api('GET', '/api/workers/pending').catch(() => ({ pending: [] })),
        api('GET', '/api/notifications').catch(() => ({ channels: [] })),
      ]);
      tokensUI.renderTokens(tokRes.tokens || []);
      workersUI.renderPendingWorkers(pendRes.pending || []);
      notifUI.render(notifRes);
    } else {
      workersUI.renderPendingWorkers([]);
      notifUI.render({ channels: [] });
    }
    document.getElementById('invites-wrap').hidden = !(isAdmin && isHuman);
    if (isAdmin && isHuman) {
      const invRes = await api('GET', '/api/invites');
      tokensUI.renderInvites(invRes.invites || []);
    }
    return true;
  } catch (err) {
    if (surfaceError) showToast(err.message === 'Unauthorized' ? 'Invalid or expired token' : err.message);
    return false;
  }
}

// Tab switching
document.querySelectorAll('.tab-btn').forEach((btn) => {
  btn.addEventListener('click', () => switchTab(btn.dataset.tab));
});

// Copy buttons
document.addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-copy]');
  if (!btn) return;
  const src = document.getElementById(btn.dataset.copy);
  if (!src) return;
  try {
    await navigator.clipboard.writeText(src.textContent || '');
    const prev = btn.textContent;
    btn.textContent = 'Copied';
    showToast('Copied to clipboard');
    setTimeout(() => { btn.textContent = prev; }, 1400);
  } catch (_) {
    showToast('Copy failed — select text manually');
  }
});

document.getElementById('btn-help').addEventListener('click', () => {
  recapDocsUI.openDocs('ai');
});

document.getElementById('btn-open-wizard')?.addEventListener('click', () => onboardingUI.openWizard());
document.getElementById('btn-setup-open-wizard')?.addEventListener('click', () => onboardingUI.openWizard());

document.getElementById('btn-seed-business').addEventListener('click', async () => {
  try {
    await api('POST', '/api/demo/business', {});
    showToast('Loaded the Hillside Landscaping demo');
    await refreshAll();
    document.getElementById('today-panel').scrollIntoView({ block: 'start' });
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('btn-seed-demo').addEventListener('click', async () => {
  try {
    await api('POST', '/api/demo/seed', {});
    showToast('Loaded sample tasks and mock workers');
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('btn-welcome-worker').addEventListener('click', () => {
  switchTab('workers');
  document.getElementById('btn-add-worker').click();
});

document.querySelectorAll('[data-close]').forEach((btn) => {
  btn.addEventListener('click', () => document.getElementById(btn.dataset.close)?.close());
});

document.getElementById('btn-refresh').addEventListener('click', refreshAll);
document.getElementById('filter-role').addEventListener('change', renderBoard);
document.getElementById('filter-role').addEventListener('input', renderBoard);
document.getElementById('btn-view-mode')?.addEventListener('click', () => {
  const next = setViewMode(getViewMode() === 'engineer' ? 'owner' : 'engineer');
  const tpl = document.getElementById('worker-templates-details');
  if (tpl && !tpl.dataset.userToggled) tpl.open = next === 'engineer';
  const byokD = document.getElementById('byok-details');
  if (byokD) byokD.open = next === 'engineer';
  renderBoard();
  populateAssignmentSelects();
  syncLanesDatalist();
  workersUI.renderWorkers(currentWorkers);
  workersUI.renderLanes(currentLanes);
  workersUI.renderHarnesses(currentHarnesses);
});
document.getElementById('worker-templates-details')?.addEventListener('toggle', (e) => {
  e.currentTarget.dataset.userToggled = '1';
});
document.getElementById('workers-tbody')?.addEventListener('click', (e) => {
  if (e.target.closest('#btn-workers-empty-wizard')) onboardingUI.openWizard();
  else if (e.target.closest('#btn-workers-empty-add')) document.getElementById('btn-add-worker')?.click();
});
document.getElementById('nt-role')?.addEventListener('change', (e) => {
  const custom = document.getElementById('nt-role-custom');
  if (!custom) return;
  const isCustom = e.target.value === '__custom__';
  custom.hidden = !isCustom;
  custom.required = isCustom;
  if (isCustom) custom.focus();
});
document.getElementById('filter-workspace')?.addEventListener('change', (e) => {
  currentWorkspace = e.target.value;
  refreshAll();
});
document.getElementById('btn-today-federated')?.addEventListener('click', (e) => {
  federatedTodayMode = !federatedTodayMode;
  e.currentTarget.setAttribute('aria-pressed', String(federatedTodayMode));
  refreshAll();
});

document.getElementById('auth-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  authToken = document.getElementById('token-input').value.trim();
  const remember = document.getElementById('auth-remember').checked;
  sessionStorage.removeItem('agent_board_token');
  localStorage.removeItem('agent_board_token');
  pwaUI.clearOfflineCache();
  if (authToken) {
    if (remember) localStorage.setItem('agent_board_token', authToken);
    else sessionStorage.setItem('agent_board_token', authToken);
  }
  syncSignoutBtn();
  await refreshAll(true);
});

document.getElementById('btn-standup').addEventListener('click', () => {
  recapDocsUI.openRecap(24);
});

document.getElementById('btn-signout').addEventListener('click', () => {
  authToken = '';
  sessionStorage.removeItem('agent_board_token');
  localStorage.removeItem('agent_board_token');
  pwaUI.clearOfflineCache();
  document.getElementById('token-input').value = '';
  syncSignoutBtn();
  setAuthUiState(true);
  showToast('Signed out — token cleared');
  refreshAll();
});

document.getElementById('btn-welcome-new-task')?.addEventListener('click', () => {
  document.getElementById('btn-new-task').click();
});

document.getElementById('btn-new-task').addEventListener('click', () => {
  document.getElementById('nt-status').textContent = '';
  const ntWs = document.getElementById('nt-workspace');
  if (ntWs && !ntWs.value && currentWorkspace) ntWs.value = currentWorkspace;
  const ntCustom = document.getElementById('nt-role-custom');
  if (ntCustom) { ntCustom.hidden = true; ntCustom.required = false; ntCustom.value = ''; }
  const ntEng = document.getElementById('nt-eng-details');
  if (ntEng) ntEng.open = getViewMode() === 'engineer';
  syncLanesDatalist();
  populateAssignmentSelects();
  syncReviewerField();
  document.getElementById('new-task-dialog').showModal();
});

document.getElementById('nt-tier').addEventListener('change', syncReviewerField);

document.getElementById('nt-agent-type').addEventListener('change', (e) => {
  document.getElementById('nt-worker').innerHTML = workerOptions(e.target.value, '');
});

document.getElementById('approve-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const taskId = document.getElementById('ap-task-id').value;
  const token = document.getElementById('ap-token').value.trim();
  const res = await approveWithToken(taskId, token);
  if (!res.ok) {
    document.getElementById('ap-status').textContent = res.status === 401 ? 'That token is not valid.' : res.error;
    return;
  }
  if (document.getElementById('ap-remember').checked) sessionStorage.setItem('agent_board_approver_token', token);
  document.getElementById('ap-token').value = '';
  document.getElementById('approve-dialog').close();
  document.getElementById('task-detail-dialog').close();
  showToast('Approved');
  await refreshAll();
});

document.getElementById('today-list').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-today-task], button[data-today-lane]');
  if (!btn) return;
  if (btn.dataset.todayTask) {
    openTaskDetail(btn.dataset.todayTask);
    return;
  }
  const filter = document.getElementById('filter-role');
  filter.value = btn.dataset.todayLane;
  renderBoard();
  document.getElementById('kanban-grid').scrollIntoView({ behavior: 'smooth', block: 'start' });
});

document.getElementById('btn-today-more').addEventListener('click', () => {
  todayExpanded = !todayExpanded;
  renderToday();
});

document.getElementById('new-task-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  let roleVal = String(fd.get('role') || 'general').trim();
  if (roleVal === '__custom__') {
    roleVal = (document.getElementById('nt-role-custom')?.value || '').trim().toLowerCase() || 'general';
  }
  const depsRaw = String(fd.get('depends_on') || '').split(',').map((s) => s.trim()).filter(Boolean);
  const parentIdVal = String(fd.get('parent_id') || '').trim();
  const payload = {
    title: fd.get('title'),
    role: roleVal,
    tier: fd.get('tier'),
    priority: Number(fd.get('priority') || 1),
    repo: fd.get('repo'),
    body: fd.get('body'),
    acceptance: fd.get('acceptance'),
    assigned_harness: fd.get('assigned_harness') || '',
    assigned_worker: fd.get('assigned_worker') || '',
    reviewer_type: fd.get('tier') === 'pair' ? (fd.get('reviewer_type') || '') : '',
    depends_on: depsRaw,
    model_tier: String(fd.get('model_tier') || 'auto'),
    thinking_level: String(fd.get('thinking_level') || 'auto'),
  };
  const wsVal = String(fd.get('workspace') || '').trim();
  if (wsVal) payload.workspace = wsVal;
  if (parentIdVal) payload.parent_id = parentIdVal;
  try {
    const res = await api('POST', '/api/tasks', payload);
    e.target.reset();
    syncReviewerField();
    document.getElementById('new-task-dialog').close();
    if (res.warnings && res.warnings.length) showToast(res.warnings[0]);
    await refreshAll();
  } catch (err) {
    document.getElementById('nt-status').textContent = err.message;
  }
});

document.getElementById('mobile-col-bar').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-mobile-col]');
  if (!btn) return;
  activeMobileCol = btn.dataset.mobileCol;
  userPickedMobileCol = true;
  renderBoard();
});

document.getElementById('btn-toggle-archived').addEventListener('click', async (e) => {
  showArchived = !showArchived;
  e.currentTarget.setAttribute('aria-pressed', String(showArchived));
  await refreshAll();
});

document.getElementById('btn-toggle-initiatives')?.addEventListener('click', (e) => {
  showInitiativesOnly = !showInitiativesOnly;
  e.currentTarget.setAttribute('aria-pressed', String(showInitiativesOnly));
  renderBoard();
});

document.getElementById('initiatives-overview')?.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-open-task]');
  if (btn) openTaskDetail(btn.dataset.openTask);
});

document.getElementById('kanban-grid').addEventListener('click', (e) => {
  const moreDone = e.target.closest('[data-done-more]');
  if (moreDone) {
    doneLimit += 25;
    renderBoard();
    return;
  }
  const moreArch = e.target.closest('[data-archived-more]');
  if (moreArch) {
    archiveLimit += 25;
    renderBoard();
    return;
  }
  const card = e.target.closest('[data-task-id]');
  if (card) openTaskDetail(card.dataset.taskId);
});

document.addEventListener('keydown', (e) => {
  if (e.target.matches('input, textarea, select') || e.metaKey || e.ctrlKey || e.altKey) return;
  const anyOpen = Boolean(document.querySelector('dialog[open]'));
  if (e.key === '?' && !anyOpen) {
    e.preventDefault();
    document.getElementById('help-dialog').showModal();
  } else if (e.key === 'n' && !anyOpen) {
    e.preventDefault();
    document.getElementById('btn-new-task').click();
  } else if (e.key === 'r' && !anyOpen) {
    e.preventDefault();
    refreshAll();
    showToast('Refreshed');
  } else if (e.key === '1' && !anyOpen) {
    switchTab('board');
  } else if (e.key === '2' && !anyOpen) {
    switchTab('workers');
  } else if (e.key === '3' && !anyOpen) {
    switchTab('setup');
  }
});

// Help dialog tabs managed by recap-docs.js

// Stale Card Maintenance modal
document.getElementById('btn-stale-sweep').addEventListener('click', async () => {
  const dlg = document.getElementById('stale-sweep-dialog');
  const body = document.getElementById('stale-sweep-body');
  const foot = document.getElementById('stale-sweep-foot');
  const staleCards = currentTasks.filter((t) => t.stale_level === 'warn' || t.stale_level === 'danger');
  const listHtml = staleCards.map((t) =>
    `<li><code>${esc(t.id)}</code> <span class="pill">${esc(t.status)}</span> <span class="pill" data-tone="${esc(t.stale_level)}">idle ${esc(t.days_idle ?? 0)}d</span> ${esc(t.title)}</li>`
  ).join('');
  body.innerHTML = `<p style="margin:0">Detected <strong>${staleCards.length}</strong> stale/aging card(s) across the board:</p>
    <ul style="margin:0.35rem 0 0;padding-inline-start:1.2rem;display:grid;gap:0.3rem">${listHtml}</ul>
    <div id="sw-dryrun-box" style="margin-top:0.5rem;color:var(--muted);font-size:0.8rem"></div>`;
  foot.innerHTML = `<span class="mono" style="font-size:0.74rem;color:var(--muted)">Sweep expires untouched ready cards (&gt;7d) to blocked/needs_input</span>
    ${isAdmin ? '<button type="button" class="btn btn-primary" id="sw-apply-btn">Expire Untouched Ready (&gt;7d)</button>' : ''}`;
  dlg.showModal();
  if (isAdmin) {
    try {
      const dry = await api('POST', '/api/maintenance/sweep', { stale_days: 7, apply: false });
      const box = document.getElementById('sw-dryrun-box');
      if (box) {
        box.textContent = `Dry-run (>7d untouched in ready): ${dry.count} card(s) eligible for auto-expiry.`;
      }
      const applyBtn = document.getElementById('sw-apply-btn');
      if (applyBtn) {
        applyBtn.disabled = dry.count === 0;
        applyBtn.onclick = async () => {
          try {
            const applied = await api('POST', '/api/maintenance/sweep', { stale_days: 7, apply: true });
            dlg.close();
            showToast(`Expired ${applied.expired_count} stale ready card(s)`);
            await refreshAll();
          } catch (err) {
            showToast(err.message);
          }
        };
      }
    } catch (err) {
      const box = document.getElementById('sw-dryrun-box');
      if (box) box.textContent = `Sweep preview error: ${err.message}`;
    }
  }
});

const pwaUI = initPwa({ showToast, refreshAll });
const notifUI = initNotifications({ api, esc, showToast, fmtAbsTime, refreshAll, getIsAdmin: () => isAdmin });
const federationUI = initFederation({
  api, esc, showToast, fmtAbsTime, refreshAll,
  getIsAdmin: () => isAdmin,
  getWorkspaceFilter: () => currentWorkspace,
  getIsHuman: () => isHuman,
  todayLabel,
});
const swarmsUI = initSwarms({ api, esc, showToast, fmtAbsTime, refreshAll, openTaskDetail, getIsAdmin: () => isAdmin });
const deliverablesUI = initDeliverables({
  api, showToast, refreshAll, esc, fmtCompactAge,
  getOpenTaskId: () => currentDetailTaskId,
  openTaskDetail: (id) => openTaskDetail(id),
  getIsAdvisor: () => isAdvisor,
});
const initiativesUI = initInitiatives({ api, esc, showToast, refreshAll, openTaskDetail, getIsAdmin: () => isAdmin });
const playbooksUI = initPlaybooks({
  api, esc, showToast, refreshAll, openTaskDetail,
  getIsAdmin: () => isAdmin,
  getIsAdvisor: () => isAdvisor,
  laneDisplayName,
  buildLaneSelectHtml,
  formatTier,
  getViewMode,
  getCurrentLanes: () => currentLanes,
  getCurrentTasks: () => currentTasks,
  getCurrentWorkers: () => currentWorkers,
});
let workersUI;
const tokensUI = initTokensUI({
  api, showToast, refreshAll,
  getIsAdmin: () => isAdmin,
  getIsHuman: () => isHuman,
  getPublicUrl: () => publicUrl,
  getHarnessCatalog,
  getCurrentWorkers: () => currentWorkers,
  getCurrentTokens: () => currentTokens,
  setCurrentTokens: (t) => { currentTokens = t; },
  renderWorkers: (w) => workersUI.renderWorkers(w),
  renderLanePicker,
  getLanePickerValues,
});
workersUI = initWorkersUI({
  api, showToast, refreshAll,
  getIsAdmin: () => isAdmin,
  getPublicUrl: () => publicUrl,
  getServerVersion: () => serverVersion,
  getHarnessCatalog,
  getCurrentLanes: () => currentLanes,
  setCurrentLanes: (l) => { currentLanes = l; },
  getCurrentWorkers: () => currentWorkers,
  setCurrentWorkers: (w) => { currentWorkers = w; },
  getCurrentHarnesses: () => currentHarnesses,
  setCurrentHarnesses: (h) => { currentHarnesses = h; },
  getCurrentTokens: () => currentTokens,
  syncLanesDatalist,
  syncAllLanePickers,
  renderLanePicker,
  getLanePickerValues,
  populateAssignmentSelects,
  onHarnessesRendered: () => tokensUI.populateAwAgentSelect(),
  openEditTokenDialog: (p) => tokensUI.openEditTokenDialog(p),
  revokeTokenByPrefix: (p) => tokensUI.revokeTokenByPrefix(p),
  renderSwarmTierBadge: (s) => swarmsUI.renderTierBadge(s),
});
const byokUI = initByok({
  showToast,
  getPublicUrl: () => publicUrl,
  renderLanePicker,
  getLanePickerValues,
  switchTab,
});
const onboardingUI = initOnboarding({
  api, showToast, refreshAll, switchTab,
  getIsAdmin: () => isAdmin,
  getHarnessCatalog,
  openAddWorkerDialog: (opts) => tokensUI.openAddWorkerDialog(opts),
  openInviteDialog: (opts) => tokensUI.openInviteDialog(opts),
  renderByokCard: (list) => byokUI.renderByokCard(list),
  openByokSection: (prov) => byokUI.openByokSection(prov),
});
const recapDocsUI = initRecapAndDocs({
  api, showToast, openTaskDetail,
  getCurrentLanes: () => currentLanes,
  getWorkspace: () => currentWorkspace,
  getViewMode,
  openWizard: () => onboardingUI.openWizard(),
});
document.getElementById('update-pill')?.addEventListener('click', () => {
  if (lastUpdateInfo) recapDocsUI.openUpdateDialog(lastUpdateInfo);
});
applyViewMode(getViewMode());
tokensUI.populateAwAgentSelect();
workersUI.populateWorkerHarnessSelects();
syncAllLanePickers();
workersUI.updateSetupSnippets();
byokUI.renderByokCard();
{
  const m = location.hash.match(/^#invite=(abi_[A-Za-z0-9_-]+)$/);
  if (m) {
    // Take the code out of the address bar so it is not bookmarked or shared by accident.
    history.replaceState(null, '', location.pathname + location.search);
    tokensUI.openInviteClaim(m[1]);
  }
}
function parseTaskHash(hash) {
  const m = String(hash || '').match(/^#task[=/]([A-Za-z0-9_-]+)$/);
  return m ? m[1] : '';
}

document.getElementById('task-detail-dialog')?.addEventListener('close', () => {
  currentDetailTaskId = '';
  if (parseTaskHash(location.hash)) {
    history.replaceState(null, '', location.pathname + location.search);
  }
});

function handleRouteHash(hash) {
  if (hash === '#playbooks') {
    playbooksUI.openPlaybooksDialog();
    return;
  }
  if (hash === '#today') {
    switchTab('board');
    document.getElementById('today-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    return;
  }
  const tid = parseTaskHash(hash);
  if (tid) openTaskDetail(tid).catch((err) => showToast(err.message));
}

window.addEventListener('hashchange', () => handleRouteHash(location.hash));

const initialHash = location.hash;
refreshAll().then(() => {
  if (initialHash) handleRouteHash(initialHash);
});
setInterval(refreshAll, 10000);
