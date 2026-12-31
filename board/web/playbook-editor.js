// Zero-build ES module for Playbook visual step builder & editor form.

const TEMPLATE_VAR_RE = /\{\{\s*([a-zA-Z0-9_-]+)\s*\}\}/g;
const CAT_OPTS = ['operations', 'engineering', 'research', 'general'];
const MODEL_OPTS = ['auto', 'fast', 'standard', 'deep'];
const THINK_OPTS = ['auto', 'low', 'medium', 'high'];
export const PLAYBOOK_TIER_LABELS = [
  ['notify', 'Auto — finish & notify me'],
  ['review', 'Review Result — run now, pause before Done'],
  ['pair', 'Double-Check — two helpers must agree'],
  ['gate', 'Ask Before Starting — pause before running'],
  ['silent', 'Quiet — finish silently'],
];
export const PLAYBOOK_PRIO_LABELS = [
  [5, 'Urgent (5)'], [4, 'High (4)'], [3, 'Medium-High (3)'],
  [2, 'Normal (2)'], [1, 'Low (1)'], [0, 'Backlog (0)'],
];

export const slugifyPlaybook = (s, fallback = '') => String(s || '')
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

export function createPlaybookEditor(ctx) {
  const {
    api, esc, showToast, getViewMode, getCurrentLanes,
    laneSelect, getPlaybooks, onSaved, onCancel, builderBox, titleHead,
  } = ctx;
  const $ = (id) => document.getElementById(id);
  const simpleOpts = (list, sel) => list.map(([v, l]) => `<option value="${esc(v)}"${String(v) === String(sel) ? ' selected' : ''}>${esc(l)}</option>`).join('');
  const valOpts = (vals, sel) => vals.map((v) => `<option value="${esc(v)}"${v === sel ? ' selected' : ''}>${esc(v)}</option>`).join('');

  let editor = null;
  let lastFocusInput = null;

  function initState(mode, pb = null) {
    const lanes = getCurrentLanes();
    const covered = lanes.find((l) => Number(l.online_workers || 0) > 0);
    const defLane = (lanes.find((l) => l.name === pb?.default_role)?.name) || covered?.name || lanes[0]?.name || 'general';
    if (mode === 'create' || !pb) {
      return {
        mode: 'create', id: '', idTouched: false, name: '', category: 'operations',
        default_role: defLane, default_priority: 3, description: '',
        title_template: '{{subject}}', titleTouched: false,
        params: [{ name: 'subject', label: 'Topic / Subject', placeholder: 'e.g. Spring price list', required: true, keyTouched: true }],
        steps: [
          { key: 'plan', keyTouched: true, title: 'Research & plan: {{subject}}', role: '', tier: 'notify', body: '', depends_on_steps: [], model_tier: 'auto', thinking_level: 'auto' },
          { key: 'draft', keyTouched: true, title: 'Draft deliverable: {{subject}}', role: '', tier: 'review', body: '', depends_on_steps: ['plan'], model_tier: 'auto', thinking_level: 'auto' },
        ],
        hasSynth: false,
        synthesis: { title: 'Final package: {{subject}}', role: '', tier: 'review', model_tier: 'deep', thinking_level: 'high' },
      };
    }
    const isDup = mode === 'duplicate';
    const baseId = isDup ? `${pb.id}-custom` : pb.id;
    let uniqueId = baseId;
    if (isDup) {
      let n = 2;
      const all = getPlaybooks();
      while (all.some((x) => x.id === uniqueId)) uniqueId = `${baseId}-${n++}`;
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
        tier: pb.synthesis?.tier || 'review', model_tier: pb.synthesis?.model_tier || 'deep',
        thinking_level: pb.synthesis?.thinking_level || 'high',
      },
    };
  }

  function paramChipsHtml() {
    const vars = (editor?.params || []).map((p) => p.name).filter(Boolean);
    if (!vars.length) return '';
    return `<div class="pb-var-chips"><span>Insert:</span>${vars.map((v) => `<button type="button" class="pb-var-chip" data-pbe-insert="{{${esc(v)}}}">{{${esc(v)}}}</button>`).join('')}</div>`;
  }

  function render() {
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
        <div class="field"><label>Step Title *</label><input type="text" data-pbe-step-title="${idx}" value="${esc(st.title)}" placeholder="e.g. Draft options for {{subject}}" required></div>
        <div class="grid-2">
          <div class="field"><label>Department</label><select data-pbe-step-role="${idx}">${laneSelect(st.role, { includeAllOption: true, allLabel: 'Use playbook default' })}</select></div>
          <div class="field"><label>Oversight</label><select data-pbe-step-tier="${idx}">${simpleOpts(PLAYBOOK_TIER_LABELS, st.tier)}</select></div>
        </div>
        ${otherChecks ? `<div class="field"><label>Runs after (upstream results passed automatically)</label><div class="pb-dep-checks">${otherChecks}</div></div>` : ''}
        <div class="field"><label>Instructions (optional)</label><textarea rows="2" data-pbe-step-body="${idx}" placeholder="Guidance for the helper handling this step…">${esc(st.body)}</textarea></div>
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
          <div class="field"><label for="pb-e-prio">Default Urgency</label><select id="pb-e-prio">${simpleOpts(PLAYBOOK_PRIO_LABELS, editor.default_priority)}</select></div>
          <div class="field"><label for="pb-e-tmpl">Parent Card Title</label><input id="pb-e-tmpl" value="${esc(editor.title_template)}" placeholder="e.g. Review: {{subject}}"></div>
        </div>
        <div class="field"><label for="pb-e-desc">Short Description</label><input id="pb-e-desc" value="${esc(editor.description)}" placeholder="What this workflow helps you accomplish"></div>
        ${paramChipsHtml()}
      </div>
      <div class="pb-editor-sec"><div class="pb-sec-head"><strong>Fill-In Fields</strong><button type="button" class="btn btn-sm" id="pbe-add-param">+ Add Field</button></div>${paramRows}</div>
      <div class="pb-editor-sec"><div class="pb-sec-head"><strong>Steps (${editor.steps.length})</strong><button type="button" class="btn btn-sm" id="pbe-add-step">+ Add Step</button></div>${stepCards}</div>
      <div class="pb-editor-sec">
        <label class="pb-inline-chk"><strong><input type="checkbox" id="pbe-has-synth"${editor.hasSynth ? ' checked' : ''}> Add a final wrap-up step after all steps finish</strong></label>
        ${editor.hasSynth ? `<div class="grid-2" style="margin-top:0.4rem">
          <div class="field"><label for="pbe-synth-title">Wrap-up Title</label><input id="pbe-synth-title" value="${esc(editor.synthesis.title)}" placeholder="Summary: {{subject}}"></div>
          <div class="field"><label for="pbe-synth-role">Department</label><select id="pbe-synth-role">${laneSelect(editor.synthesis.role, { includeAllOption: true, allLabel: 'Use playbook default' })}</select></div>
          <div class="field"><label for="pbe-synth-tier">Oversight</label><select id="pbe-synth-tier">${simpleOpts(PLAYBOOK_TIER_LABELS, editor.synthesis.tier)}</select></div>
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
    bindEvents();
  }

  function bindEvents() {
    const form = $('pb-builder-form');
    if (!form || !editor) return;
    form.addEventListener('focusin', (e) => {
      if (e.target.matches('input[type="text"], input:not([type]), textarea') && !e.target.readOnly) lastFocusInput = e.target;
    });
    $('pb-e-name')?.addEventListener('input', (e) => {
      editor.name = e.target.value;
      if (!editor.idTouched && editor.mode !== 'edit') { editor.id = slugifyPlaybook(editor.name); if ($('pb-e-id')) $('pb-e-id').value = editor.id; }
      if (!editor.titleTouched) { const fp = editor.params[0]?.name; editor.title_template = fp ? `${editor.name}: {{${fp}}}` : editor.name; if ($('pb-e-tmpl')) $('pb-e-tmpl').value = editor.title_template; }
    });
    $('pb-e-id')?.addEventListener('input', (e) => { editor.id = e.target.value; editor.idTouched = true; });
    $('pb-e-cat')?.addEventListener('change', (e) => { editor.category = e.target.value; });
    $('pb-e-role')?.addEventListener('change', (e) => { editor.default_role = e.target.value; });
    $('pb-e-prio')?.addEventListener('change', (e) => { editor.default_priority = Number(e.target.value); });
    $('pb-e-tmpl')?.addEventListener('input', (e) => { editor.title_template = e.target.value; editor.titleTouched = true; });
    $('pb-e-desc')?.addEventListener('input', (e) => { editor.description = e.target.value; });
    $('pbe-has-synth')?.addEventListener('change', (e) => { editor.hasSynth = e.target.checked; render(); });
    $('pbe-synth-title')?.addEventListener('input', (e) => { editor.synthesis.title = e.target.value; });
    $('pbe-synth-role')?.addEventListener('change', (e) => { editor.synthesis.role = e.target.value; });
    $('pbe-synth-tier')?.addEventListener('change', (e) => { editor.synthesis.tier = e.target.value; });
    $('pbe-synth-model')?.addEventListener('change', (e) => { editor.synthesis.model_tier = e.target.value; });
    $('pbe-synth-think')?.addEventListener('change', (e) => { editor.synthesis.thinking_level = e.target.value; });
    $('pbe-cancel')?.addEventListener('click', () => { editor = null; onCancel(); });
    $('pbe-add-param')?.addEventListener('click', () => { editor.params.push({ name: `field_${editor.params.length + 1}`, label: '', placeholder: '', required: false, keyTouched: false }); render(); });
    $('pbe-add-step')?.addEventListener('click', () => { const n = editor.steps.length + 1; editor.steps.push({ key: `step-${n}`, keyTouched: false, title: '', role: '', tier: 'notify', body: '', depends_on_steps: [], model_tier: 'auto', thinking_level: 'auto' }); render(); });
    form.querySelectorAll('[data-pbe-insert]').forEach((btn) => btn.addEventListener('click', () => {
      const token = btn.dataset.pbeInsert;
      const target = lastFocusInput && form.contains(lastFocusInput) ? lastFocusInput : $('pb-e-tmpl');
      if (!target) return;
      const start = target.selectionStart ?? target.value.length;
      const end = target.selectionEnd ?? target.value.length;
      target.value = target.value.slice(0, start) + token + target.value.slice(end);
      target.focus();
      target.dispatchEvent(new Event('input', { bubbles: true }));
    }));
    form.querySelectorAll('[data-pbe-param-lbl]').forEach((el) => el.addEventListener('input', () => { const p = editor.params[Number(el.dataset.pbeParamLbl)]; p.label = el.value; if (!p.keyTouched) p.name = slugifyPlaybook(el.value, 'field').replace(/-/g, '_'); }));
    form.querySelectorAll('[data-pbe-param-ph]').forEach((el) => el.addEventListener('input', () => { editor.params[Number(el.dataset.pbeParamPh)].placeholder = el.value; }));
    form.querySelectorAll('[data-pbe-param-req]').forEach((el) => el.addEventListener('change', () => { editor.params[Number(el.dataset.pbeParamReq)].required = el.checked; }));
    form.querySelectorAll('[data-pbe-param-rm]').forEach((el) => el.addEventListener('click', () => { editor.params.splice(Number(el.dataset.pbeParamRm), 1); render(); }));
    form.querySelectorAll('[data-pbe-step-title]').forEach((el) => el.addEventListener('input', () => { const st = editor.steps[Number(el.dataset.pbeStepTitle)]; st.title = el.value; if (!st.keyTouched) st.key = slugifyPlaybook(el.value.replace(TEMPLATE_VAR_RE, ''), `step-${Number(el.dataset.pbeStepTitle) + 1}`); }));
    form.querySelectorAll('[data-pbe-step-key]').forEach((el) => el.addEventListener('input', () => { const idx = Number(el.dataset.pbeStepKey); const oldKey = editor.steps[idx].key; const newKey = slugifyPlaybook(el.value, oldKey); editor.steps[idx].key = newKey; editor.steps[idx].keyTouched = true; editor.steps.forEach((s) => { s.depends_on_steps = s.depends_on_steps.map((d) => (d === oldKey ? newKey : d)); }); }));
    form.querySelectorAll('[data-pbe-step-role]').forEach((el) => el.addEventListener('change', () => { editor.steps[Number(el.dataset.pbeStepRole)].role = el.value; }));
    form.querySelectorAll('[data-pbe-step-tier]').forEach((el) => el.addEventListener('change', () => { editor.steps[Number(el.dataset.pbeStepTier)].tier = el.value; }));
    form.querySelectorAll('[data-pbe-step-body]').forEach((el) => el.addEventListener('input', () => { editor.steps[Number(el.dataset.pbeStepBody)].body = el.value; }));
    form.querySelectorAll('[data-pbe-step-model]').forEach((el) => el.addEventListener('change', () => { editor.steps[Number(el.dataset.pbeStepModel)].model_tier = el.value; }));
    form.querySelectorAll('[data-pbe-step-think]').forEach((el) => el.addEventListener('change', () => { editor.steps[Number(el.dataset.pbeStepThink)].thinking_level = el.value; }));
    form.querySelectorAll('[data-pbe-step-dep]').forEach((el) => el.addEventListener('change', () => { const st = editor.steps[Number(el.dataset.pbeStepDep)]; const dep = el.value; st.depends_on_steps = el.checked ? [...new Set([...st.depends_on_steps, dep])] : st.depends_on_steps.filter((d) => d !== dep); }));
    form.querySelectorAll('[data-pbe-step-up]').forEach((el) => el.addEventListener('click', () => { const i = Number(el.dataset.pbeStepUp); if (i > 0) { [editor.steps[i - 1], editor.steps[i]] = [editor.steps[i], editor.steps[i - 1]]; render(); } }));
    form.querySelectorAll('[data-pbe-step-dn]').forEach((el) => el.addEventListener('click', () => { const i = Number(el.dataset.pbeStepDn); if (i < editor.steps.length - 1) { [editor.steps[i], editor.steps[i + 1]] = [editor.steps[i + 1], editor.steps[i]]; render(); } }));
    form.querySelectorAll('[data-pbe-step-rm]').forEach((el) => el.addEventListener('click', () => { if (editor.steps.length <= 1) { showToast('At least one step is required.'); return; } const idx = Number(el.dataset.pbeStepRm); const rk = editor.steps[idx].key; editor.steps.splice(idx, 1); editor.steps.forEach((s) => { s.depends_on_steps = s.depends_on_steps.filter((d) => d !== rk); }); render(); }));

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const bStatus = $('pb-b-status');
      if (bStatus) bStatus.textContent = '';
      const cleanId = slugifyPlaybook(editor.id);
      if (!editor.name.trim()) { if (bStatus) bStatus.textContent = 'Playbook name is required.'; return; }
      if (!cleanId) { if (bStatus) bStatus.textContent = 'Valid slug ID is required.'; return; }
      const seenKeys = new Set();
      const cleanSteps = [];
      for (let i = 0; i < editor.steps.length; i++) {
        const s = editor.steps[i];
        const key = slugifyPlaybook(s.key || s.title, `step-${i + 1}`);
        if (seenKeys.has(key)) { if (bStatus) bStatus.textContent = `Duplicate step key "${key}".`; return; }
        seenKeys.add(key);
        cleanSteps.push({ key, title: s.title.trim(), role: s.role || '', tier: s.tier || 'notify', body: s.body.trim(), depends_on_steps: s.depends_on_steps.filter((d) => d !== key), model_tier: s.model_tier || 'auto', thinking_level: s.thinking_level || 'auto' });
      }
      if (hasCycle(cleanSteps)) { if (bStatus) bStatus.textContent = 'Steps cannot depend on each other in a loop.'; return; }
      const payload = {
        name: editor.name.trim(), category: editor.category, description: editor.description.trim(),
        default_role: editor.default_role || 'general', default_priority: Number(editor.default_priority ?? 3),
        title_template: editor.title_template.trim() || editor.name.trim(),
        params: editor.params.filter((p) => p.label.trim() || p.name.trim()).map((p) => ({ name: slugifyPlaybook(p.name || p.label, 'field').replace(/-/g, '_'), label: p.label.trim() || p.name, placeholder: p.placeholder.trim(), required: Boolean(p.required) })),
        steps: cleanSteps,
        synthesis: editor.hasSynth ? { title: editor.synthesis.title.trim() || 'Wrap up results', role: editor.synthesis.role || '', tier: editor.synthesis.tier || 'review', model_tier: editor.synthesis.model_tier || 'deep', thinking_level: editor.synthesis.thinking_level || 'high' } : null,
      };
      try {
        const res = editor.mode === 'edit'
          ? await api('PATCH', `/api/playbooks/${encodeURIComponent(cleanId)}`, payload)
          : await api('POST', '/api/playbooks', { id: cleanId, ...payload });
        const savedId = res.playbook?.id || cleanId;
        showToast(editor.mode === 'edit' ? `Saved ${savedId}` : `Created ${savedId}`);
        editor = null;
        await onSaved(savedId);
      } catch (err) { if (bStatus) bStatus.textContent = err.message; }
    });
  }

  return {
    open(mode, pb = null) {
      editor = initState(mode, pb);
      lastFocusInput = null;
      if (titleHead) titleHead.textContent = mode === 'edit' ? `Edit Playbook: ${pb.name}` : (mode === 'duplicate' ? 'Duplicate & Customize' : 'New Playbook');
      render();
    },
    close() { editor = null; },
  };
}
