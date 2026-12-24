// Zero-build ES module for Hub-and-Spoke Multi-Board Federation UI.

function safeHttpUrl(raw) {
  const s = String(raw || '').trim();
  return /^https?:\/\//i.test(s) ? s : '';
}

const FED_TODAY_LABELS = {
  blind: ['Can\'t tell', 'danger'],
  check_failed: ['Check failed', 'danger'],
  check_overdue: ['Check overdue', 'danger'],
  approve_start: ['Approve to start', 'warn'],
  approve_result: ['Approve result', 'warn'],
  decision: ['Decide', 'warn'],
  awaiting_ship: ['Awaiting Ship', 'warn'],
  input: ['Answer', 'warn'],
  remote_unreachable: ['Unreachable', 'danger'],
};

function defaultLabelFor(it) {
  if (FED_TODAY_LABELS[it.kind]) return FED_TODAY_LABELS[it.kind];
  if (it.tier === 'health') return [it.kind || 'Health', 'danger'];
  if (it.tier === 'uncovered') return ['Nobody on it', ''];
  if (it.tier === 'stale') return ['Stale', ''];
  return [it.tier || 'item', ''];
}

export function initFederation({
  api,
  esc,
  showToast,
  fmtAbsTime,
  refreshAll,
  getIsAdmin,
  getWorkspaceFilter,
  getIsHuman = () => false,
  todayLabel = null,
}) {
  let boards = [];
  const $ = (id) => document.getElementById(id);

  const card = $('federation-card');
  const tbody = $('federation-tbody');
  const toggleBtn = $('btn-today-federated');
  const dlg = $('federation-dialog');
  const form = $('federation-form');
  const dispDlg = $('fed-dispatch-dialog');
  const dispForm = $('fed-dispatch-form');

  function updateToggleVisibility(hasRemoteBoards) {
    if (!toggleBtn) return;
    const canFederate = Boolean(getIsAdmin() || getIsHuman());
    toggleBtn.hidden = !(canFederate && hasRemoteBoards);
  }

  function renderBoards(list) {
    boards = Array.isArray(list) ? list : [];
    updateToggleVisibility(boards.length > 0);
    if (!tbody) return;
    if (!boards.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="5" style="color:var(--muted);text-align:center;padding:0.75rem">No remote spoke boards connected yet. Click "+ Add Board" to aggregate Today queues or dispatch tasks across boards.</td></tr>`;
      return;
    }
    tbody.innerHTML = boards.map((b) => {
      let statusTone = '';
      let statusText = b.last_status || 'never synced';
      if (!b.enabled) {
        statusTone = 'warn';
        statusText = 'paused';
      } else if (b.last_status === 'ok') {
        statusTone = 'ok';
        statusText = 'ok';
      } else if (b.last_status === 'error') {
        statusTone = 'danger';
        statusText = 'error';
      }
      const errTitle = b.last_error ? ` title="${esc(b.last_error)}"` : '';
      const lastSync = b.last_sync_at
        ? `<div class="mono" style="font-size:0.7rem;color:var(--muted)">${esc(fmtAbsTime(b.last_sync_at))}</div>`
        : '';
      const tokPill = b.has_token
        ? `<span class="pill" title="Saved token hint">${esc(b.token_hint || 'saved')}</span>`
        : `<span class="pill" data-tone="warn">no token</span>`;
      const dispatchPill = b.allow_dispatch
        ? `<span class="pill" data-tone="ok">dispatch on</span>`
        : `<span class="pill">read-only</span>`;
      const actions = getIsAdmin()
        ? `<div style="display:flex;gap:0.35rem;flex-wrap:wrap">
             <button type="button" class="btn btn-sm btn-primary" data-fed-test="${esc(b.id)}">Test</button>
             <button type="button" class="btn btn-sm" data-fed-edit="${esc(b.id)}">Edit</button>
             ${b.allow_dispatch ? `<button type="button" class="btn btn-sm" data-fed-dispatch="${esc(b.id)}">Dispatch</button>` : ''}
             <button type="button" class="btn btn-sm btn-danger" data-fed-delete="${esc(b.id)}">Delete</button>
           </div>`
        : '—';
      const safeUrl = safeHttpUrl(b.url);
      const urlHtml = safeUrl
        ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="mono" style="font-size:0.72rem;color:var(--accent)">${esc(b.url)}</a>`
        : `<span class="mono" style="font-size:0.72rem;color:var(--muted)">${esc(b.url)}</span>`;
      return `<tr>
        <th scope="row"><strong>${esc(b.name)}</strong><br>${urlHtml}</th>
        <td data-label="Workspace">${b.workspace ? `<span class="pill">${esc(b.workspace)}</span>` : '<span style="color:var(--muted)">all</span>'}</td>
        <td data-label="Access">${dispatchPill} ${tokPill}</td>
        <td data-label="Status"><span class="pill" data-tone="${statusTone}"${errTitle}>${esc(statusText)}</span>${lastSync}</td>
        <td class="cell-actions">${actions}</td>
      </tr>`;
    }).join('');
  }

  async function loadBoards() {
    const admin = Boolean(getIsAdmin());
    if (card) card.hidden = !admin;
    if (admin) {
      try {
        const res = await api('GET', '/api/federation/boards');
        renderBoards(res.boards || []);
        return boards;
      } catch (_) {
        renderBoards([]);
        return [];
      }
    }
    if (getIsHuman()) {
      try {
        const res = await api('GET', '/api/federation/today?visible=1');
        const remoteBoards = (res.boards || []).filter((b) => !b.is_local);
        updateToggleVisibility(remoteBoards.length > 0);
        return remoteBoards;
      } catch (_) {
        updateToggleVisibility(false);
        return [];
      }
    }
    updateToggleVisibility(false);
    return [];
  }

  async function loadFederatedToday(workspace = '') {
    const ws = String(workspace || '').trim();
    const qs = `visible=15${ws ? `&workspace=${encodeURIComponent(ws)}` : ''}`;
    return api('GET', `/api/federation/today?${qs}`);
  }

  function renderFederatedToday(payload, targetListEl) {
    if (!targetListEl) return;
    const items = (payload && (payload.visible || payload.items)) || [];
    const sub = $('today-sub');
    if (sub && payload) {
      const nBoards = Array.isArray(payload.boards) ? payload.boards.length : 1;
      const unreach = Number(payload.unreachable_count || 0);
      const total = Number(payload.total || items.length);
      const base = total
        ? `${total} item${total === 1 ? '' : 's'} across ${nBoards} board${nBoards === 1 ? '' : 's'}, most important first.`
        : `Nothing needs you across ${nBoards} board${nBoards === 1 ? '' : 's'}.`;
      sub.textContent = unreach > 0 ? `${base} (${unreach} remote board unreachable)` : base;
    }
    if (!items.length) {
      targetListEl.innerHTML = `<li><p class="today-empty">Nothing needs you across connected boards right now.</p></li>`;
      return;
    }
    const labelFn = typeof todayLabel === 'function' ? todayLabel : defaultLabelFor;
    targetListEl.innerHTML = items.map((it) => {
      const isHealth = it.tier === 'health' || it.kind === 'remote_unreachable';
      const [rawLabel, rawTone] = labelFn(it);
      const label = it.kind === 'remote_unreachable' ? 'Unreachable' : rawLabel;
      const tone = isHealth ? 'danger' : rawTone;
      const boardName = it.board_name || it.board_id || (it.is_remote ? 'Remote' : 'Local');
      const boardBadge = `<span class="pill"${it.is_remote ? ' data-tone="pair"' : ''}>${esc(boardName)}</span>`;
      const canApproveFalse = it.can_approve === false;
      const scopeBadge = canApproveFalse
        ? `<span class="pill" data-tone="warn" title="Your human token is scoped to other lanes">Not your lane</span>`
        : '';
      const action = it.action && it.action.label ? ` ${esc(it.action.label)}.` : '';
      const inner = `
        <span class="pill"${tone ? ` data-tone="${esc(tone)}"` : ''}>${esc(label)}</span>
        <span class="today-title">${boardBadge} ${scopeBadge}${esc(it.title)}</span>
        <span class="today-why">${esc(it.why || '')}${action}</span>
      `;
      if (it.is_remote) {
        const href = safeHttpUrl(it.deep_link || it.board_url);
        const body = href
          ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer" title="${esc(it.action?.label || 'Open on remote board')}">${inner}</a>`
          : `<button type="button" disabled>${inner}</button>`;
        return `<li class="today-item" data-tier="${esc(it.tier || '')}" data-kind="${esc(it.kind || '')}"${canApproveFalse ? ' data-can-approve="false"' : ''}>${body}</li>`;
      }
      const ids = Array.isArray(it.task_ids) ? it.task_ids : [];
      const target = ids.length === 1
        ? `data-today-task="${esc(ids[0])}"`
        : (it.lane ? `data-today-lane="${esc(it.lane)}"` : (ids.length ? `data-today-task="${esc(ids[0])}"` : ''));
      return `<li class="today-item" data-tier="${esc(it.tier || '')}" data-kind="${esc(it.kind || '')}"${canApproveFalse ? ' data-can-approve="false"' : ''}>
        <button type="button" ${target} title="${esc(it.action?.label || '')}">${inner}</button>
      </li>`;
    }).join('');
  }

  function openCreateBoard() {
    if (!dlg || !form) return;
    $('fed-mode').value = 'create';
    $('fed-id').value = '';
    $('fed-title').textContent = 'Add Remote Board';
    $('fed-status').textContent = '';
    form.reset();
    $('fed-enabled').checked = true;
    $('fed-allow-dispatch').checked = false;
    $('fed-token').placeholder = 'Optional bearer token (abt_...)';
    $('fed-clear-token-wrap').hidden = true;
    $('fed-clear-token').checked = false;
    dlg.showModal();
  }

  function openEditBoard(b) {
    if (!dlg || !form) return;
    $('fed-mode').value = 'edit';
    $('fed-id').value = b.id;
    $('fed-title').textContent = `Edit Board: ${b.name}`;
    $('fed-status').textContent = '';
    form.reset();
    $('fed-name').value = b.name || '';
    $('fed-url').value = b.url || '';
    $('fed-token').value = '';
    $('fed-token').placeholder = b.has_token
      ? `Saved (${b.token_hint || '***'}) — leave blank to keep`
      : 'Optional bearer token (abt_...)';
    $('fed-workspace').value = b.workspace || '';
    $('fed-enabled').checked = Boolean(b.enabled);
    $('fed-allow-dispatch').checked = Boolean(b.allow_dispatch);
    $('fed-clear-token-wrap').hidden = !b.has_token;
    $('fed-clear-token').checked = false;
    dlg.showModal();
  }

  function openDispatchDialog(b) {
    if (!dispDlg || !dispForm) return;
    dispForm.reset();
    $('fd-board-id').value = b.id;
    $('fd-title-head').textContent = `Dispatch Task to ${b.name}`;
    $('fd-role').value = 'general';
    $('fd-tier').value = 'notify';
    $('fd-priority').value = '2';
    $('fd-workspace').value = b.workspace || (typeof getWorkspaceFilter === 'function' ? getWorkspaceFilter() : '') || '';
    $('fd-status').textContent = '';
    dispDlg.showModal();
  }

  $('btn-add-federation-board')?.addEventListener('click', openCreateBoard);

  form?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const mode = $('fed-mode').value;
    const id = $('fed-id').value;
    $('fed-status').textContent = '';
    const tokenVal = $('fed-token').value.trim();
    const payload = {
      name: $('fed-name').value.trim(),
      url: $('fed-url').value.trim(),
      workspace: $('fed-workspace').value.trim(),
      enabled: $('fed-enabled').checked,
      allow_dispatch: $('fed-allow-dispatch').checked,
    };
    if (tokenVal) payload.token = tokenVal;
    if (mode === 'edit' && $('fed-clear-token').checked) payload.clear_token = true;
    try {
      if (mode === 'edit') {
        await api('PATCH', `/api/federation/boards/${encodeURIComponent(id)}`, payload);
        showToast(`Updated remote board "${payload.name}"`);
      } else {
        await api('POST', '/api/federation/boards', payload);
        showToast(`Added remote board "${payload.name}"`);
      }
      dlg.close();
      await refreshAll();
    } catch (err) {
      $('fed-status').textContent = err.message;
    }
  });

  dispForm?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const bid = $('fd-board-id').value;
    $('fd-status').textContent = '';
    const payload = {
      title: $('fd-title').value.trim(),
      role: $('fd-role').value.trim() || 'general',
      tier: $('fd-tier').value || 'notify',
      priority: Number($('fd-priority').value || 2),
      workspace: $('fd-workspace').value.trim(),
      local_task_id: $('fd-local-task-id').value.trim(),
      body: $('fd-body').value,
    };
    try {
      const res = await api('POST', `/api/federation/boards/${encodeURIComponent(bid)}/dispatch`, payload);
      dispDlg.close();
      const rid = res.remote_task?.id ? ` (${res.remote_task.id})` : '';
      showToast(`Dispatched to ${res.board_name || 'remote board'}${rid}`);
      await refreshAll();
    } catch (err) {
      $('fd-status').textContent = err.message;
    }
  });

  tbody?.addEventListener('click', async (e) => {
    try {
      const testBtn = e.target.closest('[data-fed-test]');
      if (testBtn) {
        testBtn.disabled = true;
        const res = await api('POST', `/api/federation/boards/${encodeURIComponent(testBtn.dataset.fedTest)}/test`, {});
        const who = res.identity_label ? ` as ${res.identity_label}` : '';
        showToast(res.ok
          ? `Connected${who} (${res.latency_ms}ms${res.remote_board_name ? ` · ${res.remote_board_name}` : ''})`
          : `Test failed: ${res.error || 'unreachable'}`);
        await refreshAll();
        return;
      }
      const editBtn = e.target.closest('[data-fed-edit]');
      if (editBtn) {
        const b = boards.find((x) => x.id === editBtn.dataset.fedEdit);
        if (b) openEditBoard(b);
        return;
      }
      const dispBtn = e.target.closest('[data-fed-dispatch]');
      if (dispBtn) {
        const b = boards.find((x) => x.id === dispBtn.dataset.fedDispatch);
        if (b) openDispatchDialog(b);
        return;
      }
      const delBtn = e.target.closest('[data-fed-delete]');
      if (delBtn) {
        await api('DELETE', `/api/federation/boards/${encodeURIComponent(delBtn.dataset.fedDelete)}`);
        showToast('Remote board removed');
        await refreshAll();
      }
    } catch (err) {
      showToast(err.message);
    }
  });

  return { loadBoards, loadFederatedToday, renderFederatedToday };
}
