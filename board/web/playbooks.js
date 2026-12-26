// Zero-build ES module for One-Click Swarm Playbooks (no top-level imports so Node can test renderTemplatePreview directly).

const TEMPLATE_VAR_RE = /\{\{\s*([a-zA-Z0-9_-]+)\s*\}\}/g;
const CAT_OPTS = ['operations', 'engineering', 'research', 'general'];
const MODEL_OPTS = ['auto', 'fast', 'standard', 'deep'];
const THINK_OPTS = ['auto', 'low', 'medium', 'high'];
const TIER_LABELS = [
  ['notify', 'Auto — notify when done'],
  ['gate', 'Needs my approval'],
  ['pair', 'Double-check (2 helpers)'],
  ['silent', 'Quiet — finish silently'],
];
const PRIO_LABELS = [[5, 'Urgent (5)'], [4, 'High (4)'], [3, 'Medium-High (3)'], [2, 'Normal (2)'], [1, 'Low (1)'], [0, 'Backlog (0)']];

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

const slugify = (s, fallback = '') => String(s || '')
  .toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 48) || fallback;

function hasCycle(steps) {
  const byKey = new Map(steps.map((s) => [s.key, s.depends_on_steps || []]));
  const state = new Map();
  const visit = (k) => {
    if (state.get(k) === 1) return true;
    if (state.get(k) === 2) return false;
    state.set(k, 1);
    for (const d of byKey.get(k) || []) { if (byKey.has(d) && visit(d)) return true; }
    state.set(k, 2);
    return false;
  };
  return steps.some((s) => visit(s.key));
}

export function initPlaybooks(deps) {
  const {
    api, esc, showToast, refreshAll, openTaskDetail, getIsAdmin, getIsAdvisor,
    laneDisplayName = (s) => s,
    buildLaneSelectHtml = (lanes, _t, _w, sel) => (lanes || []).map((l) => `<option value="${esc(l.name)}"${l.name === sel ? ' selected' : ''}>${esc(l.display_name || l.name)}</option>`).join(''),
    formatTier = (t) => ({ label: t, tone: t === 'gate' ? 'warn' : (t === 'pair' ? 'pair' : '') }),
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
  let editor = null;
  let lastFocusInput = null;
  let confirmDeleteId = '';

  const currentPlaybook = () => playbooks.find((p) => p.id === selectedId) || null;
  const laneSelect = (sel, opts = {}) => buildLaneSelectHtml(getCurrentLanes(), getCurrentTasks(), getCurrentWorkers(), sel, opts);
  const simpleOpts = (list, sel) => list.map(([v, l]) => `<option value="${esc(v)}"${String(v) === String(sel) ? ' selected' : ''}>${esc(l)}</option>`).join('');
  const valOpts = (vals, sel) => vals.map((v) => `<option value="${esc(v)}"${v === sel ? ' selected' : ''}>${esc(v)}</option>`).join('');

  function collectParamValues() {
    const out = { date: new Date().toISOString().slice(0, 10) };
    detail?.querySelectorAll('[data-pb-param]').forEach((el) => { out[el.dataset.pbParam] = el.value.trim(); });
    const ovRole = $('pb-ov-role')?.value.trim();
    const ovRepo = $('pb-ov-repo')?.value.trim();
    if (ovRole) out.role = ovRole;
    if (ovRepo) out.repo = ovRepo;
    return out;
  }

  function showBrowseView() {
    editor = null;
    if (browseView) browseView.hidden = false;
    if (builderBox) builderBox.hidden = true;
    if (backBtn) backBtn.hidden = true;
    if (newBtn) newBtn.hidden = !getIsAdmin();
    if (titleHead) titleHead.textContent = 'Playbooks';
  }

  function initEditorState(mode, pb = null) {
    const lanes = getCurrentLanes();
    const defLane = (lanes.find((l) => l.name === pb?.default_role)?.name) || lanes[0]?.name || 'general';
    if (mode === 'create' || !pb) {
      return {
        mode: 'create', id: '', idTouched: false, name: '', category: 'operations',
        default_role: defLane, default_priority: 3, description: '',
        title_template: '{{subject}}', titleTouched: false,
        params: [{ name: 'subject', label: 'Topic / Subject', placeholder: 'e.g. Spring price list', required: true, keyTouched: true }],
        steps: [
          { key: 'plan', keyTouched: true, title: 'Plan: {{subject}}', role: '', tier: 'notify', body: '', depends_on_steps: [], model_tier: 'auto', thinking_level: 'auto' },
          { key: 'execute', keyTouched: true, title: 'Execute: {{subject}}', role: '', tier: 'notify', body: '', depends_on_steps: ['plan'], model_tier: 'auto', thinking_level: 'auto' },
        ],
        hasSynth: false,
        synthesis: { title: 'Summary: {{subject}}', role: '', tier: 'gate', model_tier: 'deep', thinking_level: 'high' },
      };
    }
    const isDup = mode === 'duplicate';
    const baseId = isDup ? `${pb.id}-custom` : pb.id;
    let uniqueId = baseId;
    if (isDup) {
      let n = 2;
      while (playbooks.some((x) => x.id === uniqueId)) uniqueId = `${baseId}-${n++}`;
    }
    return {
      mode, id: uniqueId, idTouched: true, name: isDup ? `${pb.name} (Copy)` : (pb.name || pb.id),
      category: pb.category || 'general', default_role: pb.default_role || defLane,
      default_priority: Number(pb.default_priority ?? 3), description: pb.description || '',
      title_template: pb.title_template || pb.name || '', titleTouched: true,
      params: (pb.params || []).map((p) => ({ name: p.name, label: p.label || p.name, placeholder: p.placeholder || '', required: Boolean(p.required), keyTouched: true })),
      steps: (pb.steps || []).map((s) => ({
        key: s.key, keyTouched: true, title: s.title || '', role: s.role || '', tier: s.tier || 'notify',
        body: s.body || '', depends_on_steps: Array.isArray(s.depends_on_steps) ? [...s.depends_on_steps] : [],
        model_tier: s.model_tier || 'auto', thinking_level: s.thinking_level || 'auto',
      })),
      hasSynth: Boolean(pb.synthesis),
      synthesis: {
        title: pb.synthesis?.title || 'Synthesize results', role: pb.synthesis?.role || '',
        tier: pb.synthesis?.tier || 'notify', model_tier: pb.synthesis?.model_tier || 'deep',
        thinking_level: pb.synthesis?.thinking_level || 'high',
      },
    };
  }

  function showEditorView(mode, pb = null) {
    editor = initEditorState(mode, pb);
    lastFocusInput = null;
    if (browseView) browseView.hidden = true;
    if (builderBox) builderBox.hidden = false;
    if (backBtn) backBtn.hidden = false;
    if (newBtn) newBtn.hidden = true;
    if (titleHead) {
      titleHead.textContent = mode === 'edit' ? `Edit Playbook: ${pb.name}` : (mode === 'duplicate' ? 'Duplicate & Customize' : 'New Playbook');
    }
    renderEditor();
  }

  function renderDagPreview() {
    const pb = currentPlaybook();
    const dagWrap = $('pb-dag-preview');
    const titlePrev = $('pb-title-preview');
    if (!pb || !dagWrap) return;
    const vals = collectParamValues();
    const mode = getViewMode();
    const lanes = getCurrentLanes();
    const stepTitles = new Map((pb.steps || []).map((s) => [s.key, renderTemplatePreview(s.title, vals)]));
    if (titlePrev) titlePrev.textContent = renderTemplatePreview(pb.title_template || pb.name, vals);
    const stepsHtml = (pb.steps || []).map((st, idx) => {
      const tFmt = formatTier(st.tier || 'notify', mode);
      const depList = Array.isArray(st.depends_on_steps) ? st.depends_on_steps : [];
      const depLabel = depList.length ? `After: ${depList.map((k) => stepTitles.get(k) || k).join(', ')}` : 'Starts first';
      const roleVal = laneDisplayName(renderTemplatePreview(st.role || pb.default_role || 'general', vals), lanes);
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
          return `<div class="pb-step pb-step-synth">
            <div class="pb-step-head">
              <span class="pill" data-tone="pair">Wrap-up · after all steps</span>
              <span class="pill"${sf.tone ? ` data-tone="${esc(sf.tone)}"` : ''}>${esc(sf.label)}</span>
              ${mode === 'engineer' ? `<span class="pill">${esc(pb.synthesis.model_tier || 'deep')}/${esc(pb.synthesis.thinking_level || 'high')}</span>` : ''}
            </div>
            <div class="pb-step-title">${esc(renderTemplatePreview(pb.synthesis.title || 'Wrap up results', vals))}</div>
          </div>`;
        })()
      : '';
    dagWrap.innerHTML = stepsHtml + synthHtml;
  }

  function renderGrid() {
    if (!grid) return;
    if (!playbooks.length) {
      grid.innerHTML = '<p class="desc" style="margin:0">No playbooks yet. Click "+ New Playbook" to create one.</p>';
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
    if (launchBtn) launchBtn.disabled = Boolean(getIsAdvisor && getIsAdvisor());
    const paramFields = (pb.params || []).map((p) => {
      const isRole = p.name === 'role';
      return `<div class="field">
        <label for="pb-p-${esc(p.name)}">${esc(p.label || p.name)}${p.required ? ' *' : ''}</label>
        <input id="pb-p-${esc(p.name)}" data-pb-param="${esc(p.name)}" value="${esc(p.default || '')}" placeholder="${esc(p.placeholder || '')}"${isRole ? ' list="lanes-datalist"' : ''}${p.required ? ' required' : ''}>
      </div>`;
    }).join('');
    let actionBtns = '';
    if (getIsAdmin()) {
      actionBtns = pb.builtin
        ? `<button type="button" class="btn btn-sm" data-pb-dup="${esc(pb.id)}">Duplicate &amp; Customize</button>`
        : `<button type="button" class="btn btn-sm" data-pb-edit="${esc(pb.id)}">Edit</button>
           <button type="button" class="btn btn-sm" data-pb-dup="${esc(pb.id)}">Duplicate</button>
           <button type="button" class="btn btn-sm btn-danger" data-pb-delete="${esc(pb.id)}">${confirmDeleteId === pb.id ? 'Confirm Delete' : 'Delete'}</button>`;
    }
    detail.innerHTML = `
      <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:0.5rem">
        <div>
          <strong style="font-size:0.96rem">${esc(pb.name)}</strong>
          <div class="desc" id="pb-title-preview" style="font-size:0.8rem"></div>
        </div>
        <div style="display:flex;gap:0.35rem;flex-wrap:wrap">${actionBtns}</div>
      </div>
      ${paramFields ? `<div class="grid-2">${paramFields}</div>` : ''}
      <details class="eng-details">
        <summary>Optional overrides (department, urgency, repo, parent)</summary>
        <div class="grid-2 eng-details-body" style="margin-top:0.5rem">
          <div class="field"><label for="pb-ov-role">Override Department</label><select id="pb-ov-role">${laneSelect('', { includeAllOption: true, allLabel: `Use default (${laneDisplayName(pb.default_role || 'general', getCurrentLanes())})` })}</select></div>
          <div class="field"><label for="pb-ov-prio">Urgency</label><select id="pb-ov-prio"><option value="">Use default</option>${simpleOpts(PRIO_LABELS, '')}</select></div>
          <div class="field"><label for="pb-ov-repo">Override Repo</label><input id="pb-ov-repo" placeholder="${esc(pb.default_repo || 'optional')}"></div>
          <div class="field"><label for="pb-ov-parent">Attach to Parent ID</label><input id="pb-ov-parent" placeholder="optional task id"></div>
        </div>
      </details>
      <div style="display:grid;gap:0.35rem">
        <strong style="font-size:0.78rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.04em">Workflow Preview</strong>
        <div id="pb-dag-preview" class="pb-dag"></div>
      </div>
    `;
    renderDagPreview();
  }

  function paramChipsHtml() {
    const vars = (editor?.params || []).map((p) => p.name).filter(Boolean);
    if (!vars.length) return '';
    return `<div class="pb-var-chips"><span>Insert:</span>${vars.map((v) => `<button type="button" class="pb-var-chip" data-pbe-insert="{{${esc(v)}}}">{{${esc(v)}}}</button>`).join('')}</div>`;
  }

  function renderEditor() {
    if (!builderBox || !editor) return;
    const engOpen = getViewMode() === 'engineer';
    const paramRows = editor.params.map((p, i) => `
      <div class="pb-param-row">
        <input type="text" data-pbe-param-lbl="${i}" value="${esc(p.label)}" placeholder="Field label (e.g. Client Name)" aria-label="Field label">
        <input type="text" data-pbe-param-ph="${i}" value="${esc(p.placeholder)}" placeholder="Placeholder hint" aria-label="Placeholder">
        <label class="pb-inline-chk"><input type="checkbox" data-pbe-param-req="${i}"${p.required ? ' checked' : ''}> Required</label>
        <button type="button" class="btn btn-sm btn-danger" data-pbe-param-rm="${i}" aria-label="Remove field">×</button>
      </div>`).join('') || '<p class="desc" style="margin:0">No fill-in fields yet (optional).</p>';

    const stepCards = editor.steps.map((st, idx) => {
      const otherChecks = editor.steps
        .map((other, oi) => (oi === idx ? '' : `<label class="pb-dep-chk"><input type="checkbox" data-pbe-step-dep="${idx}" value="${esc(other.key)}"${st.depends_on_steps.includes(other.key) ? ' checked' : ''}> ${esc(oi + 1)}. ${esc(other.title || other.key)}</label>`))
        .filter(Boolean).join('');
      return `<div class="pb-step-card">
        <div class="pb-step-card-head">
          <span class="pill">Step ${idx + 1}</span>
          <div style="display:flex;gap:0.3rem">
            <button type="button" class="btn btn-sm" data-pbe-step-up="${idx}"${idx === 0 ? ' disabled' : ''} aria-label="Move step up">↑</button>
            <button type="button" class="btn btn-sm" data-pbe-step-dn="${idx}"${idx === editor.steps.length - 1 ? ' disabled' : ''} aria-label="Move step down">↓</button>
            <button type="button" class="btn btn-sm btn-danger" data-pbe-step-rm="${idx}" aria-label="Remove step">Remove</button>
          </div>
        </div>
        <div class="field">
          <label>Step Title *</label>
          <input type="text" data-pbe-step-title="${idx}" value="${esc(st.title)}" placeholder="e.g. Draft options for {{subject}}" required>
        </div>
        <div class="grid-2">
          <div class="field">
            <label>Department</label>
            <select data-pbe-step-role="${idx}">${laneSelect(st.role, { includeAllOption: true, allLabel: 'Use playbook default' })}</select>
          </div>
          <div class="field">
            <label>Approval</label>
            <select data-pbe-step-tier="${idx}">${simpleOpts(TIER_LABELS, st.tier)}</select>
          </div>
        </div>
        ${otherChecks ? `<div class="field"><label>Runs after (optional)</label><div class="pb-dep-checks">${otherChecks}</div></div>` : ''}
        <div class="field">
          <label>Instructions (optional)</label>
          <textarea rows="2" data-pbe-step-body="${idx}" placeholder="Guidance for the helper handling this step…">${esc(st.body)}</textarea>
        </div>
        <details class="eng-details"${engOpen ? ' open' : ''}>
          <summary>Technical Options (step key, model, thinking)</summary>
          <div class="pb-tech-grid">
            <div class="field"><label>Step Key</label><input class="mono" data-pbe-step-key="${idx}" value="${esc(st.key)}"></div>
            <div class="field"><label>Model Tier</label><select data-pbe-step-model="${idx}">${valOpts(MODEL_OPTS, st.model_tier)}</select></div>
            <div class="field"><label>Thinking Level</label><select data-pbe-step-think="${idx}">${valOpts(THINK_OPTS, st.thinking_level)}</select></div>
          </div>
        </details>
      </div>`;
    }).join('');

    builderBox.innerHTML = `<form id="pb-builder-form" class="pb-editor">
      <div class="pb-editor-sec">
        <div class="grid-2">
          <div class="field"><label for="pb-e-name">Playbook Name *</label><input id="pb-e-name" value="${esc(editor.name)}" required placeholder="e.g. Monthly Vendor Review"></div>
          <div class="field"><label for="pb-e-id">Slug ID ${editor.mode === 'edit' ? '(locked)' : '*'}</label><input id="pb-e-id" class="mono" value="${esc(editor.id)}"${editor.mode === 'edit' ? ' readonly' : ''} required placeholder="e.g. monthly-vendor-review"></div>
          <div class="field"><label for="pb-e-cat">Category</label><select id="pb-e-cat">${valOpts(CAT_OPTS, editor.category)}</select></div>
          <div class="field"><label for="pb-e-role">Default Department</label><select id="pb-e-role">${laneSelect(editor.default_role, { showUnused: true })}</select></div>
          <div class="field"><label for="pb-e-prio">Default Urgency</label><select id="pb-e-prio">${simpleOpts(PRIO_LABELS, editor.default_priority)}</select></div>
          <div class="field"><label for="pb-e-tmpl">Parent Card Title</label><input id="pb-e-tmpl" value="${esc(editor.title_template)}" placeholder="e.g. Review: {{subject}}"></div>
        </div>
        <div class="field"><label for="pb-e-desc">Short Description</label><input id="pb-e-desc" value="${esc(editor.description)}" placeholder="What this workflow helps you accomplish"></div>
        ${paramChipsHtml()}
      </div>
      <div class="pb-editor-sec">
        <div class="pb-sec-head"><strong>Fill-In Fields</strong><button type="button" class="btn btn-sm" id="pbe-add-param">+ Add Field</button></div>
        ${paramRows}
      </div>
      <div class="pb-editor-sec">
        <div class="pb-sec-head"><strong>Steps (${editor.steps.length})</strong><button type="button" class="btn btn-sm" id="pbe-add-step">+ Add Step</button></div>
        ${stepCards}
      </div>
      <div class="pb-editor-sec">
        <label class="pb-inline-chk"><strong><input type="checkbox" id="pbe-has-synth"${editor.hasSynth ? ' checked' : ''}> Add a final wrap-up step after all steps finish</strong></label>
        ${editor.hasSynth ? `<div class="grid-2" style="margin-top:0.4rem">
          <div class="field"><label for="pbe-synth-title">Wrap-up Title</label><input id="pbe-synth-title" value="${esc(editor.synthesis.title)}" placeholder="Summary: {{subject}}"></div>
          <div class="field"><label for="pbe-synth-role">Department</label><select id="pbe-synth-role">${laneSelect(editor.synthesis.role, { includeAllOption: true, allLabel: 'Use playbook default' })}</select></div>
          <div class="field"><label for="pbe-synth-tier">Approval</label><select id="pbe-synth-tier">${simpleOpts(TIER_LABELS, editor.synthesis.tier)}</select></div>
          ${engOpen ? `<div class="field"><label for="pbe-synth-model">Model / Thinking</label><div style="display:flex;gap:0.4rem"><select id="pbe-synth-model">${valOpts(MODEL_OPTS, editor.synthesis.model_tier)}</select><select id="pbe-synth-think">${valOpts(THINK_OPTS, editor.synthesis.thinking_level)}</select></div></div>` : ''}
        </div>` : ''}
      </div>
      <div class="modal-foot" style="padding:0;border:0">
        <span id="pb-b-status" class="mono" style="font-size:0.76rem;color:var(--danger)"></span>
        <div style="display:flex;gap:0.45rem;flex-wrap:wrap">
          <button type="button" class="btn" id="pbe-cancel">Cancel</button>
          <button type="submit" class="btn btn-primary">${editor.mode === 'edit' ? 'Save Changes' : 'Create Playbook'}</button>
        </div>
      </div>
    </form>`;
    bindEditorEvents();
  }

  function bindEditorEvents() {
    const form = $('pb-builder-form');
    if (!form || !editor) return;
    form.addEventListener('focusin', (e) => {
      if (e.target.matches('input[type="text"], input:not([type]), textarea') && !e.target.readOnly) lastFocusInput = e.target;
    });
    $('pb-e-name')?.addEventListener('input', (e) => {
      editor.name = e.target.value;
      if (!editor.idTouched && editor.mode !== 'edit') {
        editor.id = slugify(editor.name);
        if ($('pb-e-id')) $('pb-e-id').value = editor.id;
      }
      if (!editor.titleTouched) {
        const firstP = editor.params[0]?.name;
        editor.title_template = firstP ? `${editor.name}: {{${firstP}}}` : editor.name;
        if ($('pb-e-tmpl')) $('pb-e-tmpl').value = editor.title_template;
      }
    });
    $('pb-e-id')?.addEventListener('input', (e) => { editor.id = e.target.value; editor.idTouched = true; });
    $('pb-e-cat')?.addEventListener('change', (e) => { editor.category = e.target.value; });
    $('pb-e-role')?.addEventListener('change', (e) => { editor.default_role = e.target.value; });
    $('pb-e-prio')?.addEventListener('change', (e) => { editor.default_priority = Number(e.target.value); });
    $('pb-e-tmpl')?.addEventListener('input', (e) => { editor.title_template = e.target.value; editor.titleTouched = true; });
    $('pb-e-desc')?.addEventListener('input', (e) => { editor.description = e.target.value; });
    $('pbe-has-synth')?.addEventListener('change', (e) => { editor.hasSynth = e.target.checked; renderEditor(); });
    $('pbe-synth-title')?.addEventListener('input', (e) => { editor.synthesis.title = e.target.value; });
    $('pbe-synth-role')?.addEventListener('change', (e) => { editor.synthesis.role = e.target.value; });
    $('pbe-synth-tier')?.addEventListener('change', (e) => { editor.synthesis.tier = e.target.value; });
    $('pbe-synth-model')?.addEventListener('change', (e) => { editor.synthesis.model_tier = e.target.value; });
    $('pbe-synth-think')?.addEventListener('change', (e) => { editor.synthesis.thinking_level = e.target.value; });
    $('pbe-cancel')?.addEventListener('click', showBrowseView);
    $('pbe-add-param')?.addEventListener('click', () => {
      editor.params.push({ name: `field_${editor.params.length + 1}`, label: '', placeholder: '', required: false, keyTouched: false });
      renderEditor();
    });
    $('pbe-add-step')?.addEventListener('click', () => {
      const n = editor.steps.length + 1;
      editor.steps.push({ key: `step-${n}`, keyTouched: false, title: '', role: '', tier: 'notify', body: '', depends_on_steps: [], model_tier: 'auto', thinking_level: 'auto' });
      renderEditor();
    });
    form.querySelectorAll('[data-pbe-insert]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const token = btn.dataset.pbeInsert;
        const target = lastFocusInput && form.contains(lastFocusInput) ? lastFocusInput : $('pb-e-tmpl');
        if (!target) return;
        const start = target.selectionStart ?? target.value.length;
        const end = target.selectionEnd ?? target.value.length;
        target.value = target.value.slice(0, start) + token + target.value.slice(end);
        target.focus();
        target.dispatchEvent(new Event('input', { bubbles: true }));
      });
    });
    form.querySelectorAll('[data-pbe-param-lbl]').forEach((el) => el.addEventListener('input', () => {
      const p = editor.params[Number(el.dataset.pbeParamLbl)];
      p.label = el.value;
      if (!p.keyTouched) p.name = slugify(el.value, 'field').replace(/-/g, '_');
    }));
    form.querySelectorAll('[data-pbe-param-ph]').forEach((el) => el.addEventListener('input', () => { editor.params[Number(el.dataset.pbeParamPh)].placeholder = el.value; }));
    form.querySelectorAll('[data-pbe-param-req]').forEach((el) => el.addEventListener('change', () => { editor.params[Number(el.dataset.pbeParamReq)].required = el.checked; }));
    form.querySelectorAll('[data-pbe-param-rm]').forEach((el) => el.addEventListener('click', () => { editor.params.splice(Number(el.dataset.pbeParamRm), 1); renderEditor(); }));
    form.querySelectorAll('[data-pbe-step-title]').forEach((el) => el.addEventListener('input', () => {
      const st = editor.steps[Number(el.dataset.pbeStepTitle)];
      st.title = el.value;
      if (!st.keyTouched) st.key = slugify(el.value.replace(TEMPLATE_VAR_RE, ''), `step-${Number(el.dataset.pbeStepTitle) + 1}`);
    }));
    form.querySelectorAll('[data-pbe-step-key]').forEach((el) => el.addEventListener('input', () => {
      const idx = Number(el.dataset.pbeStepKey);
      const oldKey = editor.steps[idx].key;
      const newKey = slugify(el.value, oldKey);
      editor.steps[idx].key = newKey;
      editor.steps[idx].keyTouched = true;
      editor.steps.forEach((s) => { s.depends_on_steps = s.depends_on_steps.map((d) => (d === oldKey ? newKey : d)); });
    }));
    form.querySelectorAll('[data-pbe-step-role]').forEach((el) => el.addEventListener('change', () => { editor.steps[Number(el.dataset.pbeStepRole)].role = el.value; }));
    form.querySelectorAll('[data-pbe-step-tier]').forEach((el) => el.addEventListener('change', () => { editor.steps[Number(el.dataset.pbeStepTier)].tier = el.value; }));
    form.querySelectorAll('[data-pbe-step-body]').forEach((el) => el.addEventListener('input', () => { editor.steps[Number(el.dataset.pbeStepBody)].body = el.value; }));
    form.querySelectorAll('[data-pbe-step-model]').forEach((el) => el.addEventListener('change', () => { editor.steps[Number(el.dataset.pbeStepModel)].model_tier = el.value; }));
    form.querySelectorAll('[data-pbe-step-think]').forEach((el) => el.addEventListener('change', () => { editor.steps[Number(el.dataset.pbeStepThink)].thinking_level = el.value; }));
    form.querySelectorAll('[data-pbe-step-dep]').forEach((el) => el.addEventListener('change', () => {
      const st = editor.steps[Number(el.dataset.pbeStepDep)];
      const dep = el.value;
      st.depends_on_steps = el.checked ? [...new Set([...st.depends_on_steps, dep])] : st.depends_on_steps.filter((d) => d !== dep);
    }));
    form.querySelectorAll('[data-pbe-step-up]').forEach((el) => el.addEventListener('click', () => {
      const i = Number(el.dataset.pbeStepUp);
      if (i > 0) { [editor.steps[i - 1], editor.steps[i]] = [editor.steps[i], editor.steps[i - 1]]; renderEditor(); }
    }));
    form.querySelectorAll('[data-pbe-step-dn]').forEach((el) => el.addEventListener('click', () => {
      const i = Number(el.dataset.pbeStepDn);
      if (i < editor.steps.length - 1) { [editor.steps[i], editor.steps[i + 1]] = [editor.steps[i + 1], editor.steps[i]]; renderEditor(); }
    }));
    form.querySelectorAll('[data-pbe-step-rm]').forEach((el) => el.addEventListener('click', () => {
      if (editor.steps.length <= 1) { showToast('At least one step is required.'); return; }
      const idx = Number(el.dataset.pbeStepRm);
      const removedKey = editor.steps[idx].key;
      editor.steps.splice(idx, 1);
      editor.steps.forEach((s) => { s.depends_on_steps = s.depends_on_steps.filter((d) => d !== removedKey); });
      renderEditor();
    }));

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const bStatus = $('pb-b-status');
      if (bStatus) bStatus.textContent = '';
      const cleanId = slugify(editor.id);
      if (!editor.name.trim()) { if (bStatus) bStatus.textContent = 'Playbook name is required.'; return; }
      if (!cleanId) { if (bStatus) bStatus.textContent = 'Valid slug ID is required.'; return; }
      if (!editor.steps.length) { if (bStatus) bStatus.textContent = 'Add at least one step.'; return; }
      const seenKeys = new Set();
      const cleanSteps = [];
      for (let i = 0; i < editor.steps.length; i++) {
        const s = editor.steps[i];
        const key = slugify(s.key || s.title, `step-${i + 1}`);
        if (seenKeys.has(key)) { if (bStatus) bStatus.textContent = `Duplicate step key "${key}". Open Technical Options to rename it.`; return; }
        seenKeys.add(key);
        cleanSteps.push({
          key, title: s.title.trim(), role: s.role || '', tier: s.tier || 'notify',
          body: s.body.trim(), depends_on_steps: s.depends_on_steps.filter((d) => d !== key),
          model_tier: s.model_tier || 'auto', thinking_level: s.thinking_level || 'auto',
        });
      }
      if (hasCycle(cleanSteps)) { if (bStatus) bStatus.textContent = 'Steps cannot depend on each other in a loop.'; return; }
      const payload = {
        name: editor.name.trim(), category: editor.category, description: editor.description.trim(),
        default_role: editor.default_role || 'general', default_priority: Number(editor.default_priority ?? 3),
        title_template: editor.title_template.trim() || editor.name.trim(),
        params: editor.params.filter((p) => p.label.trim() || p.name.trim()).map((p) => ({
          name: slugify(p.name || p.label, 'field').replace(/-/g, '_'),
          label: p.label.trim() || p.name, placeholder: p.placeholder.trim(), required: Boolean(p.required),
        })),
        steps: cleanSteps,
        synthesis: editor.hasSynth ? {
          title: editor.synthesis.title.trim() || 'Wrap up results', role: editor.synthesis.role || '',
          tier: editor.synthesis.tier || 'notify', model_tier: editor.synthesis.model_tier || 'deep',
          thinking_level: editor.synthesis.thinking_level || 'high',
        } : null,
      };
      try {
        const res = editor.mode === 'edit'
          ? await api('PATCH', `/api/playbooks/${encodeURIComponent(cleanId)}`, payload)
          : await api('POST', '/api/playbooks', { id: cleanId, ...payload });
        selectedId = res.playbook?.id || cleanId;
        showToast(editor.mode === 'edit' ? `Saved ${selectedId}` : `Created ${selectedId}`);
        showBrowseView();
        await loadPlaybooks();
      } catch (err) {
        if (bStatus) bStatus.textContent = err.message;
      }
    });
  }

  async function loadPlaybooks() {
    const res = await api('GET', '/api/playbooks');
    playbooks = Array.isArray(res.playbooks) ? res.playbooks : [];
    if (!playbooks.some((p) => p.id === selectedId)) selectedId = playbooks[0]?.id || '';
    renderGrid();
    renderDetail();
  }

  async function openPlaybooksDialog() {
    if (!dlg) return;
    if (statusEl) statusEl.textContent = '';
    confirmDeleteId = '';
    showBrowseView();
    if (grid) grid.innerHTML = '<p class="desc" style="margin:0">Loading playbooks…</p>';
    dlg.showModal();
    try { await loadPlaybooks(); } catch (err) { if (grid) grid.innerHTML = `<p style="color:var(--danger);margin:0">${esc(err.message)}</p>`; }
  }

  $('btn-playbooks')?.addEventListener('click', openPlaybooksDialog);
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
      showToast(`Launched ${pb.name} (${count} card${count === 1 ? '' : 's'})`);
      await refreshAll();
      if (res.parent_id && openTaskDetail) await openTaskDetail(res.parent_id);
    } catch (err) { if (statusEl) statusEl.textContent = err.message; }
  });

  return { openPlaybooksDialog };
}
