// Zero-build ES module for One-Click Swarm Playbooks (parameterized DAG templates).

const TEMPLATE_VAR_RE = /\{\{\s*([a-zA-Z0-9_-]+)\s*\}\}/g;
const TIER_OPTS = ['notify', 'pair', 'gate', 'silent'];
const MODEL_OPTS = ['auto', 'fast', 'standard', 'deep'];
const THINK_OPTS = ['auto', 'low', 'medium', 'high'];

export function renderTemplatePreview(template, values = {}) {
  if (!template) return '';
  const map = values && typeof values === 'object' ? values : {};
  return String(template)
    .replace(TEMPLATE_VAR_RE, (_, key) => {
      const val = map[key];
      return val !== undefined && val !== null && String(val).trim() !== ''
        ? String(val).trim()
        : `{{${key}}}`;
    })
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function opts(values, selected) {
  return values.map((v) => `<option value="${v}"${v === selected ? ' selected' : ''}>${v}</option>`).join('');
}

function tierTone(tier) {
  if (tier === 'gate') return 'warn';
  if (tier === 'pair') return 'pair';
  return '';
}

export function initPlaybooks({ api, esc, showToast, refreshAll, openTaskDetail, getIsAdmin, getIsAdvisor }) {
  const $ = (id) => document.getElementById(id);
  const dlg = $('playbook-dialog');
  const grid = $('pb-grid');
  const detail = $('pb-detail');
  const launchForm = $('pb-launch-form');
  const statusEl = $('pb-status');
  const launchBtn = $('pb-launch-submit');
  const builderBox = $('pb-builder');
  const builderForm = $('pb-builder-form');
  const builderRows = $('pb-b-steps');

  let playbooks = [];
  let selectedId = '';

  function currentPlaybook() {
    return playbooks.find((p) => p.id === selectedId) || null;
  }

  function collectParamValues() {
    const out = {};
    detail?.querySelectorAll('[data-pb-param]').forEach((el) => {
      out[el.dataset.pbParam] = el.value.trim();
    });
    const ovRole = $('pb-ov-role')?.value.trim();
    const ovRepo = $('pb-ov-repo')?.value.trim();
    if (ovRole) out.role = ovRole;
    if (ovRepo) out.repo = ovRepo;
    out.date = new Date().toISOString().slice(0, 10);
    return out;
  }

  function renderDagPreview() {
    const pb = currentPlaybook();
    const dagWrap = $('pb-dag-preview');
    const titlePrev = $('pb-title-preview');
    if (!pb || !dagWrap) return;
    const vals = collectParamValues();
    if (titlePrev) {
      titlePrev.textContent = renderTemplatePreview(pb.title_template || pb.name, vals);
    }
    const stepsHtml = (pb.steps || []).map((st, idx) => {
      const t = tierTone(st.tier);
      const deps = Array.isArray(st.depends_on_steps) && st.depends_on_steps.length
        ? `<span class="pill" title="Runs after upstream step(s) finish">after: ${esc(st.depends_on_steps.join(', '))}</span>`
        : '<span class="pill" data-tone="ok">start</span>';
      const roleVal = renderTemplatePreview(st.role || pb.default_role || 'general', vals);
      return `<div class="pb-step">
        <div class="pb-step-head">
          <span class="pill">${idx + 1}. ${esc(st.key)}</span>
          ${deps}
          <span class="pill"${t ? ` data-tone="${t}"` : ''}>${esc(st.tier || 'notify')}</span>
          <span class="pill">${esc(roleVal)}</span>
          <span class="pill">${esc(st.model_tier || 'auto')}/${esc(st.thinking_level || 'auto')}</span>
        </div>
        <div class="pb-step-title">${esc(renderTemplatePreview(st.title, vals))}</div>
      </div>`;
    }).join('');
    const synthHtml = pb.synthesis
      ? `<div class="pb-step pb-step-synth">
          <div class="pb-step-head">
            <span class="pill" data-tone="pair">synthesis</span>
            <span class="pill">after: all steps</span>
            <span class="pill"${tierTone(pb.synthesis.tier) ? ` data-tone="${tierTone(pb.synthesis.tier)}"` : ''}>${esc(pb.synthesis.tier || 'notify')}</span>
            <span class="pill">${esc(pb.synthesis.model_tier || 'deep')}/${esc(pb.synthesis.thinking_level || 'high')}</span>
          </div>
          <div class="pb-step-title">${esc(renderTemplatePreview(pb.synthesis.title || 'Synthesize results', vals))}</div>
        </div>`
      : '';
    dagWrap.innerHTML = stepsHtml + synthHtml;
  }

  function renderGrid() {
    if (!grid) return;
    if (!playbooks.length) {
      grid.innerHTML = '<p class="desc" style="margin:0">No playbooks available yet.</p>';
      return;
    }
    grid.innerHTML = playbooks.map((pb) => {
      const pressed = pb.id === selectedId ? 'true' : 'false';
      const stepCount = Array.isArray(pb.steps) ? pb.steps.length : 0;
      return `<button type="button" class="pb-card" data-pb-select="${esc(pb.id)}" aria-pressed="${pressed}">
        <div class="pb-card-head">
          <span class="pill">${esc(pb.category || 'general')}</span>
          <span class="pill">${stepCount} step${stepCount === 1 ? '' : 's'}${pb.builtin ? '' : ' · custom'}</span>
        </div>
        <span class="pb-card-title">${esc(pb.name)}</span>
        <p class="pb-card-desc">${esc(pb.description || '')}</p>
      </button>`;
    }).join('');
  }

  function renderDetail() {
    if (!detail) return;
    const pb = currentPlaybook();
    if (!pb) {
      detail.hidden = true;
      if (launchBtn) launchBtn.disabled = true;
      return;
    }
    detail.hidden = false;
    const advisor = Boolean(getIsAdvisor && getIsAdvisor());
    if (launchBtn) launchBtn.disabled = advisor;

    const paramFields = (pb.params || []).map((p) => {
      const req = p.required ? ' required' : '';
      const def = esc(p.default || '');
      const ph = esc(p.placeholder || '');
      const isRole = p.name === 'role';
      const listAttr = isRole ? ' list="lanes-datalist"' : '';
      return `<div class="field">
        <label for="pb-p-${esc(p.name)}">${esc(p.label || p.name)}${p.required ? ' *' : ''}</label>
        <input id="pb-p-${esc(p.name)}" data-pb-param="${esc(p.name)}" value="${def}" placeholder="${ph}"${listAttr}${req}>
      </div>`;
    }).join('');

    const delBtn = (!pb.builtin && getIsAdmin())
      ? `<button type="button" class="btn btn-sm btn-danger" id="pb-delete-btn" data-pb-delete="${esc(pb.id)}">Delete Custom Playbook</button>`
      : '';

    detail.innerHTML = `
      <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:0.4rem">
        <div>
          <strong style="font-size:0.95rem">${esc(pb.name)}</strong>
          <div class="desc" id="pb-title-preview" style="font-size:0.78rem"></div>
        </div>
        ${delBtn}
      </div>
      ${paramFields ? `<div class="grid-2">${paramFields}</div>` : ''}
      <details class="tip-box">
        <summary>Optional overrides (lane, priority, repo, parent card)</summary>
        <div class="grid-2" style="margin-top:0.5rem">
          <div class="field"><label for="pb-ov-role">Override Lane</label><input id="pb-ov-role" list="lanes-datalist" placeholder="${esc(pb.default_role || 'general')}"></div>
          <div class="field"><label for="pb-ov-prio">Priority (0–5)</label><input id="pb-ov-prio" type="number" min="0" max="5" placeholder="${esc(pb.default_priority ?? 3)}"></div>
          <div class="field"><label for="pb-ov-repo">Override Repo</label><input id="pb-ov-repo" placeholder="${esc(pb.default_repo || 'optional')}"></div>
          <div class="field"><label for="pb-ov-parent">Attach to Parent ID</label><input id="pb-ov-parent" placeholder="optional task id"></div>
        </div>
      </details>
      <div style="display:grid;gap:0.35rem">
        <strong style="font-size:0.8rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.04em">DAG Preview</strong>
        <div id="pb-dag-preview" class="pb-dag"></div>
      </div>
    `;
    renderDagPreview();
  }

  function makeBuilderRow(defaults = {}) {
    const row = document.createElement('div');
    row.className = 'pb-builder-row';
    row.innerHTML = `
      <input type="text" data-pbb="key" required placeholder="step-key" value="${esc(defaults.key || '')}" aria-label="Step key">
      <input type="text" data-pbb="title" required placeholder="Step title ({{param}})" value="${esc(defaults.title || '')}" aria-label="Step title">
      <input type="text" data-pbb="deps" placeholder="after: key1,key2" value="${esc(defaults.deps || '')}" aria-label="Depends on steps">
      <select data-pbb="tier" aria-label="Step tier">${opts(TIER_OPTS, defaults.tier || 'notify')}</select>
      <select data-pbb="model" aria-label="Step model tier">${opts(MODEL_OPTS, defaults.model || 'auto')}</select>
      <button type="button" class="btn btn-sm btn-danger" data-pbb-remove>×</button>
    `;
    return row;
  }

  function resetBuilder() {
    if (!builderRows) return;
    builderRows.innerHTML = '';
    builderRows.appendChild(makeBuilderRow({ key: 'plan', title: 'Plan: {{subject}}', model: 'deep' }));
    builderRows.appendChild(makeBuilderRow({ key: 'execute', title: 'Execute: {{subject}}', deps: 'plan', model: 'standard' }));
  }

  async function loadPlaybooks() {
    const res = await api('GET', '/api/playbooks');
    playbooks = Array.isArray(res.playbooks) ? res.playbooks : [];
    if (!playbooks.some((p) => p.id === selectedId)) {
      selectedId = playbooks[0]?.id || '';
    }
    renderGrid();
    renderDetail();
  }

  async function openPlaybooksDialog() {
    if (!dlg) return;
    if (statusEl) statusEl.textContent = '';
    const toggleBtn = $('pb-toggle-builder');
    if (toggleBtn) toggleBtn.hidden = !getIsAdmin();
    if (builderBox) builderBox.hidden = true;
    if (grid) grid.innerHTML = '<p class="desc" style="margin:0">Loading playbooks…</p>';
    dlg.showModal();
    try {
      await loadPlaybooks();
    } catch (err) {
      if (grid) grid.innerHTML = `<p style="color:var(--danger);margin:0">${esc(err.message)}</p>`;
    }
  }

  $('btn-playbooks')?.addEventListener('click', openPlaybooksDialog);
  $('pb-toggle-builder')?.addEventListener('click', () => {
    if (!builderBox) return;
    builderBox.hidden = !builderBox.hidden;
    if (!builderBox.hidden && builderRows && !builderRows.children.length) {
      resetBuilder();
    }
  });
  $('pb-b-add-step')?.addEventListener('click', () => {
    builderRows?.appendChild(makeBuilderRow({}));
  });
  builderRows?.addEventListener('click', (e) => {
    const rm = e.target.closest('[data-pbb-remove]');
    if (!rm) return;
    if (builderRows.children.length <= 1) {
      showToast('At least one step is required.');
      return;
    }
    rm.closest('.pb-builder-row')?.remove();
  });

  grid?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-pb-select]');
    if (!btn) return;
    selectedId = btn.dataset.pbSelect;
    if (statusEl) statusEl.textContent = '';
    renderGrid();
    renderDetail();
  });

  detail?.addEventListener('input', renderDagPreview);
  detail?.addEventListener('click', async (e) => {
    const delBtn = e.target.closest('[data-pb-delete]');
    if (!delBtn) return;
    const pid = delBtn.dataset.pbDelete;
    try {
      await api('DELETE', `/api/playbooks/${encodeURIComponent(pid)}`);
      showToast(`Deleted playbook ${pid}`);
      await loadPlaybooks();
    } catch (err) {
      if (statusEl) statusEl.textContent = err.message;
    }
  });

  launchForm?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const pb = currentPlaybook();
    if (!pb) return;
    if (statusEl) statusEl.textContent = '';
    try {
      const params = {};
      detail?.querySelectorAll('[data-pb-param]').forEach((el) => {
        if (el.value.trim()) params[el.dataset.pbParam] = el.value.trim();
      });
      const body = { params };
      const ovRole = $('pb-ov-role')?.value.trim();
      const ovPrio = $('pb-ov-prio')?.value.trim();
      const ovRepo = $('pb-ov-repo')?.value.trim();
      const ovParent = $('pb-ov-parent')?.value.trim();
      if (ovRole) body.role = ovRole;
      if (ovPrio !== '') body.priority = Number(ovPrio);
      if (ovRepo) body.repo = ovRepo;
      if (ovParent) body.parent_id = ovParent;
      const res = await api('POST', `/api/playbooks/${encodeURIComponent(pb.id)}/launch`, body);
      dlg.close();
      const count = (res.children || []).length + (res.synthesis ? 1 : 0);
      showToast(`Launched ${pb.id} (${count} card${count === 1 ? '' : 's'})`);
      await refreshAll();
      if (res.parent_id && openTaskDetail) {
        await openTaskDetail(res.parent_id);
      }
    } catch (err) {
      if (statusEl) statusEl.textContent = err.message;
    }
  });

  builderForm?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const bStatus = $('pb-b-status');
    if (bStatus) bStatus.textContent = '';
    try {
      const steps = Array.from(builderRows.querySelectorAll('.pb-builder-row')).map((row) => {
        const depsRaw = row.querySelector('[data-pbb="deps"]').value.trim();
        return {
          key: row.querySelector('[data-pbb="key"]').value.trim(),
          title: row.querySelector('[data-pbb="title"]').value.trim(),
          depends_on_steps: depsRaw ? depsRaw.split(',').map((s) => s.trim()).filter(Boolean) : [],
          tier: row.querySelector('[data-pbb="tier"]').value,
          model_tier: row.querySelector('[data-pbb="model"]').value,
          thinking_level: THINK_OPTS.includes('auto') ? 'auto' : 'medium',
        };
      });
      const paramName = $('pb-b-param')?.value.trim();
      const params = paramName
        ? [{ name: paramName, label: paramName, required: true, placeholder: `Enter ${paramName}` }]
        : [];
      const res = await api('POST', '/api/playbooks', {
        id: $('pb-b-id').value.trim(),
        name: $('pb-b-name').value.trim(),
        category: $('pb-b-cat').value,
        description: $('pb-b-desc').value.trim(),
        title_template: $('pb-b-title-tmpl').value.trim() || $('pb-b-name').value.trim(),
        params,
        steps,
      });
      selectedId = res.playbook?.id || selectedId;
      builderForm.reset();
      resetBuilder();
      if (builderBox) builderBox.hidden = true;
      showToast(`Created playbook ${selectedId}`);
      await loadPlaybooks();
    } catch (err) {
      if (bStatus) bStatus.textContent = err.message;
    }
  });

  return {
    openPlaybooksDialog,
  };
}
