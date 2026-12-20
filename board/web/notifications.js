// Zero-build ES module for multi-channel push notifications & HMAC webhooks UI.

const DEFAULT_EVENTS = [
  'task.gate_pending',
  'task.review',
  'task.blocked',
  'task.unblocked',
  'task.stale',
];

const KIND_LABELS = {
  telegram: 'Telegram',
  slack: 'Slack',
  discord: 'Discord',
  ntfy: 'ntfy',
  webhook: 'Webhook',
};

function parseHeadersText(raw) {
  const txt = (raw || '').trim();
  if (!txt) return {};
  const parsed = JSON.parse(txt);
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('Custom headers must be a JSON object (e.g. {"X-Team":"ops"}).');
  }
  return parsed;
}

export function initNotifications({ api, esc, showToast, fmtAbsTime, refreshAll, getIsAdmin }) {
  let channels = [];
  const tbody = document.getElementById('notifications-tbody');
  const envPill = document.getElementById('notif-env-pill');
  const dlg = document.getElementById('notification-dialog');
  const form = document.getElementById('notification-form');
  const histDlg = document.getElementById('notification-history-dialog');
  const histBody = document.getElementById('notification-history-body');
  const histTitle = document.getElementById('nh-title');

  const $ = (id) => document.getElementById(id);

  function syncKindFields() {
    const kind = $('nf-kind').value;
    form.querySelectorAll('[data-nf-section]').forEach((el) => {
      el.hidden = el.dataset.nfSection !== kind;
    });
  }

  function setSelectedEvents(events) {
    const want = new Set(Array.isArray(events) && events.length ? events : DEFAULT_EVENTS);
    form.querySelectorAll('input[name="nf-event"]').forEach((cb) => {
      cb.checked = want.has(cb.value);
    });
  }

  function getSelectedEvents() {
    return Array.from(form.querySelectorAll('input[name="nf-event"]:checked')).map((cb) => cb.value);
  }

  function openCreate() {
    $('nf-mode').value = 'create';
    $('nf-id').value = '';
    $('nf-title').textContent = 'Add Notification Channel';
    $('nf-status').textContent = '';
    form.reset();
    $('nf-kind').disabled = false;
    $('nf-kind').value = 'telegram';
    $('nf-roles').value = '*';
    $('nf-min-prio').value = '0';
    $('nf-enabled').checked = true;
    $('nf-tg-api').value = 'https://api.telegram.org';
    $('nf-dc-user').value = 'Agent Board';
    $('nf-ntfy-server').value = 'https://ntfy.sh';
    $('nf-clear-secret-wrap').hidden = true;
    $('nf-clear-secret').checked = false;
    $('nf-tg-token').placeholder = '123456:ABC...';
    $('nf-slack-url').placeholder = 'https://hooks.slack.com/services/...';
    $('nf-dc-url').placeholder = 'https://discord.com/api/webhooks/...';
    $('nf-ntfy-token').placeholder = 'Optional Bearer token';
    $('nf-wh-secret').placeholder = 'Optional HMAC-SHA256 signing secret';
    setSelectedEvents(DEFAULT_EVENTS);
    syncKindFields();
    dlg.showModal();
  }

  function openEdit(ch) {
    $('nf-mode').value = 'edit';
    $('nf-id').value = ch.id;
    $('nf-title').textContent = `Edit Channel: ${ch.name}`;
    $('nf-status').textContent = '';
    form.reset();
    $('nf-name').value = ch.name || '';
    $('nf-kind').value = ch.kind;
    $('nf-kind').disabled = true;
    $('nf-roles').value = (ch.roles || ['*']).join(', ');
    $('nf-min-prio').value = String(ch.min_priority ?? 0);
    $('nf-enabled').checked = Boolean(ch.enabled);
    $('nf-clear-secret').checked = false;
    const cfg = ch.config || {};
    $('nf-tg-token').value = '';
    $('nf-tg-token').placeholder = cfg.has_bot_token ? `Saved (${cfg.bot_token_masked}) — leave blank to keep` : '123456:ABC...';
    $('nf-tg-chat').value = cfg.chat_id || '';
    $('nf-tg-thread').value = cfg.message_thread_id || '';
    $('nf-tg-api').value = cfg.api_base || 'https://api.telegram.org';
    $('nf-slack-url').value = '';
    $('nf-slack-url').placeholder = cfg.has_webhook_url ? `Saved (${cfg.webhook_url_masked}) — leave blank to keep` : 'https://hooks.slack.com/services/...';
    $('nf-dc-url').value = '';
    $('nf-dc-url').placeholder = cfg.has_webhook_url ? `Saved (${cfg.webhook_url_masked}) — leave blank to keep` : 'https://discord.com/api/webhooks/...';
    $('nf-dc-user').value = cfg.username || 'Agent Board';
    $('nf-ntfy-server').value = cfg.server_url || 'https://ntfy.sh';
    $('nf-ntfy-topic').value = cfg.topic || '';
    $('nf-ntfy-token').value = '';
    $('nf-ntfy-token').placeholder = cfg.has_auth_token ? `Saved (${cfg.auth_token_masked}) — leave blank to keep` : 'Optional Bearer token';
    $('nf-wh-url').value = cfg.url || '';
    $('nf-wh-secret').value = '';
    $('nf-wh-secret').placeholder = cfg.has_secret ? `Saved (${cfg.secret_masked}) — leave blank to keep` : 'Optional HMAC-SHA256 signing secret';
    $('nf-wh-headers').value = cfg.headers ? JSON.stringify(cfg.headers) : '';
    $('nf-clear-secret-wrap').hidden = !((ch.kind === 'ntfy' && cfg.has_auth_token) || (ch.kind === 'webhook' && cfg.has_secret));
    setSelectedEvents(ch.events);
    syncKindFields();
    dlg.showModal();
  }

  function buildPayload(mode) {
    const kind = $('nf-kind').value;
    const isEdit = mode === 'edit';
    const config = {};
    if (kind === 'telegram') {
      const tok = $('nf-tg-token').value.trim();
      const chat = $('nf-tg-chat').value.trim();
      const thread = $('nf-tg-thread').value.trim();
      const apiBase = $('nf-tg-api').value.trim();
      if (!isEdit && !tok) throw new Error('Telegram bot token is required.');
      if (!chat) throw new Error('Telegram chat ID is required.');
      if (tok) config.bot_token = tok;
      config.chat_id = chat;
      if (thread) config.message_thread_id = Number(thread);
      if (apiBase) config.api_base = apiBase;
    } else if (kind === 'slack') {
      const url = $('nf-slack-url').value.trim();
      if (!isEdit && !url) throw new Error('Slack webhook URL is required.');
      if (url) config.webhook_url = url;
    } else if (kind === 'discord') {
      const url = $('nf-dc-url').value.trim();
      if (!isEdit && !url) throw new Error('Discord webhook URL is required.');
      if (url) config.webhook_url = url;
      const user = $('nf-dc-user').value.trim();
      if (user) config.username = user;
    } else if (kind === 'ntfy') {
      const serverUrl = $('nf-ntfy-server').value.trim() || 'https://ntfy.sh';
      const topic = $('nf-ntfy-topic').value.trim();
      const token = $('nf-ntfy-token').value.trim();
      if (!topic) throw new Error('ntfy topic is required.');
      config.server_url = serverUrl;
      config.topic = topic;
      if (token) config.auth_token = token;
    } else if (kind === 'webhook') {
      const url = $('nf-wh-url').value.trim();
      const secret = $('nf-wh-secret').value;
      if (!url) throw new Error('Webhook URL is required.');
      config.url = url;
      if (secret) config.secret = secret;
      const hdrsRaw = $('nf-wh-headers').value.trim();
      if (hdrsRaw) config.headers = parseHeadersText(hdrsRaw);
    }
    const events = getSelectedEvents();
    if (!events.length) throw new Error('Select at least one event.');
    const payload = {
      name: $('nf-name').value.trim(),
      config,
      events,
      roles: $('nf-roles').value.trim() || '*',
      min_priority: Number($('nf-min-prio').value || 0),
      enabled: $('nf-enabled').checked,
    };
    if (!isEdit) payload.kind = kind;
    if (isEdit && $('nf-clear-secret').checked) payload.clear_secret = true;
    return payload;
  }

  function render(data) {
    if (!tbody) return;
    channels = Array.isArray(data?.channels) ? data.channels : [];
    if (envPill) envPill.hidden = !data?.env_webhook_configured;
    if (!channels.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="5" style="color:var(--muted);text-align:center;padding:0.75rem">No push notification channels configured yet. Click "+ Add Channel" to connect Telegram, Slack, Discord, ntfy, or a signed webhook.</td></tr>`;
      return;
    }
    tbody.innerHTML = channels.map((ch) => {
      const evChips = (ch.events || []).map((ev) => `<span class="pill" style="font-size:0.68rem">${esc(ev.replace(/^task\./, ''))}</span>`).join(' ');
      const scopeParts = [];
      if ((ch.roles || ['*']).join(',') !== '*') scopeParts.push(`lanes: ${(ch.roles || []).join(', ')}`);
      if ((ch.min_priority || 0) > 0) scopeParts.push(`P${ch.min_priority}+`);
      const scopeHtml = scopeParts.length ? `<div style="font-size:0.7rem;color:var(--muted);margin-top:0.2rem">${esc(scopeParts.join(' · '))}</div>` : '';
      let statusTone = '';
      let statusLabel = 'never sent';
      if (!ch.enabled) {
        statusTone = 'warn';
        statusLabel = 'paused';
      } else if (ch.last_status === 'ok') {
        statusTone = 'ok';
        statusLabel = 'ok';
      } else if (ch.last_status === 'error') {
        statusTone = 'danger';
        statusLabel = 'error';
      }
      const errTitle = ch.last_error ? ` title="${esc(ch.last_error)}"` : '';
      const lastTime = ch.last_sent_at ? `<div class="mono" style="font-size:0.7rem;color:var(--muted)">${esc(fmtAbsTime(ch.last_sent_at))}</div>` : '';
      const actions = getIsAdmin()
        ? `<div style="display:flex;gap:0.35rem;flex-wrap:wrap">
             <button type="button" class="btn btn-sm btn-primary" data-notif-test="${esc(ch.id)}">Test</button>
             <button type="button" class="btn btn-sm" data-notif-history="${esc(ch.id)}">History</button>
             <button type="button" class="btn btn-sm" data-notif-edit="${esc(ch.id)}">Edit</button>
             <button type="button" class="btn btn-sm" data-notif-toggle="${esc(ch.id)}" data-enabled="${ch.enabled ? '1' : '0'}">${ch.enabled ? 'Pause' : 'Resume'}</button>
             <button type="button" class="btn btn-sm btn-danger" data-notif-delete="${esc(ch.id)}">Delete</button>
           </div>`
        : '—';
      return `<tr>
        <th scope="row"><strong>${esc(ch.name)}</strong><br><span class="mono" style="font-size:0.72rem;color:var(--muted)">${esc(ch.target_summary || '')}</span></th>
        <td data-label="Provider"><span class="pill">${esc(KIND_LABELS[ch.kind] || ch.kind)}</span></td>
        <td data-label="Events">${evChips}${scopeHtml}</td>
        <td data-label="Last Status"><span class="pill" data-tone="${statusTone}"${errTitle}>${esc(statusLabel)}</span>${lastTime}</td>
        <td class="cell-actions">${actions}</td>
      </tr>`;
    }).join('');
  }

  async function openHistory(ch) {
    histTitle.textContent = `Delivery History: ${ch.name}`;
    histBody.innerHTML = '<p class="desc" style="margin:0">Loading recent deliveries…</p>';
    histDlg.showModal();
    try {
      const res = await api('GET', `/api/notifications/${encodeURIComponent(ch.id)}/deliveries?limit=25`);
      const rows = Array.isArray(res.deliveries) ? res.deliveries : [];
      if (!rows.length) {
        histBody.innerHTML = '<p class="desc" style="margin:0">No deliveries recorded yet. Click "Test" to verify this channel.</p>';
        return;
      }
      histBody.innerHTML = `<div tabindex="0" role="region" aria-label="Delivery history" class="table-wrap">
        <table class="responsive-table">
          <thead><tr><th>Time</th><th>Event</th><th>Task</th><th>Result</th><th>Latency</th><th>Error</th></tr></thead>
          <tbody>${rows.map((d) => `<tr>
            <td class="mono" data-label="Time">${esc(fmtAbsTime(d.created_at))}</td>
            <td class="mono" data-label="Event">${esc(d.event)}</td>
            <td class="mono" data-label="Task">${esc(d.task_id || '—')}</td>
            <td data-label="Result"><span class="pill" data-tone="${d.ok ? 'ok' : 'danger'}">${d.ok ? 'ok' : 'fail'}${d.status_code ? ` (${d.status_code})` : ''}</span></td>
            <td class="mono" data-label="Latency">${esc(String(d.latency_ms))}ms</td>
            <td data-label="Error" style="font-size:0.74rem;color:var(--muted)">${esc(d.error || '—')}</td>
          </tr>`).join('')}</tbody>
        </table></div>`;
    } catch (err) {
      histBody.innerHTML = `<p style="color:var(--danger);margin:0">${esc(err.message)}</p>`;
    }
  }

  $('btn-add-notification')?.addEventListener('click', openCreate);
  $('nf-kind')?.addEventListener('change', syncKindFields);

  $('btn-check-stale-alerts')?.addEventListener('click', async () => {
    try {
      const res = await api('POST', '/api/notifications/check-stale', { dry_run: false });
      const n = Array.isArray(res.alerted) ? res.alerted.length : 0;
      showToast(n > 0 ? `Sent stale alerts for ${n} idle task(s)` : `Checked ${res.checked || 0} stale task(s) — no new alerts due`);
      await refreshAll();
    } catch (err) {
      showToast(err.message);
    }
  });

  form?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const mode = $('nf-mode').value;
    const id = $('nf-id').value;
    $('nf-status').textContent = '';
    try {
      const payload = buildPayload(mode);
      if (mode === 'edit') {
        await api('PATCH', `/api/notifications/${encodeURIComponent(id)}`, payload);
        showToast(`Updated channel "${payload.name}"`);
      } else {
        await api('POST', '/api/notifications', payload);
        showToast(`Added channel "${payload.name}"`);
      }
      dlg.close();
      await refreshAll();
    } catch (err) {
      $('nf-status').textContent = err.message;
    }
  });

  tbody?.addEventListener('click', async (e) => {
    try {
      const testBtn = e.target.closest('[data-notif-test]');
      if (testBtn) {
        testBtn.disabled = true;
        const res = await api('POST', `/api/notifications/${encodeURIComponent(testBtn.dataset.notifTest)}/test`, {});
        showToast(res.ok ? `Test sent (HTTP ${res.status_code || 200}, ${res.latency_ms}ms)` : `Test failed: ${res.error || 'unknown error'}`);
        await refreshAll();
        return;
      }
      const histBtn = e.target.closest('[data-notif-history]');
      if (histBtn) {
        const ch = channels.find((x) => x.id === histBtn.dataset.notifHistory);
        if (ch) await openHistory(ch);
        return;
      }
      const editBtn = e.target.closest('[data-notif-edit]');
      if (editBtn) {
        const ch = channels.find((x) => x.id === editBtn.dataset.notifEdit);
        if (ch) openEdit(ch);
        return;
      }
      const togBtn = e.target.closest('[data-notif-toggle]');
      if (togBtn) {
        const enabled = togBtn.dataset.enabled !== '1';
        await api('PATCH', `/api/notifications/${encodeURIComponent(togBtn.dataset.notifToggle)}`, { enabled });
        showToast(enabled ? 'Channel resumed' : 'Channel paused');
        await refreshAll();
        return;
      }
      const delBtn = e.target.closest('[data-notif-delete]');
      if (delBtn) {
        const cid = delBtn.dataset.notifDelete;
        await api('DELETE', `/api/notifications/${encodeURIComponent(cid)}`);
        showToast('Channel deleted');
        await refreshAll();
      }
    } catch (err) {
      showToast(err.message);
    }
  });

  return { render };
}
