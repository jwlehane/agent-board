// Pure UI formatting, Markdown, badge, and snippet helpers (zero-build ES module).

export function esc(s) {
  return String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
}

export function fmtDur(sec) {
  sec = Math.max(0, Number(sec || 0));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`;
  return `${Math.floor(sec / 86400)}d ${Math.floor((sec % 86400) / 3600)}h`;
}

export function fmtCompactAge(sec) {
  sec = Math.max(0, Number(sec || 0));
  if (sec < 60) return '<1m';
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h`;
  const days = sec / 86400;
  return days >= 10 ? `${Math.round(days)}d` : `${Math.round(days * 10) / 10}d`;
}

export function fmtAbsTime(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString();
}

export function renderInlineMd(escapedText) {
  const codeSlots = [];
  let s = escapedText.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSlots.length;
    codeSlots.push(`<code>${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });
  // Markdown links [label](https://...) — strictly http(s)
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, lbl, url) =>
    `<a href="${url}" target="_blank" rel="noopener noreferrer">${lbl}</a>`
  );
  // Bare https:// links (avoid already linked href="...")
  s = s.replace(/(^|[\s(>])(https?:\/\/[^\s<)]+)/g, (_, pre, url) => {
    const clean = url.replace(/[.,;:!?]+$/, '');
    const trail = url.slice(clean.length);
    return `${pre}<a href="${clean}" target="_blank" rel="noopener noreferrer">${clean}</a>${trail}`;
  });
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^\w*])\*([^*\n]+)\*(?!\w)/g, '$1<em>$2</em>');
  s = s.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeSlots[Number(idx)] || '');
  return s;
}

export function renderMarkdown(raw) {
  const text = String(raw ?? '').replace(/\r\n?/g, '\n').trim();
  if (!text) return '';
  const escaped = esc(text);
  const codeBlocks = [];
  const withPlaceholders = escaped.replace(/```[^\n]*\n([\s\S]*?)```/g, (_, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push(`<pre class="md-code"><code>${code.replace(/\n$/, '')}</code></pre>`);
    return `\n\u0000BLOCK${idx}\u0000\n`;
  });

  const lines = withPlaceholders.split('\n');
  const out = [];
  let listType = null;
  let paraBuf = [];

  const flushPara = () => {
    if (!paraBuf.length) return;
    out.push(`<p>${renderInlineMd(paraBuf.join('<br>'))}</p>`);
    paraBuf = [];
  };
  const closeList = () => {
    if (!listType) return;
    out.push(listType === 'ul' ? '</ul>' : '</ol>');
    listType = null;
  };

  for (const line of lines) {
    const trimmed = line.trim();
    const blockMatch = trimmed.match(/^\u0000BLOCK(\d+)\u0000$/);
    if (blockMatch) {
      flushPara();
      closeList();
      out.push(codeBlocks[Number(blockMatch[1])] || '');
      continue;
    }
    if (!trimmed) {
      flushPara();
      closeList();
      continue;
    }
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      flushPara();
      closeList();
      const lvl = Math.min(5, hMatch[1].length + 2);
      out.push(`<h${lvl}>${renderInlineMd(hMatch[2])}</h${lvl}>`);
      continue;
    }
    const ulMatch = trimmed.match(/^[-*]\s+(.+)$/);
    if (ulMatch) {
      flushPara();
      if (listType !== 'ul') {
        closeList();
        out.push('<ul>');
        listType = 'ul';
      }
      out.push(`<li>${renderInlineMd(ulMatch[1])}</li>`);
      continue;
    }
    const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
    if (olMatch) {
      flushPara();
      if (listType !== 'ol') {
        closeList();
        out.push('<ol>');
        listType = 'ol';
      }
      out.push(`<li>${renderInlineMd(olMatch[1])}</li>`);
      continue;
    }
    closeList();
    paraBuf.push(trimmed);
  }
  flushPara();
  closeList();
  return out.join('');
}

export function needsSignoff(tier) {
  return tier === 'gate' || tier === 'review' || tier === 'pair';
}

export function tierToneOf(tier) {
  if (tier === 'gate') return 'warn';
  if (tier === 'review' || tier === 'pair') return 'pair';
  return 'ok';
}

export function describeReviewer(rt) {
  if (!rt) return 'any agent other than the builder may review';
  if (rt === 'other-type') return 'reviewer must be a different agent type than the builder';
  return `reviewer must be a ${rt} agent`;
}

export function pairChip(t) {
  if (t.tier !== 'pair') return '';
  const round = Number(t.review_round || 0);
  const roundHtml = round ? `<span class="pill" data-tone="warn" title="Reviewer asked for changes ${round} time(s)">round ${round + 1}</span>` : '';
  if (t.status !== 'review') return roundHtml;
  if (t.reviewer_worker) {
    return `<span class="pill" data-tone="pair" title="Being reviewed">reviewing: ${esc(t.reviewer_worker)}</span>${roundHtml}`;
  }
  return `<span class="pill" data-tone="warn" title="${esc(describeReviewer(t.reviewer_type))}">needs reviewer</span>${roundHtml}`;
}

export function describeAssignment(t) {
  if (t.assigned_worker) return `worker ${t.assigned_worker}`;
  if (t.assigned_harness) return `any available ${t.assigned_harness} agent`;
  return 'any agent in the lane';
}

export function assignmentChip(t, harnesses = []) {
  if (t.assigned_worker) {
    return `<span class="pill" title="Only worker ${esc(t.assigned_worker)} may claim this">for ${esc(t.assigned_worker)}</span>`;
  }
  if (t.assigned_harness) {
    const h = (harnesses || []).find((x) => x.id === t.assigned_harness);
    const none = t.status === 'ready' && h && !Number(h.online_workers || 0);
    return `<span class="pill"${none ? ' data-tone="warn"' : ''} title="${none ? 'No worker of this type is online' : 'Any available agent of this type may claim it'}">any ${esc(t.assigned_harness)}</span>`;
  }
  return '';
}

export function downloadBlobText(filename, text, mime = 'application/json') {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function parseLaneList(raw) {
  if (Array.isArray(raw)) return raw.map((x) => String(x || '').trim()).filter(Boolean);
  return String(raw || '').split(',').map((s) => s.trim()).filter(Boolean);
}

export function compareSemver(a, b) {
  const parse = (v) => String(v || '').trim().replace(/^v/i, '').split(/[-+]/)[0]
    .split('.').map((p) => { const m = p.match(/^(\d+)/); return m ? Number(m[1]) : 0; });
  const pa = parse(a);
  const pb = parse(b);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i += 1) {
    const da = pa[i] || 0;
    const db = pb[i] || 0;
    if (da !== db) return da < db ? -1 : 1;
  }
  return 0;
}

export function renderWorkerMetaPills(meta, serverVersion = '', capabilities = []) {
  const hasMeta = meta && typeof meta === 'object';
  const caps = Array.isArray(capabilities) ? capabilities : [];
  if (!hasMeta && !caps.length) return '';
  const pills = [];
  if (hasMeta && meta.worker_version) {
    const wv = String(meta.worker_version).replace(/^v/i, '');
    const behind = serverVersion && compareSemver(wv, serverVersion) < 0;
    pills.push(behind
      ? `<span class="pill" data-tone="warn" title="Worker v${esc(wv)} is behind board v${esc(String(serverVersion).replace(/^v/i, ''))} — run 'agent-board update --tagged' on this host">v${esc(wv)} · update</span>`
      : `<span class="pill" data-tone="ok" title="Worker code version">v${esc(wv)}</span>`);
  }
  if (hasMeta && meta.cgroup_version != null) {
    pills.push(`<span class="pill" data-tone="${Number(meta.cgroup_version) >= 2 ? 'ok' : ''}" title="Host cgroup hierarchy">cg v${esc(meta.cgroup_version)}</span>`);
  }
  if (hasMeta && meta.swap_total_mb != null) {
    const gb = (Number(meta.swap_total_mb) / 1024).toFixed(1);
    pills.push(`<span class="pill" data-tone="${Number(meta.swap_total_mb) === 0 ? 'warn' : ''}" title="Total swap configured">swap ${gb}G</span>`);
  }
  if (hasMeta && meta.avmc_tier) {
    pills.push(`<span class="pill" title="avmc memory tier">avmc:${esc(meta.avmc_tier)}</span>`);
  }
  if (hasMeta && meta.avmc_open_issues != null) {
    const n = Number(meta.avmc_open_issues);
    pills.push(`<span class="pill" data-tone="${n > 0 ? 'warn' : 'ok'}" title="Open avmc host issues">avmc issues:${n}</span>`);
  }
  if (hasMeta && meta.node_heap_cap_mb != null) {
    pills.push(`<span class="pill" title="NODE_OPTIONS max-old-space-size">heap ${esc(meta.node_heap_cap_mb)}M</span>`);
  }
  if (hasMeta && meta.agy_bin) {
    pills.push(`<span class="pill" data-tone="${meta.agy_bin === 'agy-headless' ? 'ok' : ''}" title="Detected AGY binary">${esc(meta.agy_bin)}</span>`);
  }
  if (hasMeta && meta.disk_free_mb != null) {
    const freeMb = Number(meta.disk_free_mb);
    const usedPct = meta.disk_used_pct != null ? Number(meta.disk_used_pct) : null;
    const freeLbl = freeMb >= 1024 ? `${(freeMb / 1024).toFixed(1)}G free` : `${freeMb}M free`;
    const diskLow = freeMb < 500 || (usedPct != null && usedPct > 90);
    pills.push(`<span class="pill" data-tone="${diskLow ? 'danger' : ''}" title="Host free disk space">disk ${usedPct != null ? `${esc(usedPct)}% · ` : ''}${esc(freeLbl)}</span>`);
  }
  if (hasMeta && meta.last_auth_mismatch?.task_id) {
    pills.push(`<span class="pill" data-tone="danger" title="${esc(meta.last_auth_mismatch.reason || 'HTTP 401/403 role mismatch')}">auth_mismatch:${esc(meta.last_auth_mismatch.task_id)}</span>`);
  }
  for (const cap of caps.slice(0, 4)) {
    pills.push(`<span class="pill" title="Declared worker capability">cap:${esc(cap)}</span>`);
  }
  return pills.length ? `<div class="telemetry-pills">${pills.join('')}</div>` : '';
}

export function buildHarnessOptgroups(items) {
  const groups = [
    ['cli', 'CLI Pull-Workers'],
    ['gui', 'GUI / IDE Agents'],
    ['cloud', 'Cloud / Hosted Agents'],
  ];
  return groups.map(([t, lbl]) => {
    const sub = items.filter((a) => a.type === t);
    if (!sub.length) return '';
    return `<optgroup label="${lbl}">${sub.map((a) => `<option value="${esc(a.id)}">${esc(a.name)}</option>`).join('')}</optgroup>`;
  }).join('');
}

export function buildConnectionSnippets(agent, url, token, label, roles, withAvmc = false) {
  const avmcFlag = withAvmc ? ' --with-avmc' : '';
  const cmdPrefix = agent.adapter === 'custom' && agent.default_cmd
    ? `CUSTOM_AGENT_CMD="${String(agent.default_cmd).replaceAll('"', '\\"')}" `
    : '';
  const cliSnippet = `${cmdPrefix}bash worker-install.sh --url "${url}" --token "${token}" --worker-id "${label}" --role "${roles}" --harness "${agent.id}"${avmcFlag}`;
  const stdioSnippet = JSON.stringify({
    mcpServers: {
      'agent-board': {
        command: 'agent-board-mcp',
        env: { AGENT_BOARD_URL: url, AGENT_BOARD_TOKEN: token },
      },
    },
  }, null, 2);
  const mcpUrl = `${url.replace(/\/$/, '')}/mcp`;
  const httpSnippet = agent.id === 'claude-duet'
    ? `1. Expose your board over HTTPS (see Setup & DNS tab, e.g. Cloudflare Tunnel).\n2. In Claude (Web / Mobile / Duet) -> Settings -> Connectors -> Add Custom Connector:\n   URL: ${mcpUrl}\n3. When the OAuth 2.1 consent page opens, paste your token:\n   ${token}`
    : (agent.id === 'instinct'
      ? `1. Expose your board over HTTPS (see Setup & DNS tab).\n2. Check Instinct -> Connected Apps / Integrations for a custom MCP URL field:\n   URL: ${mcpUrl}\n   Header: Authorization: Bearer ${token}\n3. If your tier does not expose a manual URL field, prompt Instinct directly with the URL and this scoped non-human Bearer key (never give it an Owner Approver key).`
      : `Streamable HTTP MCP URL: ${mcpUrl}\nHeader: Authorization: Bearer ${token}\n\n# Note: Cloud agents require a public HTTPS URL (see Setup & DNS tab).`);

  let primaryLabel = 'Suggested Setup (CLI Pull-Worker):';
  let primaryOut = cliSnippet;
  if (agent.type === 'gui') {
    if (agent.id === 'agy-ide') {
      primaryLabel = 'Suggested Setup (Antigravity IDE / --hub / agentview — Local stdio MCP):';
      primaryOut = `${stdioSnippet}\n\n# Launch Antigravity after saving the MCP config above (CLI v1.6.1+ / v1.6.2+):\n# Browser workspace (http://localhost:4400; remote: ssh -L 4400:localhost:4400 <host> or --remote-control):\nagy --hub\n\n# Persistent split-terminal cockpit (backed by agy server; survives SSH drops):\nagy agentview --needs-you\n# Monitor cloud Remote Agents:\nagy agentview --remote-agent`;
    } else {
      primaryLabel = `Suggested Setup (${agent.name} — Private Local stdio MCP Bridge):`;
      primaryOut = stdioSnippet;
    }
  } else if (agent.type === 'cloud') {
    primaryLabel = `Suggested Setup (${agent.name} — Streamable HTTP MCP):`;
    primaryOut = httpSnippet;
  }
  return { primaryLabel, primaryOut, cliSnippet, stdioSnippet, httpSnippet };
}
