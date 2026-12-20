// Zero-build ES module for Swarms, Model/Thinking Tiers, Subtasks, and Audit Log UI.

const MODEL_TIERS = ['auto', 'fast', 'standard', 'deep'];
const THINKING_LEVELS = ['auto', 'low', 'medium', 'high'];
const MAX_SUBTASKS = 16;

function optionHtml(values, selected) {
  return values.map((v) => `<option value="${v}"${v === selected ? ' selected' : ''}>${v}</option>`).join('');
}

export function initSwarms({ api, esc, showToast, fmtAbsTime, refreshAll, openTaskDetail, getIsAdmin }) {
  const $ = (id) => document.getElementById(id);
  const swarmDlg = $('swarm-dialog');
  const swarmForm = $('swarm-form');
  const rowsWrap = $('swm-rows');
  const auditDlg = $('audit-dialog');
  const auditBody = $('audit-body');

  function makeSubtaskRow(defaults = {}) {
    const row = document.createElement('div');
    row.className = 'swm-row';
    row.style.cssText = 'display:grid;gap:0.45rem;grid-template-columns:minmax(150px,2fr) minmax(90px,1fr) auto auto auto;align-items:center;padding:0.45rem;border:1px solid var(--border);border-radius:8px;background:var(--surface-2)';
    const roleVal = esc(defaults.role || 'general');
    const titleVal = esc(defaults.title || '');
    const mtVal = defaults.model_tier || 'auto';
    const tlVal = defaults.thinking_level || 'auto';
    row.innerHTML = `
      <input type="text" data-swm-field="title" required placeholder="Subtask title" value="${titleVal}" aria-label="Subtask title">
      <input type="text" data-swm-field="role" list="lanes-datalist" value="${roleVal}" placeholder="lane" aria-label="Subtask lane">
      <select data-swm-field="model_tier" aria-label="Subtask model tier">${optionHtml(MODEL_TIERS, mtVal)}</select>
      <select data-swm-field="thinking_level" aria-label="Subtask thinking level">${optionHtml(THINKING_LEVELS, tlVal)}</select>
      <button type="button" class="btn btn-sm btn-danger" data-swm-remove title="Remove subtask">Remove</button>
    `;
    return row;
  }

  function addSubtaskRow(defaults = {}) {
    if (!rowsWrap) return;
    if (rowsWrap.children.length >= MAX_SUBTASKS) {
      showToast(`Maximum ${MAX_SUBTASKS} subtasks per swarm.`);
      return;
    }
    rowsWrap.appendChild(makeSubtaskRow(defaults));
  }

  function openSwarmDialog(parentTask = null) {
    if (!swarmDlg || !swarmForm) return;
    swarmForm.reset();
    $('swm-status').textContent = '';
    const hasParent = Boolean(parentTask && parentTask.id);
    $('swm-parent-id').value = hasParent ? parentTask.id : '';
    const goalBox = $('swm-goal-fields');
    const banner = $('swm-parent-banner');
    const goalTitle = $('swm-goal-title');
    if (hasParent) {
      $('swm-title').textContent = `Spawn Swarm for ${parentTask.id}`;
      banner.textContent = `Parent: ${parentTask.id} — ${parentTask.title || ''} (${parentTask.role || 'general'})`;
      banner.hidden = false;
      goalBox.hidden = true;
      goalTitle.required = false;
    } else {
      $('swm-title').textContent = 'Spawn Parallel Swarm';
      banner.hidden = true;
      banner.textContent = '';
      goalBox.hidden = false;
      goalTitle.required = true;
      $('swm-role').value = 'general';
      $('swm-priority').value = '3';
    }
    rowsWrap.innerHTML = '';
    const defRole = hasParent ? (parentTask.role || 'general') : 'general';
    addSubtaskRow({ role: defRole });
    addSubtaskRow({ role: defRole });
    swarmDlg.showModal();
  }

  async function openAuditDialog() {
    if (!auditDlg || !auditBody || !getIsAdmin()) return;
    auditBody.innerHTML = '<p class="desc" style="margin:0">Loading credential audit log…</p>';
    auditDlg.showModal();
    try {
      const res = await api('GET', '/api/audit?limit=100');
      const rows = Array.isArray(res.events) ? res.events : [];
      if (!rows.length) {
        auditBody.innerHTML = '<p class="desc" style="margin:0">No credential audit events recorded yet.</p>';
        return;
      }
      auditBody.innerHTML = `<div tabindex="0" role="region" aria-label="Credential audit log" class="table-wrap">
        <table class="responsive-table">
          <thead>
            <tr><th>Time</th><th>Action</th><th>Actor</th><th>Target</th><th>IP</th><th>Detail</th></tr>
          </thead>
          <tbody>${rows.map((ev) => {
            const detailObj = ev.detail && typeof ev.detail === 'object' ? ev.detail : {};
            const detailTxt = Object.keys(detailObj).length ? JSON.stringify(detailObj) : '—';
            return `<tr>
              <td class="mono" data-label="Time">${esc(fmtAbsTime(ev.created_at))}</td>
              <td data-label="Action"><span class="pill">${esc(ev.action || '')}</span></td>
              <td class="mono" data-label="Actor">${esc(ev.actor || '—')}</td>
              <td class="mono" data-label="Target">${esc(ev.target || '—')}</td>
              <td class="mono" data-label="IP">${esc(ev.client_ip || '—')}</td>
              <td class="mono" data-label="Detail" style="font-size:0.72rem;color:var(--muted);word-break:break-word">${esc(detailTxt)}</td>
            </tr>`;
          }).join('')}</tbody>
        </table></div>`;
    } catch (err) {
      auditBody.innerHTML = `<p style="color:var(--danger);margin:0">${esc(err.message)}</p>`;
    }
  }

  function renderTierBadge(task) {
    if (!task) return '';
    const mt = task.model_tier || 'auto';
    const tl = task.thinking_level || 'auto';
    const effMt = task.effective_model_tier || mt;
    const effTl = task.effective_thinking_level || tl;
    const show = (mt !== 'auto') || (tl !== 'auto') || (effMt === 'deep');
    if (!show) return '';
    const label = `${mt !== 'auto' ? mt : effMt}/${tl !== 'auto' ? tl : effTl}`;
    const tone = effMt === 'deep' ? 'pair' : (effMt === 'fast' ? 'ok' : '');
    const toneAttr = tone ? ` data-tone="${tone}"` : '';
    return `<span class="pill"${toneAttr} title="Model tier: ${esc(mt)} (effective ${esc(effMt)}) · Thinking: ${esc(tl)} (effective ${esc(effTl)})">${esc(label)}</span>`;
  }

  function renderTaskSwarmSection(detail) {
    const t = detail?.task || {};
    const subtasks = Array.isArray(detail?.subtasks) ? detail.subtasks : [];
    const mt = t.model_tier || 'auto';
    const tl = t.thinking_level || 'auto';
    const effMt = t.effective_model_tier || mt;
    const effTl = t.effective_thinking_level || tl;

    const parentHtml = t.parent_id
      ? `<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;font-size:0.82rem">
           <strong>Parent:</strong>
           <button type="button" class="pill" data-open-task="${esc(t.parent_id)}" style="cursor:pointer">↑ ${esc(t.parent_id)}</button>
         </div>`
      : '';

    const subtasksList = subtasks.length
      ? `<div style="display:grid;gap:0.35rem;margin-top:0.4rem">${subtasks.map((st) => {
          const sMt = st.effective_model_tier || st.model_tier || 'auto';
          const sTl = st.effective_thinking_level || st.thinking_level || 'auto';
          const sTone = st.status === 'done' ? 'ok' : (st.status === 'blocked' ? 'danger' : '');
          return `<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;padding:0.38rem 0.55rem;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);font-size:0.8rem">
            <button type="button" class="pill" data-open-task="${esc(st.id)}" style="cursor:pointer">${esc(st.id)}</button>
            <span class="pill"${sTone ? ` data-tone="${sTone}"` : ''}>${esc(st.status)}</span>
            <span class="pill">${esc(st.role)}</span>
            <span class="pill" title="Effective model / thinking">${esc(sMt)}/${esc(sTl)}</span>
            <span style="font-weight:600">${esc(st.title)}</span>
          </div>`;
        }).join('')}</div>`
      : '<p class="desc" style="margin-top:0.25rem">No subtasks yet.</p>';

    return `
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.45rem;font-size:0.82rem">
        <strong>Tiers:</strong>
        <span class="pill" title="Effective model tier">model: ${esc(effMt)}</span>
        <span class="pill" title="Effective thinking level">thinking: ${esc(effTl)}</span>
        <select id="td-model-tier" aria-label="Model tier">${optionHtml(MODEL_TIERS, mt)}</select>
        <select id="td-thinking-level" aria-label="Thinking level">${optionHtml(THINKING_LEVELS, tl)}</select>
        <button type="button" class="btn btn-sm" id="td-save-tiers">Save Tiers</button>
      </div>
      ${parentHtml}
      <div style="border:1px solid var(--border);border-radius:10px;padding:0.6rem 0.75rem;display:grid;gap:0.35rem">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:0.5rem;flex-wrap:wrap">
          <strong style="font-size:0.82rem">Subtasks (${subtasks.length})</strong>
          <button type="button" class="btn btn-sm btn-primary" id="btn-spawn-swarm">+ Spawn Swarm</button>
        </div>
        ${subtasksList}
      </div>
    `;
  }

  function bindTaskSwarmEvents(container, detail) {
    if (!container || !detail?.task) return;
    const taskId = detail.task.id;
    container.querySelectorAll('[data-open-task]').forEach((btn) => {
      btn.addEventListener('click', () => openTaskDetail(btn.dataset.openTask));
    });
    container.querySelector('#btn-spawn-swarm')?.addEventListener('click', () => openSwarmDialog(detail.task));
    container.querySelector('#td-save-tiers')?.addEventListener('click', async () => {
      const model_tier = container.querySelector('#td-model-tier')?.value || 'auto';
      const thinking_level = container.querySelector('#td-thinking-level')?.value || 'auto';
      try {
        await api('PATCH', `/api/tasks/${encodeURIComponent(taskId)}`, { model_tier, thinking_level });
        showToast(`Updated tiers (${model_tier}/${thinking_level})`);
        await refreshAll();
        await openTaskDetail(taskId);
      } catch (err) {
        showToast(err.message);
      }
    });
  }

  $('btn-audit-log')?.addEventListener('click', openAuditDialog);
  $('btn-new-swarm')?.addEventListener('click', () => openSwarmDialog(null));
  $('swm-add-row')?.addEventListener('click', () => addSubtaskRow({ role: $('swm-role')?.value.trim() || 'general' }));

  rowsWrap?.addEventListener('click', (e) => {
    const rmBtn = e.target.closest('[data-swm-remove]');
    if (!rmBtn) return;
    if (rowsWrap.children.length <= 1) {
      showToast('At least one subtask row is required.');
      return;
    }
    rmBtn.closest('.swm-row')?.remove();
  });

  swarmForm?.addEventListener('submit', async (e) => {
    e.preventDefault();
    $('swm-status').textContent = '';
    try {
      const parentId = $('swm-parent-id').value.trim();
      const subtasks = Array.from(rowsWrap.querySelectorAll('.swm-row')).map((row) => ({
        title: row.querySelector('[data-swm-field="title"]').value.trim(),
        role: row.querySelector('[data-swm-field="role"]').value.trim() || 'general',
        model_tier: row.querySelector('[data-swm-field="model_tier"]').value || 'auto',
        thinking_level: row.querySelector('[data-swm-field="thinking_level"]').value || 'auto',
      })).filter((s) => s.title);
      if (!subtasks.length) throw new Error('Enter a title for at least one subtask.');

      const synthTitle = $('swm-synth-title').value.trim();
      const synthRole = $('swm-synth-role').value.trim();
      const body = { subtasks };
      if (synthTitle || synthRole) {
        body.synthesis = {};
        if (synthTitle) body.synthesis.title = synthTitle;
        if (synthRole) body.synthesis.role = synthRole;
      }

      let res;
      if (parentId) {
        res = await api('POST', `/api/tasks/${encodeURIComponent(parentId)}/swarm`, body);
      } else {
        const goalTitle = $('swm-goal-title').value.trim();
        if (!goalTitle) throw new Error('Goal card title is required.');
        body.title = goalTitle;
        body.role = $('swm-role').value.trim() || 'general';
        body.priority = Number($('swm-priority').value || 3);
        body.repo = $('swm-repo').value.trim();
        res = await api('POST', '/api/swarms', body);
      }

      swarmDlg.close();
      showToast(`Spawned swarm (${(res.children || []).length} subtask(s))`);
      await refreshAll();
      if (parentId && $('task-detail-dialog')?.open) {
        await openTaskDetail(parentId);
      }
    } catch (err) {
      $('swm-status').textContent = err.message;
    }
  });

  return {
    openSwarmDialog,
    openAuditDialog,
    renderTierBadge,
    renderTaskSwarmSection,
    bindTaskSwarmEvents,
  };
}
