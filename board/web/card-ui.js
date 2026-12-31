// Zero-build ES module for human-readable task cards, Owner/Engineer view modes,
// smart active-only lane & harness dropdowns, and clickable dependency chips.

import { esc, fmtCompactAge } from '/ui-utils.js';

const VIEW_MODE_KEY = 'agent_board_view_mode';

export function getViewMode() {
  try {
    return localStorage.getItem(VIEW_MODE_KEY) === 'engineer' ? 'engineer' : 'owner';
  } catch (_) {
    return 'owner';
  }
}

export function setViewMode(mode) {
  const next = mode === 'engineer' ? 'engineer' : 'owner';
  try { localStorage.setItem(VIEW_MODE_KEY, next); } catch (_) {}
  applyViewMode(next);
  return next;
}

export function applyViewMode(mode = getViewMode()) {
  const clean = mode === 'engineer' ? 'engineer' : 'owner';
  if (document.body) document.body.dataset.viewMode = clean;
  const btn = document.getElementById('btn-view-mode');
  if (btn) {
    btn.textContent = clean === 'engineer' ? 'Engineer View' : 'Owner View';
    btn.setAttribute('aria-pressed', String(clean === 'engineer'));
    btn.title = clean === 'engineer'
      ? 'Showing full engineering controls — click to switch to calm Owner View'
      : 'Showing calm business-owner cards — click to switch to Engineer View';
  }
  return clean;
}

export function laneDisplayName(slug, lanes = []) {
  const key = String(slug || '').trim().toLowerCase();
  if (!key) return 'General';
  const match = (lanes || []).find((l) => String(l.name || '').trim().toLowerCase() === key);
  if (match && match.display_name) return String(match.display_name);
  return key.split(/[-_]+/).filter(Boolean).map((p) => p.charAt(0).toUpperCase() + p.slice(1)).join(' ');
}

export function formatStatus(status) {
  return ({
    ready: 'Ready',
    running: 'In Progress',
    review: 'Needs Review',
    blocked: 'Waiting',
    done: 'Done',
    archived: 'Archived',
  })[String(status || '').toLowerCase()] || String(status || 'Open');
}

export function formatBlockKind(kind) {
  return ({
    needs_input: 'Question',
    auth_blocked: 'Auth Mismatch',
    capability: 'Capability',
    dependency: 'Dependency',
    transient: 'Transient',
    stale: 'Stalled',
    error: 'Error',
  })[String(kind || '').toLowerCase()] || 'Paused';
}

export function formatTier(tier, mode = getViewMode()) {
  const key = String(tier || 'notify').toLowerCase();
  if (mode === 'engineer') {
    const map = {
      gate: { label: 'gate · start lock', tone: 'pair', showOnCard: true },
      review: { label: 'review · result sign-off', tone: 'pair', showOnCard: true },
      pair: { label: 'pair · 2-agent', tone: 'pair', showOnCard: true },
      silent: { label: 'silent', tone: '', showOnCard: true },
      notify: { label: 'notify', tone: '', showOnCard: true },
    };
    return map[key] || { label: key, tone: '', showOnCard: true };
  }
  const map = {
    gate: { label: 'Ask Before Starting', tone: 'pair', showOnCard: true },
    review: { label: 'Review Result', tone: 'pair', showOnCard: true },
    pair: { label: 'Double-Check', tone: 'pair', showOnCard: true },
    silent: { label: 'Quiet', tone: '', showOnCard: false },
    notify: { label: 'Auto', tone: '', showOnCard: false },
  };
  return map[key] || { label: key, tone: '', showOnCard: false };
}

export function formatPriority(priority, mode = getViewMode()) {
  const n = Number(priority ?? 2);
  if (mode === 'engineer') {
    return { label: `p${n}`, tone: n >= 5 ? 'danger' : (n >= 4 ? 'warn' : ''), showOnCard: true };
  }
  if (n >= 5) return { label: 'Urgent', tone: 'danger', showOnCard: true };
  if (n >= 4) return { label: 'High', tone: 'warn', showOnCard: true };
  if (n >= 2) return { label: 'Normal', tone: '', showOnCard: false };
  return { label: 'Low', tone: '', showOnCard: false };
}

export function stripSetupDirective(body) {
  return String(body || '')
    .replace(/\n*>?\s*Setup action:\s*`setup:[^`]+`\s*/gi, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

export function extractCardPreview(task) {
  if (!task) return '';
  if ((task.status === 'review' || task.status === 'done') && (task.latest_handoff_conclusion || task.result_summary)) {
    return String(task.latest_handoff_conclusion || task.result_summary).trim();
  }
  if (task.status === 'blocked' && (task.block_reason || task.block_kind)) {
    const lbl = formatBlockKind(task.block_kind);
    return task.block_reason ? `${lbl}: ${task.block_reason}` : lbl;
  }
  const cleaned = stripSetupDirective(task.body || '');
  if (!cleaned) return '';
  const lines = cleaned.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  for (const line of lines) {
    if (line.startsWith('#') || line.startsWith('```') || line === '---') continue;
    const plain = line
      .replace(/^[-*+]\s+/, '')
      .replace(/^\d+\.\s+/, '')
      .replace(/^>\s*/, '')
      .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
      .replace(/[*_`~]+/g, '')
      .trim();
    if (!plain) continue;
    return plain.length > 130 ? `${plain.slice(0, 127).trimEnd()}…` : plain;
  }
  return '';
}

export function formatCardTiming(task, mode = getViewMode()) {
  const status = String(task.status || 'ready');
  const age = fmtCompactAge(task.age_sec);
  const inSt = fmtCompactAge(task.in_status_sec);
  if (mode === 'engineer') {
    if (status === 'ready') {
      const idleStr = Number(task.idle_sec || 0) >= 86400 ? `${task.days_idle ?? 0}d` : fmtCompactAge(task.idle_sec);
      return `opened ${age} ago · idle ${idleStr}`;
    }
    if (status === 'review') return `in review ${inSt}`;
    if (status === 'blocked') return `blocked ${inSt}`;
    if (status === 'running') return `running ${inSt}`;
    if (status === 'done') return `done ${inSt} ago`;
    if (status === 'archived') return `archived ${inSt} ago`;
    return `opened ${age} ago`;
  }
  if (status === 'running') return `In progress · ${inSt}`;
  if (status === 'review') return `Waiting review · ${inSt}`;
  if (status === 'blocked') return `Waiting · ${inSt}`;
  if (status === 'done') return `Done ${inSt} ago`;
  if (status === 'archived') return `Archived ${inSt} ago`;
  return `${age} ago`;
}

export function partitionLanes(lanes = [], tasks = [], workers = [], includeSlug = '') {
  const used = new Set();
  for (const t of tasks || []) {
    const r = String(t.role || '').trim().toLowerCase();
    if (r) used.add(r);
  }
  for (const w of workers || []) {
    for (const arr of [w.roles, w.fallbacks]) {
      for (const r of arr || []) {
        const s = String(r || '').trim().toLowerCase();
        if (s && s !== '*') used.add(s);
      }
    }
  }
  const inc = String(includeSlug || '').trim().toLowerCase();
  if (inc) used.add(inc);

  const bySlug = new Map();
  for (const ln of lanes || []) {
    const slug = String(ln.name || '').trim().toLowerCase();
    if (slug && !bySlug.has(slug)) bySlug.set(slug, ln);
    if (Number(ln.online_workers || 0) > 0 || Number(ln.ready_cards || 0) > 0) used.add(slug);
  }
  for (const slug of used) {
    if (!bySlug.has(slug)) {
      bySlug.set(slug, { name: slug, display_name: laneDisplayName(slug, lanes) });
    }
  }

  const all = [...bySlug.values()];
  const active = all.filter((l) => used.has(String(l.name || '').trim().toLowerCase()));
  const unused = all.filter((l) => !used.has(String(l.name || '').trim().toLowerCase()));
  if (!active.length) return { active: all, unused: [] };
  return { active, unused };
}

export function buildLaneSelectHtml(lanes, tasks, workers, selectedSlug = '', opts = {}) {
  const {
    includeAllOption = false,
    allLabel = 'All departments',
    allowCustom = false,
    showUnused = !includeAllOption,
  } = opts;
  const sel = String(selectedSlug || '').trim().toLowerCase();
  const { active, unused } = partitionLanes(lanes, tasks, workers, sel);
  const opt = (ln) => {
    const slug = String(ln.name || '').trim();
    const label = laneDisplayName(slug, lanes);
    return `<option value="${esc(slug)}"${slug.toLowerCase() === sel ? ' selected' : ''}>${esc(label)}</option>`;
  };
  const parts = [];
  if (includeAllOption) {
    parts.push(`<option value=""${!sel ? ' selected' : ''}>${esc(allLabel)}</option>`);
  }
  if (showUnused && unused.length) {
    parts.push(`<optgroup label="Active">${active.map(opt).join('')}</optgroup>`);
    parts.push(`<optgroup label="Unused">${unused.map(opt).join('')}</optgroup>`);
  } else {
    parts.push(active.map(opt).join(''));
  }
  if (allowCustom) {
    parts.push('<option value="__custom__">+ New department / lane…</option>');
  }
  return parts.join('');
}

export function buildSmartHarnessSelectHtml(catalog = [], workers = [], tasks = [], selectedId = '', mode = getViewMode()) {
  const inUse = new Set();
  for (const w of workers || []) {
    const h = String(w.harness || '').trim().toLowerCase();
    if (h) inUse.add(h);
  }
  for (const t of tasks || []) {
    const h = String(t.assigned_harness || '').trim().toLowerCase();
    if (h) inUse.add(h);
  }
  const sel = String(selectedId || '').trim().toLowerCase();
  if (sel) inUse.add(sel);

  const connected = [];
  const other = [];
  for (const h of catalog || []) {
    const hid = String(h.id || '').trim().toLowerCase();
    if (Number(h.online || 0) > 0 || inUse.has(hid)) connected.push(h);
    else other.push(h);
  }
  const renderOpt = (h) => {
    const label = mode === 'owner' ? h.name : `${h.id} — ${h.name}`;
    const avail = Number(h.online || 0) > 0 ? ` · ${h.online} online` : '';
    return `<option value="${esc(h.id)}"${String(h.id).toLowerCase() === sel ? ' selected' : ''}>${esc(label)}${esc(avail)}</option>`;
  };
  const parts = [`<option value=""${!sel ? ' selected' : ''}>Any available helper</option>`];
  if (connected.length) {
    parts.push(`<optgroup label="Connected / In use on this board">${connected.map(renderOpt).join('')}</optgroup>`);
  }
  if (other.length) {
    parts.push(`<optgroup label="Other available templates (not connected)">${other.map(renderOpt).join('')}</optgroup>`);
  }
  return parts.join('');
}

export function renderDependencyChips(task, allTasks = []) {
  const allDeps = Array.isArray(task?.depends_on) ? task.depends_on : [];
  const unmet = Array.isArray(task?.unmet_dependencies) ? task.unmet_dependencies : [];
  const blocks = Array.isArray(task?.blocks) ? task.blocks : [];
  if (!allDeps.length && !blocks.length) return '';

  const byId = new Map((allTasks || []).map((t) => [t.id, t]));
  const titleFor = (id, fallbackObj = null) => {
    const found = byId.get(id) || fallbackObj;
    if (found && found.title) {
      const s = String(found.title);
      return s.length > 52 ? `${s.slice(0, 49).trimEnd()}…` : s;
    }
    return id;
  };

  const parts = [];
  if (allDeps.length) {
    const chips = allDeps.map((depId) => {
      const u = unmet.find((x) => x.id === depId);
      const isUnmet = Boolean(u);
      const lbl = titleFor(depId, u);
      const stateTxt = isUnmet ? 'open' : 'done';
      return `<button type="button" class="dep-link-chip" data-tone="${isUnmet ? 'warn' : 'ok'}" data-open-task="${esc(depId)}" title="${esc(depId)} (${stateTxt})">${esc(lbl)} · ${stateTxt}</button>`;
    }).join('');
    parts.push(`<div class="dep-group"><strong>Waiting on:</strong>${chips}</div>`);
  }
  if (blocks.length) {
    const chips = blocks.map((bid) => {
      const lbl = titleFor(bid);
      return `<button type="button" class="dep-link-chip" data-open-task="${esc(bid)}" title="${esc(bid)}">${esc(lbl)}</button>`;
    }).join('');
    parts.push(`<div class="dep-group"><strong>Unlocks:</strong>${chips}</div>`);
  }
  return `<div class="dep-wrap">${parts.join('')}</div>`;
}

function _shellQuote(val) {
  return `'${String(val ?? '').replaceAll("'", "'\\''")}'`;
}

export function renderAntigravityInspectHelper(task) {
  if (!task || (!task.repo && !task.branch_name)) return '';
  const hubCmd = task.repo ? `cd ${_shellQuote(task.repo)} && agy --hub` : 'agy --hub';
  const agentViewCmd = 'agy agentview --needs-you';
  const tunnelCmd = 'ssh -L 4400:localhost:4400 <your-host>';
  const branchHtml = task.branch_name
    ? `<span class="agy-inspect-branch">Branch: <code>${esc(task.branch_name)}</code></span>`
    : '';
  return `<div class="agy-inspect-bar">
    <div class="agy-inspect-meta"><strong>Inspect in Antigravity:</strong>${branchHtml}</div>
    <div class="agy-inspect-actions">
      <button type="button" class="btn btn-sm" data-copy-agy-cmd="${esc(hubCmd)}" data-copy-agy-label="Copied agy --hub command">Copy agy --hub</button>
      <button type="button" class="btn btn-sm" data-copy-agy-cmd="${esc(agentViewCmd)}" data-copy-agy-label="Copied agy agentview command">Copy agy agentview</button>
      <button type="button" class="btn btn-sm" data-copy-agy-cmd="${esc(tunnelCmd)}" data-copy-agy-label="Copied SSH tunnel command">Copy SSH tunnel</button>
    </div>
  </div>`;
}

export function bindAntigravityInspectHelper(container, showToast) {
  if (!container) return;
  container.querySelectorAll('[data-copy-agy-cmd]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const cmd = btn.dataset.copyAgyCmd || '';
      const msg = btn.dataset.copyAgyLabel || 'Command copied';
      try {
        await navigator.clipboard.writeText(cmd);
        showToast?.(msg);
      } catch (_) {
        showToast?.(cmd);
      }
    });
  });
}
