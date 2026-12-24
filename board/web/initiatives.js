// Zero-build ES module for Multi-Phase Initiative Progress Strip & Secret-Safe Comment Guardrails.

export const SECRET_KEYWORD_RE = /\b(passphrase|secret|token|api[\s_-]?key|password)\b/i;
export const SECRET_DRAFT_RE = /\b(ab[tiorw]_[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,})\b|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(passphrase|password|secret|api[\s_-]?key|token)\s*[:=]\s*\S{4,}/i;
export const RECOMMENDED_SECRETS_PATH = '~/.config/agent-board/secrets.env';

const PHASE_TONES = {
  done: 'ok',
  waiting_on_you: 'warn',
  blocked: 'danger',
  active: 'pair',
  ready: '',
  pending: '',
};

const PHASE_LABELS = {
  done: 'Done',
  waiting_on_you: 'Waiting on You',
  blocked: 'Blocked',
  active: 'Active',
  ready: 'Ready',
  pending: 'Pending',
};

export function detectSecretInputWarning(task, detailWarning = null) {
  if (detailWarning && detailWarning.warn) {
    return {
      warn: true,
      keywords: Array.isArray(detailWarning.keywords) ? detailWarning.keywords : [],
      recommendedPath: detailWarning.recommended_path || RECOMMENDED_SECRETS_PATH,
    };
  }
  if (!task || String(task.status || '').toLowerCase() !== 'blocked') {
    return { warn: false, keywords: [], recommendedPath: RECOMMENDED_SECRETS_PATH };
  }
  const blockKind = String(task.block_kind || 'needs_input').toLowerCase();
  if (blockKind !== 'needs_input') {
    return { warn: false, keywords: [], recommendedPath: RECOMMENDED_SECRETS_PATH };
  }
  const reason = String(task.block_reason || '');
  const flags = new RegExp(SECRET_KEYWORD_RE.source, 'gi');
  const keywords = Array.from(new Set(Array.from(reason.matchAll(flags), (m) => m[1].toLowerCase()))).sort();
  return {
    warn: keywords.length > 0,
    keywords,
    recommendedPath: RECOMMENDED_SECRETS_PATH,
  };
}

export function looksLikeSecretDraft(text) {
  return SECRET_DRAFT_RE.test(String(text || ''));
}

export function isTaskInInitiative(task) {
  if (!task) return false;
  if (task.in_initiative) return true;
  if (String(task.parent_id || '').trim()) return true;
  if (Number(task.subtasks_summary?.total || 0) > 0) return true;
  if (Array.isArray(task.depends_on) && task.depends_on.length > 0) return true;
  if (Array.isArray(task.blocks) && task.blocks.length > 0) return true;
  return false;
}

function isRedactedComment(comment) {
  return /^\[Redacted by\b/i.test(String(comment?.body || '').trim());
}

function buildInitiativeClusters(tasks) {
  const byId = new Map();
  for (const t of tasks || []) {
    if (t?.id) byId.set(t.id, t);
  }
  const adj = new Map();
  const link = (a, b) => {
    if (!a || !b || a === b || !byId.has(a) || !byId.has(b)) return;
    if (!adj.has(a)) adj.set(a, new Set());
    if (!adj.has(b)) adj.set(b, new Set());
    adj.get(a).add(b);
    adj.get(b).add(a);
  };
  for (const t of byId.values()) {
    if (t.parent_id) link(t.id, t.parent_id);
    for (const dep of (Array.isArray(t.depends_on) ? t.depends_on : [])) link(t.id, dep);
    for (const blk of (Array.isArray(t.blocks) ? t.blocks : [])) link(t.id, blk);
  }

  const visited = new Set();
  const clusters = [];
  for (const id of byId.keys()) {
    if (visited.has(id)) continue;
    const queue = [id];
    const members = [];
    visited.add(id);
    while (queue.length) {
      const cur = queue.shift();
      members.push(byId.get(cur));
      for (const nb of (adj.get(cur) || [])) {
        if (!visited.has(nb)) {
          visited.add(nb);
          queue.push(nb);
        }
      }
    }
    const root = members.find((m) => !m.parent_id && Number(m.subtasks_summary?.total || 0) > 0)
      || members.find((m) => !Array.isArray(m.depends_on) || m.depends_on.length === 0)
      || members[0];
    const phaseMembers = members.length > 1 && root && Number(root.subtasks_summary?.total || 0) > 0
      ? members.filter((m) => m.id !== root.id)
      : members;
    const done = phaseMembers.filter((m) => m.status === 'done' || m.status === 'archived').length;
    const waiting = phaseMembers.filter(
      (m) => (m.status === 'review')
        || (m.tier === 'gate' && !m.approved_by && m.status !== 'done' && m.status !== 'archived')
        || (m.status === 'blocked' && (m.block_kind || 'needs_input') === 'needs_input'),
    ).length;
    clusters.push({
      rootId: root.id,
      title: root.title || root.id,
      done,
      total: phaseMembers.length,
      waiting,
      hasParent: Boolean(root && Number(root.subtasks_summary?.total || 0) > 0),
    });
  }
  return clusters.sort((a, b) => (b.waiting - a.waiting) || (a.done / Math.max(1, a.total)) - (b.done / Math.max(1, b.total)));
}

export function initInitiatives({ api, esc, showToast, refreshAll, openTaskDetail, getIsAdmin }) {
  function renderInitiativeStrip(detail) {
    const init = detail?.initiative;
    if (!init || !Array.isArray(init.phases) || !init.phases.length) return '';

    const done = Number(init.done_tasks || 0);
    const total = Number(init.total_tasks || 0);
    const pct = Number(init.percent || 0);
    const rollup = init.rollup || {};
    const curRoll = rollup.current_phase || {};
    const shipRoll = rollup.shipped || {};
    const waitRoll = rollup.waiting_on_you || {};

    const stepsHtml = init.phases.map((phase, idx) => {
      const pStatus = phase.status || 'pending';
      const pTone = PHASE_TONES[pStatus] || '';
      const pLabel = PHASE_LABELS[pStatus] || pStatus;
      const arrow = idx > 0 ? '<li class="init-arrow" aria-hidden="true">→</li>' : '';
      const tasksHtml = (phase.tasks || []).map((pt) => {
        const tTone = pt.status === 'done' || pt.status === 'archived'
          ? 'ok'
          : (pt.needs_human ? 'warn' : (pt.status === 'blocked' ? 'danger' : (pt.status === 'running' ? 'pair' : '')));
        return `<button type="button" class="init-task-btn" data-open-task="${esc(pt.id)}" data-focus="${pt.is_focus ? 'true' : 'false'}" title="${esc(pt.title)}${pt.human_reason ? ` — ${esc(pt.human_reason)}` : ''}">
          <span class="init-task-name">${esc(pt.title)}</span>
          <span class="init-task-meta">
            <span class="mono">${esc(pt.id)}</span>
            <span class="pill"${tTone ? ` data-tone="${tTone}"` : ''}>${esc(pt.status)}</span>
          </span>
        </button>`;
      }).join('');
      return `${arrow}<li class="init-step" data-phase-status="${esc(pStatus)}"${phase.is_current ? ' aria-current="step"' : ''}>
        <div class="init-step-head">
          <strong>Phase ${esc(phase.index)}</strong>
          <span class="pill"${pTone ? ` data-tone="${pTone}"` : ''}>${esc(pLabel)}</span>
          ${phase.is_gate ? '<span class="pill" data-tone="warn">Gate</span>' : ''}
        </div>
        <div class="init-step-tasks">${tasksHtml}</div>
      </li>`;
    }).join('');

    const curTone = PHASE_TONES[curRoll.status] || '';
    const shippedTasks = Array.isArray(shipRoll.tasks) ? shipRoll.tasks : [];
    const shippedHtml = shippedTasks.length
      ? shippedTasks.map((st) => `<button type="button" class="pill init-chip-btn" data-tone="ok" data-open-task="${esc(st.id)}" title="${esc(st.title)}">${esc(st.id)}</button>`).join(' ')
      : '<span class="desc">None yet</span>';

    const waitItems = Array.isArray(waitRoll.items) ? waitRoll.items : [];
    const waitingHtml = waitItems.length
      ? waitItems.map((wi) => `<button type="button" class="pill init-chip-btn" data-tone="warn" data-open-task="${esc(wi.id)}" title="${esc(wi.title)}">${esc(wi.id)}: ${esc(wi.reason)}</button>`).join(' ')
      : '<span class="pill" data-tone="ok">Nothing waiting on you</span>';

    return `<section class="init-strip" aria-label="Multi-phase initiative progress">
      <div class="init-strip-head">
        <strong>Initiative: ${esc(init.root_title || init.root_id)}</strong>
        <span class="pill" data-tone="${done === total && total > 0 ? 'ok' : ''}">${esc(done)}/${esc(total)} shipped · ${esc(pct)}%</span>
      </div>
      <progress class="init-progress" value="${esc(done)}" max="${esc(Math.max(1, total))}" aria-label="Initiative completion">${esc(pct)}%</progress>
      <ol class="init-stepper" aria-label="Initiative phases">${stepsHtml}</ol>
      <div class="init-rollup">
        <div class="init-rollup-row"><strong>Current Phase:</strong> <span>${esc(curRoll.summary || '')}</span>${curTone ? ` <span class="pill" data-tone="${curTone}">${esc(PHASE_LABELS[curRoll.status] || curRoll.status)}</span>` : ''}</div>
        <div class="init-rollup-row"><strong>Shipped:</strong> <span>${esc(shipRoll.summary || `${done}/${total}`)}</span> ${shippedHtml}</div>
        <div class="init-rollup-row"><strong>Waiting on You:</strong> ${waitingHtml}</div>
      </div>
    </section>`;
  }

  function renderInitiativesOverview(tasks, active) {
    const el = document.getElementById('initiatives-overview');
    if (!el) return;
    if (!active) {
      el.hidden = true;
      el.innerHTML = '';
      return;
    }
    const clusters = buildInitiativeClusters(tasks);
    el.hidden = false;
    if (!clusters.length) {
      el.innerHTML = '<p class="desc" style="margin:0">No multi-phase initiatives match the current filter.</p>';
      return;
    }
    el.innerHTML = clusters.map((c) => {
      const pct = Math.round((c.done / Math.max(1, c.total)) * 100);
      return `<div class="init-overview-card">
        <div class="init-overview-head">
          <strong>${esc(c.title)}</strong>
          <span class="pill" data-tone="${c.done === c.total ? 'ok' : ''}">${esc(c.done)}/${esc(c.total)} (${esc(pct)}%)</span>
        </div>
        <div class="init-overview-meta">
          <span class="pill">${c.hasParent ? 'Parent + Phases' : 'Dependency Chain'}</span>
          ${c.waiting > 0
            ? `<span class="pill" data-tone="warn">${esc(c.waiting)} waiting on you</span>`
            : '<span class="pill" data-tone="ok">Clear</span>'}
          <button type="button" class="btn btn-sm" data-open-task="${esc(c.rootId)}">Open Phase Strip</button>
        </div>
      </div>`;
    }).join('');
  }

  function renderSecretGuardBanner(detail) {
    const info = detectSecretInputWarning(detail?.task, detail?.secret_input_warning);
    const kwText = info.keywords.length ? ` (detected: ${info.keywords.join(', ')})` : '';
    return `<div id="td-secret-guard" class="secret-guard-banner" role="alert"${info.warn ? '' : ' hidden'} data-needs-input-secret="${info.warn ? '1' : '0'}">
      <strong>Secret-Safe Guardrail — Do not paste secrets into comments${esc(kwText)}</strong>
      <p style="margin:0">Store credentials out-of-band in <code>${esc(info.recommendedPath)}</code> (<code>chmod 600</code>) or your password manager. Post only a confirmation note here (e.g., <em>"Added credentials to ${esc(info.recommendedPath)} — ready to resume"</em>).</p>
      <label class="secret-guard-ack">
        <input type="checkbox" id="td-secret-confirm">
        <span>I confirm this comment contains no raw secret, passphrase, token, or API key</span>
      </label>
    </div>`;
  }

  function renderCommentRedactButton(comment, isAdmin) {
    if (!isAdmin || isRedactedComment(comment) || comment?.id == null) return '';
    return `<button type="button" class="btn btn-sm btn-danger" data-redact-comment="${esc(comment.id)}" title="Admin: redact this comment and scrub matching SQLite event payloads">Redact</button>`;
  }

  function canSubmitComment(container, detail, text) {
    const info = detectSecretInputWarning(detail?.task, detail?.secret_input_warning);
    const risky = info.warn || looksLikeSecretDraft(text);
    if (!risky) return true;
    const confirmBox = container?.querySelector('#td-secret-confirm');
    if (confirmBox && confirmBox.checked) return true;
    const banner = container?.querySelector('#td-secret-guard');
    if (banner) banner.hidden = false;
    confirmBox?.focus();
    showToast(`Secret guardrail: store secrets in ${RECOMMENDED_SECRETS_PATH} and check the confirmation box before posting.`);
    return false;
  }

  function bindTaskInitiativeAndSecretEvents(container, detail) {
    if (!container || !detail?.task) return;
    const taskId = detail.task.id;

    container.querySelectorAll('.init-strip [data-open-task]').forEach((btn) => {
      btn.addEventListener('click', () => openTaskDetail(btn.dataset.openTask));
    });

    container.querySelectorAll('[data-redact-comment]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        if (!getIsAdmin()) return;
        const commentId = btn.dataset.redactComment;
        btn.disabled = true;
        try {
          const res = await api(
            'POST',
            `/api/tasks/${encodeURIComponent(taskId)}/comments/${encodeURIComponent(commentId)}/redact`,
            {},
          );
          const scrubbed = Number(res.scrubbed_events || 0);
          showToast(
            res.already_redacted
              ? 'Comment was already redacted'
              : `Comment redacted (${scrubbed} event payload(s) scrubbed)`,
          );
          await openTaskDetail(taskId);
          await refreshAll();
        } catch (err) {
          btn.disabled = false;
          showToast(err.message);
        }
      });
    });

    const input = container.querySelector('#td-comment-input');
    const banner = container.querySelector('#td-secret-guard');
    if (input && banner) {
      input.addEventListener('input', () => {
        if (banner.dataset.needsInputSecret === '1') return;
        banner.hidden = !looksLikeSecretDraft(input.value);
      });
    }
  }

  return {
    renderInitiativeStrip,
    renderInitiativesOverview,
    renderSecretGuardBanner,
    renderCommentRedactButton,
    canSubmitComment,
    bindTaskInitiativeAndSecretEvents,
  };
}
