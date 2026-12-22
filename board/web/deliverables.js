// Zero-build ES module for Awaiting-Ship deliverables, pinned Status & Next Action banner, and PR chips.

export function safeHttpUrl(raw) {
  const s = String(raw || '').trim();
  return /^https?:\/\//i.test(s) ? s : '';
}

export function renderDeliverableChips(deliverables, esc) {
  const items = Array.isArray(deliverables) ? deliverables : [];
  const valid = items.filter((d) => d && safeHttpUrl(d.url));
  if (!valid.length) return '';
  return `<div class="deliv-chips">${valid.map((d) => {
    const url = safeHttpUrl(d.url);
    const isPr = d.kind === 'pr';
    const icon = isPr ? 'PR ' : (d.kind === 'release' ? 'REL ' : '↗ ');
    const label = d.label || url;
    return `<a class="deliv-chip${isPr ? ' deliv-pr' : ''}" href="${esc(url)}" target="_blank" rel="noopener noreferrer" data-deliv-link="1">${esc(icon)}${esc(label)}</a>`;
  }).join('')}</div>`;
}

export function renderStatusBanner(detail, opts = {}) {
  const { esc, fmtCompactAge, isAdvisor } = opts;
  const t = (detail && detail.task) || {};
  const delivs = Array.isArray(t.deliverables) ? t.deliverables : [];
  const chipsHtml = renderDeliverableChips(delivs, esc);
  const ageTxt = fmtCompactAge ? fmtCompactAge(t.in_status_sec) : '';
  const latestHo = ((detail && detail.handoffs) || [])[0];

  let tone = 'neutral';
  let heading = `Status: ${t.status || 'ready'}${ageTxt ? ` (${ageTxt})` : ''}`;
  let summary = '';
  let actionHtml = '';

  if (t.status === 'done' && t.awaiting_ship) {
    tone = 'review';
    heading = `Awaiting Ship${ageTxt ? ` (${ageTxt})` : ''}`;
    summary = t.next_human_action || 'Deliverable is built and waiting on human merge or deploy.';
    if (!isAdvisor) {
      actionHtml = `<button type="button" class="btn btn-primary btn-sm" data-ship-task="${esc(t.id)}">Mark Shipped / Cleared</button>`;
    }
  } else if (t.status === 'review') {
    tone = 'review';
    heading = `Awaiting Review${ageTxt ? ` (${ageTxt})` : ''}`;
    summary = (latestHo && latestHo.conclusion) || t.latest_handoff_conclusion || t.next_human_action || 'Ready for human review.';
  } else if (t.status === 'blocked') {
    tone = 'blocked';
    heading = `Blocked (${t.block_kind || 'needs_input'}${ageTxt ? ` · ${ageTxt}` : ''})`;
    summary = t.block_reason || 'Action needed to unblock this card.';
  } else if (t.status === 'done' && t.shipped_at) {
    tone = 'ok';
    heading = `Shipped by ${t.shipped_by || 'human'}`;
    summary = t.next_human_action || '';
  } else if (!delivs.length && !t.next_human_action) {
    return '';
  } else {
    summary = t.next_human_action || '';
  }

  return `<div class="callout-banner status-banner" data-tone="${esc(tone)}">
    <div class="status-banner-head">
      <strong>${esc(heading)}</strong>
      ${actionHtml}
    </div>
    ${summary ? `<span style="white-space:pre-wrap">${esc(summary)}</span>` : ''}
    ${chipsHtml}
  </div>`;
}

export function renderTodayShipExtras(it, opts = {}) {
  if (!it || it.kind !== 'awaiting_ship') return '';
  const { esc, isAdvisor } = opts;
  const chips = renderDeliverableChips(it.deliverables, esc);
  const id = (it.task_ids && it.task_ids[0]) || '';
  const shipBtn = (!isAdvisor && id)
    ? `<button type="button" class="btn btn-primary btn-sm" data-ship-task="${esc(id)}">Mark Shipped</button>`
    : '';
  if (!chips && !shipBtn) return '';
  return `<div class="today-ship-extras">${chips}${shipBtn}</div>`;
}

export function renderDoneCardBadge(t, esc) {
  if (!t || t.status !== 'done') return '';
  if (t.awaiting_ship) {
    const prs = (Array.isArray(t.deliverables) ? t.deliverables : []).filter((d) => d.kind === 'pr').length;
    const lbl = prs ? `Awaiting Ship (${prs} PR${prs === 1 ? '' : 's'})` : 'Awaiting Ship';
    return `<span class="pill" data-tone="warn">${esc(lbl)}</span>`;
  }
  if (t.shipped_at) {
    return `<span class="pill" data-tone="ok">Shipped</span>`;
  }
  return '';
}

export function initDeliverables({ api, showToast, refreshAll, getOpenTaskId, openTaskDetail, esc, fmtCompactAge, getIsAdvisor }) {
  document.addEventListener('click', async (e) => {
    const link = e.target.closest('a[data-deliv-link]');
    if (link) {
      e.stopPropagation();
      return;
    }
    const btn = e.target.closest('button[data-ship-task]');
    if (!btn) return;
    e.preventDefault();
    e.stopPropagation();
    const taskId = btn.dataset.shipTask;
    if (!taskId) return;
    btn.disabled = true;
    try {
      await api('POST', `/api/tasks/${encodeURIComponent(taskId)}/ship`, {});
      showToast('Marked shipped');
      await refreshAll();
      if (getOpenTaskId && getOpenTaskId() === taskId) {
        await openTaskDetail(taskId);
      }
    } catch (err) {
      btn.disabled = false;
      showToast(err && err.message ? err.message : 'Could not mark shipped');
    }
  });

  return {
    renderDeliverableChips: (delivs) => renderDeliverableChips(delivs, esc),
    renderStatusBanner: (detail) => renderStatusBanner(detail, { esc, fmtCompactAge, isAdvisor: getIsAdvisor() }),
    renderTodayShipExtras: (it) => renderTodayShipExtras(it, { esc, isAdvisor: getIsAdvisor() }),
    renderDoneCardBadge: (t) => renderDoneCardBadge(t, esc),
  };
}
