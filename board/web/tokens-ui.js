// Zero-build ES module for Scoped Tokens, Approver Invites, and Add Worker Snippets UI.

import { esc, fmtDur, downloadBlobText, buildHarnessOptgroups, buildConnectionSnippets } from '/ui-utils.js';

export function initTokensUI({
  api, showToast, refreshAll, getIsAdmin, getIsHuman, getMyLabel = () => '', getViewMode = () => 'owner',
  getPublicUrl, getHarnessCatalog, getCurrentWorkers, getCurrentTokens, setCurrentTokens,
  renderWorkers, renderLanePicker, getLanePickerValues,
}) {
  const $ = (id) => document.getElementById(id);
  let lastMintedWorkerCtx = null, awTypeFilter = 'all', awActiveIdx = 0, inviteCode = '';
  const SURFACE_GROUPS = [['cloud', 'Phone & Web Assistants'], ['cli', 'Background Workers'], ['gui', 'Desktop Editors / IDEs']];
  const SURFACE_BADGES = { cloud: 'Phone & Web', cli: 'Background', gui: 'Desktop' };

  function setAwStep(step) {
    const isStep2 = step === 2 && Boolean(lastMintedWorkerCtx);
    const s1 = $('aw-step-1'), s2 = $('aw-result'), t1 = $('aw-tab-1'), t2 = $('aw-tab-2'), sub = $('aw-submit');
    if (s1) s1.hidden = isStep2;
    if (s2) s2.hidden = !isStep2;
    if (t1) { t1.setAttribute('aria-selected', String(!isStep2)); t1.classList.toggle('is-done', isStep2); }
    if (t2) { t2.disabled = !lastMintedWorkerCtx; t2.setAttribute('aria-selected', String(isStep2)); }
    if (sub) sub.hidden = isStep2;
  }

  function updateAgentDesc() {
    const id = $('aw-harness')?.value || '';
    const catalog = getHarnessCatalog();
    const item = catalog.find((a) => a.id === id) || catalog[0];
    if ($('aw-agent-desc')) $('aw-agent-desc').textContent = item ? item.desc : '';
    const inp = $('aw-harness-search');
    if (inp && item && document.activeElement !== inp) inp.value = item.name;
    const avmcRow = $('aw-avmc-row');
    if (avmcRow) {
      const isAgyCli = ['agy', 'agy-headless'].includes(id);
      avmcRow.hidden = !isAgyCli;
      if (!isAgyCli && $('aw-with-avmc')) $('aw-with-avmc').checked = false;
    }
  }

  function getFilteredAwCatalog(query = '') {
    const catalog = getHarnessCatalog();
    const base = awTypeFilter === 'all' ? catalog : catalog.filter((a) => a.type === awTypeFilter);
    const q = String(query || '').trim().toLowerCase();
    return q ? base.filter((a) => `${a.name} ${a.id} ${a.desc || ''}`.toLowerCase().includes(q)) : base;
  }

  function renderAwComboMenu(query = '') {
    const menu = $('aw-harness-menu');
    const inp = $('aw-harness-search');
    if (!menu || !inp) return;
    const matches = getFilteredAwCatalog(query);
    if (!matches.length) {
      menu.innerHTML = '<div class="desc" style="padding:0.5rem 0.6rem">No matching AI tools found. Try "Claude", "Muse", "ChatGPT", or "Antigravity".</div>';
      return;
    }
    if (awActiveIdx >= matches.length) awActiveIdx = 0;
    let flatIdx = 0;
    const curId = $('aw-harness')?.value || '';
    const html = [];
    for (const [typeKey, groupLabel] of SURFACE_GROUPS) {
      const grp = matches.filter((a) => (a.type || 'cli') === typeKey);
      if (!grp.length) continue;
      html.push(`<div class="ac-group-label">${esc(groupLabel)}</div>`);
      for (const item of grp) {
        const idx = flatIdx++;
        const active = idx === awActiveIdx || (!query && item.id === curId);
        html.push(`<button type="button" class="ac-item${active ? ' is-active' : ''}" role="option" data-ac-pick="${esc(item.id)}">
          <span class="ac-item-main"><span class="ac-item-name">${esc(item.name)}</span><span class="ac-item-sub">${esc(item.id)}</span></span>
          <span class="pill">${esc(SURFACE_BADGES[item.type] || item.type || 'Worker')}</span>
        </button>`);
      }
    }
    menu.innerHTML = html.join('');
  }

  function openAwComboMenu(query = '') {
    const menu = $('aw-harness-menu'), inp = $('aw-harness-search');
    if (!menu || !inp) return;
    awActiveIdx = 0;
    renderAwComboMenu(query);
    menu.hidden = false;
    inp.setAttribute('aria-expanded', 'true');
  }

  function closeAwComboMenu(restoreLabel = true) {
    const menu = $('aw-harness-menu'), inp = $('aw-harness-search');
    if (menu) menu.hidden = true;
    if (inp) inp.setAttribute('aria-expanded', 'false');
    if (restoreLabel) updateAgentDesc();
  }

  function selectAwHarness(id) {
    const sel = $('aw-harness');
    const catalog = getHarnessCatalog();
    const item = catalog.find((a) => a.id === id) || catalog[0];
    if (!sel || !item) return;
    sel.value = item.id;
    if ($('aw-harness-search')) $('aw-harness-search').value = item.name;
    closeAwComboMenu(false);
    updateAgentDesc();
  }

  function populateAwAgentSelect() {
    const catalog = getHarnessCatalog();
    const sel = $('aw-harness');
    if (!sel) return;
    const prev = sel.value;
    const awList = awTypeFilter === 'all' ? catalog : catalog.filter((a) => a.type === awTypeFilter);
    sel.innerHTML = buildHarnessOptgroups(awList);
    if (awList.some((a) => a.id === prev)) sel.value = prev;
    updateAgentDesc();
  }

  function renderTokens(tokens) {
    const tbody = $('tokens-tbody');
    const isAdmin = getIsAdmin();
    const sorted = [...(tokens || [])].sort((a, b) => {
      const aUsed = a.last_used_age_sec != null;
      const bUsed = b.last_used_age_sec != null;
      if (aUsed !== bUsed) return aUsed ? -1 : 1;
      if (aUsed && bUsed && a.last_used_age_sec !== b.last_used_age_sec) {
        return a.last_used_age_sec - b.last_used_age_sec;
      }
      return (b.created_at || 0) - (a.created_at || 0);
    });
    setCurrentTokens(sorted);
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
      const rolesRaw = t.roles || [];
      const rolesDisp = rolesRaw.includes('*')
        ? (getViewMode() === 'owner' ? 'All departments' : '*')
        : rolesRaw.join(', ');
      const appScope = t.human && Array.isArray(t.approver_roles) && t.approver_roles.length
        ? ` <span class="pill" title="Restricted to approving these lanes">approves: ${esc(t.approver_roles.join(', '))}</span>`
        : '';
      const leadBadge = t.orchestrator
        ? ` <span class="pill" data-tone="pair" title="Can delegate subtasks across fleet & author playbooks">${esc(t.lead_persona === 'chief_engineer' ? 'Chief Engineer' : (t.lead_persona === 'chief_of_staff' ? 'Chief of Staff' : 'Lead'))}</span>`
        : '';
      return `<tr>
      <th scope="row" class="mono eng-col">${esc(t.prefix)}…</th>
      <td data-label="Name">${esc(t.label || '—')}</td>
      <td data-label="Type" class="mono">${esc(t.harness)}</td>
      <td data-label="Departments" class="mono">${esc(rolesDisp)}</td>
      <td data-label="Access">${t.advisor ? '<span class="pill" data-tone="pair">advisor</span>' : `${t.human ? '<span class="pill" data-tone="ok">human</span> ' : ''}${t.admin ? '<span class="pill" data-tone="pair">admin</span>' : (t.human || t.orchestrator ? '' : 'helper')}${leadBadge}${appScope}`}</td>
      <td data-label="Last Used" class="mono">${lastUsedHtml}</td>
      <td class="cell-actions">${actions}</td>
    </tr>`;
    }).join('') || `<tr class="empty-row"><td colspan="7" style="color:var(--muted)">No tokens issued yet.</td></tr>`;
    renderWorkers(getCurrentWorkers());
  }

  function renderInvites(invites) {
    const tbody = $('invites-tbody'), now = Math.floor(Date.now() / 1000);
    tbody.innerHTML = (invites || []).map((i) => {
      const tone = { pending: 'pair', used: 'ok', expired: '', revoked: '' }[i.state] || '';
      const detail = i.state === 'pending' ? `in ${fmtDur(Math.max(0, i.expires_at - now))}` : (i.state === 'used' ? `<span class="mono">${esc(i.used_by || '')}…</span>` : '—');
      const action = i.state === 'pending' ? `<button type="button" class="btn btn-sm btn-danger" data-revoke-invite="${esc(i.id)}">Cancel</button>` : '—';
      return `<tr><th scope="row">${esc(i.label || '—')}</th><td data-label="State"><span class="pill" data-tone="${tone}">${esc(i.state)}</span></td><td data-label="Created By">${esc(i.created_by || '—')}</td><td data-label="Expires / Used">${detail}</td><td class="cell-actions">${action}</td></tr>`;
    }).join('') || `<tr class="empty-row"><td colspan="5" style="color:var(--muted)">No approver links yet.</td></tr>`;
  }

  function openInviteClaim(code = '') {
    if (code) inviteCode = code;
    $('ic-result').hidden = true;
    $('ic-label-field').hidden = false;
    $('ic-submit').hidden = false;
    $('ic-signin').hidden = true;
    $('ic-status').textContent = '';
    $('invite-claim-dialog').showModal();
  }

  function syncEtApproverWrap(show) { const wrap = $('et-approver-roles-wrap'); if (wrap) wrap.hidden = !show; }

  function openEditTokenDialog(prefix) {
    const tok = getCurrentTokens().find((x) => x.prefix === prefix);
    if (!tok) return;
    const isHuman = getIsHuman();
    $('et-prefix').value = tok.prefix;
    $('et-title').textContent = `Edit Token: ${tok.prefix}…`;
    $('et-label').value = tok.label || '';
    renderLanePicker('et-roles', tok.roles || []);
    renderLanePicker('et-approver-roles', tok.approver_roles || []);
    $('et-admin').checked = Boolean(tok.admin);
    $('et-human').checked = Boolean(tok.human);
    $('et-human').disabled = !isHuman;
    $('et-human-row').title = isHuman ? '' : 'Only a human approver can change this';
    if ($('et-orchestrator')) { $('et-orchestrator').checked = Boolean(tok.orchestrator); $('et-orchestrator').disabled = !isHuman || Boolean(tok.bound_worker_id); }
    if ($('et-lead-persona')) $('et-lead-persona').value = tok.lead_persona || '';
    syncEtApproverWrap(isHuman && Boolean(tok.human));
    $('et-status').textContent = '';
    $('edit-token-dialog').showModal();
  }

  async function revokeTokenByPrefix(prefix) {
    try { await api('DELETE', `/api/tokens/${encodeURIComponent(prefix)}`); showToast('Token revoked'); await refreshAll(); }
    catch (err) { showToast(err.message); }
  }

  function humanDialogFields() {
    if (!$('human-token-form').reportValidity()) return null;
    const picked = getLanePickerValues('ht-roles'), rolesList = picked.length ? picked : ['*'];
    const advApp = getLanePickerValues('inv-approver-roles');
    const effApp = advApp.length ? advApp : (rolesList.includes('*') ? [] : rolesList);
    return { label: $('ht-label').value.trim(), roles: rolesList.join(', '), admin: $('ht-admin').checked, ...(effApp.length ? { approver_roles: effApp } : {}) };
  }

  function renderMintedSnippets() {
    if (!lastMintedWorkerCtx) return;
    const { agent, token, label, roles } = lastMintedWorkerCtx;
    const withAvmc = Boolean($('aw-with-avmc')?.checked);
    const snips = buildConnectionSnippets(agent, getPublicUrl(), token, label, roles, withAvmc);
    $('aw-token-out').textContent = token;
    $('aw-primary-label').textContent = snips.primaryLabel;
    $('aw-primary-out').textContent = snips.primaryOut;
    $('aw-alt-cli').textContent = snips.cliSnippet;
    $('aw-alt-stdio').textContent = snips.stdioSnippet;
    $('aw-alt-http').textContent = snips.httpSnippet;
  }

  $('btn-add-advisor').addEventListener('click', () => {
    $('at-result').hidden = true;
    $('at-status').textContent = '';
    $('advisor-token-dialog').showModal();
  });

  $('advisor-token-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const label = $('at-label').value.trim();
    try {
      const res = await api('POST', '/api/tokens', { label, advisor: true, harness: 'web-ui' });
      $('at-token-out').textContent = res.token;
      $('at-result').hidden = false;
      $('at-result').scrollIntoView?.({ behavior: 'smooth', block: 'nearest' });
      $('at-status').textContent = 'Advisor token minted.';
      await refreshAll();
    } catch (err) {
      $('at-status').textContent = err.message;
    }
  });

  function openAddWorkerDialog({ harness = '', roles = ['general'], label = '', admin = false, scope = '' } = {}) {
    lastMintedWorkerCtx = null;
    awTypeFilter = 'all';
    document.querySelectorAll('#aw-type-filter button').forEach((b) => {
      b.setAttribute('aria-pressed', String(b.dataset.awtype === 'all'));
    });
    $('aw-result').hidden = true;
    $('aw-other-methods').open = false;
    $('aw-status').textContent = '';
    setAwStep(1);
    closeAwComboMenu(false);
    if ($('aw-label')) $('aw-label').value = label || '';
    if ($('aw-admin')) $('aw-admin').value = scope || (admin ? '1' : '0');
    const initRoles = (scope === 'lead' || scope === 'chief_engineer') && (!roles || !roles.length) ? ['*'] : roles;
    renderLanePicker('aw-roles', Array.isArray(initRoles) && initRoles.length ? initRoles : ['general']);
    populateAwAgentSelect();
    if (harness && $('aw-harness')) {
      selectAwHarness(harness);
    } else {
      updateAgentDesc();
    }
    $('add-worker-dialog').showModal();
  }

  function renderHumanTeamRoster() {
    const box = $('ht-team-roster');
    if (!box) return;
    const humans = (getCurrentTokens() || []).filter((t) => t.human);
    const alreadyMe = Boolean(getIsHuman && getIsHuman());
    const meLbl = (getMyLabel && getMyLabel()) || 'this device';
    const titleEl = $('ht-title');
    if (titleEl) titleEl.textContent = (alreadyMe || humans.length) ? 'Add Another Device or Teammate Approver' : 'Set Up Your Owner Approver Access';
    const pills = humans.map((h) => {
      const scopeTxt = Array.isArray(h.approver_roles) && h.approver_roles.length
        ? h.approver_roles.join(', ')
        : ((h.roles || []).includes('*') ? 'All departments' : (h.roles || []).join(', '));
      return `<span class="pill" data-tone="ok">👤 ${esc(h.label || h.prefix)} · ${esc(scopeTxt)}</span>`;
    }).join(' ');
    if (alreadyMe) {
      box.dataset.tone = 'ok';
      box.innerHTML = `<strong>✓ You are already signed in as an Approver (${esc(meLbl)})</strong>
        <span>You do <strong>not</strong> need another key for this browser. Use this form only to sign in on a <strong>second personal device</strong> (laptop/tablet) or invite a <strong>human teammate</strong>.</span>
        ${pills ? `<div style="display:flex;flex-wrap:wrap;gap:0.3rem;margin-top:0.2rem">${pills}</div>` : ''}`;
    } else if (humans.length) {
      box.dataset.tone = 'neutral';
      box.innerHTML = `<strong>People already set up to approve on this board:</strong>
        <div style="display:flex;flex-wrap:wrap;gap:0.3rem;margin-top:0.15rem">${pills}</div>
        <span>Create a link below for yourself on another device or for a human teammate (never give human tokens to an AI).</span>`;
    } else {
      box.dataset.tone = 'review';
      box.innerHTML = `<strong>No human approvers set up yet</strong>
        <span>Create your Owner Approver link or token below so AI helpers can never approve their own gated work.</span>`;
    }
  }

  function openInviteDialog({ label = '', roles = '*', admin = true } = {}) {
    $('ht-result').hidden = true;
    $('ht-link-result').hidden = true;
    $('ht-status').textContent = '';
    const humans = (getCurrentTokens() || []).filter((t) => t.human);
    const defLabel = label && !(label === 'owner' && humans.length > 0) ? label : '';
    if ($('ht-label')) $('ht-label').value = defLabel;
    if ($('ht-admin')) $('ht-admin').checked = Boolean(admin);
    const roleList = Array.isArray(roles) ? roles : String(roles || '*').split(',').map((s) => s.trim()).filter(Boolean);
    renderLanePicker('ht-roles', roleList.length ? roleList : ['*']);
    renderLanePicker('inv-approver-roles', []);
    renderHumanTeamRoster();
    $('human-token-dialog').showModal();
  }

  $('btn-add-human').addEventListener('click', () => openInviteDialog());

  $('human-token-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const f = humanDialogFields();
    if (!f) return;
    try {
      const res = await api('POST', '/api/invites', { ...f, hours: Number($('ht-hours').value) });
      $('ht-result').hidden = true;
      $('ht-link-out').textContent = res.url;
      $('ht-link-result').hidden = false;
      $('ht-share').hidden = !navigator.share;
      $('ht-status').textContent = '1-tap sign-in link ready at the top of this dialog.';
      $('ht-link-result').scrollIntoView?.({ behavior: 'smooth', block: 'nearest' });
      await refreshAll();
      renderHumanTeamRoster();
    } catch (err) {
      $('ht-status').textContent = err.message;
    }
  });

  $('ht-share').addEventListener('click', async () => {
    const url = $('ht-link-out').textContent;
    try {
      await navigator.share({ title: 'Agent Board approver link', text: 'Your one-time link to approve work on our board', url });
    } catch (_) { /* the person closed the share sheet */ }
  });

  $('ht-show-token').addEventListener('click', async () => {
    const f = humanDialogFields();
    if (!f) return;
    try {
      const res = await api('POST', '/api/tokens', { ...f, human: true, harness: 'web-ui' });
      $('ht-link-result').hidden = true;
      $('ht-token-out').textContent = res.token;
      $('ht-result').hidden = false;
      $('ht-status').textContent = 'Raw approver token ready at the top of this dialog.';
      $('ht-result').scrollIntoView?.({ behavior: 'smooth', block: 'nearest' });
      await refreshAll();
      renderHumanTeamRoster();
    } catch (err) {
      $('ht-status').textContent = err.message;
    }
  });

  $('invites-tbody').addEventListener('click', async (e) => {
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

  $('invite-claim-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const status = $('ic-status');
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
        body: JSON.stringify({ code: inviteCode, label: $('ic-label').value.trim() }),
        cache: 'no-store',
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      inviteCode = '';
      $('ic-token-out').textContent = data.token;
      $('ic-result').hidden = false;
      $('ic-label-field').hidden = true;
      $('ic-submit').hidden = true;
      $('ic-signin').hidden = false;
      status.textContent = '';
    } catch (err) {
      status.textContent = err.message;
    }
  });

  $('ic-signin').addEventListener('click', () => {
    // Sign in through the normal login form, so the browser's password manager offers to save it.
    $('token-input').value = $('ic-token-out').textContent;
    $('auth-remember').checked = true;
    $('invite-claim-dialog').close();
    $('auth-banner').hidden = false;
    $('auth-form').requestSubmit();
    showToast('Signed in as an approver');
  });

  $('tokens-tbody').addEventListener('click', async (e) => {
    const editBtn = e.target.closest('[data-edit-token]');
    if (editBtn) {
      openEditTokenDialog(editBtn.dataset.editToken);
      return;
    }
    const btn = e.target.closest('[data-revoke-prefix]');
    if (!btn) return;
    await revokeTokenByPrefix(btn.dataset.revokePrefix);
  });

  $('et-human')?.addEventListener('change', (e) => {
    syncEtApproverWrap(getIsHuman() && e.target.checked);
  });

  $('edit-token-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const prefix = $('et-prefix').value;
    const label = $('et-label').value.trim();
    const roles = getLanePickerValues('et-roles');
    if (!roles.length) {
      $('et-status').textContent = 'Select at least one lane or * All lanes.';
      return;
    }
    const admin = $('et-admin').checked;
    const patch = { label, roles, admin };
    const tokBefore = getCurrentTokens().find((x) => x.prefix === prefix);
    const humanNow = $('et-human').checked;
    if (getIsHuman()) {
      if (tokBefore && Boolean(tokBefore.human) !== humanNow) patch.human = humanNow;
      if (humanNow) {
        const appRoles = getLanePickerValues('et-approver-roles');
        patch.approver_roles = appRoles.length ? appRoles : null;
      }
      if ($('et-orchestrator') && !tokBefore?.bound_worker_id) {
        const orchNow = $('et-orchestrator').checked;
        if (Boolean(tokBefore?.orchestrator) !== orchNow) patch.orchestrator = orchNow;
        if ($('et-lead-persona')) patch.lead_persona = orchNow ? $('et-lead-persona').value : '';
      }
    }
    try {
      await api('PATCH', `/api/tokens/${encodeURIComponent(prefix)}`, patch);
      $('edit-token-dialog').close();
      showToast(`Updated permissions for ${prefix}…`);
      await refreshAll();
    } catch (err) {
      $('et-status').textContent = err.message;
    }
  });

  $('aw-type-filter').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-awtype]');
    if (!btn) return;
    awTypeFilter = btn.dataset.awtype;
    document.querySelectorAll('#aw-type-filter button').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
    populateAwAgentSelect();
    openAwComboMenu('');
  });

  $('aw-harness').addEventListener('change', updateAgentDesc);

  $('aw-dl-worker').addEventListener('click', () => {
    if (!lastMintedWorkerCtx) return;
    const { agent, token, label, roles } = lastMintedWorkerCtx;
    const roleList = roles.split(',').map((s) => s.trim()).filter(Boolean);
    const base = (getPublicUrl() || window.location.origin).replace(/\/+$/, '');
    const cfg = {
      board_url: base, token, worker_id: label || `worker-${agent.id}`,
      roles: roleList.length ? [roleList[0]] : ['general'], fallbacks: roleList.slice(1),
      harness: agent.id || 'custom', repo_dir: '', min_mem_mb: 512, heartbeat_sec: 240,
    };
    downloadBlobText('worker.json', JSON.stringify(cfg, null, 2) + '\n');
    showToast('Downloaded worker.json (chmod 600 ~/.config/agent-board/worker.json)');
  });

  $('aw-dl-mcp').addEventListener('click', () => {
    if (!lastMintedWorkerCtx) return;
    const { token } = lastMintedWorkerCtx;
    const base = (getPublicUrl() || window.location.origin).replace(/\/+$/, '');
    const cfg = { mcpServers: { 'agent-board': { command: 'agent-board-mcp', env: { AGENT_BOARD_URL: base, AGENT_BOARD_TOKEN: token } } } };
    downloadBlobText('mcp.json', JSON.stringify(cfg, null, 2) + '\n');
    showToast('Downloaded mcp.json');
  });

  $('aw-dl-env').addEventListener('click', () => {
    if (!lastMintedWorkerCtx) return;
    const url = (getPublicUrl() || window.location.origin).replace(/\/+$/, '');
    downloadBlobText('agent-board.env', `AGENT_BOARD_URL=${url}\nAGENT_BOARD_TOKEN=${lastMintedWorkerCtx.token}\n`, 'text/plain');
    showToast('Downloaded agent-board.env');
  });

  $('aw-with-avmc').addEventListener('change', renderMintedSnippets);
  $('aw-tab-1')?.addEventListener('click', () => setAwStep(1));
  $('aw-tab-2')?.addEventListener('click', () => setAwStep(2));
  $('aw-back-step1')?.addEventListener('click', () => setAwStep(1));

  $('aw-harness-search')?.addEventListener('focus', (e) => {
    e.target.select();
    openAwComboMenu('');
  });
  $('aw-harness-search')?.addEventListener('input', (e) => {
    openAwComboMenu(e.target.value);
  });
  $('aw-harness-search')?.addEventListener('keydown', (e) => {
    const menu = $('aw-harness-menu');
    const items = menu ? [...menu.querySelectorAll('[data-ac-pick]')] : [];
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (menu?.hidden) openAwComboMenu('');
      else if (items.length) { awActiveIdx = (awActiveIdx + 1) % items.length; renderAwComboMenu(e.target.value); }
    } else if (e.key === 'ArrowUp' && items.length) {
      e.preventDefault();
      awActiveIdx = (awActiveIdx - 1 + items.length) % items.length;
      renderAwComboMenu(e.target.value);
    } else if (e.key === 'Enter' && menu && !menu.hidden && items.length) {
      e.preventDefault();
      const pick = items[awActiveIdx] || items[0];
      if (pick) selectAwHarness(pick.dataset.acPick);
    } else if (e.key === 'Escape' && menu && !menu.hidden) {
      e.preventDefault();
      e.stopPropagation();
      closeAwComboMenu(true);
    }
  });
  $('aw-harness-toggle')?.addEventListener('click', () => {
    const menu = $('aw-harness-menu');
    if (menu && !menu.hidden) closeAwComboMenu(true);
    else { $('aw-harness-search')?.focus(); openAwComboMenu(''); }
  });
  $('aw-harness-menu')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-ac-pick]');
    if (btn) selectAwHarness(btn.dataset.acPick);
  });
  document.addEventListener('click', (e) => {
    if (!e.target.closest('#aw-combo')) closeAwComboMenu(true);
  });

  $('btn-add-worker').addEventListener('click', () => openAddWorkerDialog());

  $('add-worker-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const label = $('aw-label').value.trim();
    const harness = $('aw-harness').value;
    const rolesList = getLanePickerValues('aw-roles');
    if (!rolesList.length) {
      $('aw-status').textContent = 'Select at least one lane or * All lanes.';
      return;
    }
    const roles = rolesList.join(', ');
    const scopeVal = $('aw-admin').value;
    const admin = scopeVal === '1';
    const orchestrator = scopeVal === 'lead' || scopeVal === 'chief_engineer';
    const leadPersona = scopeVal === 'chief_engineer' ? 'chief_engineer' : (scopeVal === 'lead' ? 'chief_of_staff' : '');
    const catalog = getHarnessCatalog();
    const agent = catalog.find((a) => a.id === harness) || { id: harness, name: harness, type: 'cli' };
    try {
      const res = await api('POST', '/api/tokens', { label, harness, roles, admin, ...(orchestrator ? { orchestrator: true, lead_persona: leadPersona } : {}) });
      lastMintedWorkerCtx = { agent, token: res.token, label, roles };
      renderMintedSnippets();
      setAwStep(2);
      $('aw-status').textContent = 'Step 2: copy your connection details above.';
      if ($('add-worker-dialog')?.querySelector('.modal-body')) {
        $('add-worker-dialog').querySelector('.modal-body').scrollTop = 0;
      }
      showToast(`Minted token for ${label}`);
      await refreshAll();
    } catch (err) {
      $('aw-status').textContent = err.message;
    }
  });

  return {
    renderTokens,
    renderInvites,
    openInviteClaim,
    openEditTokenDialog,
    openAddWorkerDialog,
    openInviteDialog,
    revokeTokenByPrefix,
    populateAwAgentSelect,
  };
}
