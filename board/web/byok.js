// Zero-build ES module for Technical BYOK & OpenRouter Explainer + Interactive Config Generator.

import { esc, downloadBlobText } from '/ui-utils.js';

const FALLBACK_BYOK_PROVIDERS = [
  {
    id: 'openrouter',
    name: 'OpenRouter',
    description: 'Single API key routing to hundreds of models across providers with tier-based cost control.',
    api_key_env: 'OPENROUTER_API_KEY',
    base_url_env: 'OPENAI_API_BASE',
    default_base_url: 'https://openrouter.ai/api/v1',
    opencode_models: { fast: 'openrouter/deepseek/deepseek-chat', standard: 'openrouter/anthropic/claude-sonnet-4', deep: 'openrouter/anthropic/claude-opus-4' },
    aider_models: { fast: 'openrouter/deepseek/deepseek-chat', standard: 'openrouter/anthropic/claude-sonnet-4', deep: 'openrouter/anthropic/claude-opus-4' },
    notes: 'Ideal for mixing pennies-per-run draft models on fast/standard cards with frontier models on deep cards.',
  },
  {
    id: 'deepseek',
    name: 'DeepSeek API',
    description: 'Ultra-low-cost OpenAI-compatible API ideal for summaries, drafts, and routine tasks.',
    api_key_env: 'DEEPSEEK_API_KEY',
    base_url_env: 'OPENAI_API_BASE',
    default_base_url: 'https://api.deepseek.com/v1',
    opencode_models: { fast: 'deepseek/deepseek-chat', standard: 'deepseek/deepseek-chat', deep: 'deepseek/deepseek-reasoner' },
    aider_models: { fast: 'deepseek/deepseek-chat', standard: 'deepseek/deepseek-chat', deep: 'deepseek/deepseek-reasoner' },
    notes: 'Store your key only in ~/.config/agent-board/secrets.env (chmod 600), never in board comments.',
  },
  {
    id: 'ollama',
    name: 'Ollama (Local)',
    description: 'Run local open-weight models on your own hardware with zero API charges.',
    api_key_env: 'OLLAMA_API_BASE',
    base_url_env: 'OPENAI_API_BASE',
    default_base_url: 'http://127.0.0.1:11434/v1',
    opencode_models: { fast: 'ollama/qwen2.5-coder:7b', standard: 'ollama/qwen2.5-coder:14b', deep: 'ollama/deepseek-r1:14b' },
    aider_models: { fast: 'ollama_chat/qwen2.5-coder:7b', standard: 'ollama_chat/qwen2.5-coder:14b', deep: 'ollama_chat/deepseek-r1:14b' },
    notes: 'Ensure the host meets min_mem_mb before running larger local models.',
  },
];

export function initByok({
  showToast,
  getPublicUrl,
  renderLanePicker,
  getLanePickerValues,
  switchTab,
}) {
  let providers = [...FALLBACK_BYOK_PROVIDERS];
  let selectedProviderId = 'openrouter';
  let selectedHarness = 'opencode';
  let initialized = false;

  const $ = (id) => document.getElementById(id);

  function getProvider(id) {
    return providers.find((p) => p.id === id) || providers[0];
  }

  function applyProviderDefaults(providerId) {
    const p = getProvider(providerId);
    if (!p) return;
    const models = selectedHarness === 'aider' ? p.aider_models : p.opencode_models;
    if ($('byok-base-url')) $('byok-base-url').value = p.default_base_url || '';
    if ($('byok-base-url-wrap')) $('byok-base-url-wrap').hidden = !p.base_url_env;
    if ($('byok-model-fast')) $('byok-model-fast').value = models?.fast || '';
    if ($('byok-model-std')) $('byok-model-std').value = models?.standard || '';
    if ($('byok-model-deep')) $('byok-model-deep').value = models?.deep || '';
    if ($('byok-provider-note')) $('byok-provider-note').textContent = `${p.description} ${p.notes || ''}`.trim();
    if ($('byok-worker-id') && !$('byok-worker-id').dataset.touched) {
      $('byok-worker-id').value = `${p.id}-${selectedHarness}`;
    }
    updateOutputs();
  }

  function buildSecretsEnv() {
    const p = getProvider(selectedProviderId);
    const prefix = selectedHarness === 'aider' ? 'AIDER' : 'OPENCODE';
    const fast = ($('byok-model-fast')?.value || '').trim();
    const std = ($('byok-model-std')?.value || '').trim();
    const deep = ($('byok-model-deep')?.value || '').trim();
    const baseUrl = ($('byok-base-url')?.value || '').trim();
    const lines = [
      '# Save to ~/.config/agent-board/secrets.env and run: chmod 600 ~/.config/agent-board/secrets.env',
      '# NEVER paste real API keys into board comments or commit this file.',
      '',
    ];
    if (p.id === 'ollama') {
      lines.push(`OLLAMA_API_BASE="${baseUrl || 'http://127.0.0.1:11434/v1'}"`);
    } else {
      lines.push(`${p.api_key_env || 'OPENAI_API_KEY'}="YOUR_API_KEY_HERE"`);
      if (p.base_url_env && baseUrl) {
        lines.push(`${p.base_url_env}="${baseUrl}"`);
      }
    }
    lines.push('');
    lines.push(`# Model tier routing used by adapters/${selectedHarness}.sh`);
    if (fast) lines.push(`${prefix}_MODEL_FAST="${fast}"`);
    if (std) lines.push(`${prefix}_MODEL_STANDARD="${std}"`);
    if (deep) lines.push(`${prefix}_MODEL_DEEP="${deep}"`);
    return lines.join('\n') + '\n';
  }

  function buildInstallCmd() {
    const url = (getPublicUrl() || window.location.origin).replace(/\/+$/, '');
    const workerId = ($('byok-worker-id')?.value || `${selectedProviderId}-${selectedHarness}`).trim();
    const rolesArr = getLanePickerValues('byok-roles');
    const roles = rolesArr.length ? rolesArr.join(',') : 'general';
    const worktree = $('byok-worktree')?.checked ? ' --worktree' : '';
    return `# 1. Load your 0600 secrets file on the worker host:\nset -a; source ~/.config/agent-board/secrets.env; set +a\n\n# 2. Install the pull-worker (replace abt_... with a scoped token or use --join-code):\nbash worker-install.sh \\\n  --url "${url}" \\\n  --token "abt_YOUR_SCOPED_WORKER_TOKEN" \\\n  --worker-id "${workerId}" \\\n  --role "${roles}" \\\n  --harness "${selectedHarness}"${worktree}`;
  }

  function buildSmokeCmd() {
    const workerId = ($('byok-worker-id')?.value || `${selectedProviderId}-${selectedHarness}`).trim();
    return `# Verify one pull cycle safely with your secrets loaded:\nset -a; source ~/.config/agent-board/secrets.env; set +a\nagent-worker --once\n\n# Inspect worker heartbeat & status:\nagent-board workers | grep "${workerId}"`;
  }

  function updateOutputs() {
    if ($('byok-env-out')) $('byok-env-out').textContent = buildSecretsEnv();
    if ($('byok-install-out')) $('byok-install-out').textContent = buildInstallCmd();
    if ($('byok-smoke-out')) $('byok-smoke-out').textContent = buildSmokeCmd();
  }

  function renderByokCard(providerList = null) {
    if (Array.isArray(providerList) && providerList.length) {
      providers = providerList;
    }
    const card = $('byok-card');
    if (!card) return;
    const opts = providers.map((p) => `<option value="${esc(p.id)}"${p.id === selectedProviderId ? ' selected' : ''}>${esc(p.name)}</option>`).join('');
    if (!initialized) {
      initialized = true;
      card.innerHTML = `
        <div class="card-head">
          <div>
            <h2>3. BYOK &amp; OpenRouter Path (Technical)</h2>
            <p class="desc">Run pay-as-you-go API keys (OpenRouter, DeepSeek, Gemini, Anthropic, OpenAI, xAI) or local free models (Ollama) through <code>opencode</code> or <code>aider</code>.</p>
          </div>
          <span class="pill" data-tone="pair">CLI + 0600 Secrets</span>
        </div>
        <details class="eng-details" id="byok-details"${document.body.dataset.viewMode === 'engineer' ? ' open' : ''}>
          <summary>Show BYOK Explainer &amp; Interactive Config Generator</summary>
          <div class="eng-details-body">
        <div class="byok-explainer">
          <strong>How BYOK works today in Agent Board</strong>
          <ul style="margin:0;padding-inline-start:1.15rem;display:grid;gap:0.25rem">
            <li><strong>Tiered cost routing:</strong> Both <code>adapters/opencode.sh</code> and <code>adapters/aider.sh</code> automatically read <code>MODEL_TIER</code> (<code>fast</code>, <code>standard</code>, <code>deep</code>) from each card and swap to the matching <code>*_MODEL_FAST</code>, <code>*_MODEL_STANDARD</code>, or <code>*_MODEL_DEEP</code> env var.</li>
            <li><strong>Zero-leak secret hygiene:</strong> API keys stay on your worker machine inside <code>~/.config/agent-board/secrets.env</code> (<code>chmod 600</code>). Keys are never stored in SQLite or pasted into task comments.</li>
            <li><strong>Coming next (<code>v1.3.0</code> side quest):</strong> A native zero-CLI Python stdlib OpenRouter/BYOK runner for non-coding business tasks so owners won't need to install <code>opencode</code> or <code>aider</code>.</li>
          </ul>
        </div>
        <div class="byok-grid">
          <div class="field">
            <label for="byok-provider">Provider Preset</label>
            <select id="byok-provider">${opts}</select>
          </div>
          <div class="field">
            <label for="byok-harness">Worker Adapter</label>
            <select id="byok-harness">
              <option value="opencode">opencode (multi-provider CLI)</option>
              <option value="aider">aider (git-native CLI)</option>
            </select>
          </div>
          <div class="field">
            <label for="byok-worker-id">Worker ID</label>
            <input id="byok-worker-id" class="mono" value="openrouter-opencode" placeholder="e.g. openrouter-worker">
          </div>
          <div class="field" id="byok-base-url-wrap">
            <label for="byok-base-url">API Base URL</label>
            <input id="byok-base-url" class="mono" placeholder="https://openrouter.ai/api/v1">
          </div>
        </div>
        <p id="byok-provider-note" style="margin:0;font-size:0.8rem;color:var(--muted)"></p>
        <div class="byok-grid">
          <div class="field"><label for="byok-model-fast">FAST Tier Model</label><input id="byok-model-fast" class="mono"></div>
          <div class="field"><label for="byok-model-std">STANDARD Tier Model</label><input id="byok-model-std" class="mono"></div>
          <div class="field"><label for="byok-model-deep">DEEP Tier Model</label><input id="byok-model-deep" class="mono"></div>
        </div>
        <div class="field">
          <label>Target Lanes</label>
          <div id="byok-roles" class="lane-picker"></div>
          <label style="display:inline-flex;align-items:center;gap:0.4rem;font-size:0.8rem;cursor:pointer;margin-top:0.25rem">
            <input type="checkbox" id="byok-worktree" checked> Isolate each task in its own git branch (<code>--worktree</code>)
          </label>
        </div>
        <div class="byok-outputs">
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.35rem;flex-wrap:wrap;gap:0.4rem">
              <strong style="font-size:0.84rem">A. <code>~/.config/agent-board/secrets.env</code> (<code>chmod 600</code>)</strong>
              <button type="button" class="btn btn-sm" id="btn-byok-dl-env">Download secrets.env.example</button>
            </div>
            <div class="code-wrap">
              <button type="button" class="btn copy-btn" data-copy="byok-env-out">Copy</button>
              <pre class="codebox" id="byok-env-out"></pre>
            </div>
          </div>
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.35rem;flex-wrap:wrap;gap:0.4rem">
              <strong style="font-size:0.84rem">B. Install Pull-Worker</strong>
              <button type="button" class="btn btn-sm" id="btn-byok-dl-json">Download worker.json</button>
            </div>
            <div class="code-wrap">
              <button type="button" class="btn copy-btn" data-copy="byok-install-out">Copy</button>
              <pre class="codebox" id="byok-install-out"></pre>
            </div>
          </div>
          <div>
            <strong style="font-size:0.84rem;display:block;margin-bottom:0.35rem">C. Smoke-Test One Run</strong>
            <div class="code-wrap">
              <button type="button" class="btn copy-btn" data-copy="byok-smoke-out">Copy</button>
              <pre class="codebox" id="byok-smoke-out"></pre>
            </div>
          </div>
        </div>
          </div>
        </details>
      `;

      $('byok-provider').addEventListener('change', (e) => {
        selectedProviderId = e.target.value;
        applyProviderDefaults(selectedProviderId);
      });
      $('byok-harness').addEventListener('change', (e) => {
        selectedHarness = e.target.value;
        applyProviderDefaults(selectedProviderId);
      });
      $('byok-worker-id').addEventListener('input', (e) => {
        e.target.dataset.touched = '1';
        updateOutputs();
      });
      ['byok-base-url', 'byok-model-fast', 'byok-model-std', 'byok-model-deep', 'byok-worktree'].forEach((id) => {
        $(id)?.addEventListener('input', updateOutputs);
        $(id)?.addEventListener('change', updateOutputs);
      });
      $('byok-roles')?.addEventListener('change', updateOutputs);
      $('btn-byok-dl-env').addEventListener('click', () => {
        downloadBlobText('byok-secrets.env.example', buildSecretsEnv(), 'text/plain');
        showToast('Downloaded byok-secrets.env.example');
      });
      $('btn-byok-dl-json').addEventListener('click', () => {
        const url = (getPublicUrl() || window.location.origin).replace(/\/+$/, '');
        const rolesArr = getLanePickerValues('byok-roles');
        const workerId = ($('byok-worker-id')?.value || `${selectedProviderId}-${selectedHarness}`).trim();
        const cfg = {
          board_url: url,
          token: 'abt_YOUR_SCOPED_WORKER_TOKEN',
          worker_id: workerId,
          roles: rolesArr.length ? [rolesArr[0]] : ['general'],
          fallbacks: rolesArr.slice(1),
          harness: selectedHarness,
          worktree: Boolean($('byok-worktree')?.checked),
          min_mem_mb: 512,
          heartbeat_sec: 240,
        };
        downloadBlobText('worker.json', JSON.stringify(cfg, null, 2) + '\n');
        showToast('Downloaded worker.json');
      });
      renderLanePicker('byok-roles', ['general']);
      applyProviderDefaults(selectedProviderId);
    } else {
      const sel = $('byok-provider');
      if (sel) sel.innerHTML = opts;
      updateOutputs();
    }
  }

  function openByokSection(providerId = '') {
    switchTab('setup');
    if (providerId && providers.some((p) => p.id === providerId)) {
      selectedProviderId = providerId;
    }
    renderByokCard();
    if ($('byok-details')) $('byok-details').open = true;
    if ($('byok-provider')) $('byok-provider').value = selectedProviderId;
    applyProviderDefaults(selectedProviderId);
    $('byok-card')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  return { renderByokCard, openByokSection };
}
