// Zero-build ES module for Account-First Setup Wizard, Demo/Setup Banners & Setup Card Actions.

import { esc } from '/ui-utils.js';
import { setViewMode } from '/card-ui.js';

const DEMO_AUTHORS = new Set(['business-demo', 'demo-seed']);
const SETUP_AUTHOR = 'setup-wizard';
const CLOUD_IDS = new Set(['claude-duet', 'codex-web', 'dot', 'instinct', 'grokbot', 'devin', 'copilot-cloud']);

export function parseSetupDirective(body) {
  const m = String(body || '').match(/`setup:([^`]+)`/);
  if (!m) return null;
  const raw = m[1].trim();
  if (raw === 'invite') return { kind: 'invite' };
  if (raw === 'https') return { kind: 'https' };
  if (raw === 'notifications') return { kind: 'notifications' };
  if (raw.startsWith('playbook:')) return { kind: 'playbook', playbookId: raw.slice(9).trim() || 'first-handoff' };
  if (raw.startsWith('byok:')) {
    const params = new URLSearchParams(raw.slice(5));
    return { kind: 'byok', provider: params.get('provider') || 'openrouter' };
  }
  if (raw.startsWith('connect:')) {
    const rest = raw.slice(8);
    const idx = rest.indexOf(':');
    const harness = decodeURIComponent(idx >= 0 ? rest.slice(0, idx) : rest);
    const params = new URLSearchParams(idx >= 0 ? rest.slice(idx + 1) : '');
    const roles = (params.get('roles') || 'general').split(',').map((s) => s.trim()).filter(Boolean);
    return { kind: 'connect', harness, label: params.get('label') || `${harness}-worker`, roles, lead: params.get('lead') === '1' };
  }
  return null;
}

export function initOnboarding({
  api,
  showToast,
  refreshAll,
  switchTab,
  getIsAdmin,
  getIsHuman = () => false,
  getCurrentTokens = () => [],
  getHarnessCatalog,
  openAddWorkerDialog,
  openInviteDialog,
  renderByokCard,
  openByokSection,
}) {
  const $ = (id) => document.getElementById(id);
  let catalog = null;
  let state = {
    step: 1,
    style: 'business',
    mode: 'guided',
    selectedLanes: [],
    customLane: '',
    selectedAccounts: new Set(['google_pro', 'claude_pro']),
    techSelected: new Set(),
    toolRows: [],
    includeApprover: true,
    includeNotifications: true,
    includeByok: false,
    byokProvider: 'openrouter',
  };

  async function ensureCatalog() {
    try {
      catalog = await api('GET', '/api/onboarding/catalog');
      if (catalog?.byok_providers) renderByokCard(catalog.byok_providers);
    } catch (_) {
      catalog = catalog || { style_presets: [], account_catalog: [], byok_providers: [], is_https: window.location.protocol === 'https:' };
    }
    return catalog;
  }

  function stylePreset(id) {
    return (catalog?.style_presets || []).find((s) => s.id === id) || (catalog?.style_presets || [])[0] || { id: 'business', name: 'Running a Business', lanes: [] };
  }

  function allAccountsFlat() {
    const out = [];
    for (const grp of (catalog?.account_catalog || [])) {
      for (const acct of (grp.accounts || [])) {
        out.push({ ...acct, provider: grp.provider, provider_name: grp.name });
      }
    }
    return out;
  }

  function buildRecommendedToolsFromAccounts() {
    const seen = new Map();
    let suggestByok = false;
    let byokProvider = 'openrouter';
    const laneNames = currentLaneSlugs();
    const accts = allAccountsFlat().filter((a) => state.selectedAccounts.has(a.id));
    for (const acct of accts) {
      if (acct.suggest_byok) {
        suggestByok = true;
        if (acct.id === 'deepseek_api') byokProvider = 'deepseek';
        else if (acct.id === 'ollama_local' && byokProvider === 'openrouter') byokProvider = 'ollama';
      }
      for (const t of (acct.tools || [])) {
        if (t.optional || seen.has(t.harness)) continue;
        const isLead = Boolean(t.is_lead);
        const hint = Array.isArray(t.role_hint) ? t.role_hint : [];
        const roles = isLead || hint.includes('*')
          ? ['*']
          : hint.filter((r) => laneNames.includes(r));
        seen.set(t.harness, {
          harness: t.harness,
          label: t.label || `${t.harness}-worker`,
          is_lead: isLead,
          roles: roles.length ? roles : [laneNames[0] || 'general'],
          reason: t.reason || '',
          source: acct.label,
        });
      }
    }
    return {
      tools: [...seen.values()].sort((a, b) => (a.is_lead === b.is_lead ? a.harness.localeCompare(b.harness) : (a.is_lead ? -1 : 1))),
      suggestByok,
      byokProvider,
    };
  }

  function currentLaneSlugs() {
    const base = [...state.selectedLanes];
    const extra = state.customLane.trim().toLowerCase().replace(/[^a-z0-9._-]+/g, '-').replace(/^-|-$/g, '');
    if (extra && !base.includes(extra)) base.push(extra);
    return base.length ? base : ['general'];
  }

  function syncToolRowsForStep3() {
    if (state.mode === 'guided') {
      const rec = buildRecommendedToolsFromAccounts();
      const prev = new Map(state.toolRows.map((r) => [r.harness, r]));
      state.toolRows = rec.tools.map((t) => prev.get(t.harness) || t);
      state.includeByok = state.includeByok || rec.suggestByok;
      if (rec.suggestByok) state.byokProvider = rec.byokProvider;
    } else {
      const prev = new Map(state.toolRows.map((r) => [r.harness, r]));
      const hCat = getHarnessCatalog();
      const firstLane = currentLaneSlugs()[0] || 'general';
      state.toolRows = [...state.techSelected].map((hid) => {
        if (prev.has(hid)) return prev.get(hid);
        const hDef = hCat.find((h) => h.id === hid);
        const isLead = CLOUD_IDS.has(hid) && (hid === 'claude-duet' || hid === 'dot');
        return {
          harness: hid,
          label: `${hid}-worker`,
          is_lead: isLead,
          roles: isLead ? ['*'] : [firstLane],
          reason: hDef?.desc || '',
        };
      });
    }
  }

  function renderWizard() {
    const dlg = $('onboarding-dialog');
    if (!dlg) return;
    const preset = stylePreset(state.style);
    const lanes = currentLaneSlugs();
    const recPreview = buildRecommendedToolsFromAccounts();
    const hCat = getHarnessCatalog();

    let bodyHtml = '';
    if (state.step === 1) {
      const styleCards = (catalog?.style_presets || []).map((s) => `
        <button type="button" class="ob-style-card" data-ob-style="${esc(s.id)}" aria-pressed="${state.style === s.id}">
          <strong>${esc(s.name)}</strong>
          <span>${esc(s.tagline)}</span>
        </button>`).join('');
      const laneChecks = (preset.lanes || []).map((ln) => `
        <label class="ob-check-card">
          <input type="checkbox" data-ob-lane="${esc(ln.name)}"${state.selectedLanes.includes(ln.name) ? ' checked' : ''}>
          <span><strong>${esc(ln.display_name || ln.name)}</strong>${ln.default_tier === 'gate' ? ' <span class="pill" data-tone="pair" style="font-size:0.65rem">Approval</span>' : ''}<small>${esc(ln.description || '')}</small></span>
        </label>`).join('');
      bodyHtml = `
        <p style="margin:0;font-size:0.86rem;color:var(--muted)">Pick a starting layout. We'll build real setup cards on your board so you learn by setting up your actual team.</p>
        <div class="ob-style-grid">${styleCards}</div>
        <div>
          <strong style="font-size:0.84rem;display:block;margin-bottom:0.4rem">Departments / Lanes to create</strong>
          <div class="ob-lane-grid">${laneChecks}</div>
        </div>
        <div class="field" style="max-inline-size:320px">
          <label for="ob-custom-lane">Add your own department/lane (optional)</label>
          <input id="ob-custom-lane" value="${esc(state.customLane)}" placeholder="e.g. support, finance, qa">
        </div>`;
    } else if (state.step === 2) {
      const modeBar = `
        <div class="ob-mode-bar">
          <button type="button" class="chip" data-ob-mode="guided" aria-pressed="${state.mode === 'guided'}">Start with my AI accounts (Recommended)</button>
          <button type="button" class="chip" data-ob-mode="technical" aria-pressed="${state.mode === 'technical'}">I'm technical — pick exact tools</button>
          <button type="button" class="btn btn-sm" id="ob-open-byok-link" style="margin-inline-start:auto">BYOK / OpenRouter Guide →</button>
        </div>`;
      if (state.mode === 'guided') {
        const providerHtml = (catalog?.account_catalog || []).map((grp) => `
          <div class="provider-card">
            <h4>${esc(grp.name)}</h4>
            <p>${esc(grp.tagline)}</p>
            ${(grp.accounts || []).map((a) => `
              <label class="account-opt">
                <input type="checkbox" data-ob-acct="${esc(a.id)}"${state.selectedAccounts.has(a.id) ? ' checked' : ''}>
                <span><strong>${esc(a.label)}</strong> <span class="pill" style="font-size:0.62rem;padding:0.02rem 0.35rem">${esc(a.kind)}</span><small>${esc(a.note)}</small></span>
              </label>`).join('')}
          </div>`).join('');
        const revealItems = recPreview.tools.map((t) =>
          `<li><strong>${esc(t.harness)}</strong>${t.is_lead ? ' <span class="pill" data-tone="ok" style="font-size:0.64rem">Lead Assistant</span>' : ''} — ${esc(t.reason || t.source)}</li>`
        ).join('');
        const revealBox = recPreview.tools.length
          ? `<div class="reveal-box"><strong>Recommended setup cards from your accounts:</strong><ul>${revealItems}</ul>${recPreview.suggestByok ? '<div style="font-size:0.76rem;color:var(--muted)">Includes a BYOK / OpenRouter configuration card for API or local model routing.</div>' : ''}</div>`
          : `<div class="reveal-box" style="border-color:var(--border);background:var(--surface-2)">Check any paid or API account above to see recommended helpers, or switch to technical mode to pick exact tools.</div>`;
        bodyHtml = `${modeBar}<div class="provider-grid">${providerHtml}</div>${revealBox}`;
      } else {
        const groups = [['cloud', 'Phone & Cloud Assistants'], ['cli', 'Background CLI Workers'], ['gui', 'Desktop Editors / IDEs']];
        const techHtml = groups.map(([type, lbl]) => {
          const items = hCat.filter((h) => h.type === type);
          if (!items.length) return '';
          return `<div><strong style="font-size:0.83rem;display:block;margin-bottom:0.35rem">${esc(lbl)}</strong><div class="ob-lane-grid">
            ${items.map((h) => `<label class="ob-check-card"><input type="checkbox" data-ob-tech="${esc(h.id)}"${state.techSelected.has(h.id) ? ' checked' : ''}><span><strong>${esc(h.name)}</strong><small>${esc(h.id)}</small></span></label>`).join('')}
          </div></div>`;
        }).join('');
        bodyHtml = `${modeBar}${techHtml}`;
      }
    } else {
      const rowsHtml = state.toolRows.length
        ? state.toolRows.map((row, idx) => `
          <div class="scope-row">
            <div class="scope-row-head">
              <div class="scope-row-meta">
                <strong>${esc(row.harness)}</strong>
                <input class="scope-label-input" data-ob-row-label="${idx}" value="${esc(row.label)}" aria-label="Worker label">
              </div>
              <label style="font-size:0.8rem;cursor:pointer;display:inline-flex;align-items:center;gap:0.35rem">
                <input type="checkbox" data-ob-row-lead="${idx}"${row.is_lead ? ' checked' : ''}> Lead Assistant (all lanes)
              </label>
            </div>
            <div class="scope-lanes">
              ${row.is_lead
                ? `<span class="pill" data-tone="ok">All departments — plans, delegates &amp; builds playbooks; cannot approve human gates</span>`
                : lanes.map((ln) => `<label><input type="checkbox" data-ob-row-role="${idx}" value="${esc(ln)}"${row.roles.includes(ln) ? ' checked' : ''}> ${esc(ln)}</label>`).join('')}
            </div>
          </div>`).join('')
        : `<p style="margin:0;font-size:0.83rem;color:var(--muted)">No AI tools selected yet—your setup board will still include Owner Approve key, phone alerts, and your first real task.</p>`;
      const needsHttps = !catalog?.is_https && state.toolRows.some((r) => CLOUD_IDS.has(r.harness));
      const alreadyHuman = Boolean(getIsHuman && getIsHuman());
      const humanCount = (getCurrentTokens() || []).filter((t) => t.human).length;
      const approverLabel = alreadyHuman
        ? `✓ You're already signed in as an Owner Approver${humanCount > 1 ? ` (${humanCount} people on team)` : ''} — check only to add a card for another device or teammate`
        : 'Set up your Owner Approver key (recommended so agents can never approve their own gates)';
      bodyHtml = `
        <p style="margin:0;font-size:0.84rem;color:var(--muted)">Recommended: mark <strong>1 Lead Assistant</strong> (yes, you can mark <strong>multiple Leads</strong>—like Claude on your phone and Antigravity on your laptop!) plus <strong>at least 1 Helper</strong> to draft and review work. You can add more helpers anytime.</p>
        <div class="scope-list">${rowsHtml}</div>
        ${needsHttps ? '<div class="reveal-box" style="border-color:color-mix(in srgb,var(--warn) 55%,var(--border));background:color-mix(in srgb,var(--warn) 8%,var(--surface-2))">We detected a phone/web assistant on a private HTTP address, so we will add an <strong>HTTPS setup card</strong> automatically.</div>' : ''}
        <div style="display:grid;gap:0.4rem">
          <label class="ob-check-card"><input type="checkbox" id="ob-inc-approver"${state.includeApprover ? ' checked' : ''}><span><strong>${approverLabel}</strong><small>${alreadyHuman ? 'Unchecked by default because this browser already has human approval rights.' : 'Creates a setup step to claim your human approval link.'}</small></span></label>
          <label class="ob-check-card"><input type="checkbox" id="ob-inc-notif"${state.includeNotifications ? ' checked' : ''}><span><strong>Turn on phone alerts &amp; install the mobile app</strong><small>Reminds you to connect Telegram, Slack, Discord, or ntfy + home screen app.</small></span></label>
          <label class="ob-check-card"><input type="checkbox" id="ob-inc-byok"${state.includeByok ? ' checked' : ''}><span><strong>Include BYOK / OpenRouter setup card</strong><small>Links straight to the technical BYOK configurator (${esc(state.byokProvider)}).</small></span></label>
        </div>`;
    }

    dlg.innerHTML = `
      <div class="wizard-inner">
        <div class="wizard-head">
          <h3 id="ob-title">Set Up Your Agent Board</h3>
          <button type="button" class="btn btn-sm" id="ob-close">Close</button>
        </div>
        <div class="wizard-stepper">
          <div class="wizard-step-pill" data-active="${state.step === 1}" data-done="${state.step > 1}">1. Style &amp; Lanes</div>
          <div class="wizard-step-pill" data-active="${state.step === 2}" data-done="${state.step > 2}">2. Your AI Accounts</div>
          <div class="wizard-step-pill" data-active="${state.step === 3}" data-done="false">3. Lead &amp; Scopes</div>
        </div>
        <div class="wizard-body">${bodyHtml}</div>
        <div class="wizard-foot">
          <span id="ob-status" class="mono" style="font-size:0.76rem;color:var(--danger)"></span>
          <div style="display:flex;gap:0.5rem;flex-wrap:wrap">
            ${state.step > 1 ? '<button type="button" class="btn" id="ob-back">← Back</button>' : ''}
            ${state.step < 3
              ? '<button type="button" class="btn btn-primary" id="ob-next">Next →</button>'
              : '<button type="button" class="btn btn-primary" id="ob-submit">Build My Setup Board</button>'}
          </div>
        </div>
      </div>`;

    bindWizardEvents(dlg);
  }

  function bindWizardEvents(dlg) {
    $('ob-close')?.addEventListener('click', () => dlg.close());
    $('ob-back')?.addEventListener('click', () => { state.step = Math.max(1, state.step - 1); renderWizard(); });
    $('ob-next')?.addEventListener('click', () => {
      if (state.step === 2) syncToolRowsForStep3();
      state.step = Math.min(3, state.step + 1);
      renderWizard();
    });
    $('ob-open-byok-link')?.addEventListener('click', () => {
      dlg.close();
      openByokSection(state.byokProvider);
    });
    dlg.querySelectorAll('[data-ob-style]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.style = btn.dataset.obStyle;
        state.selectedLanes = (stylePreset(state.style).lanes || []).map((l) => l.name);
        renderWizard();
      });
    });
    dlg.querySelectorAll('[data-ob-lane]').forEach((chk) => {
      chk.addEventListener('change', () => {
        const name = chk.dataset.obLane;
        if (chk.checked && !state.selectedLanes.includes(name)) state.selectedLanes.push(name);
        if (!chk.checked) state.selectedLanes = state.selectedLanes.filter((x) => x !== name);
      });
    });
    $('ob-custom-lane')?.addEventListener('input', (e) => { state.customLane = e.target.value; });
    dlg.querySelectorAll('[data-ob-mode]').forEach((btn) => {
      btn.addEventListener('click', () => { state.mode = btn.dataset.obMode; renderWizard(); });
    });
    dlg.querySelectorAll('[data-ob-acct]').forEach((chk) => {
      chk.addEventListener('change', () => {
        if (chk.checked) state.selectedAccounts.add(chk.dataset.obAcct);
        else state.selectedAccounts.delete(chk.dataset.obAcct);
        renderWizard();
      });
    });
    dlg.querySelectorAll('[data-ob-tech]').forEach((chk) => {
      chk.addEventListener('change', () => {
        if (chk.checked) state.techSelected.add(chk.dataset.obTech);
        else state.techSelected.delete(chk.dataset.obTech);
      });
    });
    dlg.querySelectorAll('[data-ob-row-label]').forEach((inp) => {
      inp.addEventListener('input', () => {
        const r = state.toolRows[Number(inp.dataset.obRowLabel)];
        if (r) r.label = inp.value;
      });
    });
    dlg.querySelectorAll('[data-ob-row-lead]').forEach((chk) => {
      chk.addEventListener('change', () => {
        const r = state.toolRows[Number(chk.dataset.obRowLead)];
        if (!r) return;
        r.is_lead = chk.checked;
        if (r.is_lead) r.roles = ['*'];
        else r.roles = [currentLaneSlugs()[0] || 'general'];
        renderWizard();
      });
    });
    dlg.querySelectorAll('[data-ob-row-role]').forEach((chk) => {
      chk.addEventListener('change', () => {
        const r = state.toolRows[Number(chk.dataset.obRowRole)];
        if (!r) return;
        const val = chk.value;
        r.roles = (r.roles || []).filter((x) => x !== '*');
        if (chk.checked && !r.roles.includes(val)) r.roles.push(val);
        if (!chk.checked) r.roles = r.roles.filter((x) => x !== val);
      });
    });
    $('ob-inc-approver')?.addEventListener('change', (e) => { state.includeApprover = e.target.checked; });
    $('ob-inc-notif')?.addEventListener('change', (e) => { state.includeNotifications = e.target.checked; });
    $('ob-inc-byok')?.addEventListener('change', (e) => { state.includeByok = e.target.checked; });
    $('ob-submit')?.addEventListener('click', async () => {
      const status = $('ob-status');
      status.textContent = 'Building setup board…';
      try {
        const payload = {
          mode: state.mode,
          style: state.style,
          lanes: currentLaneSlugs(),
          accounts: [...state.selectedAccounts],
          tools: state.toolRows.map((r) => ({
            harness: r.harness,
            label: (r.label || `${r.harness}-worker`).trim(),
            is_lead: Boolean(r.is_lead),
            roles: r.is_lead ? ['*'] : (r.roles?.length ? r.roles : [currentLaneSlugs()[0] || 'general']),
            reason: r.reason || '',
          })),
          include_approver: state.includeApprover,
          include_notifications: state.includeNotifications,
          include_byok: state.includeByok,
          byok_provider: state.byokProvider,
        };
        const res = await api('POST', '/api/onboarding/apply', payload);
        setViewMode(state.style === 'builder' ? 'engineer' : 'owner');
        dlg.close();
        showToast(`Created ${res.created_count} setup cards`);
        switchTab('focus');
        await refreshAll();
        $('today-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      } catch (err) {
        status.textContent = err.message;
      }
    });
  }

  async function openWizard() {
    await ensureCatalog();
    state.step = 1;
    state.includeApprover = !Boolean(getIsHuman && getIsHuman());
    state.selectedLanes = (stylePreset(state.style).lanes || []).map((l) => l.name);
    renderWizard();
    $('onboarding-dialog')?.showModal();
  }

  function syncBanners(tasks) {
    const banner = $('demo-mode-banner');
    if (!banner) return;
    if (!getIsAdmin()) { banner.hidden = true; return; }
    const list = Array.isArray(tasks) ? tasks : [];
    const hasDemo = list.some((t) => DEMO_AUTHORS.has(t.created_by));
    const setupTasks = list.filter((t) => t.created_by === SETUP_AUTHOR && t.status !== 'archived');
    const setupAllDone = setupTasks.length > 0 && setupTasks.every((t) => t.status === 'done');

    if (hasDemo) {
      banner.hidden = false;
      banner.dataset.tone = '';
      banner.innerHTML = `
        <span><strong>Viewing demo board</strong> — ready to set up your real board?</span>
        <div class="demo-banner-actions">
          <button type="button" class="btn btn-sm btn-primary" id="btn-clear-demo-wizard">Clear Demo &amp; Run Setup Wizard</button>
          <button type="button" class="btn btn-sm" id="btn-clear-demo-only">Clear Demo Only</button>
        </div>`;
      $('btn-clear-demo-wizard')?.addEventListener('click', async () => {
        try {
          await api('POST', '/api/demo/clear', { scope: 'demo' });
          await refreshAll();
          await openWizard();
        } catch (err) { showToast(err.message); }
      });
      $('btn-clear-demo-only')?.addEventListener('click', async () => {
        try {
          const res = await api('POST', '/api/demo/clear', { scope: 'demo' });
          showToast(`Removed ${res.removed_tasks} demo card(s)`);
          await refreshAll();
        } catch (err) { showToast(err.message); }
      });
      return;
    }

    if (setupAllDone) {
      banner.hidden = false;
      banner.dataset.tone = 'ok';
      banner.innerHTML = `
        <span><strong>All setup steps complete!</strong> Ready to tidy up your board?</span>
        <div class="demo-banner-actions">
          <button type="button" class="btn btn-sm btn-primary" id="btn-archive-setup">Archive Setup Cards</button>
        </div>`;
      $('btn-archive-setup')?.addEventListener('click', async () => {
        try {
          const res = await api('POST', '/api/demo/clear', { scope: 'setup' });
          showToast(`Archived ${res.archived_tasks} setup card(s)`);
          await refreshAll();
        } catch (err) { showToast(err.message); }
      });
      return;
    }

    banner.hidden = true;
  }

  function renderTaskSetupBar(task) {
    if (!task || task.created_by !== SETUP_AUTHOR || task.status === 'done' || task.status === 'archived') return '';
    const d = parseSetupDirective(task.body);
    if (!d) return '';
    const labels = {
      invite: 'Create My Owner Approve Link',
      https: 'Open HTTPS & Tunnel Setup',
      connect: `Open Connect Agent (${d.harness})`,
      byok: 'Open BYOK Configurator',
      notifications: 'Open Phone Alerts Setup',
      playbook: 'Launch First Cross-Helper Handoff',
    };
    const primaryBtn = `<button type="button" class="btn btn-sm btn-primary" id="td-setup-action">${esc(labels[d.kind] || 'Open Setup Step')}</button>`;
    const doneBtn = task.tier !== 'gate'
      ? `<button type="button" class="btn btn-sm" id="td-setup-done">Mark Setup Step Done</button>`
      : '';
    return `<div class="setup-action-bar"><strong>Setup Step Action</strong><div class="setup-action-bar-btns">${primaryBtn}${doneBtn}</div></div>`;
  }

  function bindTaskSetupBar(container, task) {
    const d = task ? parseSetupDirective(task.body) : null;
    if (!d || !container) return;
    container.querySelector('#td-setup-action')?.addEventListener('click', () => {
      $('task-detail-dialog')?.close();
      if (d.kind === 'invite') {
        openInviteDialog({ label: 'owner' });
      } else if (d.kind === 'https') {
        switchTab('setup');
      } else if (d.kind === 'connect') {
        openAddWorkerDialog({ harness: d.harness, roles: d.roles, label: d.label, scope: d.lead ? 'lead' : '0' });
      } else if (d.kind === 'byok') {
        openByokSection(d.provider);
      } else if (d.kind === 'notifications') {
        switchTab('alerts');
      } else if (d.kind === 'playbook') {
        document.querySelector(`[data-open-pb="${d.playbookId}"]`)?.click() || document.getElementById('btn-playbooks')?.click();
      }
    });
    container.querySelector('#td-setup-done')?.addEventListener('click', async () => {
      try {
        await api('POST', `/api/tasks/${encodeURIComponent(task.id)}/complete`, { evidence: 'Completed via setup card action' });
        $('task-detail-dialog')?.close();
        showToast('Setup step marked done');
        await refreshAll();
      } catch (err) {
        showToast(err.message);
      }
    });
  }

  return { ensureCatalog, openWizard, syncBanners, renderTaskSetupBar, bindTaskSetupBar };
}
