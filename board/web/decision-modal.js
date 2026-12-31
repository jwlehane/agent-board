// Zero-build ES module for Action-First Card Detail Modal (Top Decision Box, Proof & Consequence Clarity).

import {
  esc, fmtDur, fmtCompactAge, fmtAbsTime, renderInlineMd, renderMarkdown,
  needsSignoff, describeReviewer, describeAssignment,
} from '/ui-utils.js';
import {
  getViewMode, laneDisplayName, formatStatus, formatTier, formatPriority,
  stripSetupDirective, buildLaneSelectHtml, renderDependencyChips,
  renderAntigravityInspectHelper, bindAntigravityInspectHelper,
} from '/card-ui.js';

const AUDIT_COMMENT_RE = /^\[(Completed|Blocked|Approved|Pair approved|Changes requested|Review released|Requeued|Assigned|Swarm|Archived|Unarchived|stale-sweep|Incomplete exit)\b/i;
const REDACTED_COMMENT_RE = /^\[Redacted by\b/i;

function parseEvidenceJson(raw) {
  if (!raw) return {};
  if (typeof raw === 'object') return raw;
  try { return JSON.parse(raw) || {}; } catch (_) { return {}; }
}

function describeNextConsequence(task, allTasks, lanes, workers) {
  const byId = new Map((allTasks || []).map((x) => [x.id, x]));
  const unlockedTitles = (task.blocks || [])
    .map((bid) => byId.get(bid)?.title || bid)
    .slice(0, 2);
  const laneLbl = laneDisplayName(task.role, lanes);
  const covering = (workers || []).filter((w) => w.online && !w.paused && ((w.roles || []).includes('*') || (w.roles || []).includes(task.role) || (w.fallbacks || []).includes(task.role)));
  const helperNote = covering.length
    ? `covered by ${covering.slice(0, 2).map((w) => w.id).join(', ')}`
    : `waiting for a helper in ${laneLbl}`;

  if (task.status === 'review') {
    return unlockedTitles.length
      ? `Approving marks this card Done and immediately unlocks: ${unlockedTitles.join(' · ')}.`
      : 'Approving marks this card Done and records your sign-off.';
  }
  if (task.status === 'ready' && task.tier === 'gate' && !(task.start_approved_by || task.approved_by)) {
    return `Approving unlocks this card to start in ${laneLbl} (${helperNote}).`;
  }
  if (task.status === 'blocked') {
    return `Sending your answer posts it to the card and moves it back to Ready (${helperNote}).`;
  }
  return '';
}

function renderTopDecisionBox(detail, ctx) {
  const t = detail.task;
  const latestHo = (detail.handoffs || [])[0] || null;
  const ev = parseEvidenceJson(latestHo?.evidence_json);
  const laneOk = !ctx.isHuman || ctx.canApproveLane(t.role);
  const gateNeedsStart = t.status === 'ready' && t.tier === 'gate' && !(t.start_approved_by || t.approved_by);
  const isReview = t.status === 'review';
  const isBlocked = t.status === 'blocked';
  if (!isReview && !gateNeedsStart && !isBlocked) return '';

  const consequence = describeNextConsequence(t, ctx.currentTasks, ctx.currentLanes, ctx.currentWorkers);
  const hasDelivs = Array.isArray(t.deliverables) && t.deliverables.length > 0;
  const hasGitProof = Boolean(ev.head_sha || ev.patch_snapshot);
  const unverifiableRepo = isReview && Boolean(t.repo) && !hasGitProof && !hasDelivs;

  let kindPill = 'Decision Needed';
  let boxTone = 'warn';
  let headline = t.title;
  if (gateNeedsStart) {
    kindPill = 'Ask Before Starting';
    headline = 'Paused before running — confirm this helper may start.';
  } else if (isBlocked) {
    if (t.block_kind === 'auth_blocked' || t.failure_class === 'auth_mismatch') {
      kindPill = 'Permission Mismatch (401/403)';
      boxTone = 'danger';
    } else if (t.failure_class === 'incomplete_exit_limit') {
      kindPill = 'Incomplete Exit Limit';
      boxTone = 'danger';
    } else {
      kindPill = t.block_kind === 'stale' ? 'Stalled Card' : 'Needs Your Answer';
      boxTone = t.block_kind === 'error' ? 'danger' : 'warn';
    }
    headline = t.block_reason || 'A helper paused and asked for your input before continuing.';
  } else if (isReview) {
    kindPill = t.tier === 'pair' ? 'Double-Check in Review' : 'Review Result';
    boxTone = t.tier === 'pair' ? 'pair' : 'warn';
    headline = (latestHo?.conclusion || t.result_summary || 'Work is ready for review.').trim();
  }

  const bullets = [];
  if (latestHo?.observation) bullets.push(`<li><strong>What changed:</strong> ${renderInlineMd(esc(latestHo.observation))}</li>`);
  if (latestHo?.verification_method || t.verification_summary) {
    bullets.push(`<li><strong>How checked:</strong> ${renderInlineMd(esc(latestHo?.verification_method || t.verification_summary))}</li>`);
  }
  if (hasGitProof) {
    const shaShort = ev.head_sha ? ev.head_sha.slice(0, 8) : 'patch';
    const fCnt = Array.isArray(ev.changed_files) ? ev.changed_files.length : 0;
    bullets.push(`<li><strong>Git proof:</strong> <code>${esc(shaShort)}</code>${ev.branch_name ? ` on <code>${esc(ev.branch_name)}</code>` : ''}${fCnt ? ` (${fCnt} file${fCnt === 1 ? '' : 's'} changed)` : ''}</li>`);
  } else if (unverifiableRepo) {
    bullets.push(`<li><span class="pill" data-tone="warn">Unverified prose</span> No git commit SHA, diff snapshot, or PR link was attached for <code>${esc(t.repo)}</code>.</li>`);
  }
  if (latestHo?.caveats) bullets.push(`<li><strong>Risks / Open items:</strong> ${renderInlineMd(esc(latestHo.caveats))}</li>`);
  if (Array.isArray(t.requires) && t.requires.length) {
    bullets.push(`<li><strong>Requires capabilities:</strong> ${t.requires.map((c) => `<code>${esc(c)}</code>`).join(', ')}</li>`);
  }
  if (Array.isArray(t.quarantined_workers) && t.quarantined_workers.length) {
    bullets.push(`<li><span class="pill" data-tone="danger">Quarantined</span> Workers blocked after 401/403 mismatch: <code>${esc(t.quarantined_workers.join(', '))}</code> (move lane or update token permissions to clear).</li>`);
  }

  let disagreeHtml = '';
  if (Number(t.review_round || 0) > 0) {
    const chgHo = (detail.handoffs || []).find((h) => h.verify_outcome === 'changes_requested' && h.verify_notes);
    disagreeHtml = `<div class="decision-disagree">
      <div><strong>Builder (${esc(t.builder_worker || latestHo?.author || 'helper')}):</strong><div style="margin-top:0.2rem;color:var(--muted)">${esc((latestHo?.conclusion || t.title).slice(0, 220))}</div></div>
      <div><strong>Reviewer feedback (round ${esc(t.review_round)}):</strong><div style="margin-top:0.2rem;color:var(--muted)">${esc((chgHo?.verify_notes || t.block_reason || 'Requested revisions').slice(0, 240))}</div></div>
    </div>`;
  }

  const secretWarn = detail.secret_input_warning?.warn;
  const notePh = isBlocked
    ? (secretWarn ? `Do not paste raw secrets — store in ${detail.secret_input_warning.recommended_path || 'secrets.env'} and confirm here…` : 'Type your answer or guidance for the helper…')
    : (isReview ? 'Optional note (or tell the helper what to change before sending back)…' : 'Optional approval note…');

  const btns = [];
  if ((isReview || gateNeedsStart) && !ctx.isAdvisor) {
    const approveLbl = gateNeedsStart
      ? 'Approve to Start'
      : (t.tier === 'pair' ? 'Approve & Finish (Human Override)' : 'Approve & Finish');
    const lbl = !ctx.isHuman ? `${approveLbl} (human key)` : (laneOk ? approveLbl : `${approveLbl} (other lane)`);
    btns.push(`<button type="button" class="btn ${laneOk ? 'btn-primary' : ''}" id="td-approve"${laneOk ? '' : ' disabled'}>${esc(lbl)}</button>`);
  }
  if (isReview && !ctx.isAdvisor) {
    btns.push('<button type="button" class="btn" id="td-request-changes">Send Back for Changes</button>');
  }
  if (isBlocked && !ctx.isAdvisor) {
    btns.push('<button type="button" class="btn btn-primary" id="td-answer-resume">Send Answer &amp; Resume</button>');
    btns.push('<button type="button" class="btn" id="td-unblock">Resume Without Note</button>');
  }

  return `<section class="decision-box" data-tone="${esc(boxTone)}" aria-label="Decision summary">
    <div class="decision-head">
      <span class="pill" data-tone="${esc(boxTone)}">${esc(kindPill)}</span>
      ${latestHo ? `<span class="mono" style="font-size:0.73rem;color:var(--muted)">by ${esc(latestHo.author)} (${esc(latestHo.harness)})</span>` : ''}
    </div>
    <p class="decision-headline">${renderInlineMd(esc(headline))}</p>
    ${bullets.length ? `<ul class="decision-bullets">${bullets.join('')}</ul>` : ''}
    ${disagreeHtml}
    ${!ctx.isAdvisor ? `<div class="decision-compose">
      <input id="td-decision-note" placeholder="${esc(notePh)}" aria-label="Decision note or answer">
      <div class="decision-actions">${btns.join('')}</div>
      ${consequence ? `<p class="decision-consequence">${esc(consequence)}</p>` : ''}
    </div>` : ''}
  </section>`;
}

export function renderAndBindTaskDetail(detail, ctx) {
  const {
    api, showToast, refreshAll, openTaskDetail, approveWithToken,
    currentTasks, currentLanes, currentWorkers,
    isAdmin, isHuman, isAdvisor, myApproverRoles, canApproveLane,
    agentTypeOptions, workerOptions, renderRemoteRefChip,
    swarmsUI, deliverablesUI, initiativesUI, onboardingUI,
  } = ctx;
  const t = detail.task;
  const mode = getViewMode();
  const tierFmt = formatTier(t.tier, mode);
  const prioFmt = formatPriority(t.priority, mode);
  const laneLabel = laneDisplayName(t.role, currentLanes);
  document.getElementById('td-title').textContent = t.title;

  const humanComments = [];
  const auditComments = [];
  for (const c of detail.comments || []) {
    const bodyTxt = (c.body || '').trim();
    const isRedacted = REDACTED_COMMENT_RE.test(bodyTxt);
    const isAudit = !isRedacted && AUDIT_COMMENT_RE.test(bodyTxt);
    (isAudit ? auditComments : humanComments).push({ c, isRedacted, isAudit });
  }
  const renderCommentRow = ({ c, isRedacted, isAudit }) => {
    const tsStr = fmtAbsTime(c.created_at);
    const redactBtn = initiativesUI.renderCommentRedactButton(c, isAdmin);
    return `<div class="comment-item${isAudit ? ' comment-audit' : ''}${isRedacted ? ' comment-redacted' : ''}">
      <div class="comment-head">
        <span>${esc(c.author)}</span>
        <span style="display:inline-flex;align-items:center;gap:0.4rem"><span title="${esc(tsStr)}">${esc(tsStr)}</span>${redactBtn}</span>
      </div>
      <div class="comment-body" style="font-size:${isAudit ? '0.77rem' : '0.84rem'};line-height:1.45">${isAudit ? esc(c.body) : renderMarkdown(c.body)}</div>
    </div>`;
  };
  const commentsHtml = humanComments.map(renderCommentRow).join('') || '<p style="font-size:0.8rem;color:var(--muted);margin:0">No conversation notes yet.</p>';
  const auditHtml = auditComments.length
    ? `<details class="tip-box"><summary>Activity &amp; Approval Log (${auditComments.length})</summary><div style="display:grid;grid-template-columns:minmax(0,1fr);gap:0.35rem;margin-top:0.45rem">${auditComments.map(renderCommentRow).join('')}</div></details>`
    : '';

  const handoffsHtml = (detail.handoffs || []).map((h) => {
    const ev = parseEvidenceJson(h.evidence_json);
    const verifiedLine = h.verified_at
      ? `<p style="font-size:0.74rem;color:var(--ok)"><strong>Verified (${esc(h.verify_outcome || 'approved')}):</strong> by ${esc(h.verified_by || 'admin')} at ${esc(fmtAbsTime(h.verified_at))}${h.verify_notes ? ` — ${esc(h.verify_notes)}` : ''}</p>`
      : '';
    const gitLine = ev.head_sha
      ? `<p class="mono" style="font-size:0.74rem;color:var(--muted)"><strong>Commit:</strong> <code>${esc(ev.head_sha.slice(0, 12))}</code>${ev.branch_name ? ` (${esc(ev.branch_name)})` : ''}${ev.diff_stat ? ` — ${esc(ev.diff_stat)}` : ''}</p>`
      : '';
    return `<div class="handoff-card">
      <div class="handoff-head">
        <strong>Result from ${esc(h.author)} (${esc(h.harness)})</strong>
        <span class="mono" style="font-size:0.72rem;color:var(--muted)">${esc(fmtAbsTime(h.created_at))}</span>
      </div>
      <p><strong>Recommendation:</strong> ${renderInlineMd(esc(h.conclusion))}</p>
      <p><strong>Findings:</strong> ${renderInlineMd(esc(h.observation))}</p>
      ${h.verification_method ? `<p><strong>Verification:</strong> ${renderInlineMd(esc(h.verification_method))}</p>` : ''}
      ${h.caveats ? `<p><strong>Caveats:</strong> ${renderInlineMd(esc(h.caveats))}</p>` : ''}
      ${h.artifacts ? `<p><strong>Artifacts:</strong> ${renderInlineMd(esc(h.artifacts))}</p>` : ''}
      ${gitLine}
      ${h.logic_chain ? `<details class="tip-box"><summary>Reasoning trace</summary><p>${renderInlineMd(esc(h.logic_chain))}</p></details>` : ''}
      ${verifiedLine}
    </div>`;
  }).join('');

  const nowSec = Math.floor(Date.now() / 1000);
  const timingParts = [
    `<span title="${esc(fmtAbsTime(t.created_at))}">Opened: <strong>${esc(fmtCompactAge(t.age_sec))} ago</strong></span>`,
    `<span>In ${esc(t.status)}: <strong>${esc(fmtCompactAge(t.in_status_sec))}</strong></span>`,
    `<span title="Last activity: ${esc(fmtAbsTime(t.last_activity_at))}">Idle: <strong>${esc(t.days_idle ?? 0)}d</strong></span>`,
  ];
  if (t.status === 'running' && t.lease_expires_at) {
    const rem = Number(t.lease_expires_at) - nowSec;
    timingParts.push(`<span>Lease: <strong>${rem > 0 ? `${esc(fmtDur(rem))} left` : 'expired'}</strong></span>`);
  }

  const runs = detail.runs || [];
  const runsHtml = runs.length
    ? `<details class="tip-box"><summary>Execution Runs (${runs.length})</summary><div style="display:grid;grid-template-columns:minmax(0,1fr);gap:0.35rem;margin-block-start:0.5rem;min-inline-size:0">${runs.map((r) => `<div class="mono" style="font-size:0.74rem;padding:0.35rem 0.5rem;border:1px solid var(--border);border-radius:6px;min-inline-size:0;overflow-wrap:anywhere">#${esc(r.id)} · ${esc(r.worker_id || 'worker')} (${esc(r.harness || '?')}) · <strong>${esc(r.outcome || 'running')}</strong> · ${esc(fmtAbsTime(r.started_at))}${r.session_name ? ` · <code>${esc(r.session_name)}</code>` : ''}${r.notes ? `<div style="color:var(--muted);margin-top:0.2rem">${esc(r.notes)}</div>` : ''}</div>`).join('')}</div></details>`
    : '';
  const deadEnds = detail.dead_ends || [];
  const deadEndsHtml = deadEnds.length
    ? `<details class="tip-box"><summary>Dead Ends (${deadEnds.length})</summary><div style="display:grid;grid-template-columns:minmax(0,1fr);gap:0.35rem;margin-block-start:0.5rem;min-inline-size:0">${deadEnds.map((de) => `<div style="font-size:0.78rem;padding:0.4rem 0.55rem;border:1px solid var(--border);border-radius:6px;min-inline-size:0;overflow-wrap:anywhere"><div><strong>Approach:</strong> ${esc(de.approach)}</div><div><strong>Why failed:</strong> ${esc(de.why_failed)}</div></div>`).join('')}</div></details>`
    : '';

  const moveLaneOpts = buildLaneSelectHtml(currentLanes, currentTasks, currentWorkers, t.role, { showUnused: true });
  const moveLaneHtml = (!isAdvisor && t.status !== 'done' && t.status !== 'archived')
    ? `<div class="td-control-row"><strong>Department:</strong><select id="td-lane-sel" aria-label="Move to department">${moveLaneOpts}</select><button type="button" class="btn btn-sm" id="td-move-lane">Move</button></div>`
    : '';
  const cleanBody = stripSetupDirective(t.body);
  const collapseOriginal = ['review', 'done', 'archived'].includes(t.status) && ((detail.handoffs || []).length > 0 || Boolean(t.result_summary));
  const bodyBlockHtml = cleanBody
    ? (collapseOriginal
        ? `<details class="tip-box"><summary>Original Task Instructions</summary><div class="md-prose" style="margin-top:0.5rem">${renderMarkdown(cleanBody)}</div></details>`
        : `<div class="md-prose">${renderMarkdown(cleanBody)}</div>`)
    : '';

  const tdBody = document.getElementById('td-body');
  tdBody.innerHTML = `
    ${onboardingUI.renderTaskSetupBar(t)}
    ${renderTopDecisionBox(detail, ctx)}
    ${deliverablesUI.renderStatusBanner(detail)}
    ${initiativesUI.renderInitiativeStrip(detail)}
    <div class="td-summary-strip">
      <span class="pill">${esc(formatStatus(t.status))}</span>
      <span class="pill">${esc(laneLabel)}</span>
      <span class="pill"${tierFmt.tone ? ` data-tone="${esc(tierFmt.tone)}"` : ''}>${esc(tierFmt.label)}</span>
      ${prioFmt.showOnCard ? `<span class="pill"${prioFmt.tone ? ` data-tone="${esc(prioFmt.tone)}"` : ''}>${esc(prioFmt.label)}</span>` : ''}
      ${t.approved_by ? `<span class="pill" data-tone="ok">Approved by ${esc(t.approved_by)}</span>` : (t.start_approved_by ? `<span class="pill" data-tone="ok">Start approved by ${esc(t.start_approved_by)}</span>` : '')}
      ${t.workspace ? `<span class="pill">${esc(t.workspace)}</span>` : ''}
      ${t.needs_input_locked && t.status === 'blocked' ? '<span class="pill" data-tone="warn" title="Locked against headless auto-claims until human unblocks">Sticky needs_input</span>' : ''}
      ${(Array.isArray(t.requires) ? t.requires : []).map((c) => `<span class="pill" title="Required worker capability">requires:${esc(c)}</span>`).join('')}
      ${t.remote_ref ? renderRemoteRefChip(t.remote_ref) : ''}
      <span class="td-summary-for">For: <strong>${esc(describeAssignment(t))}</strong></span>
    </div>
    ${renderDependencyChips(t, currentTasks)}
    ${handoffsHtml}
    ${bodyBlockHtml}
    ${t.acceptance ? `<p style="margin:0;font-size:0.84rem"><strong>Done when:</strong> ${renderInlineMd(esc(t.acceptance))}</p>` : ''}
    <div style="min-inline-size:0">
      <strong style="font-size:0.84rem">Conversation (${humanComments.length})</strong>
      <div style="display:grid;grid-template-columns:minmax(0,1fr);gap:0.45rem;margin-top:0.4rem;min-inline-size:0">${commentsHtml}</div>
    </div>
    <div class="field">
      <label for="td-comment-input">Add Note for Helpers</label>
      ${initiativesUI.renderSecretGuardBanner(detail)}
      <div class="comment-compose">
        <input id="td-comment-input" placeholder="${detail.secret_input_warning?.warn ? `Do not paste secrets here — add to ${esc(detail.secret_input_warning.recommended_path || '~/.config/agent-board/secrets.env')} and confirm...` : 'Write a note or follow-up for helpers...'}">
        <button type="button" class="btn" id="td-add-comment">Post Note</button>
      </div>
    </div>
    <details class="eng-details" id="td-eng-details"${mode === 'engineer' ? ' open' : ''}>
      <summary>Manage Department, Helper, Proof &amp; Run Logs</summary>
      <div class="eng-details-body">
        ${moveLaneHtml}
        <div class="td-control-row">
          <strong>Helper:</strong>
          ${(t.status === 'ready' || t.status === 'blocked') ? `
            <select id="td-assign-type" aria-label="Agent type">${agentTypeOptions(t.assigned_harness || '')}</select>
            <select id="td-assign-worker" aria-label="Specific worker">${workerOptions(t.assigned_harness || '', t.assigned_worker || '')}</select>
            <button type="button" class="btn btn-sm" id="td-assign">Reassign</button>` : `<span>${esc(describeAssignment(t))}</span>`}
        </div>
        ${t.repo ? `<div style="font-size:0.8rem;color:var(--muted);min-inline-size:0;overflow-wrap:anywhere"><strong>Repo:</strong> <code>${esc(t.repo)}</code></div>` : ''}
        ${renderAntigravityInspectHelper(t)}
        <div class="timing-strip">${timingParts.join('')}</div>
        ${t.tier === 'pair' ? `<div class="td-control-row">
          <strong>Pair:</strong>
          <span>builder ${esc(t.builder_worker || (t.status === 'running' ? t.worker_id : '') || 'not yet')}${t.builder_harness ? ` (${esc(t.builder_harness)})` : ''}</span>
          <span>· reviewer ${esc(t.reviewer_worker || (t.status === 'review' ? 'waiting for one' : 'not yet'))}${t.reviewer_harness ? ` (${esc(t.reviewer_harness)})` : ''}</span>
          <span>· ${esc(describeReviewer(t.reviewer_type))}</span>
        </div>` : ''}
        ${swarmsUI.renderTaskSwarmSection(detail)}
        ${runsHtml}
        ${deadEndsHtml}
        ${auditHtml}
      </div>
    </details>`;

  const footActions = [];
  if (t.status === 'archived') {
    if (!needsSignoff(t.tier) || t.approved_by) footActions.push('<button type="button" class="btn" id="td-unarchive-done">Restore to Done</button>');
    footActions.push('<button type="button" class="btn" id="td-unarchive-ready">Reopen to Ready</button>');
  } else if (!needsSignoff(t.tier) || isAdmin || t.approved_by) {
    footActions.push('<button type="button" class="btn btn-sm" id="td-archive">Archive</button>');
  }
  document.getElementById('td-foot').innerHTML = `<div class="td-foot-meta"><span>Added by ${esc(t.created_by)}</span><button type="button" class="td-id-pill" id="td-copy-id" title="Copy task ID">${esc(t.id)}</button></div><div style="display:flex;gap:0.5rem;flex-wrap:wrap">${footActions.join('')}</div>`;

  const taskId = t.id;
  const noteVal = () => (document.getElementById('td-decision-note')?.value || '').trim();
  document.getElementById('td-copy-id')?.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(t.id); showToast(`Copied ${t.id}`); } catch (_) { showToast(t.id); }
  });
  tdBody.querySelectorAll('[data-open-task]').forEach((btn) => btn.addEventListener('click', () => openTaskDetail(btn.dataset.openTask)));
  swarmsUI.bindTaskSwarmEvents(tdBody, detail);
  initiativesUI.bindTaskInitiativeAndSecretEvents(tdBody, detail);
  onboardingUI.bindTaskSetupBar(tdBody, t);
  bindAntigravityInspectHelper(tdBody, showToast);

  document.getElementById('td-add-comment').onclick = async () => {
    const val = document.getElementById('td-comment-input').value.trim();
    if (!val || !initiativesUI.canSubmitComment(tdBody, detail, val)) return;
    try { await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/comment`, { body: val }); await openTaskDetail(taskId); } catch (err) { showToast(err.message); }
  };
  document.getElementById('td-approve')?.addEventListener('click', async () => {
    const note = noteVal() || 'Approved from Web UI';
    if (isHuman) {
      try {
        await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/approve`, { note });
        document.getElementById('task-detail-dialog').close();
        showToast(t.status === 'review' ? 'Approved & marked Done' : 'Approved to start');
        await refreshAll();
      } catch (err) { showToast(err.message); }
      return;
    }
    const remembered = sessionStorage.getItem('agent_board_approver_token');
    if (remembered) {
      const res = await approveWithToken(taskId, remembered, note);
      if (res.ok) { document.getElementById('task-detail-dialog').close(); showToast('Approved'); await refreshAll(); return; }
      sessionStorage.removeItem('agent_board_approver_token');
    }
    document.getElementById('ap-task-id').value = taskId;
    document.getElementById('ap-token').value = '';
    document.getElementById('ap-status').textContent = !canApproveLane(t.role) && myApproverRoles
      ? `Your token only approves: ${myApproverRoles.join(', ')}`
      : 'Paste your human approver token, or create one with: agent-board token invite';
    document.getElementById('approve-dialog').showModal();
  });
  document.getElementById('td-request-changes')?.addEventListener('click', async () => {
    const note = noteVal();
    if (!note) {
      document.getElementById('td-decision-note')?.focus();
      showToast('Add a quick note explaining what should change before sending back.');
      return;
    }
    if (!initiativesUI.canSubmitComment(tdBody, detail, note)) return;
    try {
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/comment`, { body: `[Changes requested] ${note}` });
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/unblock`, { note });
      document.getElementById('task-detail-dialog').close();
      showToast('Sent back to Ready with your revision notes');
      await refreshAll();
    } catch (err) { showToast(err.message); }
  });
  document.getElementById('td-answer-resume')?.addEventListener('click', async () => {
    const note = noteVal();
    if (!note) {
      document.getElementById('td-decision-note')?.focus();
      showToast('Type your answer above, or click Resume Without Note.');
      return;
    }
    if (!initiativesUI.canSubmitComment(tdBody, detail, note)) return;
    try {
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/comment`, { body: note });
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/unblock`, { note: 'Owner answered question' });
      document.getElementById('task-detail-dialog').close();
      showToast('Answer sent & card resumed');
      await refreshAll();
    } catch (err) { showToast(err.message); }
  });
  document.getElementById('td-unblock')?.addEventListener('click', async () => {
    try { await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/unblock`, { note: noteVal() || 'Requeued from Web UI' }); document.getElementById('task-detail-dialog').close(); await refreshAll(); } catch (err) { showToast(err.message); }
  });
  document.getElementById('td-move-lane')?.addEventListener('click', async () => {
    const newRole = document.getElementById('td-lane-sel')?.value || '';
    if (!newRole || newRole === t.role) return;
    try { await api('PATCH', `/api/tasks/${encodeURIComponent(taskId)}`, { role: newRole }); showToast(`Moved ${taskId} to ${newRole}`); await openTaskDetail(taskId); await refreshAll(); } catch (err) { showToast(err.message); }
  });
  document.getElementById('td-assign-type')?.addEventListener('change', (ev) => { document.getElementById('td-assign-worker').innerHTML = workerOptions(ev.target.value, ''); });
  document.getElementById('td-assign')?.addEventListener('click', async () => {
    try {
      const res = await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/assign`, { assigned_harness: document.getElementById('td-assign-type').value, assigned_worker: document.getElementById('td-assign-worker').value });
      showToast((res.warnings && res.warnings[0]) || `Now for ${describeAssignment(res.task)}`);
      await refreshAll();
      await openTaskDetail(taskId);
    } catch (err) { showToast(err.message); }
  });
  document.getElementById('td-archive')?.addEventListener('click', async () => {
    try { await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/archive`, { reason: 'Archived from Web UI' }); document.getElementById('task-detail-dialog').close(); showToast('Task archived'); await refreshAll(); } catch (err) { showToast(err.message); }
  });
  document.getElementById('td-unarchive-done')?.addEventListener('click', async () => {
    try { await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/unarchive`, { status: 'done', note: 'Restored from Web UI' }); document.getElementById('task-detail-dialog').close(); showToast('Restored to Done'); await refreshAll(); } catch (err) { showToast(err.message); }
  });
  document.getElementById('td-unarchive-ready')?.addEventListener('click', async () => {
    try { await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/unarchive`, { status: 'ready', note: 'Reopened from Web UI' }); document.getElementById('task-detail-dialog').close(); showToast('Reopened to Ready'); await refreshAll(); } catch (err) { showToast(err.message); }
  });
  document.getElementById('task-detail-dialog').showModal();
}
