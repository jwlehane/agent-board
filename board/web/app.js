import { initNotifications } from '/notifications.js';
import { initSwarms } from '/swarms.js';
import { initInitiatives, isTaskInInitiative } from '/initiatives.js';
import { initPlaybooks } from '/playbooks.js';
import { initPwa } from '/pwa.js';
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
  { id: 'codex', name: 'OpenAI Codex (CLI)', type: 'cli', desc: 'OpenAI terminal coding agent. Pulls tasks via adapters/codex.sh or connects via codex mcp add.' },
  { id: 'aider', name: 'Aider (CLI)', type: 'cli', desc: 'Open-source git-native terminal pair programmer. Pulls tasks via adapters/aider.sh.' },
  { id: 'opencode', name: 'OpenCode (CLI)', type: 'cli', desc: 'Open-source BYO-key terminal coding agent. Pulls tasks via adapters/opencode.sh.' },
  { id: 'muse', name: 'Muse (CLI / Autonomous)', type: 'cli', desc: 'Persistent CLI/bot worker. Pulls tasks via adapters/muse.sh or direct CLI.' },
  { id: 'custom', name: 'Custom CLI / Script', type: 'cli', desc: 'Any executable CLI agent or shell script via CUSTOM_AGENT_CMD in adapters/custom.sh.' },
  // GUI / IDE Agents
  { id: 'claude-gui', name: 'Claude Code (GUI) / Claude Desktop', type: 'gui', desc: 'Desktop app supporting local stdio MCP (100% private via agent-board-mcp) or Streamable HTTP.' },
  { id: 'cursor', name: 'Cursor (IDE)', type: 'gui', desc: 'AI-native IDE. Add to .cursor/mcp.json using local agent-board-mcp or Streamable HTTP.' },
  { id: 'windsurf', name: 'Windsurf (IDE)', type: 'gui', desc: 'Collaborative AI IDE. Connects via local stdio MCP bridge or Streamable HTTP.' },
  { id: 'cline', name: 'Cline / Roo Code (VS Code / JetBrains)', type: 'gui', desc: 'Open-source editor agent extension. Connects via local stdio MCP or Streamable HTTP.' },
  { id: 'copilot-ide', name: 'GitHub Copilot (IDE)', type: 'gui', desc: 'VS Code / JetBrains agent mode via .vscode/mcp.json (local stdio or Streamable HTTP).' },
  { id: 'agy-ide', name: 'Antigravity IDE / App', type: 'gui', desc: 'Antigravity desktop/IDE surface via local stdio MCP or Streamable HTTP.' },
  // Cloud / Hosted Agents
  { id: 'claude-duet', name: 'Claude Duet / Web / Mobile (claude.ai)', type: 'cloud', desc: 'Cloud-hosted Claude surface. Requires HTTPS /mcp endpoint (Cloudflare Tunnel / Funnel) using OAuth 2.1.' },
  { id: 'devin', name: 'Devin (Cognition Cloud)', type: 'cloud', desc: 'Cloud autonomous software engineer. Connects over HTTPS to /mcp with a scoped Bearer token.' },
  { id: 'codex-web', name: 'OpenAI Codex Web / ChatGPT', type: 'cloud', desc: 'Hosted OpenAI agent surface. Connects over HTTPS to /mcp with OAuth 2.1 or Bearer auth.' },
  { id: 'copilot-cloud', name: 'GitHub Copilot Coding Agent (Cloud)', type: 'cloud', desc: 'Cloud GitHub agent. Connects over HTTPS to /mcp with a scoped Bearer token.' },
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
let currentPendingWorkers = [];
let currentTokens = [];
let currentLanes = [];
let currentHarnesses = [];
let currentSchedules = [];
let lastMintedWorkerCtx = null;
let workerTypeFilter = 'all';
let awTypeFilter = 'all';
let showAllHarnesses = false;
let setupDomainTouched = false;
let isAdmin = false;
let isHuman = false;
let inviteCode = '';
let isAdvisor = false;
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

function esc(s) {
  return String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
}

function fmtDur(sec) {
  sec = Math.max(0, Number(sec || 0));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`;
  return `${Math.floor(sec / 86400)}d ${Math.floor((sec % 86400) / 3600)}h`;
}

function fmtCompactAge(sec) {
  sec = Math.max(0, Number(sec || 0));
  if (sec < 60) return '<1m';
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h`;
  const days = sec / 86400;
  return days >= 10 ? `${Math.round(days)}d` : `${Math.round(days * 10) / 10}d`;
}

function fmtAbsTime(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString();
}

function renderInlineMd(escapedText) {
  const codeSlots = [];
  let s = escapedText.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSlots.length;
    codeSlots.push(`<code>${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });
  // Markdown links [label](https://...) — strictly http(s)
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, lbl, url) =>
    `<a href="${url}" target="_blank" rel="noopener noreferrer">${lbl}</a>`
  );
  // Bare https:// links (avoid already linked href="...")
  s = s.replace(/(^|[\s(>])(https?:\/\/[^\s<)]+)/g, (_, pre, url) => {
    const clean = url.replace(/[.,;:!?]+$/, '');
    const trail = url.slice(clean.length);
    return `${pre}<a href="${clean}" target="_blank" rel="noopener noreferrer">${clean}</a>${trail}`;
  });
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^\w*])\*([^*\n]+)\*(?!\w)/g, '$1<em>$2</em>');
  s = s.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeSlots[Number(idx)] || '');
  return s;
}

function renderMarkdown(raw) {
  const text = String(raw ?? '').replace(/\r\n?/g, '\n').trim();
  if (!text) return '';
  const escaped = esc(text);
  const codeBlocks = [];
  const withPlaceholders = escaped.replace(/```[^\n]*\n([\s\S]*?)```/g, (_, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push(`<pre class="md-code"><code>${code.replace(/\n$/, '')}</code></pre>`);
    return `\n\u0000BLOCK${idx}\u0000\n`;
  });

  const lines = withPlaceholders.split('\n');
  const out = [];
  let listType = null;
  let paraBuf = [];

  const flushPara = () => {
    if (!paraBuf.length) return;
    out.push(`<p>${renderInlineMd(paraBuf.join('<br>'))}</p>`);
    paraBuf = [];
  };
  const closeList = () => {
    if (!listType) return;
    out.push(listType === 'ul' ? '</ul>' : '</ol>');
    listType = null;
  };

  for (const line of lines) {
    const trimmed = line.trim();
    const blockMatch = trimmed.match(/^\u0000BLOCK(\d+)\u0000$/);
    if (blockMatch) {
      flushPara();
      closeList();
      out.push(codeBlocks[Number(blockMatch[1])] || '');
      continue;
    }
    if (!trimmed) {
      flushPara();
      closeList();
      continue;
    }
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      flushPara();
      closeList();
      const lvl = Math.min(5, hMatch[1].length + 2);
      out.push(`<h${lvl}>${renderInlineMd(hMatch[2])}</h${lvl}>`);
      continue;
    }
    const ulMatch = trimmed.match(/^[-*]\s+(.+)$/);
    if (ulMatch) {
      flushPara();
      if (listType !== 'ul') {
        closeList();
        out.push('<ul>');
        listType = 'ul';
      }
      out.push(`<li>${renderInlineMd(ulMatch[1])}</li>`);
      continue;
    }
    const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
    if (olMatch) {
      flushPara();
      if (listType !== 'ol') {
        closeList();
        out.push('<ol>');
        listType = 'ol';
      }
      out.push(`<li>${renderInlineMd(olMatch[1])}</li>`);
      continue;
    }
    closeList();
    paraBuf.push(trimmed);
  }
  flushPara();
  closeList();
  return out.join('');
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
  if (!dl) return;
  const seen = new Set();
  const opts = [];
  for (const ln of currentLanes) {
    if (!seen.has(ln.name)) {
      seen.add(ln.name);
      const lbl = ln.display_name && ln.display_name !== ln.name ? `${ln.display_name}` : ln.description || '';
      opts.push(`<option value="${esc(ln.name)}"${lbl ? ` label="${esc(lbl)}"` : ''}></option>`);
    }
  }
  for (const t of currentTasks) {
    if (t.role && !seen.has(t.role)) {
      seen.add(t.role);
      opts.push(`<option value="${esc(t.role)}"></option>`);
    }
  }
  dl.innerHTML = opts.join('');
}

function parseLaneList(raw) {
  if (Array.isArray(raw)) return raw.map((x) => String(x || '').trim()).filter(Boolean);
  return String(raw || '').split(',').map((s) => s.trim()).filter(Boolean);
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

function needsSignoff(tier) {
  return tier === 'gate' || tier === 'pair';
}

function tierToneOf(tier) {
  if (tier === 'gate') return 'warn';
  if (tier === 'pair') return 'pair';
  return 'ok';
}

function describeReviewer(rt) {
  if (!rt) return 'any agent other than the builder may review';
  if (rt === 'other-type') return 'reviewer must be a different agent type than the builder';
  return `reviewer must be a ${rt} agent`;
}

function pairChip(t) {
  if (t.tier !== 'pair') return '';
  const round = Number(t.review_round || 0);
  const roundHtml = round ? `<span class="pill" data-tone="warn" title="Reviewer asked for changes ${round} time(s)">round ${round + 1}</span>` : '';
  if (t.status !== 'review') return roundHtml;
  if (t.reviewer_worker) {
    return `<span class="pill" data-tone="pair" title="Being reviewed">reviewing: ${esc(t.reviewer_worker)}</span>${roundHtml}`;
  }
  return `<span class="pill" data-tone="warn" title="${esc(describeReviewer(t.reviewer_type))}">needs reviewer</span>${roundHtml}`;
}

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

function describeAssignment(t) {
  if (t.assigned_worker) return `worker ${t.assigned_worker}`;
  if (t.assigned_harness) return `any available ${t.assigned_harness} agent`;
  return 'any agent in the lane';
}

function assignmentChip(t) {
  if (t.assigned_worker) {
    return `<span class="pill" title="Only worker ${esc(t.assigned_worker)} may claim this">for ${esc(t.assigned_worker)}</span>`;
  }
  if (t.assigned_harness) {
    const h = currentHarnesses.find((x) => x.id === t.assigned_harness);
    const none = t.status === 'ready' && h && !Number(h.online_workers || 0);
    return `<span class="pill"${none ? ' data-tone="warn"' : ''} title="${none ? 'No worker of this type is online' : 'Any available agent of this type may claim it'}">any ${esc(t.assigned_harness)}</span>`;
  }
  return '';
}

function agentTypeOptions(selected) {
  const opts = [`<option value="">Any agent (unassigned)</option>`];
  for (const h of getHarnessCatalog()) {
    const sel = h.id === selected ? ' selected' : '';
    const avail = h.online ? ` · ${h.online} online` : '';
    opts.push(`<option value="${esc(h.id)}"${sel}>${esc(h.id)} — ${esc(h.name)}${esc(avail)}</option>`);
  }
  return opts.join('');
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

async function api(method, path, body = null) {
  const headers = { Accept: 'application/json' };
  if (authToken) headers.Authorization = `Bearer ${authToken}`;
  if (body !== null) headers['Content-Type'] = 'application/json';
  const res = await fetch(path, { method, headers, body: body !== null ? JSON.stringify(body) : undefined, cache: 'no-store' });
  if (typeof pwaUI !== 'undefined' && pwaUI) pwaUI.notifyResponse(res);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    if (typeof pwaUI !== 'undefined' && pwaUI) pwaUI.clearOfflineCache();
    document.getElementById('auth-banner').hidden = false;
    throw new Error('Unauthorized');
  }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  document.getElementById('auth-banner').hidden = true;
  return data;
}

function updateSetupSnippets() {
  const domainEl = document.getElementById('dns-domain');
  const liveBase = (publicUrl || window.location.origin).replace(/\/+$/, '');
  if (domainEl && !setupDomainTouched) {
    try {
      const parsed = new URL(liveBase);
      if (parsed.protocol === 'https:' && parsed.hostname) {
        domainEl.value = parsed.hostname;
      }
    } catch (_) {}
  }
  const domain = (domainEl ? domainEl.value : 'board.example.com').trim() || 'board.example.com';
  const port = window.location.port || '8731';
  const isHttps = liveBase.startsWith('https://');
  const httpsPill = document.getElementById('setup-https-pill');
  const urlPill = document.getElementById('setup-url-pill');
  const mcpPill = document.getElementById('setup-mcp-pill');
  if (httpsPill) {
    httpsPill.textContent = isHttps ? 'HTTPS Ready (Cloud MCP ok)' : 'Private HTTP (LAN / Tailnet)';
    httpsPill.dataset.tone = isHttps ? 'ok' : 'warn';
  }
  if (urlPill) urlPill.textContent = `URL: ${liveBase}`;
  if (mcpPill) mcpPill.textContent = `MCP: ${liveBase}/mcp`;

  document.getElementById('cmd-cf-tunnel').textContent =
`# In the agent-board folder on this machine (sudo for a desk install).
# Logs in, creates the tunnel, routes DNS, installs the service,
# sets the board's public URL, then checks it from outside:
bash scripts/tunnel.sh setup --hostname ${domain} --port ${port}

# Check it again any time, as Claude reaches it:
agent-board public-check https://${domain}`;

  document.getElementById('cmd-ts-serve').textContent =
`# Private to your Tailscale tailnet:
tailscale serve --bg http://127.0.0.1:${port}

# Or expose HTTPS publicly with Funnel (protected by abt_* bearer tokens):
tailscale funnel --bg http://127.0.0.1:${port}

# Then check the Funnel address from outside:
agent-board public-check https://<machine>.<tailnet>.ts.net`;

  document.getElementById('cmd-mcp-snippet').textContent =
`Streamable HTTP MCP URL:  https://${domain}/mcp
OAuth 2.1 Discovery:      https://${domain}/.well-known/oauth-protected-resource

# Static Bearer Header (for CLI / IDE MCP clients):
Authorization: Bearer abt_<your-scoped-token>`;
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
      const tierTone = tierToneOf(t.tier);
      const laneColor = laneColors[t.role] || '';
      const safeColor = /^#[0-9a-fA-F]{3,8}$/.test(laneColor) ? laneColor : '';
      const swatch = safeColor ? `<span class="lane-swatch" style="background:${safeColor}"></span>` : '';

      let previewTxt = '';
      if (t.status === 'review' && t.latest_handoff_conclusion) {
        previewTxt = t.latest_handoff_conclusion;
      } else if (t.status === 'blocked' && (t.block_reason || t.block_kind)) {
        previewTxt = `${t.block_kind || 'blocked'}: ${t.block_reason || ''}`;
      }
      const previewHtml = previewTxt ? `<p class="task-preview" title="${esc(previewTxt)}">${esc(previewTxt)}</p>` : '';

      let timingTxt = `opened ${fmtCompactAge(t.age_sec)} ago`;
      if (t.status === 'ready') {
        const idleStr = Number(t.idle_sec || 0) >= 86400 ? `${t.days_idle ?? 0}d` : fmtCompactAge(t.idle_sec);
        timingTxt = `opened ${fmtCompactAge(t.age_sec)} ago · idle ${idleStr}`;
      } else if (t.status === 'review') {
        timingTxt = `in review ${fmtCompactAge(t.in_status_sec)}`;
      } else if (t.status === 'blocked') {
        timingTxt = `blocked ${fmtCompactAge(t.in_status_sec)}`;
      } else if (t.status === 'running') {
        timingTxt = `running ${fmtCompactAge(t.in_status_sec)}`;
      } else if (t.status === 'done') {
        timingTxt = `done ${fmtCompactAge(t.in_status_sec)} ago`;
      } else if (t.status === 'archived') {
        timingTxt = `archived ${fmtCompactAge(t.in_status_sec)} ago`;
      }

      const lastActTitle = `Last activity: ${fmtAbsTime(t.last_activity_at)}`;
      const stalePill = (t.stale_level === 'warn' || t.stale_level === 'danger')
        ? `<span class="pill" data-tone="${esc(t.stale_level)}" title="${esc(lastActTitle)}">${
          t.status === 'running' ? 'hb stale' : `idle ${esc(t.days_idle ?? 0)}d`
        }</span>`
        : '';
      const cCnt = Number(t.comment_count || 0);
      const hCnt = Number(t.handoff_count || 0);
      const countsHtml = (cCnt || hCnt)
        ? `<span class="task-foot-counts">${cCnt ? `<span title="${cCnt} comment(s)">💬 ${cCnt}</span>` : ''}${hCnt ? `<span title="${hCnt} handoff(s)">⇄ ${hCnt}</span>` : ''}</span>`
        : '';

      return `<button type="button" class="task-card" data-task-id="${esc(t.id)}">
        <p class="task-title">${esc(t.title)}</p>
        <div class="task-meta">
          <span class="pill">${swatch}${esc(t.role)}</span>
          <span class="pill" data-tone="${tierTone}">${esc(t.tier)}</span>
          <span>p${esc(t.priority)}</span>
          ${assignmentChip(t)}
          ${pairChip(t)}
          ${swarmsUI.renderTierBadge(t)}
          ${(t.subtasks_summary && Number(t.subtasks_summary.total || 0) > 0)
            ? `<span class="pill" data-tone="${t.subtasks_summary.done === t.subtasks_summary.total ? 'ok' : ''}" title="Subtasks: ${esc(t.subtasks_summary.done)} done, ${esc(t.subtasks_summary.running || 0)} running, ${esc(t.subtasks_summary.blocked || 0)} blocked">${esc(t.subtasks_summary.done)}/${esc(t.subtasks_summary.total)} subtasks</span>`
            : ''}
          ${(t.status === 'ready' && Array.isArray(t.unmet_dependencies) && t.unmet_dependencies.length)
            ? `<span class="pill" data-tone="warn" title="Waiting on upstream task(s): ${esc(t.unmet_dependencies.map((u) => u.id).join(', '))}">waiting on ${t.unmet_dependencies.length} dep${t.unmet_dependencies.length === 1 ? '' : 's'}</span>`
            : ''}
          ${t.harness ? `<span>@${esc(t.harness)}</span>` : ''}
        </div>
        ${previewHtml}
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
  document.getElementById('welcome-box').hidden = !(currentTasks.length === 0 && isAdmin);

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

function renderWorkerMetaPills(meta) {
  if (!meta || typeof meta !== 'object') return '';
  const pills = [];
  if (meta.cgroup_version != null) {
    pills.push(`<span class="pill" data-tone="${Number(meta.cgroup_version) >= 2 ? 'ok' : ''}" title="Host cgroup hierarchy">cg v${esc(meta.cgroup_version)}</span>`);
  }
  if (meta.swap_total_mb != null) {
    const gb = (Number(meta.swap_total_mb) / 1024).toFixed(1);
    pills.push(`<span class="pill" data-tone="${Number(meta.swap_total_mb) === 0 ? 'warn' : ''}" title="Total swap configured">swap ${gb}G</span>`);
  }
  if (meta.avmc_tier) {
    pills.push(`<span class="pill" title="avmc memory tier">avmc:${esc(meta.avmc_tier)}</span>`);
  }
  if (meta.avmc_open_issues != null) {
    const n = Number(meta.avmc_open_issues);
    pills.push(`<span class="pill" data-tone="${n > 0 ? 'warn' : 'ok'}" title="Open avmc host issues">avmc issues:${n}</span>`);
  }
  if (meta.node_heap_cap_mb != null) {
    pills.push(`<span class="pill" title="NODE_OPTIONS max-old-space-size">heap ${esc(meta.node_heap_cap_mb)}M</span>`);
  }
  if (meta.agy_bin) {
    pills.push(`<span class="pill" data-tone="${meta.agy_bin === 'agy-headless' ? 'ok' : ''}" title="Detected AGY binary">${esc(meta.agy_bin)}</span>`);
  }
  return pills.length ? `<div class="telemetry-pills">${pills.join('')}</div>` : '';
}

const TOKEN_SYSTEM_HARNESSES = new Set(['', 'web-ui', 'cli', 'generic']);

function renderPendingWorkers(pending) {
  currentPendingWorkers = Array.isArray(pending) ? pending : [];
  const card = document.getElementById('pending-workers-card');
  const badge = document.getElementById('pending-tab-badge');
  const countEl = document.getElementById('pending-workers-count');
  const tbody = document.getElementById('pending-workers-tbody');
  const count = isAdmin ? currentPendingWorkers.length : 0;
  if (badge) {
    badge.textContent = String(count);
    badge.hidden = count === 0;
  }
  if (countEl) countEl.textContent = String(count);
  if (!card || !tbody) return;
  card.hidden = count === 0;
  if (!count) {
    tbody.innerHTML = '';
    return;
  }
  tbody.innerHTML = currentPendingWorkers.map((p) => {
    const rolesTxt = (p.requested_roles || ['general']).join(', ');
    const fbTxt = (p.requested_fallbacks || []).length ? ` -> ${(p.requested_fallbacks || []).join(', ')}` : '';
    const memTxt = p.mem_avail_mb != null ? `${esc(p.mem_avail_mb)} MiB` : '—';
    const metaPills = renderWorkerMetaPills(p.meta);
    return `<tr>
      <th scope="row"><strong>${esc(p.worker_id)}</strong><br><span class="mono" style="font-size:0.72rem;color:var(--muted)">${esc(p.hostname)}${p.client_ip ? ` · ${esc(p.client_ip)}` : ''}</span>${metaPills}</th>
      <td data-label="Verify Code"><span class="pill mono" data-tone="warn">${esc(p.code || '—')}</span></td>
      <td data-label="Harness" class="mono">${esc(p.harness || 'custom')}</td>
      <td data-label="Requested Lanes" class="mono">${esc(rolesTxt + fbTxt)}</td>
      <td data-label="RAM Free" class="mono">${memTxt}</td>
      <td data-label="Expires" class="mono">${fmtDur(p.expires_in_sec)}</td>
      <td class="cell-actions">
        <div style="display:flex;gap:0.35rem;flex-wrap:wrap">
          <button type="button" class="btn btn-sm btn-primary" data-approve-quick="${esc(p.request_id)}">Approve</button>
          <button type="button" class="btn btn-sm" data-approve-custom="${esc(p.request_id)}">Assign Lanes…</button>
          <button type="button" class="btn btn-sm btn-danger" data-deny-pending="${esc(p.request_id)}">Deny</button>
        </div>
      </td>
    </tr>`;
  }).join('');
}

function workerStatusBadge(w) {
  if (w.online) {
    return { label: `Live (${w.status || 'idle'})`, tone: 'ok' };
  }
  if (w.paused) {
    return { label: 'Paused', tone: 'warn' };
  }
  if (Number(w.uptime_sec || 0) === 0 && String(w.last_action || '').startsWith('Enrolled')) {
    return { label: 'Awaiting check-in', tone: 'warn' };
  }
  if (w.last_seen_age_sec != null && Number(w.last_seen_age_sec) < 7200) {
    return { label: `Scheduled (${fmtCompactAge(w.last_seen_age_sec)})`, tone: '' };
  }
  return { label: 'Offline', tone: 'danger' };
}

function mcpStatusBadge(tok) {
  if (tok.last_used_age_sec == null) return { label: 'Idle (MCP)', tone: '' };
  const age = Number(tok.last_used_age_sec);
  if (age < 3600) return { label: `Active (MCP · ${fmtCompactAge(age)})`, tone: 'ok' };
  if (age < 86400) return { label: `Recent (MCP · ${fmtCompactAge(age)})`, tone: 'pair' };
  return { label: `Idle (MCP · ${fmtCompactAge(age)})`, tone: '' };
}

function renderWorkers(workers) {
  currentWorkers = Array.isArray(workers) ? workers : [];
  const catalog = getHarnessCatalog();
  const workerIdsLower = new Set(currentWorkers.map((w) => String(w.id || '').trim().toLowerCase()));
  const unified = currentWorkers.map((w) => ({
    kind: 'worker',
    id: w.id,
    subtitle: w.hostname || 'unknown',
    agent_type: w.agent_type || 'cli',
    harness: w.harness || 'custom',
    roles: w.roles || [],
    fallbacks: w.fallbacks || [],
    statusBadge: workerStatusBadge(w),
    seenText: w.online ? `up ${fmtDur(w.uptime_sec)} · seen ${fmtDur(w.last_seen_age_sec)} ago` : `seen ${fmtDur(w.last_seen_age_sec)} ago`,
    activityHtml: `${w.current_task_id ? `<span class="pill" data-tone="ok">${esc(w.current_task_id)}</span> ` : ''}<span style="font-size:0.78rem">${esc(w.last_action || '—')}</span>`,
    memText: w.mem_avail_mb != null ? `${esc(w.mem_avail_mb)} MiB` : '—',
    metaPills: renderWorkerMetaPills(w.meta),
    raw: w,
  }));

  for (const tok of currentTokens) {
    if (tok.admin || tok.human || tok.advisor) continue;
    const hLower = String(tok.harness || '').trim().toLowerCase();
    if (TOKEN_SYSTEM_HARNESSES.has(hLower)) continue;
    const lbl = String(tok.label || tok.prefix || '').trim();
    if (!lbl || workerIdsLower.has(lbl.toLowerCase())) continue;
    const hDef = catalog.find((h) => h.id.toLowerCase() === hLower);
    const atype = hDef ? hDef.type : (hLower.includes('duet') || hLower.includes('cloud') ? 'cloud' : 'cli');
    const seenTxt = tok.last_used_age_sec != null ? `MCP call ${fmtDur(tok.last_used_age_sec)} ago` : 'Never connected';
    unified.push({
      kind: 'mcp',
      id: lbl,
      subtitle: `token ${tok.prefix}…`,
      agent_type: atype,
      harness: hDef ? hDef.id : (tok.harness || 'custom'),
      roles: tok.roles || [],
      fallbacks: [],
      statusBadge: mcpStatusBadge(tok),
      seenText: seenTxt,
      activityHtml: '<span style="font-size:0.78rem;color:var(--muted)">Direct MCP / API agent</span>',
      memText: '—',
      metaPills: '',
      raw: tok,
    });
  }

  const summaryEl = document.getElementById('fleet-summary');
  if (summaryEl) {
    const liveN = unified.filter((x) => x.kind === 'worker' && x.raw.online).length;
    const mcpN = unified.filter((x) => x.kind === 'mcp' && x.raw.last_used_age_sec != null && Number(x.raw.last_used_age_sec) < 86400).length;
    const waitN = unified.filter((x) => x.statusBadge.label === 'Awaiting check-in').length;
    const offN = unified.filter((x) => x.statusBadge.label === 'Offline').length;
    summaryEl.innerHTML = `
      <span class="pill" data-tone="${liveN ? 'ok' : ''}">Live workers: ${liveN}</span>
      <span class="pill" data-tone="${mcpN ? 'pair' : ''}">Active MCP agents: ${mcpN}</span>
      ${waitN ? `<span class="pill" data-tone="warn">Awaiting check-in: ${waitN}</span>` : ''}
      ${offN ? `<span class="pill" data-tone="danger">Offline: ${offN}</span>` : ''}
    `;
  }

  const filtered = workerTypeFilter === 'all'
    ? unified
    : unified.filter((u) => (u.agent_type || 'cli') === workerTypeFilter);
  const tbody = document.getElementById('workers-tbody');
  if (!filtered.length) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="7" style="color:var(--muted);text-align:center;padding:1rem">${unified.length ? 'No fleet entries match the selected type filter.' : 'No workers or MCP agents connected yet. Click "+ Add Worker / Connect Agent" to onboard your first machine or agent.'}</td></tr>`;
    return;
  }
  const typeLabels = { cli: 'CLI', gui: 'GUI / IDE', cloud: 'Cloud' };
  tbody.innerHTML = filtered.map((u) => {
    const rolesTxt = (u.roles || []).join(', ');
    const fbTxt = (u.fallbacks || []).length ? ` -> ${(u.fallbacks || []).join(', ')}` : '';
    let controls = '—';
    if (isAdmin && u.kind === 'worker') {
      const w = u.raw;
      const toggleLabel = w.paused ? 'Resume' : 'Pause';
      controls = `<div style="display:flex;gap:0.35rem;flex-wrap:wrap">
           <button type="button" class="btn btn-sm" data-edit-worker="${esc(w.id)}">Lanes</button>
           <button type="button" class="btn btn-sm btn-primary" data-join-worker="${esc(w.id)}">Join Code</button>
           <button type="button" class="btn btn-sm" data-toggle-worker="${esc(w.id)}" data-paused="${w.paused ? '1' : '0'}">${toggleLabel}</button>
           <button type="button" class="btn btn-sm btn-danger" data-delete-worker="${esc(w.id)}">Remove</button>
         </div>`;
    } else if (isAdmin && u.kind === 'mcp') {
      const t = u.raw;
      controls = `<div style="display:flex;gap:0.35rem;flex-wrap:wrap">
           <button type="button" class="btn btn-sm" data-edit-token="${esc(t.prefix)}">Permissions</button>
           <button type="button" class="btn btn-sm btn-danger" data-revoke-prefix="${esc(t.prefix)}">Revoke</button>
         </div>`;
    }
    return `<tr>
      <th scope="row"><strong>${esc(u.id)}</strong><br><span class="mono" style="font-size:0.72rem;color:var(--muted)">${esc(u.subtitle)}</span>${u.metaPills}</th>
      <td data-label="Status"><span class="pill" data-tone="${esc(u.statusBadge.tone)}"><span class="dot"></span>${esc(u.statusBadge.label)}</span></td>
      <td data-label="Type &amp; Harness"><span class="pill">${esc(typeLabels[u.agent_type] || u.agent_type)}</span> <span class="mono">${esc(u.harness)}</span></td>
      <td data-label="Lanes" class="mono">${esc(rolesTxt + fbTxt)}</td>
      <td data-label="Seen &amp; Activity"><span class="mono" style="font-size:0.74rem;color:var(--muted)">${esc(u.seenText)}</span><br>${u.activityHtml}</td>
      <td data-label="RAM" class="mono">${u.memText}</td>
      <td class="cell-actions">${controls}</td>
    </tr>`;
  }).join('');
}

function renderLanes(lanes) {
  currentLanes = lanes || [];
  syncLanesDatalist();
  syncAllLanePickers();
  const tbody = document.getElementById('lanes-tbody');
  if (!tbody) return;
  if (!currentLanes.length) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="7" style="color:var(--muted);text-align:center;padding:0.75rem">No lanes configured yet.</td></tr>`;
    return;
  }
  tbody.innerHTML = currentLanes.map((ln) => {
    const safeColor = /^#[0-9a-fA-F]{3,8}$/.test(ln.color || '') ? ln.color : '';
    const swatch = safeColor ? `<span class="lane-swatch" style="background:${safeColor}"></span>` : '';
    const aliasesHtml = (ln.aliases || []).length
      ? (ln.aliases || []).map((a) => `<span class="pill">${esc(a)}</span>`).join(' ')
      : '<span style="color:var(--muted)">—</span>';
    const actions = isAdmin
      ? `<div style="display:flex;gap:0.3rem;flex-wrap:wrap">
           <button type="button" class="btn btn-sm" data-edit-lane="${esc(ln.name)}">Edit</button>
           <button type="button" class="btn btn-sm btn-danger" data-delete-lane="${esc(ln.name)}">Delete</button>
         </div>`
      : '—';
    const cov = Array.isArray(ln.covering_workers) ? ln.covering_workers : [];
    const covPills = cov.slice(0, 3).map((c) => {
      const tip = c.wildcard ? 'Matches all lanes via wildcard (*)' : 'Dedicated lane worker/agent';
      return `<span class="pill" data-tone="${c.wildcard ? '' : 'ok'}" title="${tip}">${esc(c.id)}${c.wildcard ? ' (*)' : ''}</span>`;
    }).join(' ');
    const extraCov = cov.length > 3 ? ` <span class="pill">+${cov.length - 3}</span>` : '';
    const coverage = ln.uncovered
      ? `<span class="pill" data-tone="warn" title="Ready cards here, but no online worker lists this lane">${esc(ln.ready_cards)} ready · no worker online</span>`
      : `<span class="mono">${esc(ln.ready_cards ?? 0)} ready</span>${cov.length ? `<div class="telemetry-pills">${covPills}${extraCov}</div>` : ` <span class="mono" style="color:var(--muted)">(${esc(ln.online_workers ?? 0)} online)</span>`}`;
    return `<tr>
      <th scope="row">${swatch}<strong>${esc(ln.name)}</strong>${ln.display_name && ln.display_name !== ln.name ? `<br><span style="font-size:0.72rem;color:var(--muted)">${esc(ln.display_name)}</span>` : ''}</th>
      <td data-label="Coverage">${coverage}</td>
      <td data-label="Aliases">${aliasesHtml}</td>
      <td data-label="Default Tier"><span class="pill" data-tone="${tierToneOf(ln.default_tier)}">${esc(ln.default_tier)}</span></td>
      <td data-label="Min RAM" class="mono">${esc(ln.min_mem_mb ?? 512)} MiB</td>
      <td data-label="Description" style="font-size:0.78rem;color:var(--muted)">${esc(ln.description || '—')}</td>
      <td class="cell-actions">${actions}</td>
    </tr>`;
  }).join('');
}

function renderHarnesses(harnesses) {
  currentHarnesses = harnesses || [];
  populateAgentSelect();
  populateAssignmentSelects();
  const tbody = document.getElementById('harnesses-tbody');
  if (!tbody) return;
  const catalog = getHarnessCatalog();
  const activeList = catalog.filter((h) => Number(h.online || 0) > 0 || Number(h.waiting || 0) > 0 || !h.builtin);
  const toggleBtn = document.getElementById('btn-toggle-all-harnesses');
  if (toggleBtn) {
    const useFilter = activeList.length > 0 && activeList.length < catalog.length;
    toggleBtn.hidden = !useFilter;
    toggleBtn.setAttribute('aria-pressed', String(showAllHarnesses));
    toggleBtn.textContent = showAllHarnesses
      ? `Show active only (${activeList.length})`
      : `Show all ${catalog.length} templates`;
  }
  const list = (!showAllHarnesses && activeList.length > 0) ? activeList : catalog;
  const typeLabels = { cli: 'CLI', gui: 'GUI / IDE', cloud: 'Cloud' };
  tbody.innerHTML = list.map((h) => {
    const actions = isAdmin
      ? `<div style="display:flex;gap:0.3rem;flex-wrap:wrap">
           <button type="button" class="btn btn-sm" data-edit-harness="${esc(h.id)}">Edit</button>
           ${h.builtin ? '' : `<button type="button" class="btn btn-sm btn-danger" data-delete-harness="${esc(h.id)}">Delete</button>`}
         </div>`
      : '—';
    return `<tr>
      <th scope="row" class="mono"><strong>${esc(h.id)}</strong>${h.builtin ? ' <span class="pill" style="font-size:0.64rem">built-in</span>' : ''}</th>
      <td data-label="Name">${esc(h.name)}</td>
      <td data-label="Online / Waiting">${h.waiting && !h.online
        ? `<span class="pill" data-tone="warn" title="Cards are waiting for this agent type but none is online">0 online · ${esc(h.waiting)} waiting</span>`
        : `<span class="mono">${esc(h.online || 0)} online${h.waiting ? ` · ${esc(h.waiting)} waiting` : ''}</span>`}</td>
      <td data-label="Type"><span class="pill">${esc(typeLabels[h.type] || h.type)}</span></td>
      <td data-label="Adapter / Cmd" class="mono">${esc(h.adapter || 'custom')}${h.default_cmd ? `<br><span style="font-size:0.72rem;color:var(--muted)">${esc(h.default_cmd)}</span>` : ''}</td>
      <td data-label="Description" style="font-size:0.78rem;color:var(--muted)">${esc(h.desc || '—')}</td>
      <td class="cell-actions">${actions}</td>
    </tr>`;
  }).join('');
}

function populateAgentSelect() {
  const catalog = getHarnessCatalog();
  const groups = [
    ['cli', 'CLI Pull-Workers'],
    ['gui', 'GUI / IDE Agents'],
    ['cloud', 'Cloud / Hosted Agents'],
  ];
  const buildOptions = (items) => groups.map(([t, lbl]) => {
    const sub = items.filter((a) => a.type === t);
    if (!sub.length) return '';
    return `<optgroup label="${lbl}">${sub.map((a) => `<option value="${esc(a.id)}">${esc(a.name)}</option>`).join('')}</optgroup>`;
  }).join('');

  const sel = document.getElementById('aw-harness');
  const prev = sel.value;
  const awList = awTypeFilter === 'all' ? catalog : catalog.filter((a) => a.type === awTypeFilter);
  sel.innerHTML = buildOptions(awList);
  if (awList.some((a) => a.id === prev)) sel.value = prev;

  const aeSel = document.getElementById('ae-harness');
  if (aeSel) {
    const prevAe = aeSel.value;
    aeSel.innerHTML = buildOptions(catalog);
    if (catalog.some((a) => a.id === prevAe)) aeSel.value = prevAe;
  }

  const jcSel = document.getElementById('jc-harness');
  if (jcSel) {
    const prevJc = jcSel.value;
    jcSel.innerHTML = `<option value="">Auto (let worker report)</option>${buildOptions(catalog)}`;
    if (catalog.some((a) => a.id === prevJc)) jcSel.value = prevJc;
  }
  updateAgentDesc();
}

function updateAgentDesc() {
  const id = document.getElementById('aw-harness').value;
  const catalog = getHarnessCatalog();
  const item = catalog.find((a) => a.id === id) || catalog[0];
  document.getElementById('aw-agent-desc').textContent = item ? item.desc : '';
}

function buildConnectionSnippets(agent, url, token, label, roles, withAvmc = false) {
  const avmcFlag = withAvmc ? ' --with-avmc' : '';
  const cmdPrefix = agent.adapter === 'custom' && agent.default_cmd
    ? `CUSTOM_AGENT_CMD="${String(agent.default_cmd).replaceAll('"', '\\"')}" `
    : '';
  const cliSnippet = `${cmdPrefix}bash worker-install.sh --url "${url}" --token "${token}" --worker-id "${label}" --role "${roles}" --harness "${agent.id}"${avmcFlag}`;
  const stdioSnippet = JSON.stringify({
    mcpServers: {
      'agent-board': {
        command: 'agent-board-mcp',
        env: { AGENT_BOARD_URL: url, AGENT_BOARD_TOKEN: token },
      },
    },
  }, null, 2);
  const mcpUrl = `${url.replace(/\/$/, '')}/mcp`;
  const httpSnippet = agent.id === 'claude-duet'
    ? `1. Expose your board over HTTPS (see Setup & DNS tab, e.g. Cloudflare Tunnel).\n2. In Claude (Web / Mobile / Duet) -> Settings -> Connectors -> Add Custom Connector:\n   URL: ${mcpUrl}\n3. When the OAuth 2.1 consent page opens, paste your token:\n   ${token}`
    : `Streamable HTTP MCP URL: ${mcpUrl}\nHeader: Authorization: Bearer ${token}\n\n# Note: Cloud agents require a public HTTPS URL (see Setup & DNS tab).`;

  let primaryLabel = 'Suggested Setup (CLI Pull-Worker):';
  let primaryOut = cliSnippet;
  if (agent.type === 'gui') {
    primaryLabel = `Suggested Setup (${agent.name} — Private Local stdio MCP Bridge):`;
    primaryOut = stdioSnippet;
  } else if (agent.type === 'cloud') {
    primaryLabel = `Suggested Setup (${agent.name} — Streamable HTTP MCP):`;
    primaryOut = httpSnippet;
  }
  return { primaryLabel, primaryOut, cliSnippet, stdioSnippet, httpSnippet };
}

function renderTokens(tokens) {
  const tbody = document.getElementById('tokens-tbody');
  const sorted = [...(tokens || [])].sort((a, b) => {
    const aUsed = a.last_used_age_sec != null;
    const bUsed = b.last_used_age_sec != null;
    if (aUsed !== bUsed) return aUsed ? -1 : 1;
    if (aUsed && bUsed && a.last_used_age_sec !== b.last_used_age_sec) {
      return a.last_used_age_sec - b.last_used_age_sec;
    }
    return (b.created_at || 0) - (a.created_at || 0);
  });
  currentTokens = sorted;
  tbody.innerHTML = sorted.map((t) => {
    const lastUsedHtml = t.last_used_age_sec != null
      ? `${fmtDur(t.last_used_age_sec)} ago`
      : '<span style="color:var(--muted)">Never</span>';
    const actions = isAdmin
      ? `<div style="display:flex;gap:0.3rem;flex-wrap:wrap">
           <button type="button" class="btn btn-sm" data-edit-token="${esc(t.prefix)}">Edit</button>
           <button type="button" class="btn btn-sm btn-danger" data-revoke-prefix="${esc(t.prefix)}">Revoke</button>
         </div>`
      : '—';
    return `<tr>
    <th scope="row" class="mono">${esc(t.prefix)}…</th>
    <td data-label="Label">${esc(t.label || '—')}</td>
    <td data-label="Agent Type" class="mono">${esc(t.harness)}</td>
    <td data-label="Roles" class="mono">${esc((t.roles || []).join(', '))}</td>
    <td data-label="Rights">${t.advisor ? '<span class="pill" data-tone="pair">advisor</span>' : `${t.human ? '<span class="pill" data-tone="ok">human</span> ' : ''}${t.admin ? '<span class="pill" data-tone="warn">admin</span>' : (t.human ? '' : 'lane')}`}</td>
    <td data-label="Last Used" class="mono">${lastUsedHtml}</td>
    <td class="cell-actions">${actions}</td>
  </tr>`;
  }).join('') || `<tr class="empty-row"><td colspan="7" style="color:var(--muted)">No tokens issued yet.</td></tr>`;
  renderWorkers(currentWorkers);
}

function renderInvites(invites) {
  const tbody = document.getElementById('invites-tbody');
  const now = Math.floor(Date.now() / 1000);
  tbody.innerHTML = (invites || []).map((i) => {
    const tone = { pending: 'warn', used: 'ok', expired: '', revoked: '' }[i.state] || '';
    const detail = i.state === 'pending'
      ? `in ${fmtDur(Math.max(0, i.expires_at - now))}`
      : (i.state === 'used' ? `<span class="mono">${esc(i.used_by || '')}…</span>` : '—');
    const action = i.state === 'pending'
      ? `<button type="button" class="btn btn-sm btn-danger" data-revoke-invite="${esc(i.id)}">Cancel</button>`
      : '—';
    return `<tr>
      <th scope="row">${esc(i.label || '—')}</th>
      <td data-label="State"><span class="pill" data-tone="${tone}">${esc(i.state)}</span></td>
      <td data-label="Created By">${esc(i.created_by || '—')}</td>
      <td data-label="Expires / Used">${detail}</td>
      <td class="cell-actions">${action}</td>
    </tr>`;
  }).join('') || `<tr class="empty-row"><td colspan="5" style="color:var(--muted)">No approver links yet.</td></tr>`;
}

function openInviteClaim() {
  document.getElementById('ic-result').hidden = true;
  document.getElementById('ic-label-field').hidden = false;
  document.getElementById('ic-submit').hidden = false;
  document.getElementById('ic-signin').hidden = true;
  document.getElementById('ic-status').textContent = '';
  document.getElementById('invite-claim-dialog').showModal();
}

const TODAY_LABELS = {
  blind: ['Can\'t tell', 'danger'],
  check_failed: ['Check failed', 'danger'],
  check_overdue: ['Check overdue', 'danger'],
  approve_start: ['Approve to start', 'warn'],
  approve_result: ['Approve result', 'warn'],
  decision: ['Decide', 'warn'],
  input: ['Answer', 'warn'],
};

function todayLabel(it) {
  if (TODAY_LABELS[it.kind]) return TODAY_LABELS[it.kind];
  if (it.tier === 'uncovered') return ['Nobody on it', ''];
  if (it.tier === 'stale') return ['Stale', ''];
  return [it.tier, ''];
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
      return `<li class="today-item" data-tier="${esc(it.tier)}" data-kind="${esc(it.kind)}">
        <button type="button" ${target} title="${esc(it.action?.label || '')}">
          <span class="pill"${tone ? ` data-tone="${tone}"` : ''}>${esc(label)}</span>
          <span class="today-title">${esc(it.title)}</span>
          <span class="today-why">${esc(it.why)}${action}</span>
        </button>
      </li>`;
    }).join('');
  }
  more.hidden = !rest.length;
  more.textContent = todayExpanded ? 'Show fewer' : `Show ${rest.length} more`;
  more.setAttribute('aria-expanded', String(todayExpanded));
}

async function openTaskDetail(taskId) {
  const d = await api('GET', `/api/tasks/${encodeURIComponent(taskId)}`);
  const t = d.task;
  document.getElementById('td-title').textContent = `${t.id}: ${t.title}`;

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
      <p><strong>Observation:</strong> ${renderInlineMd(esc(h.observation))}</p>
      <p><strong>Conclusion:</strong> ${renderInlineMd(esc(h.conclusion))}</p>
      ${h.verification_method ? `<p><strong>Verification:</strong> ${renderInlineMd(esc(h.verification_method))}</p>` : ''}
      ${h.caveats ? `<p><strong>Caveats:</strong> ${renderInlineMd(esc(h.caveats))}</p>` : ''}
      ${h.artifacts ? `<p><strong>Artifacts:</strong> ${renderInlineMd(esc(h.artifacts))}</p>` : ''}
      ${h.logic_chain ? `<p><strong>Logic Chain:</strong> ${renderInlineMd(esc(h.logic_chain))}</p>` : ''}
      ${verifiedLine}
    </div>`;
  }).join('');

  let calloutHtml = '';
  if (t.status === 'review') {
    const latestHo = (d.handoffs || [])[0];
    const summary = latestHo ? latestHo.conclusion : (t.latest_handoff_conclusion || 'Ready for human review.');
    calloutHtml = `<div class="callout-banner" data-tone="review">
      <strong>Awaiting Review (${esc(fmtCompactAge(t.in_status_sec))})</strong>
      <span>${renderInlineMd(esc(summary))}</span>
    </div>`;
  } else if (t.status === 'blocked') {
    calloutHtml = `<div class="callout-banner" data-tone="blocked">
      <strong>Blocked (${esc(t.block_kind || 'needs_input')} · ${esc(fmtCompactAge(t.in_status_sec))})</strong>
      <span style="white-space:pre-wrap">${renderInlineMd(esc(t.block_reason || 'Action needed to unblock this card.'))}</span>
    </div>`;
  }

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

  const unmetDeps = Array.isArray(t.unmet_dependencies) ? t.unmet_dependencies : [];
  const allDeps = Array.isArray(t.depends_on) ? t.depends_on : [];
  const blocksList = Array.isArray(t.blocks) ? t.blocks : [];
  const depsHtml = (allDeps.length || blocksList.length)
    ? `<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;font-size:0.8rem">
        ${allDeps.length ? `<strong>Depends on:</strong> ${allDeps.map((depId) => {
          const isUnmet = unmetDeps.some((u) => u.id === depId);
          return `<span class="pill" data-tone="${isUnmet ? 'warn' : 'ok'}">${esc(depId)}${isUnmet ? ' (open)' : ' (done)'}</span>`;
        }).join(' ')}` : ''}
        ${blocksList.length ? `<strong>Blocks:</strong> ${blocksList.map((bid) => `<span class="pill">${esc(bid)}</span>`).join(' ')}` : ''}
      </div>`
    : '';

  const moveLaneOpts = currentLanes.map((ln) => `<option value="${esc(ln.name)}"${ln.name === t.role ? ' selected' : ''}>${esc(ln.name)}</option>`).join('');
  const moveLaneHtml = (!isAdvisor && t.status !== 'done' && t.status !== 'archived' && currentLanes.length)
    ? `<select id="td-lane-sel" aria-label="Move to lane">${moveLaneOpts}</select><button type="button" class="btn btn-sm" id="td-move-lane">Move Lane</button>`
    : '';

  document.getElementById('td-body').innerHTML = `
    ${calloutHtml}
    ${initiativesUI.renderInitiativeStrip(d)}
    <div class="task-meta">
      <span class="pill">${esc(t.status)}</span>
      <span class="pill">${esc(t.role)}</span>
      ${moveLaneHtml}
      <span class="pill" data-tone="${tierToneOf(t.tier)}">${esc(t.tier)}</span>
      <span>priority ${esc(t.priority)}</span>
      ${t.repo ? `<span>repo: ${esc(t.repo)}</span>` : ''}
      ${t.worker_id ? `<span>worker: ${esc(t.worker_id)}</span>` : ''}
      ${t.approved_by ? `<span class="pill" data-tone="ok">approved by ${esc(t.approved_by)}</span>` : ''}
    </div>
    ${depsHtml}
    <div class="timing-strip">${timingParts.join('')}</div>
    ${t.tier === 'pair' ? `<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.45rem;font-size:0.82rem">
      <strong>Pair:</strong>
      <span>builder ${esc(t.builder_worker || (t.status === 'running' ? t.worker_id : '') || 'not yet')}${t.builder_harness ? ` (${esc(t.builder_harness)})` : ''}</span>
      <span>· reviewer ${esc(t.reviewer_worker || (t.status === 'review' ? 'waiting for one' : 'not yet'))}${t.reviewer_harness ? ` (${esc(t.reviewer_harness)})` : ''}</span>
      <span>· ${esc(describeReviewer(t.reviewer_type))}</span>
      ${Number(t.review_round || 0) ? `<span class="pill" data-tone="warn">changes requested ${esc(t.review_round)}×</span>` : ''}
    </div>` : ''}
    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.45rem;font-size:0.82rem">
      <strong>For:</strong> <span>${esc(describeAssignment(t))}</span>
      ${(t.status === 'ready' || t.status === 'blocked') ? `
        <select id="td-assign-type" aria-label="Agent type">${agentTypeOptions(t.assigned_harness || '')}</select>
        <select id="td-assign-worker" aria-label="Specific worker">${workerOptions(t.assigned_harness || '', t.assigned_worker || '')}</select>
        <button type="button" class="btn btn-sm" id="td-assign">Reassign</button>` : ''}
    </div>
    ${swarmsUI.renderTaskSwarmSection(d)}
    ${t.body ? `<div class="md-prose">${renderMarkdown(t.body)}</div>` : ''}
    ${t.acceptance ? `<p style="margin:0;font-size:0.83rem"><strong>Acceptance:</strong> ${renderInlineMd(esc(t.acceptance))}</p>` : ''}
    ${handoffsHtml}
    ${runsHtml}
    ${deadEndsHtml}
    <div style="min-inline-size:0"><strong style="font-size:0.82rem">Comments (${(d.comments || []).length})</strong><div style="display:grid;grid-template-columns:minmax(0,1fr);gap:0.45rem;margin-top:0.4rem;min-inline-size:0">${commentsHtml}</div></div>
    <div class="field">
      <label for="td-comment-input">Add Comment</label>
      ${initiativesUI.renderSecretGuardBanner(d)}
      <div class="comment-compose">
        <input id="td-comment-input" placeholder="${d.secret_input_warning?.warn ? 'Do not paste secrets here — add to ~/.config/jlc/secrets.env and confirm...' : 'Write a note or guidance for workers...'}">
        <button type="button" class="btn btn-primary" id="td-add-comment">Post</button>
      </div>
    </div>`;

  const actions = [];
  if (t.status === 'review' || (t.tier === 'gate' && !t.approved_by && t.status !== 'archived')) {
    const base = t.tier === 'pair' ? 'Approve as human' : 'Approve';
    const lbl = isHuman ? base : `${base} (human token)`;
    const tip = t.tier === 'pair'
      ? 'A second agent normally reviews pair cards; a human approval overrides that'
      : 'Approvals need a human approver';
    actions.push(`<button type="button" class="btn btn-primary" id="td-approve" title="${esc(tip)}">${lbl}</button>`);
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
  document.getElementById('td-foot').innerHTML = `<span class="mono" style="font-size:0.74rem;color:var(--muted)">Created by ${esc(t.created_by)}</span><div style="display:flex;gap:0.5rem;flex-wrap:wrap">${actions.join('')}</div>`;
  swarmsUI.bindTaskSwarmEvents(document.getElementById('td-body'), d);
  initiativesUI.bindTaskInitiativeAndSecretEvents(document.getElementById('td-body'), d);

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
    document.getElementById('ap-status').textContent = '';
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
    document.getElementById('btn-add-human').hidden = !isHuman;
    document.getElementById('btn-add-advisor').hidden = !isAdmin;
    document.getElementById('advisor-pill').hidden = !isAdvisor;
    document.getElementById('btn-new-task').hidden = isAdvisor;
    const newSwarmBtn = document.getElementById('btn-new-swarm');
    if (newSwarmBtn) newSwarmBtn.hidden = isAdvisor;
    publicUrl = me.public_url || window.location.origin;
    updateSetupSnippets();
    archiveDays = me.archive_days ?? 7;
    const policyPill = document.getElementById('archive-policy-pill');
    if (policyPill) {
      policyPill.textContent = archiveDays > 0 ? `Auto-archive: ${archiveDays}d` : 'Auto-archive: Off';
    }
    document.getElementById('tokens-card').hidden = !isAdmin;
    document.getElementById('notifications-card').hidden = !isAdmin;
    const auditBtn = document.getElementById('btn-audit-log');
    if (auditBtn) auditBtn.hidden = !isAdmin;
    document.getElementById('btn-add-worker').hidden = !isAdmin;
    document.getElementById('btn-add-lane').hidden = !isAdmin;
    document.getElementById('btn-add-harness').hidden = !isAdmin;
    const updatePill = document.getElementById('update-pill');
    if (me.update && me.update.update_available) {
      updatePill.textContent = `Update ${me.update.latest} available`;
      updatePill.href = /^https?:\/\//i.test(me.update.url || '') ? me.update.url : '#';
      updatePill.hidden = false;
    } else {
      updatePill.hidden = true;
    }

    const tasksUrl = showArchived ? '/api/tasks?include_archived=1&limit=500' : '/api/tasks';
    const [tRes, wRes, lRes, hRes, sRes, todayRes] = await Promise.all([
      api('GET', tasksUrl),
      api('GET', '/api/workers'),
      api('GET', '/api/lanes').catch(() => ({ lanes: [] })),
      api('GET', '/api/harnesses').catch(() => ({ harnesses: [] })),
      api('GET', '/api/schedules').catch(() => ({ schedules: [] })),
      api('GET', '/api/today?visible=5').then((d) => ({ ok: d }), (err) => ({ err: err.message || String(err) })),
    ]);
    todayData = todayRes.ok || null;
    todayError = todayRes.err || '';
    renderToday();
    currentTasks = tRes.tasks || [];
    renderLanes(lRes.lanes || []);
    renderHarnesses(hRes.harnesses || []);
    renderSchedules(sRes.schedules || []);
    renderBoard();
    renderWorkers(wRes.workers || []);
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
      renderTokens(tokRes.tokens || []);
      renderPendingWorkers(pendRes.pending || []);
      notifUI.render(notifRes);
    } else {
      renderPendingWorkers([]);
      notifUI.render({ channels: [] });
    }
    document.getElementById('invites-wrap').hidden = !(isAdmin && isHuman);
    if (isAdmin && isHuman) {
      const invRes = await api('GET', '/api/invites');
      renderInvites(invRes.invites || []);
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
  document.getElementById('help-dialog').showModal();
});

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
document.getElementById('filter-role').addEventListener('input', renderBoard);
document.getElementById('dns-domain').addEventListener('input', () => {
  setupDomainTouched = true;
  updateSetupSnippets();
});
document.getElementById('btn-copy-setup-url')?.addEventListener('click', async () => {
  const liveBase = (publicUrl || window.location.origin).replace(/\/+$/, '');
  try {
    await navigator.clipboard.writeText(liveBase);
    showToast('Copied board URL');
  } catch (_) {
    showToast('Copy failed');
  }
});
document.getElementById('btn-copy-setup-mcp')?.addEventListener('click', async () => {
  const liveBase = (publicUrl || window.location.origin).replace(/\/+$/, '');
  try {
    await navigator.clipboard.writeText(`${liveBase}/mcp`);
    showToast('Copied /mcp URL');
  } catch (_) {
    showToast('Copy failed');
  }
});
document.getElementById('btn-toggle-all-harnesses')?.addEventListener('click', () => {
  showAllHarnesses = !showAllHarnesses;
  renderHarnesses(currentHarnesses);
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

document.getElementById('btn-standup').addEventListener('click', async () => {
  const dlg = document.getElementById('standup-dialog');
  const body = document.getElementById('standup-body');
  body.textContent = 'Loading standup digest...';
  dlg.showModal();
  try {
    const s = await api('GET', '/api/standup?hours=24');
    const c = s.counts;
    const w = s.workers;
    const listHtml = (items, empty, mode = '') => items.length
      ? `<ul style="margin:0.35rem 0 0;padding-inline-start:1.2rem;display:grid;gap:0.3rem">${items.map((t) => {
          const tone = t.stale_level && t.stale_level !== 'ok' ? ` data-tone="${esc(t.stale_level)}"` : '';
          let ageBadge = '';
          if (mode === 'review') {
            ageBadge = ` <span class="pill"${tone} title="Last activity: ${esc(fmtAbsTime(t.last_activity_at))}">in review ${esc(fmtCompactAge(t.in_status_sec))}</span>`;
          } else if (mode === 'blocked') {
            ageBadge = ` <span class="pill"${tone} title="Last activity: ${esc(fmtAbsTime(t.last_activity_at))}">idle ${esc(t.days_idle ?? 0)}d</span>`;
          } else if (t.days_idle != null && t.stale_level && t.stale_level !== 'ok') {
            ageBadge = ` <span class="pill"${tone}>idle ${esc(t.days_idle)}d</span>`;
          }
          return `<li><code>${esc(t.id)}</code> <span class="pill">${esc(t.role)}</span> ${esc(t.title)}${ageBadge}</li>`;
        }).join('')}</ul>`
      : `<p class="desc" style="margin-block-start:0.25rem">${empty}</p>`;
    body.innerHTML = `
      <div style="display:flex;flex-wrap:wrap;gap:0.4rem">
        <span class="pill">Ready ${c.ready}</span>
        <span class="pill" data-tone="${c.running ? 'ok' : ''}">Running ${c.running}</span>
        <span class="pill" data-tone="${c.review ? 'warn' : ''}">Review ${c.review}</span>
        <span class="pill" data-tone="${c.blocked ? 'danger' : ''}">Blocked ${c.blocked}</span>
        <span class="pill">Done ${c.done}</span>
        <span class="pill">Archived ${c.archived ?? 0}</span>
        <span class="pill" style="margin-inline-start:auto">Workers ${w.online}/${w.total} online</span>
      </div>
      <div><strong>Completed (last ${s.window_hours}h): ${s.completed_recent.length}</strong>${listHtml(s.completed_recent, 'No tasks completed in this window.')}</div>
      <div><strong>Awaiting Review: ${s.in_review.length}</strong>${listHtml(s.in_review, 'Nothing awaiting review.', 'review')}</div>
      <div><strong>Blocked: ${s.blocked.length}</strong>${listHtml(s.blocked, 'No blocked tasks.', 'blocked')}</div>
    `;
  } catch (err) {
    body.textContent = `Error loading standup: ${err.message}`;
  }
});

document.getElementById('btn-signout').addEventListener('click', () => {
  authToken = '';
  sessionStorage.removeItem('agent_board_token');
  localStorage.removeItem('agent_board_token');
  pwaUI.clearOfflineCache();
  document.getElementById('token-input').value = '';
  syncSignoutBtn();
  showToast('Signed out — token cleared');
  refreshAll();
});

document.getElementById('btn-new-task').addEventListener('click', () => {
  document.getElementById('nt-status').textContent = '';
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

document.getElementById('btn-add-advisor').addEventListener('click', () => {
  document.getElementById('at-result').hidden = true;
  document.getElementById('at-status').textContent = '';
  document.getElementById('advisor-token-dialog').showModal();
});

document.getElementById('advisor-token-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const label = document.getElementById('at-label').value.trim();
  try {
    const res = await api('POST', '/api/tokens', { label, advisor: true, harness: 'web-ui' });
    document.getElementById('at-token-out').textContent = res.token;
    document.getElementById('at-result').hidden = false;
    document.getElementById('at-status').textContent = 'Advisor token minted.';
    await refreshAll();
  } catch (err) {
    document.getElementById('at-status').textContent = err.message;
  }
});

document.getElementById('btn-add-human').addEventListener('click', () => {
  document.getElementById('ht-result').hidden = true;
  document.getElementById('ht-link-result').hidden = true;
  document.getElementById('ht-status').textContent = '';
  document.getElementById('human-token-dialog').showModal();
});

function humanDialogFields() {
  const form = document.getElementById('human-token-form');
  if (!form.reportValidity()) return null;
  return {
    label: document.getElementById('ht-label').value.trim(),
    roles: document.getElementById('ht-roles').value.trim() || '*',
    admin: document.getElementById('ht-admin').checked,
  };
}

document.getElementById('human-token-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = humanDialogFields();
  if (!f) return;
  try {
    const res = await api('POST', '/api/invites', { ...f, hours: Number(document.getElementById('ht-hours').value) });
    document.getElementById('ht-result').hidden = true;
    document.getElementById('ht-link-out').textContent = res.url;
    document.getElementById('ht-link-result').hidden = false;
    document.getElementById('ht-share').hidden = !navigator.share;
    document.getElementById('ht-status').textContent = 'Approver link created.';
    await refreshAll();
  } catch (err) {
    document.getElementById('ht-status').textContent = err.message;
  }
});

document.getElementById('ht-share').addEventListener('click', async () => {
  const url = document.getElementById('ht-link-out').textContent;
  try {
    await navigator.share({ title: 'Agent Board approver link', text: 'Your one-time link to approve work on our board', url });
  } catch (_) { /* the person closed the share sheet */ }
});

document.getElementById('ht-show-token').addEventListener('click', async () => {
  const f = humanDialogFields();
  if (!f) return;
  try {
    const res = await api('POST', '/api/tokens', { ...f, human: true, harness: 'web-ui' });
    document.getElementById('ht-link-result').hidden = true;
    document.getElementById('ht-token-out').textContent = res.token;
    document.getElementById('ht-result').hidden = false;
    document.getElementById('ht-status').textContent = 'Human approver token minted.';
    await refreshAll();
  } catch (err) {
    document.getElementById('ht-status').textContent = err.message;
  }
});

document.getElementById('invites-tbody').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-revoke-invite]');
  if (!btn) return;
  try {
    await api('POST', `/api/invites/${encodeURIComponent(btn.dataset.revokeInvite)}/revoke`, {});
    showToast('Approver link cancelled');
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('invite-claim-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const status = document.getElementById('ic-status');
  if (!inviteCode) {
    status.textContent = 'This link was already used on this page.';
    return;
  }
  status.textContent = 'Creating…';
  try {
    // No Authorization header: the one-time code is the credential.
    const res = await fetch('/api/invites/redeem', {
      method: 'POST',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: inviteCode, label: document.getElementById('ic-label').value.trim() }),
      cache: 'no-store',
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    inviteCode = '';
    document.getElementById('ic-token-out').textContent = data.token;
    document.getElementById('ic-result').hidden = false;
    document.getElementById('ic-label-field').hidden = true;
    document.getElementById('ic-submit').hidden = true;
    document.getElementById('ic-signin').hidden = false;
    status.textContent = '';
  } catch (err) {
    status.textContent = err.message;
  }
});

document.getElementById('ic-signin').addEventListener('click', () => {
  // Sign in through the normal login form, so the browser's password manager offers to save it.
  document.getElementById('token-input').value = document.getElementById('ic-token-out').textContent;
  document.getElementById('auth-remember').checked = true;
  document.getElementById('invite-claim-dialog').close();
  document.getElementById('auth-banner').hidden = false;
  document.getElementById('auth-form').requestSubmit();
  showToast('Signed in as an approver');
});

document.getElementById('new-task-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const depsRaw = String(fd.get('depends_on') || '').split(',').map((s) => s.trim()).filter(Boolean);
  const parentIdVal = String(fd.get('parent_id') || '').trim();
  const payload = {
    title: fd.get('title'),
    role: fd.get('role'),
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

document.getElementById('pending-workers-tbody').addEventListener('click', async (e) => {
  try {
    const quickBtn = e.target.closest('[data-approve-quick]');
    if (quickBtn) {
      const rid = quickBtn.dataset.approveQuick;
      const res = await api('POST', `/api/workers/pending/${encodeURIComponent(rid)}/approve`, {});
      showToast(`Approved ${res.worker_id || 'worker'} — token delivered automatically on next poll`);
      await refreshAll();
      return;
    }
    const customBtn = e.target.closest('[data-approve-custom]');
    if (customBtn) {
      const p = currentPendingWorkers.find((x) => x.request_id === customBtn.dataset.approveCustom);
      if (!p) return;
      document.getElementById('ae-req-id').value = p.request_id;
      document.getElementById('ae-title').textContent = `Approve Worker: ${p.worker_id}`;
      document.getElementById('ae-summary').textContent = `Host: ${p.hostname}${p.client_ip ? ` (${p.client_ip})` : ''} · Verify code: ${p.code}`;
      renderLanePicker('ae-roles', p.requested_roles || ['general']);
      renderLanePicker('ae-fallbacks', p.requested_fallbacks || []);
      const aeHarnessEl = document.getElementById('ae-harness');
      const reqH = (p.harness || 'custom').trim();
      const matchedOpt = Array.from(aeHarnessEl.options).find((o) => o.value.toLowerCase() === reqH.toLowerCase());
      if (matchedOpt) {
        aeHarnessEl.value = matchedOpt.value;
      } else {
        const opt = document.createElement('option');
        opt.value = reqH;
        opt.textContent = `${reqH} (unregistered)`;
        aeHarnessEl.appendChild(opt);
        aeHarnessEl.value = reqH;
      }
      document.getElementById('ae-label').value = p.worker_id || '';
      document.getElementById('ae-status').textContent = '';
      document.getElementById('approve-enroll-dialog').showModal();
      return;
    }
    const denyBtn = e.target.closest('[data-deny-pending]');
    if (denyBtn) {
      const rid = denyBtn.dataset.denyPending;
      const res = await api('POST', `/api/workers/pending/${encodeURIComponent(rid)}/deny`, {});
      showToast(`Denied enrollment for ${res.worker_id || rid}`);
      await refreshAll();
    }
  } catch (err) {
    showToast(err.message);
  }
});

function openJoinCodeDialog(worker = null) {
  document.getElementById('jc-result').hidden = true;
  document.getElementById('jc-status').textContent = '';
  document.getElementById('jc-require-approval').checked = false;
  const replaceRow = document.getElementById('jc-replace-row');
  const replaceChk = document.getElementById('jc-replace-tokens');
  if (replaceChk) replaceChk.checked = false;
  const widInput = document.getElementById('jc-worker-id');
  const labelInput = document.getElementById('jc-label');
  const harnessSel = document.getElementById('jc-harness');
  if (worker) {
    widInput.value = worker.id;
    document.getElementById('jc-title').textContent = `Join Code: ${worker.id}`;
    labelInput.value = worker.id;
    const hLower = String(worker.harness || '').trim().toLowerCase();
    const matchedOpt = harnessSel ? Array.from(harnessSel.options).find((o) => o.value.toLowerCase() === hLower) : null;
    if (harnessSel) harnessSel.value = matchedOpt ? matchedOpt.value : '';
    renderLanePicker('jc-roles', worker.roles && worker.roles.length ? worker.roles : ['general']);
    renderLanePicker('jc-fallbacks', worker.fallbacks || []);
    if (replaceRow) replaceRow.hidden = false;
  } else {
    widInput.value = '';
    document.getElementById('jc-title').textContent = 'One-Time Worker Join Code';
    labelInput.value = '';
    if (harnessSel) harnessSel.value = '';
    renderLanePicker('jc-roles', ['general']);
    renderLanePicker('jc-fallbacks', []);
    if (replaceRow) replaceRow.hidden = true;
  }
  document.getElementById('join-code-dialog').showModal();
}

document.getElementById('approve-enroll-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const rid = document.getElementById('ae-req-id').value;
  const roles = getLanePickerValues('ae-roles');
  if (!roles.length) {
    document.getElementById('ae-status').textContent = 'Select at least one primary lane.';
    return;
  }
  const fallbacks = getLanePickerValues('ae-fallbacks');
  const harness = document.getElementById('ae-harness').value.trim();
  const label = document.getElementById('ae-label').value.trim();
  try {
    const res = await api('POST', `/api/workers/pending/${encodeURIComponent(rid)}/approve`, {
      roles,
      fallbacks,
      harness,
      label,
    });
    document.getElementById('approve-enroll-dialog').close();
    showToast(`Approved ${res.worker_id || 'worker'} (${(res.roles || roles).join(', ')})`);
    await refreshAll();
  } catch (err) {
    document.getElementById('ae-status').textContent = err.message;
  }
});

document.getElementById('btn-worker-join-code').addEventListener('click', () => {
  openJoinCodeDialog(null);
});

document.getElementById('join-code-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const wid = (document.getElementById('jc-worker-id')?.value || '').trim();
  const label = document.getElementById('jc-label').value.trim();
  const harness = document.getElementById('jc-harness').value.trim();
  const roles = getLanePickerValues('jc-roles');
  if (!roles.length) {
    document.getElementById('jc-status').textContent = 'Select at least one primary lane.';
    return;
  }
  const fallbacks = getLanePickerValues('jc-fallbacks');
  const requireApproval = document.getElementById('jc-require-approval').checked;
  const replaceTokens = Boolean(wid && document.getElementById('jc-replace-tokens')?.checked);
  try {
    const endpoint = wid
      ? `/api/workers/${encodeURIComponent(wid)}/join-code`
      : '/api/workers/join-codes';
    const res = await api('POST', endpoint, {
      label,
      harness,
      roles,
      fallbacks,
      require_approval: requireApproval,
      replace_tokens: replaceTokens,
    });
    const base = res.board_url || publicUrl || window.location.origin;
    const targetId = wid || label;
    const widFlag = targetId ? ` --worker-id ${JSON.stringify(targetId)}` : '';
    document.getElementById('jc-code-out').textContent = res.code;
    document.getElementById('jc-cmd-out').textContent =
      res.command || `agent-worker --enroll --url ${JSON.stringify(base)} --join-code ${JSON.stringify(res.code)}${widFlag}`;
    document.getElementById('jc-result').hidden = false;
    document.getElementById('jc-status').textContent = `Single-use code active for ${Math.round((res.expires_in_sec || 900) / 60)} min.`;
    showToast(wid ? `Generated join code for ${wid}` : 'Generated one-time worker join code');
  } catch (err) {
    document.getElementById('jc-status').textContent = err.message;
  }
});

function openEditTokenDialog(prefix) {
  const tok = currentTokens.find((x) => x.prefix === prefix);
  if (!tok) return;
  document.getElementById('et-prefix').value = tok.prefix;
  document.getElementById('et-title').textContent = `Edit Token: ${tok.prefix}…`;
  document.getElementById('et-label').value = tok.label || '';
  renderLanePicker('et-roles', tok.roles || []);
  document.getElementById('et-admin').checked = Boolean(tok.admin);
  document.getElementById('et-human').checked = Boolean(tok.human);
  document.getElementById('et-human').disabled = !isHuman;
  document.getElementById('et-human-row').title = isHuman ? '' : 'Only a human approver can change this';
  document.getElementById('et-status').textContent = '';
  document.getElementById('edit-token-dialog').showModal();
}

async function revokeTokenByPrefix(prefix) {
  try {
    await api('DELETE', `/api/tokens/${encodeURIComponent(prefix)}`);
    showToast('Token revoked');
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  }
}

document.getElementById('workers-tbody').addEventListener('click', async (e) => {
  try {
    const joinBtn = e.target.closest('[data-join-worker]');
    if (joinBtn) {
      const w = currentWorkers.find((x) => x.id === joinBtn.dataset.joinWorker);
      if (w) openJoinCodeDialog(w);
      return;
    }
    const editTokBtn = e.target.closest('[data-edit-token]');
    if (editTokBtn) {
      openEditTokenDialog(editTokBtn.dataset.editToken);
      return;
    }
    const revokeTokBtn = e.target.closest('[data-revoke-prefix]');
    if (revokeTokBtn) {
      await revokeTokenByPrefix(revokeTokBtn.dataset.revokePrefix);
      return;
    }
    const toggleBtn = e.target.closest('[data-toggle-worker]');
    if (toggleBtn) {
      const wid = toggleBtn.dataset.toggleWorker;
      const paused = toggleBtn.dataset.paused !== '1';
      await api('POST', `/api/workers/${encodeURIComponent(wid)}/config`, { paused });
      showToast(paused ? `Paused ${wid}` : `Resumed ${wid}`);
      await refreshAll();
      return;
    }
    const editBtn = e.target.closest('[data-edit-worker]');
    if (editBtn) {
      const w = currentWorkers.find((x) => x.id === editBtn.dataset.editWorker);
      if (!w) return;
      document.getElementById('ew-id').value = w.id;
      document.getElementById('ew-title').textContent = `Edit Routing: ${w.id}`;
      renderLanePicker('ew-roles', w.roles || []);
      renderLanePicker('ew-fallbacks', w.fallbacks || []);
      document.getElementById('ew-status').textContent = '';
      document.getElementById('edit-worker-dialog').showModal();
      return;
    }
    const delBtn = e.target.closest('[data-delete-worker]');
    if (delBtn) {
      const wid = delBtn.dataset.deleteWorker;
      await api('DELETE', `/api/workers/${encodeURIComponent(wid)}`);
      showToast(`Removed worker ${wid}`);
      await refreshAll();
    }
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('edit-worker-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const wid = document.getElementById('ew-id').value;
  const roles = getLanePickerValues('ew-roles');
  if (!roles.length) {
    document.getElementById('ew-status').textContent = 'Select at least one primary lane.';
    return;
  }
  const fallbacks = getLanePickerValues('ew-fallbacks');
  const syncTokenRoles = document.getElementById('ew-sync-token') ? document.getElementById('ew-sync-token').checked : true;
  try {
    const res = await api('POST', `/api/workers/${encodeURIComponent(wid)}/config`, { roles, fallbacks, sync_token_roles: syncTokenRoles });
    document.getElementById('edit-worker-dialog').close();
    const syncedN = (res.synced_tokens || []).length;
    showToast(syncedN ? `Updated routing for ${wid} & synced ${syncedN} token(s)` : `Updated routing for ${wid}`);
    await refreshAll();
  } catch (err) {
    document.getElementById('ew-status').textContent = err.message;
  }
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

document.getElementById('tokens-tbody').addEventListener('click', async (e) => {
  const editBtn = e.target.closest('[data-edit-token]');
  if (editBtn) {
    openEditTokenDialog(editBtn.dataset.editToken);
    return;
  }
  const btn = e.target.closest('[data-revoke-prefix]');
  if (!btn) return;
  await revokeTokenByPrefix(btn.dataset.revokePrefix);
});

document.getElementById('edit-token-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const prefix = document.getElementById('et-prefix').value;
  const label = document.getElementById('et-label').value.trim();
  const roles = getLanePickerValues('et-roles');
  if (!roles.length) {
    document.getElementById('et-status').textContent = 'Select at least one lane or * All lanes.';
    return;
  }
  const admin = document.getElementById('et-admin').checked;
  const patch = { label, roles, admin };
  const tokBefore = currentTokens.find((x) => x.prefix === prefix);
  const humanNow = document.getElementById('et-human').checked;
  if (isHuman && tokBefore && Boolean(tokBefore.human) !== humanNow) patch.human = humanNow;
  try {
    await api('PATCH', `/api/tokens/${encodeURIComponent(prefix)}`, patch);
    document.getElementById('edit-token-dialog').close();
    showToast(`Updated permissions for ${prefix}…`);
    await refreshAll();
  } catch (err) {
    document.getElementById('et-status').textContent = err.message;
  }
});

document.getElementById('worker-type-filter').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-wtype]');
  if (!btn) return;
  workerTypeFilter = btn.dataset.wtype;
  document.querySelectorAll('#worker-type-filter button').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
  renderWorkers(currentWorkers);
});

document.getElementById('aw-type-filter').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-awtype]');
  if (!btn) return;
  awTypeFilter = btn.dataset.awtype;
  document.querySelectorAll('#aw-type-filter button').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
  populateAgentSelect();
});

document.getElementById('aw-harness').addEventListener('change', updateAgentDesc);

document.querySelectorAll('button[data-doc-tab]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const target = btn.dataset.docTab;
    document.querySelectorAll('button[data-doc-tab]').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
    ['workflow', 'agents', 'security', 'shortcuts'].forEach((name) => {
      document.getElementById(`doc-${name}`).hidden = name !== target;
    });
  });
});

function renderMintedSnippets() {
  if (!lastMintedWorkerCtx) return;
  const { agent, token, label, roles } = lastMintedWorkerCtx;
  const withAvmc = Boolean(document.getElementById('aw-with-avmc')?.checked);
  const snips = buildConnectionSnippets(agent, publicUrl, token, label, roles, withAvmc);
  document.getElementById('aw-token-out').textContent = token;
  document.getElementById('aw-primary-label').textContent = snips.primaryLabel;
  document.getElementById('aw-primary-out').textContent = snips.primaryOut;
  document.getElementById('aw-alt-cli').textContent = snips.cliSnippet;
  document.getElementById('aw-alt-stdio').textContent = snips.stdioSnippet;
  document.getElementById('aw-alt-http').textContent = snips.httpSnippet;
}

function downloadBlobText(filename, text, mime = 'application/json') {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

document.getElementById('aw-dl-worker').addEventListener('click', () => {
  if (!lastMintedWorkerCtx) return;
  const { agent, token, label, roles } = lastMintedWorkerCtx;
  const roleList = roles.split(',').map((s) => s.trim()).filter(Boolean);
  const cfg = {
    board_url: (publicUrl || window.location.origin).replace(/\/+$/, ''),
    token,
    worker_id: label || `worker-${agent.id}`,
    roles: roleList.length ? [roleList[0]] : ['general'],
    fallbacks: roleList.slice(1),
    harness: agent.id || 'custom',
    repo_dir: '',
    min_mem_mb: 512,
    heartbeat_sec: 240,
  };
  downloadBlobText('worker.json', JSON.stringify(cfg, null, 2) + '\n');
  showToast('Downloaded worker.json (chmod 600 ~/.config/agent-board/worker.json)');
});

document.getElementById('aw-dl-mcp').addEventListener('click', () => {
  if (!lastMintedWorkerCtx) return;
  const { token } = lastMintedWorkerCtx;
  const cfg = {
    mcpServers: {
      'agent-board': {
        command: 'agent-board-mcp',
        env: {
          AGENT_BOARD_URL: (publicUrl || window.location.origin).replace(/\/+$/, ''),
          AGENT_BOARD_TOKEN: token,
        },
      },
    },
  };
  downloadBlobText('mcp.json', JSON.stringify(cfg, null, 2) + '\n');
  showToast('Downloaded mcp.json');
});

document.getElementById('aw-dl-env').addEventListener('click', () => {
  if (!lastMintedWorkerCtx) return;
  const { token } = lastMintedWorkerCtx;
  const url = (publicUrl || window.location.origin).replace(/\/+$/, '');
  downloadBlobText('agent-board.env', `AGENT_BOARD_URL=${url}\nAGENT_BOARD_TOKEN=${token}\n`, 'text/plain');
  showToast('Downloaded agent-board.env');
});

document.getElementById('aw-with-avmc').addEventListener('change', renderMintedSnippets);

document.getElementById('btn-add-worker').addEventListener('click', () => {
  lastMintedWorkerCtx = null;
  document.getElementById('aw-result').hidden = true;
  document.getElementById('aw-other-methods').open = false;
  document.getElementById('aw-status').textContent = '';
  renderLanePicker('aw-roles', ['general']);
  populateAgentSelect();
  document.getElementById('add-worker-dialog').showModal();
});

document.getElementById('add-worker-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const label = document.getElementById('aw-label').value.trim();
  const harness = document.getElementById('aw-harness').value;
  const rolesList = getLanePickerValues('aw-roles');
  if (!rolesList.length) {
    document.getElementById('aw-status').textContent = 'Select at least one lane or * All lanes.';
    return;
  }
  const roles = rolesList.join(', ');
  const admin = document.getElementById('aw-admin').value === '1';
  const catalog = getHarnessCatalog();
  const agent = catalog.find((a) => a.id === harness) || { id: harness, name: harness, type: 'cli' };
  try {
    const res = await api('POST', '/api/tokens', { label, harness, roles, admin });
    lastMintedWorkerCtx = { agent, token: res.token, label, roles };
    renderMintedSnippets();
    document.getElementById('aw-result').hidden = false;
    document.getElementById('aw-status').textContent = 'Scoped token issued.';
    showToast(`Minted token for ${label}`);
    await refreshAll();
  } catch (err) {
    document.getElementById('aw-status').textContent = err.message;
  }
});

// Lanes CRUD
document.getElementById('btn-add-lane').addEventListener('click', () => {
  document.getElementById('ln-mode').value = 'create';
  document.getElementById('ln-title').textContent = 'Add Lane / Role';
  document.getElementById('ln-name').value = '';
  document.getElementById('ln-name').disabled = false;
  document.getElementById('ln-display').value = '';
  document.getElementById('ln-aliases').value = '';
  document.getElementById('ln-color').value = '';
  document.getElementById('ln-tier').value = 'notify';
  document.getElementById('ln-min-mem').value = '512';
  document.getElementById('ln-stale-warn').value = '';
  document.getElementById('ln-desc').value = '';
  document.getElementById('ln-prompt').value = '';
  document.getElementById('ln-status').textContent = '';
  document.getElementById('lane-dialog').showModal();
});

document.getElementById('lanes-tbody').addEventListener('click', async (e) => {
  const editBtn = e.target.closest('[data-edit-lane]');
  if (editBtn) {
    const ln = currentLanes.find((x) => x.name === editBtn.dataset.editLane);
    if (!ln) return;
    document.getElementById('ln-mode').value = 'edit';
    document.getElementById('ln-title').textContent = `Edit Lane: ${ln.name}`;
    document.getElementById('ln-name').value = ln.name;
    document.getElementById('ln-name').disabled = true;
    document.getElementById('ln-display').value = ln.display_name || '';
    document.getElementById('ln-aliases').value = (ln.aliases || []).join(', ');
    document.getElementById('ln-color').value = ln.color || '';
    document.getElementById('ln-tier').value = ln.default_tier || 'notify';
    document.getElementById('ln-min-mem').value = String(ln.min_mem_mb ?? 512);
    document.getElementById('ln-stale-warn').value = ln.stale_warn_hours != null ? String(ln.stale_warn_hours) : '';
    document.getElementById('ln-desc').value = ln.description || '';
    document.getElementById('ln-prompt').value = ln.default_prompt || '';
    document.getElementById('ln-status').textContent = '';
    document.getElementById('lane-dialog').showModal();
    return;
  }
  const delBtn = e.target.closest('[data-delete-lane]');
  if (delBtn) {
    const name = delBtn.dataset.deleteLane;
    try {
      await api('DELETE', `/api/lanes/${encodeURIComponent(name)}`);
      showToast(`Deleted lane ${name}`);
      await refreshAll();
    } catch (err) {
      showToast(err.message);
    }
  }
});

document.getElementById('lane-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const mode = document.getElementById('ln-mode').value;
  const name = document.getElementById('ln-name').value.trim();
  const staleWarnRaw = document.getElementById('ln-stale-warn').value.trim();
  const payload = {
    name,
    display_name: document.getElementById('ln-display').value.trim(),
    aliases: document.getElementById('ln-aliases').value.split(',').map((s) => s.trim()).filter(Boolean),
    color: document.getElementById('ln-color').value.trim(),
    default_tier: document.getElementById('ln-tier').value,
    min_mem_mb: Number(document.getElementById('ln-min-mem').value || 512),
    stale_warn_hours: staleWarnRaw ? Number(staleWarnRaw) : null,
    description: document.getElementById('ln-desc').value.trim(),
    default_prompt: document.getElementById('ln-prompt').value,
  };
  try {
    if (mode === 'edit') {
      await api('PATCH', `/api/lanes/${encodeURIComponent(name)}`, payload);
      showToast(`Updated lane ${name}`);
    } else {
      await api('POST', '/api/lanes', payload);
      showToast(`Created lane ${name}`);
    }
    document.getElementById('lane-dialog').close();
    await refreshAll();
  } catch (err) {
    document.getElementById('ln-status').textContent = err.message;
  }
});

// Harnesses CRUD
document.getElementById('btn-add-harness').addEventListener('click', () => {
  document.getElementById('hn-mode').value = 'create';
  document.getElementById('hn-title').textContent = 'Add Harness / Adapter';
  document.getElementById('hn-id').value = '';
  document.getElementById('hn-id').disabled = false;
  document.getElementById('hn-name').value = '';
  document.getElementById('hn-type').value = 'cli';
  document.getElementById('hn-adapter').value = 'custom';
  document.getElementById('hn-cmd').value = '';
  document.getElementById('hn-desc').value = '';
  document.getElementById('hn-status').textContent = '';
  document.getElementById('harness-dialog').showModal();
});

document.getElementById('harnesses-tbody').addEventListener('click', async (e) => {
  const editBtn = e.target.closest('[data-edit-harness]');
  if (editBtn) {
    const h = getHarnessCatalog().find((x) => x.id === editBtn.dataset.editHarness);
    if (!h) return;
    document.getElementById('hn-mode').value = 'edit';
    document.getElementById('hn-title').textContent = `Edit Harness: ${h.id}`;
    document.getElementById('hn-id').value = h.id;
    document.getElementById('hn-id').disabled = true;
    document.getElementById('hn-name').value = h.name || '';
    document.getElementById('hn-type').value = h.type || 'cli';
    document.getElementById('hn-adapter').value = h.adapter || 'custom';
    document.getElementById('hn-cmd').value = h.default_cmd || '';
    document.getElementById('hn-desc').value = h.desc || '';
    document.getElementById('hn-status').textContent = '';
    document.getElementById('harness-dialog').showModal();
    return;
  }
  const delBtn = e.target.closest('[data-delete-harness]');
  if (delBtn) {
    const hid = delBtn.dataset.deleteHarness;
    try {
      await api('DELETE', `/api/harnesses/${encodeURIComponent(hid)}`);
      showToast(`Deleted harness ${hid}`);
      await refreshAll();
    } catch (err) {
      showToast(err.message);
    }
  }
});

document.getElementById('harness-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const mode = document.getElementById('hn-mode').value;
  const id = document.getElementById('hn-id').value.trim();
  const payload = {
    id,
    name: document.getElementById('hn-name').value.trim(),
    agent_type: document.getElementById('hn-type').value,
    adapter: document.getElementById('hn-adapter').value.trim() || 'custom',
    default_cmd: document.getElementById('hn-cmd').value.trim(),
    description: document.getElementById('hn-desc').value.trim(),
  };
  try {
    if (mode === 'edit') {
      await api('PATCH', `/api/harnesses/${encodeURIComponent(id)}`, payload);
      showToast(`Updated harness ${id}`);
    } else {
      await api('POST', '/api/harnesses', payload);
      showToast(`Created harness ${id}`);
    }
    document.getElementById('harness-dialog').close();
    await refreshAll();
  } catch (err) {
    document.getElementById('hn-status').textContent = err.message;
  }
});

function renderSchedules(schedules) {
  currentSchedules = Array.isArray(schedules) ? schedules : [];
  const tbody = document.getElementById('schedules-tbody');
  if (!tbody) return;
  if (!currentSchedules.length) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="6" style="color:var(--muted);text-align:center;padding:0.75rem">No recurring routines yet. Click "+ Add Routine" to automate daily/weekly work.</td></tr>`;
    return;
  }
  tbody.innerHTML = currentSchedules.map((s) => {
    const tierBadge = swarmsUI.renderTierBadge(s);
    const actions = isAdmin
      ? `<div style="display:flex;gap:0.35rem;flex-wrap:wrap">
           <button type="button" class="btn btn-sm btn-primary" data-run-schedule="${esc(s.id)}">Run Now</button>
           <button type="button" class="btn btn-sm" data-edit-schedule="${esc(s.id)}">Edit</button>
           <button type="button" class="btn btn-sm" data-toggle-schedule="${esc(s.id)}" data-enabled="${s.enabled ? '1' : '0'}">${s.enabled ? 'Pause' : 'Resume'}</button>
           <button type="button" class="btn btn-sm btn-danger" data-delete-schedule="${esc(s.id)}">Delete</button>
         </div>`
      : '—';
    return `<tr>
      <th scope="row"><strong>${esc(s.name)}</strong><br><span style="font-size:0.72rem;color:var(--muted)">${esc(s.title_template)}</span></th>
      <td data-label="Cadence" class="mono">${esc(s.cadence)}</td>
      <td data-label="Lane &amp; Tier"><span class="pill">${esc(s.role)}</span> <span class="pill" data-tone="${tierToneOf(s.tier)}">${esc(s.tier)}</span>${tierBadge ? ` ${tierBadge}` : ''}</td>
      <td data-label="Next Run" class="mono">${esc(fmtAbsTime(s.next_run_at))}</td>
      <td data-label="Status"><span class="pill" data-tone="${s.enabled ? 'ok' : 'warn'}">${s.enabled ? 'active' : 'paused'}</span></td>
      <td class="cell-actions">${actions}</td>
    </tr>`;
  }).join('');
}

document.getElementById('btn-add-schedule')?.addEventListener('click', () => {
  document.getElementById('sch-status').textContent = '';
  document.getElementById('schedule-form').reset();
  document.getElementById('sch-id').value = '';
  document.getElementById('sch-title').textContent = 'Add Recurring Routine';
  document.getElementById('sch-submit').textContent = 'Create Routine';
  document.getElementById('sc-model-tier').value = 'auto';
  document.getElementById('sc-thinking').value = 'auto';
  document.getElementById('sch-skip-open').checked = true;
  document.getElementById('schedule-dialog').showModal();
});

document.getElementById('schedule-form')?.addEventListener('submit', async (e) => {
  e.preventDefault();
  const schId = document.getElementById('sch-id').value.trim();
  const payload = {
    name: document.getElementById('sch-name').value.trim(),
    cadence: document.getElementById('sch-cadence').value.trim(),
    role: document.getElementById('sch-role').value.trim() || 'general',
    tier: document.getElementById('sch-tier').value,
    model_tier: document.getElementById('sc-model-tier').value || 'auto',
    thinking_level: document.getElementById('sc-thinking').value || 'auto',
    title_template: document.getElementById('sch-title-tmpl').value.trim(),
    body_template: document.getElementById('sch-body-tmpl').value,
    skip_if_open: document.getElementById('sch-skip-open').checked,
  };
  try {
    if (schId) {
      await api('PATCH', `/api/schedules/${encodeURIComponent(schId)}`, payload);
      showToast('Updated recurring routine');
    } else {
      await api('POST', '/api/schedules', payload);
      showToast('Created recurring routine');
    }
    document.getElementById('schedule-dialog').close();
    await refreshAll();
  } catch (err) {
    document.getElementById('sch-status').textContent = err.message;
  }
});

document.getElementById('schedules-tbody')?.addEventListener('click', async (e) => {
  try {
    const editBtn = e.target.closest('[data-edit-schedule]');
    if (editBtn) {
      const s = currentSchedules.find((x) => x.id === editBtn.dataset.editSchedule);
      if (s) {
        document.getElementById('sch-status').textContent = '';
        document.getElementById('sch-id').value = s.id;
        document.getElementById('sch-title').textContent = `Edit Routine: ${s.name}`;
        document.getElementById('sch-submit').textContent = 'Save Routine';
        document.getElementById('sch-name').value = s.name || '';
        document.getElementById('sch-cadence').value = s.cadence || '';
        document.getElementById('sch-role').value = s.role || 'general';
        document.getElementById('sch-tier').value = s.tier || 'notify';
        document.getElementById('sc-model-tier').value = s.model_tier || 'auto';
        document.getElementById('sc-thinking').value = s.thinking_level || 'auto';
        document.getElementById('sch-title-tmpl').value = s.title_template || '';
        document.getElementById('sch-body-tmpl').value = s.body_template || '';
        document.getElementById('sch-skip-open').checked = Boolean(s.skip_if_open);
        document.getElementById('schedule-dialog').showModal();
      }
      return;
    }
    const runBtn = e.target.closest('[data-run-schedule]');
    if (runBtn) {
      const res = await api('POST', `/api/schedules/${encodeURIComponent(runBtn.dataset.runSchedule)}/run`, {});
      showToast(`Spawned ${res.task?.id || 'card'}`);
      await refreshAll();
      return;
    }
    const togBtn = e.target.closest('[data-toggle-schedule]');
    if (togBtn) {
      const enabled = togBtn.dataset.enabled !== '1';
      await api('PATCH', `/api/schedules/${encodeURIComponent(togBtn.dataset.toggleSchedule)}`, { enabled });
      showToast(enabled ? 'Routine resumed' : 'Routine paused');
      await refreshAll();
      return;
    }
    const delBtn = e.target.closest('[data-delete-schedule]');
    if (delBtn) {
      await api('DELETE', `/api/schedules/${encodeURIComponent(delBtn.dataset.deleteSchedule)}`);
      showToast('Routine deleted');
      await refreshAll();
    }
  } catch (err) {
    showToast(err.message);
  }
});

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
const swarmsUI = initSwarms({ api, esc, showToast, fmtAbsTime, refreshAll, openTaskDetail, getIsAdmin: () => isAdmin });
const initiativesUI = initInitiatives({ api, esc, showToast, refreshAll, openTaskDetail, getIsAdmin: () => isAdmin });
const playbooksUI = initPlaybooks({
  api, esc, showToast, refreshAll, openTaskDetail, getIsAdmin: () => isAdmin, getIsAdvisor: () => isAdvisor,
});
populateAgentSelect();
syncAllLanePickers();
updateSetupSnippets();
{
  const m = location.hash.match(/^#invite=(abi_[A-Za-z0-9_-]+)$/);
  if (m) {
    inviteCode = m[1];
    // Take the code out of the address bar so it is not bookmarked or shared by accident.
    history.replaceState(null, '', location.pathname + location.search);
    openInviteClaim();
  }
}
function parseTaskHash(hash) {
  const m = String(hash || '').match(/^#task[=/]([A-Za-z0-9_-]+)$/);
  return m ? m[1] : '';
}

document.getElementById('task-detail-dialog')?.addEventListener('close', () => {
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
