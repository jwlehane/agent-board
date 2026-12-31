// Zero-build ES module for One-Click Swarm Playbooks (no top-level imports so Node can test renderTemplatePreview directly).

const TEMPLATE_VAR_RE = /\{\{\s*([a-zA-Z0-9_-]+)\s*\}\}/g;
const PRIO_LABELS = [[5, 'Urgent (5)'], [4, 'High (4)'], [3, 'Medium-High (3)'], [2, 'Normal (2)'], [1, 'Low (1)'], [0, 'Backlog (0)']];

export function seasonalDraftPrompts(now = new Date()) {
  const m = now.getMonth(); // 0=Jan .. 11=Dec
  if (m === 11 || m === 0) {
    return [
      'Year-end customer thank-you & January check-in note',
      'Q1 top 3 priorities & weekly owner checklist',
      'Friendly follow-up template for open quotes',
    ];
  }
  if (m >= 1 && m <= 3) {
    return [
      'Spring customer check-in & upcoming schedule note',
      'Q2 priorities memo & bottleneck review',
      'Follow-up reply for open quotes over 5 days old',
    ];
  }
  if (m >= 4 && m <= 7) {
    return [
      'Mid-year customer check-in & referral thank-you',
      'Summer operations handoff & coverage checklist',
      'Short proposal summary for a new project inquiry',
    ];
  }
  return [
    'Fall customer check-in & Q4 planning note',
    'Weekly priorities memo & open commitments check',
    'Friendly follow-up note for pending proposals',
  ];
}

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

export function initPlaybooks(deps) {
  const {
    api, esc, showToast, refreshAll, openTaskDetail, getIsAdmin, getIsHuman = () => false, getIsAdvisor,
    createPlaybookEditor = null,
    canAuthorPlaybooks = () => Boolean(getIsAdmin && getIsAdmin()),
    laneDisplayName = (s) => s,
    buildLaneSelectHtml = (lanes, _t, _w, sel) => (lanes || []).map((l) => `<option value="${esc(l.name)}"${l.name === sel ? ' selected' : ''}>${esc(l.display_name || l.name)}</option>`).join(''),
    formatTier = (t) => ({ label: t, tone: t === 'gate' ? 'warn' : (t === 'pair' || t === 'review' ? 'pair' : '') }),
    getViewMode = () => 'owner',
    getCurrentLanes = () => [],
    getCurrentTasks = () => [],
    getCurrentWorkers = () => [],
  } = deps;

  const $ = (id) => document.getElementById(id);
  const dlg = $('playbook-dialog'), browseView = $('pb-browse-view'), builderBox = $('pb-builder');
  const grid = $('pb-grid'), detail = $('pb-detail'), launchForm = $('pb-launch-form');
  const statusEl = $('pb-status'), launchBtn = $('pb-launch-submit');
  const titleHead = $('pb-title'), backBtn = $('pb-back-btn'), newBtn = $('pb-toggle-builder');

  let playbooks = [];
  let selectedId = '';
  let catFilter = 'all';
  let confirmDeleteId = '';

  const currentPlaybook = () => playbooks.find((p) => p.id === selectedId) || null;
  const laneSelect = (sel, opts = {}) => buildLaneSelectHtml(getCurrentLanes(), getCurrentTasks(), getCurrentWorkers(), sel, opts);
  const simpleOpts = (list, sel) => list.map(([v, l]) => `<option value="${esc(v)}"${String(v) === String(sel) ? ' selected' : ''}>${esc(l)}</option>`).join('');

  function showBrowseView() {
    editorCtrl?.close();
    if (browseView) browseView.hidden = false;
    if (builderBox) builderBox.hidden = true;
    if (backBtn) backBtn.hidden = true;
    if (newBtn) newBtn.hidden = !canAuthorPlaybooks();
    if (titleHead) titleHead.textContent = 'Playbooks';
  }

  const editorCtrl = createPlaybookEditor
    ? createPlaybookEditor({
        api, esc, showToast, getViewMode, getCurrentLanes, laneSelect,
        getPlaybooks: () => playbooks,
        builderBox, titleHead,
        onCancel: showBrowseView,
        onSaved: async (savedId) => {
          selectedId = savedId;
          showBrowseView();
          await loadPlaybooks();
          renderInlineShowcase();
        },
      })
    : null;

  function showEditorView(mode, pb = null) {
    if (!editorCtrl) return;
    if (browseView) browseView.hidden = true;
    if (builderBox) builderBox.hidden = false;
    if (backBtn) backBtn.hidden = false;
    if (newBtn) newBtn.hidden = true;
    editorCtrl.open(mode, pb);
  }

  function smartDefaultLane(pb) {
    const lanes = getCurrentLanes();
    const workers = getCurrentWorkers();
    const pref = String(pb?.default_role || 'general').toLowerCase();
    const isCovered = (slug) => workers.some((w) => w.online && !w.paused && ((w.roles || []).includes('*') || (w.roles || []).map((r) => r.toLowerCase()).includes(slug) || (w.fallbacks || []).map((r) => r.toLowerCase()).includes(slug)));
    if (isCovered(pref)) return pb.default_role || 'general';
    const firstCovered = lanes.find((l) => isCovered(String(l.name || '').toLowerCase()));
    return firstCovered?.name || pb?.default_role || lanes[0]?.name || 'general';
  }

  function collectParamValues() {
    const pb = currentPlaybook();
    const out = { date: new Date().toISOString().slice(0, 10) };
    detail?.querySelectorAll('[data-pb-param]').forEach((el) => { out[el.dataset.pbParam] = el.value.trim(); });
    const ovRole = $('pb-ov-role')?.value.trim();
    const ovRepo = $('pb-ov-repo')?.value.trim();
    out.role = ovRole || out.role || smartDefaultLane(pb);
    if (ovRepo) out.repo = ovRepo;
    return out;
  }

  function computeCoveragePreflight(pb, vals) {
    const workers = getCurrentWorkers();
    const lanes = getCurrentLanes();
    const allSteps = [...(pb.steps || []), ...(pb.synthesis ? [{ ...pb.synthesis, key: 'synthesis' }] : [])];
    const autoHelpers = new Set();
    const passiveLanes = new Set();
    const uncoveredLanes = new Set();
    let pairWarning = false;

    for (const st of allSteps) {
      const roleSlug = renderTemplatePreview(st.role || vals.role || pb.default_role || 'general', vals).toLowerCase();
      const matching = workers.filter((w) => !w.paused && ((w.roles || []).includes('*') || (w.roles || []).map((r) => r.toLowerCase()).includes(roleSlug) || (w.fallbacks || []).map((r) => r.toLowerCase()).includes(roleSlug)));
      const autoOnline = matching.filter((w) => w.online && ['auto', 'scheduled', ''].includes(String(w.pull_mode || 'auto')));
      if (autoOnline.length) autoOnline.forEach((w) => autoHelpers.add(w.id));
      else if (matching.length) passiveLanes.add(laneDisplayName(roleSlug, lanes));
      else uncoveredLanes.add(laneDisplayName(roleSlug, lanes));
      if (st.tier === 'pair' && matching.filter((w) => w.online).length < 2) pairWarning = true;
    }
    if (!uncoveredLanes.size && !passiveLanes.size && !pairWarning) {
      return {
        tone: 'ok',
        headline: `Ready to run automatically (${[...autoHelpers].slice(0, 3).join(', ') || 'connected fleet'})`,
        sub: 'Steps start immediately; any Review Result or Ask Before Starting step will appear in Focus when ready.',
      };
    }
    const notes = [];
    if (uncoveredLanes.size) notes.push(`No helper is covering ${[...uncoveredLanes].join(', ')} yet — connect a helper or ask your Lead AI in chat.`);
    if (passiveLanes.size) notes.push(`${[...passiveLanes].join(', ')} is covered by an on-demand / chat helper — ask your AI to check the board after launching.`);
    if (pairWarning) notes.push('Includes a Double-Check step — needs 2 distinct helpers to finish without a human override.');
    return { tone: 'warn', headline: 'Coverage check before launching', sub: notes.join(' ') };
  }

  function renderStepFlowPills(pb) {
    const mode = getViewMode();
    const steps = [...(pb.steps || []), ...(pb.synthesis ? [{ ...pb.synthesis, _synth: true }] : [])];
    return `<div class="pb-flow-strip">${steps.slice(0, 4).map((st, idx) => {
      const tf = formatTier(st.tier || 'notify', mode);
      const shortTitle = String(st.title || st.key || `Step ${idx + 1}`).replace(TEMPLATE_VAR_RE, '…').slice(0, 26);
      return `${idx > 0 ? '<span class="pb-flow-arrow">→</span>' : ''}<span class="pb-flow-pill">${esc(shortTitle)} · ${esc(tf.label)}</span>`;
    }).join('')}</div>`;
  }

  function renderDagPreview() {
    const pb = currentPlaybook();
    const dagWrap = $('pb-dag-preview');
    const titlePrev = $('pb-title-preview');
    const preflightWrap = $('pb-preflight-box');
    if (!pb || !dagWrap) return;
    const vals = collectParamValues();
    const mode = getViewMode();
    const lanes = getCurrentLanes();
    const stepTitles = new Map((pb.steps || []).map((s) => [s.key, renderTemplatePreview(s.title, vals)]));
    if (titlePrev) titlePrev.textContent = renderTemplatePreview(pb.title_template || pb.name, vals);
    if (preflightWrap) {
      const pf = computeCoveragePreflight(pb, vals);
      preflightWrap.dataset.tone = pf.tone;
      preflightWrap.innerHTML = `<strong>${esc(pf.headline)}</strong><span style="color:var(--muted)">${esc(pf.sub)}</span>`;
    }
    const stepsHtml = (pb.steps || []).map((st, idx) => {
      const tFmt = formatTier(st.tier || 'notify', mode);
      const depList = Array.isArray(st.depends_on_steps) ? st.depends_on_steps : [];
      const depLabel = depList.length ? `After: ${depList.map((k) => stepTitles.get(k) || k).join(', ')}` : 'Starts immediately';
      const roleVal = laneDisplayName(renderTemplatePreview(st.role || vals.role || pb.default_role || 'general', vals), lanes);
      return `<div class="pb-step">
        <div class="pb-step-head">
          <span class="pill">${idx + 1}. ${esc(depLabel)}</span>
          <span class="pill"${tFmt.tone ? ` data-tone="${esc(tFmt.tone)}"` : ''}>${esc(tFmt.label)}</span>
          <span class="pill">${esc(roleVal)}</span>
          ${mode === 'engineer' ? `<span class="pill">${esc(st.model_tier || 'auto')}/${esc(st.thinking_level || 'auto')}</span>` : ''}
        </div>
        <div class="pb-step-title">${esc(stepTitles.get(st.key) || st.title)}</div>
      </div>`;
    }).join('');
    const synthHtml = pb.synthesis
      ? (() => {
          const sf = formatTier(pb.synthesis.tier || 'notify', mode);
          return `<div class="pb-step pb-step-synth"><div class="pb-step-head"><span class="pill" data-tone="pair">Wrap-up · after all steps</span><span class="pill"${sf.tone ? ` data-tone="${esc(sf.tone)}"` : ''}>${esc(sf.label)}</span></div><div class="pb-step-title">${esc(renderTemplatePreview(pb.synthesis.title || 'Wrap up results', vals))}</div></div>`;
        })()
      : '';
    dagWrap.innerHTML = stepsHtml + synthHtml;
  }

  function filteredPlaybooks() {
    if (catFilter === 'business') return playbooks.filter((p) => ['operations', 'research', 'general'].includes(p.category));
    if (catFilter === 'engineering') return playbooks.filter((p) => p.category === 'engineering');
    if (catFilter === 'custom') return playbooks.filter((p) => !p.builtin);
    return playbooks;
  }

  function renderGrid() {
    if (!grid) return;
    const list = filteredPlaybooks();
    if (!list.length) {
      grid.innerHTML = '<p class="desc" style="margin:0">No playbooks in this category yet.</p>';
      return;
    }
    grid.innerHTML = list.map((pb) => {
      const pressed = pb.id === selectedId ? 'true' : 'false';
      const stepCount = (Array.isArray(pb.steps) ? pb.steps.length : 0) + (pb.synthesis ? 1 : 0);
      const originPill = (!pb.builtin && pb.origin && pb.origin !== 'human' && !pb.approved_by)
        ? '<span class="pill" data-tone="pair">AI-drafted</span>'
        : '';
      return `<button type="button" class="pb-card" data-pb-select="${esc(pb.id)}" aria-pressed="${pressed}">
        <div class="pb-card-head">
          <span class="pill">${esc(pb.category || 'general')}</span>
          <span class="pill">${stepCount} step${stepCount === 1 ? '' : 's'}${pb.builtin ? '' : ' · custom'}</span>
          ${originPill}
        </div>
        <span class="pb-card-title">${esc(pb.name)}</span>
        <p class="pb-card-desc">${esc(pb.description || '')}</p>
        ${renderStepFlowPills(pb)}
      </button>`;
    }).join('');
  }

  function renderDetail() {
    if (!detail) return;
    const pb = currentPlaybook();
    if (!pb) { detail.hidden = true; if (launchBtn) launchBtn.disabled = true; return; }
    detail.hidden = false;
    if (launchBtn) launchBtn.disabled = Boolean(getIsAdvisor && getIsAdvisor());
    const defLane = smartDefaultLane(pb);
    const workers = getCurrentWorkers();
    const sortedWorkers = [...workers].sort((a, b) => Number(Boolean(b.online)) - Number(Boolean(a.online)));
    const defaultWorkerA = sortedWorkers[0]?.id || '';
    const defaultWorkerB = sortedWorkers.find((w) => w.id !== defaultWorkerA)?.id || '';
    const prompts = pb.id === 'first-handoff' ? seasonalDraftPrompts() : [];
    const paramFields = (pb.params || []).map((p) => {
      if (p.name === 'worker_a' || p.name === 'worker_b') {
        const pre = p.default || (p.name === 'worker_a' ? defaultWorkerA : defaultWorkerB);
        const opts = [`<option value="">${esc(p.name === 'worker_b' ? 'Any second helper (auto)' : 'Any connected helper (auto)')}</option>`]
          .concat(sortedWorkers.map((w) => `<option value="${esc(w.id)}"${w.id === pre ? ' selected' : ''}>${esc(w.id)} (${esc(w.harness)}${w.online ? ' · online' : ''})</option>`))
          .join('');
        return `<div class="field"><label for="pb-p-${esc(p.name)}">${esc(p.label || p.name)}</label><select id="pb-p-${esc(p.name)}" data-pb-param="${esc(p.name)}">${opts}</select></div>`;
      }
      const isRole = p.name === 'role';
      const val = isRole && (!p.default || p.default === 'general') ? defLane : (p.default || '');
      const chipsHtml = (pb.id === 'first-handoff' && p.name === 'request' && prompts.length)
        ? `<div class="chip-group" style="margin-top:0.25rem">${prompts.map((pr) => `<button type="button" class="chip" data-pb-fill-req="${esc(pr)}">${esc(pr)}</button>`).join('')}</div>`
        : '';
      return `<div class="field">
        <label for="pb-p-${esc(p.name)}">${esc(p.label || p.name)}${p.required ? ' *' : ''}</label>
        <input id="pb-p-${esc(p.name)}" data-pb-param="${esc(p.name)}" value="${esc(val)}" placeholder="${esc(p.placeholder || '')}"${isRole ? ' list="lanes-datalist"' : ''}${p.required ? ' required' : ''}>${chipsHtml}
      </div>`;
    }).join('');
    const btns = [];
    if (!pb.builtin && pb.origin && pb.origin !== 'human' && !pb.approved_by && getIsHuman()) {
      btns.push(`<button type="button" class="btn btn-sm btn-primary" data-pb-approve="${esc(pb.id)}">Approve AI Playbook</button>`);
    }
    if (canAuthorPlaybooks()) {
      if (pb.builtin) btns.push(`<button type="button" class="btn btn-sm" data-pb-dup="${esc(pb.id)}">Duplicate &amp; Customize</button>`);
      else {
        btns.push(`<button type="button" class="btn btn-sm" data-pb-edit="${esc(pb.id)}">Edit</button>`);
        btns.push(`<button type="button" class="btn btn-sm" data-pb-dup="${esc(pb.id)}">Duplicate</button>`);
        if (getIsAdmin()) btns.push(`<button type="button" class="btn btn-sm btn-danger" data-pb-delete="${esc(pb.id)}">${confirmDeleteId === pb.id ? 'Confirm Delete' : 'Delete'}</button>`);
      }
    }
    detail.innerHTML = `
      <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:0.5rem">
        <div><strong style="font-size:0.96rem">${esc(pb.name)}</strong><div class="desc" id="pb-title-preview" style="font-size:0.8rem"></div></div>
        <div style="display:flex;gap:0.35rem;flex-wrap:wrap">${btns.join('')}</div>
      </div>
      ${paramFields ? `<div class="grid-2">${paramFields}</div>` : ''}
      <div id="pb-preflight-box" class="pb-preflight" data-tone="ok"></div>
      <details class="eng-details">
        <summary>Optional overrides (department, urgency, repo, parent)</summary>
        <div class="grid-2 eng-details-body" style="margin-top:0.5rem">
          <div class="field"><label for="pb-ov-role">Override Department</label><select id="pb-ov-role">${laneSelect('', { includeAllOption: true, allLabel: `Smart default (${laneDisplayName(defLane, getCurrentLanes())})` })}</select></div>
          <div class="field"><label for="pb-ov-prio">Urgency</label><select id="pb-ov-prio"><option value="">Use default</option>${simpleOpts(PRIO_LABELS, '')}</select></div>
          <div class="field"><label for="pb-ov-repo">Override Repo</label><input id="pb-ov-repo" placeholder="${esc(pb.default_repo || 'optional')}"></div>
          <div class="field"><label for="pb-ov-parent">Attach to Parent ID</label><input id="pb-ov-parent" placeholder="optional task id"></div>
        </div>
      </details>
      <div style="display:grid;gap:0.35rem">
        <strong style="font-size:0.78rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.04em">Step-by-Step Handoff Plan</strong>
        <div id="pb-dag-preview" class="pb-dag"></div>
      </div>`;
    renderDagPreview();
  }

  async function loadPlaybooks() {
    const res = await api('GET', '/api/playbooks');
    playbooks = Array.isArray(res.playbooks) ? res.playbooks : [];
    if (!playbooks.some((p) => p.id === selectedId)) selectedId = playbooks[0]?.id || '';
    renderGrid();
    renderDetail();
    return playbooks;
  }

  async function openPlaybooksDialog(preselectId = '', startMode = '') {
    if (!dlg) return;
    if (statusEl) statusEl.textContent = '';
    confirmDeleteId = '';
    if (preselectId) selectedId = preselectId;
    showBrowseView();
    if (!dlg.open) dlg.showModal();
    try {
      await loadPlaybooks();
      if (startMode === 'create') showEditorView('create');
    } catch (err) {
      if (grid) grid.innerHTML = `<p style="color:var(--danger);margin:0">${esc(err.message)}</p>`;
    }
  }

  function buildLeadPlaybookPrompt() {
    return 'Connect to my Agent Board MCP tools: first call board_lead_context to see our active departments, helpers, and 5-tier oversight rules (notify, pair, review, gate). Then interview me in 2 short questions and save a custom reusable workflow for me using board_playbook_save.';
  }

  function renderInlineShowcase() {
    const panelWrap = $('playbooks-inline-host');
    const focusWrap = $('focus-playbooks-host');
    const list = playbooks;
    if (focusWrap) {
      const isOwner = getViewMode() === 'owner';
      const rankPb = (p) => (p.id === 'first-handoff' ? 0 : (isOwner && p.category !== 'engineering' ? 1 : 2));
      const picks = [...list].sort((a, b) => rankPb(a) - rankPb(b)).slice(0, 4);
      focusWrap.innerHTML = picks.map((pb) => `
        <button type="button" class="focus-pb-tile" data-open-pb="${esc(pb.id)}">
          <div style="display:flex;justify-content:space-between;gap:0.35rem;inline-size:100%">
            <span class="pill">${esc(pb.category)}</span>
            <span class="pill">${(pb.steps?.length || 0) + (pb.synthesis ? 1 : 0)} steps</span>
          </div>
          <strong>${esc(pb.name)}</strong>
          <span>${esc(pb.description || '')}</span>
        </button>`).join('');
    }
    if (!panelWrap) return;
    const shown = filteredPlaybooks();
    panelWrap.innerHTML = `
      <div class="pb-lead-callout">
        <div>
          <strong>Want your AI Lead to design a custom Playbook for you?</strong>
          <div class="desc">Claude Duet, Antigravity, ChatGPT, or Cursor can inspect your departments and save a custom workflow directly via <code>board_playbook_save</code>.</div>
        </div>
        <div style="display:flex;gap:0.4rem;flex-wrap:wrap">
          <button type="button" class="btn btn-sm btn-primary" data-copy-lead-pb="1">Copy Prompt for My Lead AI</button>
          ${canAuthorPlaybooks() ? '<button type="button" class="btn btn-sm" data-new-pb-inline="1">+ Build Manually</button>' : ''}
        </div>
      </div>
      <div class="chip-group" role="group" aria-label="Filter playbooks by category">
        ${[['all', 'All Playbooks'], ['business', 'Business & Research'], ['engineering', 'Engineering'], ['custom', 'Custom']].map(([k, lbl]) =>
          `<button type="button" class="chip" data-pb-cat="${k}" aria-pressed="${catFilter === k}">${lbl}</button>`
        ).join('')}
      </div>
      <div class="pb-grid">${shown.map((pb) => `
        <button type="button" class="pb-card" data-open-pb="${esc(pb.id)}">
          <div class="pb-card-head">
            <span class="pill">${esc(pb.category || 'general')}</span>
            <span class="pill">${(pb.steps?.length || 0) + (pb.synthesis ? 1 : 0)} steps${pb.builtin ? '' : ' · custom'}</span>
          </div>
          <span class="pb-card-title">${esc(pb.name)}</span>
          <p class="pb-card-desc">${esc(pb.description || '')}</p>
          ${renderStepFlowPills(pb)}
        </button>`).join('') || '<p class="desc">No playbooks in this filter yet.</p>'}</div>`;
  }

  document.addEventListener('click', async (e) => {
    const openBtn = e.target.closest('[data-open-pb]');
    if (openBtn) { openPlaybooksDialog(openBtn.dataset.openPb); return; }
    const catBtn = e.target.closest('[data-pb-cat]');
    if (catBtn) { catFilter = catBtn.dataset.pbCat; renderGrid(); renderInlineShowcase(); return; }
    if (e.target.closest('[data-new-pb-inline]')) { openPlaybooksDialog('', 'create'); return; }
    if (e.target.closest('[data-copy-lead-pb]')) {
      const txt = buildLeadPlaybookPrompt();
      try { await navigator.clipboard.writeText(txt); showToast('Copied prompt — paste into your Lead AI'); } catch (_) { showToast(txt); }
    }
  });

  $('btn-playbooks')?.addEventListener('click', () => openPlaybooksDialog());
  $('pb-toggle-builder')?.addEventListener('click', () => showEditorView('create'));
  backBtn?.addEventListener('click', showBrowseView);

  grid?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-pb-select]');
    if (!btn) return;
    selectedId = btn.dataset.pbSelect;
    confirmDeleteId = '';
    if (statusEl) statusEl.textContent = '';
    renderGrid();
    renderDetail();
  });
  detail?.addEventListener('input', renderDagPreview);
  detail?.addEventListener('change', renderDagPreview);
  detail?.addEventListener('click', async (e) => {
    const fillBtn = e.target.closest('[data-pb-fill-req]');
    if (fillBtn) {
      const inp = $('pb-p-request');
      if (inp) { inp.value = fillBtn.dataset.pbFillReq; renderDagPreview(); inp.focus(); }
      return;
    }
    const appBtn = e.target.closest('[data-pb-approve]');
    if (appBtn) {
      try {
        await api('POST', `/api/playbooks/${encodeURIComponent(appBtn.dataset.pbApprove)}/approve`, {});
        showToast('Approved custom playbook');
        await loadPlaybooks();
        renderInlineShowcase();
      } catch (err) { if (statusEl) statusEl.textContent = err.message; }
      return;
    }
    const editBtn = e.target.closest('[data-pb-edit]');
    if (editBtn) { showEditorView('edit', playbooks.find((p) => p.id === editBtn.dataset.pbEdit)); return; }
    const dupBtn = e.target.closest('[data-pb-dup]');
    if (dupBtn) { showEditorView('duplicate', playbooks.find((p) => p.id === dupBtn.dataset.pbDup)); return; }
    const delBtn = e.target.closest('[data-pb-delete]');
    if (!delBtn) return;
    const pid = delBtn.dataset.pbDelete;
    if (confirmDeleteId !== pid) { confirmDeleteId = pid; renderDetail(); return; }
    try {
      await api('DELETE', `/api/playbooks/${encodeURIComponent(pid)}`);
      confirmDeleteId = '';
      showToast(`Deleted playbook ${pid}`);
      await loadPlaybooks();
      renderInlineShowcase();
    } catch (err) { if (statusEl) statusEl.textContent = err.message; }
  });

  launchForm?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const pb = currentPlaybook();
    if (!pb) return;
    if (statusEl) statusEl.textContent = '';
    try {
      const params = {};
      detail?.querySelectorAll('[data-pb-param]').forEach((el) => { if (el.value.trim()) params[el.dataset.pbParam] = el.value.trim(); });
      const body = { params, role: $('pb-ov-role')?.value.trim() || smartDefaultLane(pb) };
      const ovPrio = $('pb-ov-prio')?.value.trim();
      const ovRepo = $('pb-ov-repo')?.value.trim();
      const ovParent = $('pb-ov-parent')?.value.trim();
      if (ovPrio !== '') body.priority = Number(ovPrio);
      if (ovRepo) body.repo = ovRepo;
      if (ovParent) body.parent_id = ovParent;
      const res = await api('POST', `/api/playbooks/${encodeURIComponent(pb.id)}/launch`, body);
      dlg.close();
      const count = (res.children || []).length + (res.synthesis ? 1 : 0);
      showToast(`Started ${pb.name} (${count} linked step${count === 1 ? '' : 's'})`);
      await refreshAll();
      if (res.parent_id && openTaskDetail) await openTaskDetail(res.parent_id);
    } catch (err) { if (statusEl) statusEl.textContent = err.message; }
  });

  return { openPlaybooksDialog, loadPlaybooks, renderInlineShowcase, getPlaybooks: () => playbooks };
}
