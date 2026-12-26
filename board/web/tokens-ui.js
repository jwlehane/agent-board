// Zero-build ES module for Scoped Tokens, Approver Invites, and Add Worker Snippets UI.

import {
  esc,
  fmtDur,
  downloadBlobText,
  buildHarnessOptgroups,
  buildConnectionSnippets,
} from '/ui-utils.js';

export function initTokensUI({
  api,
  showToast,
  refreshAll,
  getIsAdmin,
  getIsHuman,
  getPublicUrl,
  getHarnessCatalog,
  getCurrentWorkers,
  getCurrentTokens,
  setCurrentTokens,
  renderWorkers,
  renderLanePicker,
  getLanePickerValues,
}) {
  const $ = (id) => document.getElementById(id);
  let lastMintedWorkerCtx = null;
  let awTypeFilter = 'all';
  let inviteCode = '';

  function updateAgentDesc() {
    const id = $('aw-harness').value;
    const catalog = getHarnessCatalog();
    const item = catalog.find((a) => a.id === id) || catalog[0];
    $('aw-agent-desc').textContent = item ? item.desc : '';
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
      const appScope = t.human && Array.isArray(t.approver_roles) && t.approver_roles.length
        ? ` <span class="pill" data-tone="warn" title="Restricted to approving these lanes">approves: ${esc(t.approver_roles.join(', '))}</span>`
        : '';
      return `<tr>
      <th scope="row" class="mono eng-col">${esc(t.prefix)}…</th>
      <td data-label="Name">${esc(t.label || '—')}</td>
      <td data-label="Type" class="mono">${esc(t.harness)}</td>
      <td data-label="Departments" class="mono">${esc((t.roles || []).join(', '))}</td>
      <td data-label="Access">${t.advisor ? '<span class="pill" data-tone="pair">advisor</span>' : `${t.human ? '<span class="pill" data-tone="ok">human</span> ' : ''}${t.admin ? '<span class="pill" data-tone="warn">admin</span>' : (t.human ? '' : 'helper')}${appScope}`}</td>
      <td data-label="Last Used" class="mono">${lastUsedHtml}</td>
      <td class="cell-actions">${actions}</td>
    </tr>`;
    }).join('') || `<tr class="empty-row"><td colspan="7" style="color:var(--muted)">No tokens issued yet.</td></tr>`;
    renderWorkers(getCurrentWorkers());
  }

  function renderInvites(invites) {
    const tbody = $('invites-tbody');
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

  function openInviteClaim(code = '') {
    if (code) inviteCode = code;
    $('ic-result').hidden = true;
    $('ic-label-field').hidden = false;
    $('ic-submit').hidden = false;
    $('ic-signin').hidden = true;
    $('ic-status').textContent = '';
    $('invite-claim-dialog').showModal();
  }

  function syncEtApproverWrap(show) {
    const wrap = $('et-approver-roles-wrap');
    if (wrap) wrap.hidden = !show;
  }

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
    syncEtApproverWrap(isHuman && Boolean(tok.human));
    $('et-status').textContent = '';
    $('edit-token-dialog').showModal();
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

  function humanDialogFields() {
    const form = $('human-token-form');
    if (!form.reportValidity()) return null;
    const appRoles = getLanePickerValues('inv-approver-roles');
    return {
      label: $('ht-label').value.trim(),
      roles: $('ht-roles').value.trim() || '*',
      admin: $('ht-admin').checked,
      ...(appRoles.length ? { approver_roles: appRoles } : {}),
    };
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
      $('at-status').textContent = 'Advisor token minted.';
      await refreshAll();
    } catch (err) {
      $('at-status').textContent = err.message;
    }
  });

  function openAddWorkerDialog({ harness = '', roles = ['general'], label = '', admin = false } = {}) {
    lastMintedWorkerCtx = null;
    awTypeFilter = 'all';
    document.querySelectorAll('#aw-type-filter button').forEach((b) => {
      b.setAttribute('aria-pressed', String(b.dataset.awtype === 'all'));
    });
    $('aw-result').hidden = true;
    $('aw-other-methods').open = false;
    $('aw-status').textContent = '';
    if ($('aw-label') && label) $('aw-label').value = label;
    if ($('aw-admin')) $('aw-admin').value = admin ? '1' : '0';
    renderLanePicker('aw-roles', Array.isArray(roles) && roles.length ? roles : ['general']);
    populateAwAgentSelect();
    if (harness && $('aw-harness')) {
      $('aw-harness').value = harness;
      updateAgentDesc();
    }
    $('add-worker-dialog').showModal();
  }

  function openInviteDialog({ label = 'owner', roles = '*', admin = true } = {}) {
    $('ht-result').hidden = true;
    $('ht-link-result').hidden = true;
    $('ht-status').textContent = '';
    if ($('ht-label') && label) $('ht-label').value = label;
    if ($('ht-roles') && roles) $('ht-roles').value = roles;
    if ($('ht-admin')) $('ht-admin').checked = Boolean(admin);
    renderLanePicker('inv-approver-roles', []);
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
      $('ht-status').textContent = 'Approver link created.';
      await refreshAll();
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
      $('ht-status').textContent = 'Human approver token minted.';
      await refreshAll();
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
  });

  $('aw-harness').addEventListener('change', updateAgentDesc);

  $('aw-dl-worker').addEventListener('click', () => {
    if (!lastMintedWorkerCtx) return;
    const { agent, token, label, roles } = lastMintedWorkerCtx;
    const roleList = roles.split(',').map((s) => s.trim()).filter(Boolean);
    const cfg = {
      board_url: (getPublicUrl() || window.location.origin).replace(/\/+$/, ''),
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

  $('aw-dl-mcp').addEventListener('click', () => {
    if (!lastMintedWorkerCtx) return;
    const { token } = lastMintedWorkerCtx;
    const cfg = {
      mcpServers: {
        'agent-board': {
          command: 'agent-board-mcp',
          env: {
            AGENT_BOARD_URL: (getPublicUrl() || window.location.origin).replace(/\/+$/, ''),
            AGENT_BOARD_TOKEN: token,
          },
        },
      },
    };
    downloadBlobText('mcp.json', JSON.stringify(cfg, null, 2) + '\n');
    showToast('Downloaded mcp.json');
  });

  $('aw-dl-env').addEventListener('click', () => {
    if (!lastMintedWorkerCtx) return;
    const { token } = lastMintedWorkerCtx;
    const url = (getPublicUrl() || window.location.origin).replace(/\/+$/, '');
    downloadBlobText('agent-board.env', `AGENT_BOARD_URL=${url}\nAGENT_BOARD_TOKEN=${token}\n`, 'text/plain');
    showToast('Downloaded agent-board.env');
  });

  $('aw-with-avmc').addEventListener('change', renderMintedSnippets);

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
    const admin = $('aw-admin').value === '1';
    const catalog = getHarnessCatalog();
    const agent = catalog.find((a) => a.id === harness) || { id: harness, name: harness, type: 'cli' };
    try {
      const res = await api('POST', '/api/tokens', { label, harness, roles, admin });
      lastMintedWorkerCtx = { agent, token: res.token, label, roles };
      renderMintedSnippets();
      $('aw-result').hidden = false;
      $('aw-status').textContent = 'Scoped token issued.';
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
