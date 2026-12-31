// Zero-build ES module for Workers / Fleet, Pending Enrollment, Join Codes, Lanes, Harnesses, Schedules, and Setup Snippets UI.

import {
  esc, fmtDur, fmtCompactAge, fmtAbsTime, tierToneOf, renderWorkerMetaPills, buildHarnessOptgroups,
} from '/ui-utils.js';
import { laneDisplayName, formatTier, getViewMode } from '/card-ui.js';

const TOKEN_SYSTEM_HARNESSES = new Set(['', 'web-ui', 'cli', 'generic']);
const TYPE_LABELS = { cli: 'Background', gui: 'Desktop', cloud: 'Phone & Web' };

const workerStatusBadge = (w) => {
  if (w.online) {
    const deg = String(w.degraded_reason || w.defer_reason || '').toLowerCase();
    if (deg === 'disk_low') return { label: 'Degraded (Disk Low)', tone: 'danger' };
    if (w.auth_state === 'needs_signin') return { label: 'Needs Sign-In', tone: 'warn' };
    if (Number(w.quarantined_count || 0) > 0 || deg === 'auth_mismatch') return { label: `Auth Mismatch (${w.quarantined_count || 1})`, tone: 'danger' };
    if (deg === 'low_mem') return { label: 'Degraded (Low RAM)', tone: 'warn' };
    return { label: `Live (${w.status || 'idle'})`, tone: 'ok' };
  }
  if (w.paused) return { label: 'Paused', tone: 'warn' };
  if (Number(w.uptime_sec || 0) === 0 && String(w.last_action || '').startsWith('Enrolled')) return { label: 'Awaiting check-in', tone: 'warn' };
  if (w.last_seen_age_sec != null && Number(w.last_seen_age_sec) < 7200) return { label: `Scheduled (${fmtCompactAge(w.last_seen_age_sec)})`, tone: '' };
  return { label: 'Offline', tone: 'danger' };
};

const mcpStatusBadge = (tok) => {
  if (tok.last_used_age_sec == null) return { label: 'Idle (MCP)', tone: '' };
  const age = Number(tok.last_used_age_sec);
  if (age < 3600) return { label: `Active (MCP · ${fmtCompactAge(age)})`, tone: 'ok' };
  if (age < 86400) return { label: `Recent (MCP · ${fmtCompactAge(age)})`, tone: 'pair' };
  return { label: `Idle (MCP · ${fmtCompactAge(age)})`, tone: '' };
};

export function initWorkersUI(deps) {
  const {
    api, showToast, refreshAll, getIsAdmin, getPublicUrl, getHarnessCatalog,
    getServerVersion = () => '',
    getCurrentLanes, setCurrentLanes, getCurrentWorkers, setCurrentWorkers,
    getCurrentHarnesses, setCurrentHarnesses, getCurrentTokens,
    syncLanesDatalist, syncAllLanePickers, renderLanePicker, getLanePickerValues,
    populateAssignmentSelects, onHarnessesRendered, openEditTokenDialog, revokeTokenByPrefix, renderSwarmTierBadge,
  } = deps;
  const $ = (id) => document.getElementById(id);
  const setVals = (map) => Object.entries(map).forEach(([id, v]) => { const el = $(id); if (el) el.value = v; });
  const submitModal = (formId, statusId, dlgId, fn) => $(formId)?.addEventListener('submit', async (e) => {
    e.preventDefault();
    try { await fn(); if (dlgId) { $(dlgId).close(); await refreshAll(); } } catch (err) { $(statusId).textContent = err.message; }
  });
  const onAction = (tbodyId, fn) => $(tbodyId)?.addEventListener('click', async (e) => {
    try { await fn(e); } catch (err) { showToast(err.message); }
  });

  let currentPendingWorkers = [];
  let currentSchedules = [];
  let workerTypeFilter = 'all';
  let showAllHarnesses = false;
  let setupDomainTouched = false;

  function updateSetupSnippets() {
    const domainEl = $('dns-domain');
    const liveBase = (getPublicUrl() || window.location.origin).replace(/\/+$/, '');
    if (domainEl && !setupDomainTouched) {
      try {
        const parsed = new URL(liveBase);
        if (parsed.protocol === 'https:' && parsed.hostname) domainEl.value = parsed.hostname;
      } catch (_) {}
    }
    const domain = (domainEl ? domainEl.value : 'board.example.com').trim() || 'board.example.com';
    const port = window.location.port || '8731';
    const isHttps = liveBase.startsWith('https://');
    const httpsPill = $('setup-https-pill');
    if (httpsPill) {
      httpsPill.textContent = isHttps ? 'HTTPS Ready (Phone & Web OK)' : 'Private HTTP (LAN / Tailnet)';
      httpsPill.dataset.tone = isHttps ? 'ok' : 'pair';
    }
    const statusNote = $('setup-status-note');
    if (statusNote) {
      statusNote.textContent = isHttps
        ? 'Your board has HTTPS enabled — phone and cloud assistants (Claude Duet, ChatGPT Web, Dot, Grok Bot) can connect right away using the /mcp URL below.'
        : 'Right now this board is private on your local/Tailscale network. That is already enough for your browser and background workers. Only complete Step 1 below if you want hosted phone/web assistants (Claude Duet, ChatGPT Web, Dot, Grok Bot) to connect.';
    }
    if ($('setup-url-pill')) $('setup-url-pill').textContent = `URL: ${liveBase}`;
    if ($('setup-mcp-pill')) $('setup-mcp-pill').textContent = `MCP: ${liveBase}/mcp`;

    $('cmd-cf-tunnel').textContent =
`# In the agent-board folder on this machine (sudo for a desk install).
# Logs in, creates the tunnel, routes DNS, installs the service,
# sets the board's public URL, then checks it from outside:
bash scripts/tunnel.sh setup --hostname ${domain} --port ${port}

# Check it again any time, as Claude reaches it:
agent-board public-check https://${domain}`;

    $('cmd-ts-serve').textContent =
`# Private to your Tailscale tailnet:
tailscale serve --bg http://127.0.0.1:${port}

# Or expose HTTPS publicly with Funnel (protected by abt_* bearer tokens):
tailscale funnel --bg http://127.0.0.1:${port}

# Then check the Funnel address from outside:
agent-board public-check https://<machine>.<tailnet>.ts.net`;

    $('cmd-mcp-snippet').textContent =
`Streamable HTTP MCP URL:  https://${domain}/mcp
OAuth 2.1 Discovery:      https://${domain}/.well-known/oauth-protected-resource

# Static Bearer Header (for CLI / IDE MCP clients):
Authorization: Bearer abt_<your-scoped-token>`;
  }

  function populateWorkerHarnessSelects() {
    const catalog = getHarnessCatalog();
    const html = buildHarnessOptgroups(catalog);
    for (const [id, prefix] of [['ae-harness', ''], ['jc-harness', '<option value="">Auto (let worker report)</option>']]) {
      const sel = $(id);
      if (!sel) continue;
      const prev = sel.value;
      sel.innerHTML = prefix + html;
      if (catalog.some((a) => a.id === prev)) sel.value = prev;
    }
  }

  function renderPendingWorkers(pending) {
    currentPendingWorkers = Array.isArray(pending) ? pending : [];
    const card = $('pending-workers-card'), badge = $('pending-tab-badge'), countEl = $('pending-workers-count'), tbody = $('pending-workers-tbody');
    const count = getIsAdmin() ? currentPendingWorkers.length : 0;
    if (badge) { badge.textContent = String(count); badge.hidden = count === 0; }
    if (countEl) countEl.textContent = String(count);
    if (!card || !tbody) return;
    card.hidden = count === 0;
    if (!count) { tbody.innerHTML = ''; return; }
    tbody.innerHTML = currentPendingWorkers.map((p) => {
      const rolesTxt = (p.requested_roles || ['general']).join(', ');
      const fbTxt = (p.requested_fallbacks || []).length ? ` -> ${p.requested_fallbacks.join(', ')}` : '';
      return `<tr><th scope="row"><strong>${esc(p.worker_id)}</strong><br><span class="mono" style="font-size:0.72rem;color:var(--muted)">${esc(p.hostname)}${p.client_ip ? ` · ${esc(p.client_ip)}` : ''}</span>${renderWorkerMetaPills(p.meta, getServerVersion())}</th><td data-label="Verify Code"><span class="pill mono" data-tone="warn">${esc(p.code || '—')}</span></td><td data-label="Harness" class="mono">${esc(p.harness || 'custom')}</td><td data-label="Requested Lanes" class="mono">${esc(rolesTxt + fbTxt)}</td><td data-label="RAM Free" class="mono">${p.mem_avail_mb != null ? `${esc(p.mem_avail_mb)} MiB` : '—'}</td><td data-label="Expires" class="mono">${fmtDur(p.expires_in_sec)}</td><td class="cell-actions"><div style="display:flex;gap:0.35rem;flex-wrap:wrap"><button type="button" class="btn btn-sm btn-primary" data-approve-quick="${esc(p.request_id)}">Approve</button><button type="button" class="btn btn-sm" data-approve-custom="${esc(p.request_id)}">Assign Lanes…</button><button type="button" class="btn btn-sm btn-danger" data-deny-pending="${esc(p.request_id)}">Deny</button></div></td></tr>`;
    }).join('');
  }

  function renderWorkers(workers) {
    const list = Array.isArray(workers) ? workers : [];
    setCurrentWorkers(list);
    const catalog = getHarnessCatalog();
    const isAdmin = getIsAdmin();
    const workerIdsLower = new Set(list.map((w) => String(w.id || '').trim().toLowerCase()));
    const unified = list.map((w) => ({
      kind: 'worker', id: w.id, subtitle: w.hostname || 'unknown', agent_type: w.agent_type || 'cli',
      harness: w.harness || 'custom', roles: w.roles || [], fallbacks: w.fallbacks || [], statusBadge: workerStatusBadge(w),
      seenText: w.online ? `up ${fmtDur(w.uptime_sec)} · seen ${fmtDur(w.last_seen_age_sec)} ago` : `seen ${fmtDur(w.last_seen_age_sec)} ago`,
      activityHtml: `${w.current_task_id ? `<span class="pill" data-tone="ok">${esc(w.current_task_id)}</span> ` : ''}<span style="font-size:0.78rem">${esc(w.last_action || '—')}</span>`,
      memText: w.mem_avail_mb != null ? `${esc(w.mem_avail_mb)} MiB` : '—', metaPills: renderWorkerMetaPills(w.meta, getServerVersion(), w.capabilities), raw: w,
    }));

    for (const tok of getCurrentTokens()) {
      if (tok.admin || tok.human || tok.advisor) continue;
      const hLower = String(tok.harness || '').trim().toLowerCase();
      if (TOKEN_SYSTEM_HARNESSES.has(hLower)) continue;
      const lbl = String(tok.label || tok.prefix || '').trim();
      if (!lbl || workerIdsLower.has(lbl.toLowerCase())) continue;
      const hDef = catalog.find((h) => h.id.toLowerCase() === hLower);
      unified.push({
        kind: 'mcp', id: lbl, subtitle: `token ${tok.prefix}…`,
        agent_type: hDef ? hDef.type : (hLower.includes('duet') || hLower.includes('cloud') ? 'cloud' : 'cli'),
        harness: hDef ? hDef.id : (tok.harness || 'custom'), roles: tok.roles || [], fallbacks: [], statusBadge: mcpStatusBadge(tok),
        seenText: tok.last_used_age_sec != null ? `MCP call ${fmtDur(tok.last_used_age_sec)} ago` : 'Never connected',
        activityHtml: '<span style="font-size:0.78rem;color:var(--muted)">Direct MCP / API agent</span>',
        memText: '—', metaPills: '', raw: tok,
      });
    }

    const summaryEl = $('fleet-summary');
    if (summaryEl) {
      const liveN = unified.filter((x) => x.kind === 'worker' && x.raw.online).length;
      const mcpN = unified.filter((x) => x.kind === 'mcp' && x.raw.last_used_age_sec != null && Number(x.raw.last_used_age_sec) < 86400).length;
      const waitN = unified.filter((x) => x.statusBadge.label === 'Awaiting check-in').length;
      const diskLowN = unified.filter((x) => x.kind === 'worker' && x.raw.online && (x.raw.degraded_reason === 'disk_low' || x.raw.defer_reason === 'disk_low')).length;
      const authMisN = unified.filter((x) => x.kind === 'worker' && Number(x.raw.quarantined_count || 0) > 0).length;
      const offN = unified.filter((x) => x.statusBadge.label === 'Offline').length;
      summaryEl.innerHTML = `<span class="pill" data-tone="${liveN ? 'ok' : ''}">Live workers: ${liveN}</span>
        <span class="pill" data-tone="${mcpN ? 'pair' : ''}">Active MCP agents: ${mcpN}</span>
        ${diskLowN ? `<span class="pill" data-tone="danger">Disk low: ${diskLowN}</span>` : ''}
        ${authMisN ? `<span class="pill" data-tone="danger">Auth mismatch: ${authMisN}</span>` : ''}
        ${waitN ? `<span class="pill" data-tone="warn">Awaiting check-in: ${waitN}</span>` : ''}
        ${offN ? `<span class="pill" data-tone="danger">Offline: ${offN}</span>` : ''}`;
    }

    const filtered = workerTypeFilter === 'all' ? unified : unified.filter((u) => (u.agent_type || 'cli') === workerTypeFilter);
    const tbody = $('workers-tbody');
    if (!filtered.length) {
      tbody.innerHTML = unified.length
        ? `<tr class="empty-row"><td colspan="7" style="color:var(--muted);text-align:center;padding:1rem">No helpers match this filter.</td></tr>`
        : `<tr class="empty-row"><td colspan="7"><div class="empty-cta"><p class="desc" style="margin:0">No AI helpers connected yet. Start from the accounts you already pay for, or connect a single tool.</p><div style="display:flex;gap:0.5rem;flex-wrap:wrap;justify-content:center"><button type="button" class="btn btn-sm btn-primary" id="btn-workers-empty-wizard">Launch Setup Wizard</button><button type="button" class="btn btn-sm" id="btn-workers-empty-add">+ Connect AI Helper</button></div></div></td></tr>`;
      return;
    }
    const lanes = getCurrentLanes();
    const mode = getViewMode();
    tbody.innerHTML = filtered.map((u) => {
      const rolesTxt = (u.roles || []).map((r) => (r === '*' ? 'All departments' : laneDisplayName(r, lanes))).join(', ');
      const fbTxt = (u.fallbacks || []).length ? ` → ${u.fallbacks.map((r) => laneDisplayName(r, lanes)).join(', ')}` : '';
      let controls = '—';
      if (isAdmin && u.kind === 'worker') {
        const w = u.raw;
        controls = `<div style="display:flex;gap:0.35rem;flex-wrap:wrap"><button type="button" class="btn btn-sm" data-edit-worker="${esc(w.id)}">Lanes</button><button type="button" class="btn btn-sm btn-primary" data-join-worker="${esc(w.id)}">Join Code</button><button type="button" class="btn btn-sm" data-toggle-worker="${esc(w.id)}" data-paused="${w.paused ? '1' : '0'}">${w.paused ? 'Resume' : 'Pause'}</button><button type="button" class="btn btn-sm btn-danger" data-delete-worker="${esc(w.id)}">Remove</button></div>`;
      } else if (isAdmin && u.kind === 'mcp') {
        const t = u.raw;
        controls = `<div style="display:flex;gap:0.35rem;flex-wrap:wrap"><button type="button" class="btn btn-sm" data-edit-token="${esc(t.prefix)}">Permissions</button><button type="button" class="btn btn-sm btn-danger" data-revoke-prefix="${esc(t.prefix)}">Revoke</button></div>`;
      }
      const subHtml = mode === 'engineer' ? `<br><span class="mono" style="font-size:0.72rem;color:var(--muted)">${esc(u.subtitle)}</span>${u.metaPills}` : '';
      return `<tr><th scope="row"><strong>${esc(u.id)}</strong>${subHtml}</th><td data-label="Status"><span class="pill" data-tone="${esc(u.statusBadge.tone)}"><span class="dot"></span>${esc(u.statusBadge.label)}</span></td><td data-label="Type"><span class="pill">${esc(TYPE_LABELS[u.agent_type] || u.agent_type)}</span> <span class="mono" style="font-size:0.76rem">${esc(u.harness)}</span></td><td data-label="Departments">${esc(rolesTxt + fbTxt)}</td><td data-label="Activity"><span style="font-size:0.74rem;color:var(--muted)">${esc(u.seenText)}</span><br>${u.activityHtml}</td><td data-label="RAM" class="mono eng-col">${u.memText}</td><td class="cell-actions">${controls}</td></tr>`;
    }).join('');
  }

  function renderLanes(lanes) {
    const list = lanes || [];
    setCurrentLanes(list);
    syncLanesDatalist();
    syncAllLanePickers();
    const tbody = $('lanes-tbody');
    if (!tbody) return;
    if (!list.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="7" style="color:var(--muted);text-align:center;padding:0.75rem">No lanes configured yet.</td></tr>`;
      return;
    }
    const isAdmin = getIsAdmin();
    const mode = getViewMode();
    tbody.innerHTML = list.map((ln) => {
      const safeColor = /^#[0-9a-fA-F]{3,8}$/.test(ln.color || '') ? ln.color : '';
      const swatch = safeColor ? `<span class="lane-swatch" style="background:${safeColor}"></span>` : '';
      const display = ln.display_name || laneDisplayName(ln.name, list);
      const tierFmt = formatTier(ln.default_tier, mode);
      const aliasesHtml = (ln.aliases || []).length ? ln.aliases.map((a) => `<span class="pill">${esc(a)}</span>`).join(' ') : '<span style="color:var(--muted)">—</span>';
      const actions = isAdmin ? `<div style="display:flex;gap:0.3rem;flex-wrap:wrap"><button type="button" class="btn btn-sm" data-edit-lane="${esc(ln.name)}">Edit</button><button type="button" class="btn btn-sm btn-danger" data-delete-lane="${esc(ln.name)}">Delete</button></div>` : '—';
      const cov = Array.isArray(ln.covering_workers) ? ln.covering_workers : [];
      const covPills = cov.slice(0, 3).map((c) => `<span class="pill" data-tone="${c.wildcard ? '' : 'ok'}" title="${c.wildcard ? 'Matches all departments (*)' : 'Dedicated helper'}">${esc(c.id)}${c.wildcard ? ' (*)' : ''}</span>`).join(' ');
      const extraCov = cov.length > 3 ? ` <span class="pill">+${cov.length - 3}</span>` : '';
      const coverage = ln.uncovered
        ? `<span class="pill" data-tone="warn" title="Ready tasks here, but no online helper covers this department">${esc(ln.ready_cards)} ready · needs helper</span>`
        : `<span>${esc(ln.ready_cards ?? 0)} ready</span>${cov.length ? `<div class="telemetry-pills">${covPills}${extraCov}</div>` : ` <span style="color:var(--muted)">(${esc(ln.online_workers ?? 0)} online)</span>`}`;
      const slugSub = display.toLowerCase() !== String(ln.name).toLowerCase() ? `<br><span class="mono eng-col" style="font-size:0.72rem;color:var(--muted)">${esc(ln.name)}</span>` : '';
      return `<tr>
        <th scope="row">${swatch}<strong>${esc(display)}</strong>${slugSub}</th>
        <td data-label="Coverage">${coverage}</td>
        <td data-label="Aliases" class="eng-col">${aliasesHtml}</td>
        <td data-label="Default Approval"><span class="pill" data-tone="${esc(tierFmt.tone)}">${esc(tierFmt.label)}</span></td>
        <td data-label="Min RAM" class="mono eng-col">${esc(ln.min_mem_mb ?? 512)} MiB</td>
        <td data-label="Description" style="font-size:0.78rem;color:var(--muted)">${esc(ln.description || '—')}</td>
        <td class="cell-actions">${actions}</td>
      </tr>`;
    }).join('');
  }

  function renderHarnesses(harnesses) {
    setCurrentHarnesses(harnesses || []);
    populateWorkerHarnessSelects();
    onHarnessesRendered();
    populateAssignmentSelects();
    const tbody = $('harnesses-tbody');
    if (!tbody) return;
    const catalog = getHarnessCatalog();
    const activeList = catalog.filter((h) => Number(h.online || 0) > 0 || Number(h.waiting || 0) > 0 || !h.builtin);
    const toggleBtn = $('btn-toggle-all-harnesses');
    if (toggleBtn) {
      toggleBtn.hidden = !(activeList.length > 0 && activeList.length < catalog.length);
      toggleBtn.setAttribute('aria-pressed', String(showAllHarnesses));
      toggleBtn.textContent = showAllHarnesses ? `Show active only (${activeList.length})` : `Show all ${catalog.length} templates`;
    }
    const list = (!showAllHarnesses && activeList.length > 0) ? activeList : catalog;
    const tplDetails = $('worker-templates-details');
    if (tplDetails && !tplDetails.dataset.userToggled) {
      tplDetails.open = getViewMode() === 'engineer';
    }
    const isAdmin = getIsAdmin();
    tbody.innerHTML = list.map((h) => {
      const actions = isAdmin ? `<div style="display:flex;gap:0.3rem;flex-wrap:wrap"><button type="button" class="btn btn-sm" data-edit-harness="${esc(h.id)}">Edit</button>${h.builtin ? '' : `<button type="button" class="btn btn-sm btn-danger" data-delete-harness="${esc(h.id)}">Delete</button>`}</div>` : '—';
      return `<tr>
        <th scope="row" class="mono"><strong>${esc(h.id)}</strong>${h.builtin ? ' <span class="pill" style="font-size:0.64rem">built-in</span>' : ''}</th>
        <td data-label="Name">${esc(h.name)}</td>
        <td data-label="Online / Waiting">${h.waiting && !h.online ? `<span class="pill" data-tone="warn" title="Cards are waiting for this helper type but none is online">0 online · ${esc(h.waiting)} waiting</span>` : `<span class="mono">${esc(h.online || 0)} online${h.waiting ? ` · ${esc(h.waiting)} waiting` : ''}</span>`}</td>
        <td data-label="Type"><span class="pill">${esc(TYPE_LABELS[h.type] || h.type)}</span></td>
        <td data-label="Adapter / Cmd" class="mono eng-col">${esc(h.adapter || 'custom')}${h.default_cmd ? `<br><span style="font-size:0.72rem;color:var(--muted)">${esc(h.default_cmd)}</span>` : ''}</td>
        <td data-label="Description" style="font-size:0.78rem;color:var(--muted)">${esc(h.desc || '—')}</td>
        <td class="cell-actions">${actions}</td>
      </tr>`;
    }).join('');
  }

  function renderSchedules(schedules) {
    currentSchedules = Array.isArray(schedules) ? schedules : [];
    const tbody = $('schedules-tbody');
    if (!tbody) return;
    if (!currentSchedules.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="6" style="color:var(--muted);text-align:center;padding:0.75rem">No recurring routines yet. Click "+ Add Routine" to automate daily/weekly work.</td></tr>`;
      return;
    }
    const isAdmin = getIsAdmin();
    const lanes = getCurrentLanes();
    const mode = getViewMode();
    tbody.innerHTML = currentSchedules.map((s) => {
      const tierFmt = formatTier(s.tier, mode);
      const tierBadge = mode === 'engineer' ? renderSwarmTierBadge(s) : '';
      const actions = isAdmin ? `<div style="display:flex;gap:0.35rem;flex-wrap:wrap">
        <button type="button" class="btn btn-sm btn-primary" data-run-schedule="${esc(s.id)}">Run Now</button>
        <button type="button" class="btn btn-sm" data-edit-schedule="${esc(s.id)}">Edit</button>
        <button type="button" class="btn btn-sm" data-toggle-schedule="${esc(s.id)}" data-enabled="${s.enabled ? '1' : '0'}">${s.enabled ? 'Pause' : 'Resume'}</button>
        <button type="button" class="btn btn-sm btn-danger" data-delete-schedule="${esc(s.id)}">Delete</button>
      </div>` : '—';
      return `<tr>
        <th scope="row"><strong>${esc(s.name)}</strong><br><span style="font-size:0.72rem;color:var(--muted)">${esc(s.title_template)}</span></th>
        <td data-label="Schedule" class="mono">${esc(s.cadence)}</td>
        <td data-label="Department &amp; Approval"><span class="pill">${esc(laneDisplayName(s.role, lanes))}</span> <span class="pill" data-tone="${esc(tierFmt.tone)}">${esc(tierFmt.label)}</span>${tierBadge ? ` ${tierBadge}` : ''}</td>
        <td data-label="Next Run">${esc(fmtAbsTime(s.next_run_at))}</td>
        <td data-label="Status"><span class="pill" data-tone="${s.enabled ? 'ok' : 'warn'}">${s.enabled ? 'active' : 'paused'}</span></td>
        <td class="cell-actions">${actions}</td>
      </tr>`;
    }).join('');
  }

  function openJoinCodeDialog(worker = null) {
    $('jc-result').hidden = true;
    $('jc-status').textContent = '';
    $('jc-require-approval').checked = false;
    const replaceRow = $('jc-replace-row'), replaceChk = $('jc-replace-tokens'), harnessSel = $('jc-harness');
    if (replaceChk) replaceChk.checked = false;
    if (worker) {
      setVals({ 'jc-worker-id': worker.id, 'jc-label': worker.id });
      $('jc-title').textContent = `Join Code: ${worker.id}`;
      const matched = harnessSel && Array.from(harnessSel.options).find((o) => o.value.toLowerCase() === String(worker.harness || '').trim().toLowerCase());
      if (harnessSel) harnessSel.value = matched ? matched.value : '';
      renderLanePicker('jc-roles', worker.roles && worker.roles.length ? worker.roles : ['general']);
      renderLanePicker('jc-fallbacks', worker.fallbacks || []);
      if (replaceRow) replaceRow.hidden = false;
    } else {
      setVals({ 'jc-worker-id': '', 'jc-label': '', 'jc-harness': '' });
      $('jc-title').textContent = 'One-Time Worker Join Code';
      renderLanePicker('jc-roles', ['general']);
      renderLanePicker('jc-fallbacks', []);
      if (replaceRow) replaceRow.hidden = true;
    }
    $('join-code-dialog').showModal();
  }

  function openLaneDialog(ln = null) {
    $('ln-title').textContent = ln ? `Edit Lane: ${ln.name}` : 'Add Lane / Role';
    $('ln-name').disabled = Boolean(ln);
    $('ln-status').textContent = '';
    setVals({
      'ln-mode': ln ? 'edit' : 'create', 'ln-name': ln ? ln.name : '', 'ln-display': ln ? (ln.display_name || '') : '',
      'ln-aliases': ln ? (ln.aliases || []).join(', ') : '', 'ln-color': ln ? (ln.color || '') : '',
      'ln-tier': ln ? (ln.default_tier || 'notify') : 'notify', 'ln-min-mem': ln ? String(ln.min_mem_mb ?? 512) : '512',
      'ln-stale-warn': (ln && ln.stale_warn_hours != null) ? String(ln.stale_warn_hours) : '',
      'ln-desc': ln ? (ln.description || '') : '', 'ln-prompt': ln ? (ln.default_prompt || '') : '',
    });
    $('lane-dialog').showModal();
  }

  function openHarnessDialog(h = null) {
    $('hn-title').textContent = h ? `Edit Harness: ${h.id}` : 'Add Harness / Adapter';
    $('hn-id').disabled = Boolean(h);
    $('hn-status').textContent = '';
    setVals({
      'hn-mode': h ? 'edit' : 'create', 'hn-id': h ? h.id : '', 'hn-name': h ? (h.name || '') : '',
      'hn-type': h ? (h.type || 'cli') : 'cli', 'hn-adapter': h ? (h.adapter || 'custom') : 'custom',
      'hn-cmd': h ? (h.default_cmd || '') : '', 'hn-desc': h ? (h.desc || '') : '',
    });
    $('harness-dialog').showModal();
  }

  function openScheduleDialog(s = null) {
    $('sch-status').textContent = '';
    if (!s) $('schedule-form').reset();
    $('sch-title').textContent = s ? `Edit Routine: ${s.name}` : 'Add Recurring Routine';
    $('sch-submit').textContent = s ? 'Save Routine' : 'Create Routine';
    $('sch-skip-open').checked = s ? Boolean(s.skip_if_open) : true;
    setVals({
      'sch-id': s ? s.id : '', 'sch-name': s ? (s.name || '') : '', 'sch-cadence': s ? (s.cadence || '') : '',
      'sch-role': s ? (s.role || 'general') : 'general', 'sch-tier': s ? (s.tier || 'notify') : 'notify',
      'sc-model-tier': s ? (s.model_tier || 'auto') : 'auto', 'sc-thinking': s ? (s.thinking_level || 'auto') : 'auto',
      'sch-title-tmpl': s ? (s.title_template || '') : '', 'sch-body-tmpl': s ? (s.body_template || '') : '',
    });
    $('schedule-dialog').showModal();
  }

  $('dns-domain').addEventListener('input', () => { setupDomainTouched = true; updateSetupSnippets(); });
  $('btn-copy-setup-url')?.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText((getPublicUrl() || window.location.origin).replace(/\/+$/, '')); showToast('Copied board URL'); } catch (_) { showToast('Copy failed'); }
  });
  $('btn-copy-setup-mcp')?.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(`${(getPublicUrl() || window.location.origin).replace(/\/+$/, '')}/mcp`); showToast('Copied /mcp URL'); } catch (_) { showToast('Copy failed'); }
  });
  $('btn-toggle-all-harnesses')?.addEventListener('click', () => {
    showAllHarnesses = !showAllHarnesses;
    renderHarnesses(getCurrentHarnesses());
  });
  $('worker-type-filter').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-wtype]');
    if (!btn) return;
    workerTypeFilter = btn.dataset.wtype;
    document.querySelectorAll('#worker-type-filter button').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
    renderWorkers(getCurrentWorkers());
  });

  onAction('pending-workers-tbody', async (e) => {
    const quickBtn = e.target.closest('[data-approve-quick]');
    if (quickBtn) {
      const res = await api('POST', `/api/workers/pending/${encodeURIComponent(quickBtn.dataset.approveQuick)}/approve`, {});
      showToast(`Approved ${res.worker_id || 'worker'} — token delivered automatically on next poll`);
      await refreshAll();
      return;
    }
    const customBtn = e.target.closest('[data-approve-custom]');
    if (customBtn) {
      const p = currentPendingWorkers.find((x) => x.request_id === customBtn.dataset.approveCustom);
      if (!p) return;
      $('ae-req-id').value = p.request_id;
      $('ae-title').textContent = `Approve Worker: ${p.worker_id}`;
      $('ae-summary').textContent = `Host: ${p.hostname}${p.client_ip ? ` (${p.client_ip})` : ''} · Verify code: ${p.code}`;
      renderLanePicker('ae-roles', p.requested_roles || ['general']);
      renderLanePicker('ae-fallbacks', p.requested_fallbacks || []);
      const aeHarnessEl = $('ae-harness'), reqH = (p.harness || 'custom').trim();
      const matchedOpt = Array.from(aeHarnessEl.options).find((o) => o.value.toLowerCase() === reqH.toLowerCase());
      if (matchedOpt) aeHarnessEl.value = matchedOpt.value;
      else {
        const opt = document.createElement('option');
        opt.value = reqH; opt.textContent = `${reqH} (unregistered)`;
        aeHarnessEl.appendChild(opt); aeHarnessEl.value = reqH;
      }
      $('ae-label').value = p.worker_id || '';
      $('ae-status').textContent = '';
      $('approve-enroll-dialog').showModal();
      return;
    }
    const denyBtn = e.target.closest('[data-deny-pending]');
    if (denyBtn) {
      const rid = denyBtn.dataset.denyPending;
      const res = await api('POST', `/api/workers/pending/${encodeURIComponent(rid)}/deny`, {});
      showToast(`Denied enrollment for ${res.worker_id || rid}`);
      await refreshAll();
    }
  });

  submitModal('approve-enroll-form', 'ae-status', 'approve-enroll-dialog', async () => {
    const roles = getLanePickerValues('ae-roles');
    if (!roles.length) throw new Error('Select at least one primary lane.');
    const res = await api('POST', `/api/workers/pending/${encodeURIComponent($('ae-req-id').value)}/approve`, {
      roles, fallbacks: getLanePickerValues('ae-fallbacks'), harness: $('ae-harness').value.trim(), label: $('ae-label').value.trim(),
    });
    showToast(`Approved ${res.worker_id || 'worker'} (${(res.roles || roles).join(', ')})`);
  });

  $('btn-worker-join-code').addEventListener('click', () => openJoinCodeDialog(null));
  submitModal('join-code-form', 'jc-status', null, async () => {
    const wid = ($('jc-worker-id')?.value || '').trim(), label = $('jc-label').value.trim(), roles = getLanePickerValues('jc-roles');
    if (!roles.length) throw new Error('Select at least one primary lane.');
    const endpoint = wid ? `/api/workers/${encodeURIComponent(wid)}/join-code` : '/api/workers/join-codes';
    const res = await api('POST', endpoint, {
      label, harness: $('jc-harness').value.trim(), roles, fallbacks: getLanePickerValues('jc-fallbacks'),
      require_approval: $('jc-require-approval').checked, replace_tokens: Boolean(wid && $('jc-replace-tokens')?.checked),
    });
    const base = res.board_url || getPublicUrl() || window.location.origin;
    const targetId = wid || label;
    $('jc-code-out').textContent = res.code;
    $('jc-cmd-out').textContent = res.command || `agent-worker --enroll --url ${JSON.stringify(base)} --join-code ${JSON.stringify(res.code)}${targetId ? ` --worker-id ${JSON.stringify(targetId)}` : ''}`;
    $('jc-result').hidden = false;
    $('jc-status').textContent = `Single-use code active for ${Math.round((res.expires_in_sec || 900) / 60)} min.`;
    showToast(wid ? `Generated join code for ${wid}` : 'Generated one-time worker join code');
  });

  onAction('workers-tbody', async (e) => {
    const joinBtn = e.target.closest('[data-join-worker]');
    if (joinBtn) { const w = getCurrentWorkers().find((x) => x.id === joinBtn.dataset.joinWorker); if (w) openJoinCodeDialog(w); return; }
    const editTokBtn = e.target.closest('[data-edit-token]');
    if (editTokBtn) { openEditTokenDialog(editTokBtn.dataset.editToken); return; }
    const revokeTokBtn = e.target.closest('[data-revoke-prefix]');
    if (revokeTokBtn) { await revokeTokenByPrefix(revokeTokBtn.dataset.revokePrefix); return; }
    const toggleBtn = e.target.closest('[data-toggle-worker]');
    if (toggleBtn) {
      const wid = toggleBtn.dataset.toggleWorker, paused = toggleBtn.dataset.paused !== '1';
      await api('POST', `/api/workers/${encodeURIComponent(wid)}/config`, { paused });
      showToast(paused ? `Paused ${wid}` : `Resumed ${wid}`);
      await refreshAll();
      return;
    }
    const editBtn = e.target.closest('[data-edit-worker]');
    if (editBtn) {
      const w = getCurrentWorkers().find((x) => x.id === editBtn.dataset.editWorker);
      if (!w) return;
      $('ew-id').value = w.id; $('ew-title').textContent = `Edit Routing: ${w.id}`;
      renderLanePicker('ew-roles', w.roles || []); renderLanePicker('ew-fallbacks', w.fallbacks || []);
      $('ew-status').textContent = ''; $('edit-worker-dialog').showModal();
      return;
    }
    const delBtn = e.target.closest('[data-delete-worker]');
    if (delBtn) {
      const wid = delBtn.dataset.deleteWorker;
      await api('DELETE', `/api/workers/${encodeURIComponent(wid)}`);
      showToast(`Removed worker ${wid}`);
      await refreshAll();
    }
  });

  submitModal('edit-worker-form', 'ew-status', 'edit-worker-dialog', async () => {
    const wid = $('ew-id').value, roles = getLanePickerValues('ew-roles');
    if (!roles.length) throw new Error('Select at least one primary lane.');
    const syncTokenRoles = $('ew-sync-token') ? $('ew-sync-token').checked : true;
    const res = await api('POST', `/api/workers/${encodeURIComponent(wid)}/config`, { roles, fallbacks: getLanePickerValues('ew-fallbacks'), sync_token_roles: syncTokenRoles });
    const syncedN = (res.synced_tokens || []).length;
    showToast(syncedN ? `Updated routing for ${wid} & synced ${syncedN} token(s)` : `Updated routing for ${wid}`);
  });

  $('btn-add-lane').addEventListener('click', () => openLaneDialog(null));
  onAction('lanes-tbody', async (e) => {
    const editBtn = e.target.closest('[data-edit-lane]');
    if (editBtn) { const ln = getCurrentLanes().find((x) => x.name === editBtn.dataset.editLane); if (ln) openLaneDialog(ln); return; }
    const delBtn = e.target.closest('[data-delete-lane]');
    if (delBtn) { const name = delBtn.dataset.deleteLane; await api('DELETE', `/api/lanes/${encodeURIComponent(name)}`); showToast(`Deleted lane ${name}`); await refreshAll(); }
  });
  submitModal('lane-form', 'ln-status', 'lane-dialog', async () => {
    const mode = $('ln-mode').value, name = $('ln-name').value.trim(), staleWarnRaw = $('ln-stale-warn').value.trim();
    const payload = {
      name, display_name: $('ln-display').value.trim(), aliases: $('ln-aliases').value.split(',').map((s) => s.trim()).filter(Boolean),
      color: $('ln-color').value.trim(), default_tier: $('ln-tier').value, min_mem_mb: Number($('ln-min-mem').value || 512),
      stale_warn_hours: staleWarnRaw ? Number(staleWarnRaw) : null, description: $('ln-desc').value.trim(), default_prompt: $('ln-prompt').value,
    };
    await api(mode === 'edit' ? 'PATCH' : 'POST', mode === 'edit' ? `/api/lanes/${encodeURIComponent(name)}` : '/api/lanes', payload);
    showToast(`${mode === 'edit' ? 'Updated' : 'Created'} lane ${name}`);
  });

  $('btn-add-harness').addEventListener('click', () => openHarnessDialog(null));
  onAction('harnesses-tbody', async (e) => {
    const editBtn = e.target.closest('[data-edit-harness]');
    if (editBtn) { const h = getHarnessCatalog().find((x) => x.id === editBtn.dataset.editHarness); if (h) openHarnessDialog(h); return; }
    const delBtn = e.target.closest('[data-delete-harness]');
    if (delBtn) { const hid = delBtn.dataset.deleteHarness; await api('DELETE', `/api/harnesses/${encodeURIComponent(hid)}`); showToast(`Deleted harness ${hid}`); await refreshAll(); }
  });
  submitModal('harness-form', 'hn-status', 'harness-dialog', async () => {
    const mode = $('hn-mode').value, id = $('hn-id').value.trim();
    const payload = { id, name: $('hn-name').value.trim(), agent_type: $('hn-type').value, adapter: $('hn-adapter').value.trim() || 'custom', default_cmd: $('hn-cmd').value.trim(), description: $('hn-desc').value.trim() };
    await api(mode === 'edit' ? 'PATCH' : 'POST', mode === 'edit' ? `/api/harnesses/${encodeURIComponent(id)}` : '/api/harnesses', payload);
    showToast(`${mode === 'edit' ? 'Updated' : 'Created'} harness ${id}`);
  });

  $('btn-add-schedule')?.addEventListener('click', () => openScheduleDialog(null));
  submitModal('schedule-form', 'sch-status', 'schedule-dialog', async () => {
    const schId = $('sch-id').value.trim();
    const payload = {
      name: $('sch-name').value.trim(), cadence: $('sch-cadence').value.trim(), role: $('sch-role').value.trim() || 'general',
      tier: $('sch-tier').value, model_tier: $('sc-model-tier').value || 'auto', thinking_level: $('sc-thinking').value || 'auto',
      title_template: $('sch-title-tmpl').value.trim(), body_template: $('sch-body-tmpl').value, skip_if_open: $('sch-skip-open').checked,
    };
    await api(schId ? 'PATCH' : 'POST', schId ? `/api/schedules/${encodeURIComponent(schId)}` : '/api/schedules', payload);
    showToast(schId ? 'Updated recurring routine' : 'Created recurring routine');
  });
  onAction('schedules-tbody', async (e) => {
    const editBtn = e.target.closest('[data-edit-schedule]');
    if (editBtn) { const s = currentSchedules.find((x) => x.id === editBtn.dataset.editSchedule); if (s) openScheduleDialog(s); return; }
    const runBtn = e.target.closest('[data-run-schedule]');
    if (runBtn) { const res = await api('POST', `/api/schedules/${encodeURIComponent(runBtn.dataset.runSchedule)}/run`, {}); showToast(`Spawned ${res.task?.id || 'card'}`); await refreshAll(); return; }
    const togBtn = e.target.closest('[data-toggle-schedule]');
    if (togBtn) { const enabled = togBtn.dataset.enabled !== '1'; await api('PATCH', `/api/schedules/${encodeURIComponent(togBtn.dataset.toggleSchedule)}`, { enabled }); showToast(enabled ? 'Routine resumed' : 'Routine paused'); await refreshAll(); return; }
    const delBtn = e.target.closest('[data-delete-schedule]');
    if (delBtn) { await api('DELETE', `/api/schedules/${encodeURIComponent(delBtn.dataset.deleteSchedule)}`); showToast('Routine deleted'); await refreshAll(); }
  });

  return { updateSetupSnippets, renderPendingWorkers, renderWorkers, renderLanes, renderHarnesses, renderSchedules, populateWorkerHarnessSelects };
}
