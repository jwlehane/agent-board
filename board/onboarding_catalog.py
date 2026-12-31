"""board/onboarding_catalog.py — Static style, account-reveal & BYOK presets (stdlib only)."""

from __future__ import annotations

from typing import Any, Dict, List

STYLE_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "business",
        "name": "Running a Business",
        "tagline": "Plain-English departments with human approval on money & customer messages.",
        "lanes": [
            {"name": "operations", "display_name": "Operations", "default_tier": "notify", "description": "Day-to-day workflows, schedules, and vendor follow-ups."},
            {"name": "sales", "display_name": "Sales", "default_tier": "gate", "description": "Quotes, proposals, and customer-facing messages (needs approval)."},
            {"name": "marketing", "display_name": "Marketing", "default_tier": "notify", "description": "Drafts, website updates, and campaign ideas."},
            {"name": "books", "display_name": "Bookkeeping", "default_tier": "gate", "description": "Invoices, receipts, and bank questions (needs approval)."},
            {"name": "tech", "display_name": "Tech & Website", "default_tier": "notify", "description": "Website fixes, automations, and internal tools."},
        ],
    },
    {
        "id": "builder",
        "name": "Personal / Building Software",
        "tagline": "Engineering lanes ready for coding agents, isolated branches, and PR review.",
        "lanes": [
            {"name": "general", "display_name": "General", "default_tier": "notify", "description": "Triage, research, and uncategorized tasks."},
            {"name": "backend", "display_name": "Backend", "default_tier": "notify", "description": "APIs, databases, background jobs, and tests."},
            {"name": "frontend", "display_name": "Frontend", "default_tier": "notify", "description": "UI, accessibility, and mobile responsiveness."},
            {"name": "ops", "display_name": "Ops & Infra", "default_tier": "notify", "description": "Deploys, tunnels, backups, and monitoring."},
            {"name": "docs", "display_name": "Docs", "default_tier": "notify", "description": "Guides, changelogs, and user documentation."},
            {"name": "review", "display_name": "Review", "default_tier": "review", "description": "Plans, diffs, and deliverables agents can draft immediately, then pause for human Review Result sign-off."},
        ],
    },
]

ACCOUNT_CATALOG: List[Dict[str, Any]] = [
    {
        "provider": "google",
        "name": "Google / Gemini",
        "tagline": "Use free Gemini quota or unlock Antigravity background helpers with Google AI Pro/Ultra.",
        "accounts": [
            {
                "id": "google_free",
                "label": "Free Google / Gemini",
                "kind": "free",
                "note": "Uses Gemini CLI on free daily quota for drafts, research, and summaries.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "gemini-cli", "label": "gemini-helper", "is_lead": False, "role_hint": ["marketing", "docs", "general"], "reason": "Lightweight Gemini CLI helper using your free Google quota."},
                ],
            },
            {
                "id": "google_pro",
                "label": "Google AI Pro / Ultra (Paid)",
                "kind": "paid",
                "note": "Includes Antigravity in 3 modes: quiet background helpers (agy-headless), browser diff review (agy --hub on localhost:4400), and persistent split-terminal triage (agy agentview + agy server, survives SSH drops).",
                "suggest_byok": False,
                "tools": [
                    {"harness": "agy-headless", "label": "google-bg-worker", "is_lead": False, "role_hint": ["tech", "backend", "ops", "general"], "reason": "Always-on background helper powered by Antigravity (included with Google AI Pro/Ultra). Inspect finished work in agy --hub or monitor live turns in agy agentview."},
                    {"harness": "agy-ide", "label": "google-desktop", "is_lead": False, "role_hint": ["tech", "frontend", "backend", "general"], "optional": True, "reason": "Interactive Lead or builder in Antigravity App, browser workspace (agy --hub, remote via ssh -L or --remote-control), or terminal cockpit (agy agentview --needs-you) over local MCP — launch playbooks and inspect Review Result dossiers."},
                    {"harness": "gemini-cli", "label": "gemini-helper", "is_lead": False, "role_hint": ["marketing", "docs", "general"], "optional": True, "reason": "Fast Gemini terminal helper for text, research, and docs."},
                ],
            },
        ],
    },
    {
        "provider": "anthropic",
        "name": "Anthropic / Claude",
        "tagline": "Great as a morning Lead Assistant on your phone plus strong background coding/writing.",
        "accounts": [
            {
                "id": "claude_free",
                "label": "Claude Free",
                "kind": "free",
                "note": "You can paste drafts from Claude Free anytime. Live phone/web connectors require a paid Claude plan.",
                "suggest_byok": False,
                "tools": [],
            },
            {
                "id": "claude_pro",
                "label": "Claude Pro / Max (Paid)",
                "kind": "paid",
                "note": "Unlocks Claude on your phone & web (Duet) plus Claude Code background workers.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "claude-duet", "label": "claude-lead", "is_lead": True, "role_hint": ["*"], "reason": "Recommended Lead Assistant — launch playbooks, steer helpers, and check Review Result briefs from your phone or browser (human Review Result & Gate sign-offs stay yours)."},
                    {"harness": "claude", "label": "claude-worker", "is_lead": False, "role_hint": ["tech", "backend", "sales", "general"], "optional": True, "reason": "Background worker powered by Claude Code CLI."},
                    {"harness": "claude-gui", "label": "claude-desktop", "is_lead": False, "role_hint": ["operations", "marketing", "docs", "general"], "optional": True, "reason": "Claude Desktop app connected privately over local MCP."},
                ],
            },
            {
                "id": "anthropic_api",
                "label": "Anthropic API Key",
                "kind": "api",
                "note": "Pay-as-you-go API key for Claude Code or BYOK workers (OpenCode / Aider).",
                "suggest_byok": True,
                "tools": [
                    {"harness": "claude", "label": "claude-api-worker", "is_lead": False, "role_hint": ["tech", "backend", "general"], "reason": "Background worker using your Anthropic API key."},
                ],
            },
        ],
    },
    {
        "provider": "openai",
        "name": "OpenAI / ChatGPT",
        "tagline": "Connect ChatGPT on the web/phone or run Codex workers in the background.",
        "accounts": [
            {
                "id": "chatgpt_free",
                "label": "ChatGPT Free",
                "kind": "free",
                "note": "Use manually alongside the board. Live connectors & Codex require Plus/Pro or an API key.",
                "suggest_byok": False,
                "tools": [],
            },
            {
                "id": "chatgpt_plus",
                "label": "ChatGPT Plus / Pro (Paid)",
                "kind": "paid",
                "note": "Connects ChatGPT / Codex Web plus Codex background workers included in your plan.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "codex-web", "label": "chatgpt-web", "is_lead": False, "role_hint": ["marketing", "operations", "docs", "general"], "reason": "Hosted ChatGPT / Codex Web session or Lead connector over HTTPS /mcp — run tasks on demand and hand off deliverables for your Review Result sign-off."},
                    {"harness": "codex", "label": "codex-worker", "is_lead": False, "role_hint": ["tech", "backend", "operations", "general"], "reason": "Background helper powered by OpenAI Codex CLI."},
                ],
            },
            {
                "id": "openai_api",
                "label": "OpenAI API Key",
                "kind": "api",
                "note": "Pay-as-you-go OpenAI API key for Codex or BYOK workers (OpenCode / Aider).",
                "suggest_byok": True,
                "tools": [
                    {"harness": "codex", "label": "codex-api-worker", "is_lead": False, "role_hint": ["tech", "backend", "general"], "reason": "Background worker using your OpenAI API key."},
                ],
            },
        ],
    },
    {
        "provider": "xai",
        "name": "xAI / Grok",
        "tagline": "Connect Grok Bot in the cloud or fast Grok CLI background workers.",
        "accounts": [
            {
                "id": "grok_paid",
                "label": "Grok / SuperGrok / X Premium+",
                "kind": "paid",
                "note": "Enables Grok Bot cloud workflows and Grok CLI background runs.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "grokbot", "label": "grokbot-cloud", "is_lead": False, "role_hint": ["marketing", "operations", "general"], "reason": "Cloud Grok Bot connected over HTTPS /mcp."},
                    {"harness": "grok", "label": "grok-worker", "is_lead": False, "role_hint": ["tech", "backend", "general"], "optional": True, "reason": "Fast Grok Build CLI background worker."},
                ],
            },
            {
                "id": "xai_api",
                "label": "xAI API Key",
                "kind": "api",
                "note": "Pay-as-you-go xAI API key for Grok CLI or BYOK workers.",
                "suggest_byok": True,
                "tools": [
                    {"harness": "grok", "label": "grok-api-worker", "is_lead": False, "role_hint": ["tech", "backend", "general"], "reason": "Background worker using your xAI API key."},
                ],
            },
        ],
    },
    {
        "provider": "deepseek",
        "name": "DeepSeek",
        "tagline": "Very low-cost API workhorse for routine drafts, summaries, and documentation.",
        "accounts": [
            {
                "id": "deepseek_free",
                "label": "DeepSeek Free (Web)",
                "kind": "free",
                "note": "Use manually in the browser alongside your board.",
                "suggest_byok": False,
                "tools": [],
            },
            {
                "id": "deepseek_api",
                "label": "DeepSeek API Key (Low-Cost)",
                "kind": "api",
                "note": "Budget workhorse for routine drafts, summaries, and docs via OpenCode or Aider.",
                "suggest_byok": True,
                "tools": [
                    {"harness": "opencode", "label": "deepseek-worker", "is_lead": False, "role_hint": ["marketing", "docs", "operations", "general"], "reason": "Low-cost BYOK worker powered by DeepSeek API."},
                ],
            },
        ],
    },
    {
        "provider": "personal",
        "name": "Personal & Always-On Assistants",
        "tagline": "Connect your everyday personal AI or persistent bot helpers.",
        "accounts": [
            {
                "id": "dot_app",
                "label": "Dot (Personal AI)",
                "kind": "paid",
                "note": "Connect Dot over HTTPS /mcp as your personal Lead Assistant.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "dot", "label": "dot-lead", "is_lead": True, "role_hint": ["*"], "reason": "Recommended personal Lead Assistant connected over HTTPS /mcp — queue playbooks, track progress, and summarize cards waiting for your Review Result sign-off."},
                ],
            },
            {
                "id": "muse_free",
                "label": "Meta Muse (Free Tier — Strong Weekly Quota)",
                "kind": "free",
                "note": "Generous weekly free tier (~100M Muse tokens/week) with the same core agent features—great zero-cost starter helper.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "muse", "label": "muse-worker", "is_lead": False, "role_hint": ["operations", "general"], "reason": "Zero-cost starter helper on Meta Muse's generous weekly free tier."},
                ],
            },
            {
                "id": "muse_paid",
                "label": "Meta Muse Power / Max or Muse Code (Paid)",
                "kind": "paid",
                "note": "Higher weekly volume (Power/Max) or Muse Code CLI terminal agent for heavy daily work.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "muse", "label": "muse-worker", "is_lead": False, "role_hint": ["operations", "tech", "general"], "reason": "High-volume Meta Muse / Muse Code background helper."},
                ],
            },
            {
                "id": "instinct_app",
                "label": "Instinct (Personal AI — iMessage / RCS)",
                "kind": "paid",
                "note": "Uses MCP under the hood. Connect over HTTPS /mcp via Connected Apps where available, or prompt Instinct directly with a scoped helper key (custom MCP UI varies by tier).",
                "suggest_byok": False,
                "tools": [
                    {"harness": "instinct", "label": "instinct-assistant", "is_lead": False, "role_hint": ["operations", "sales", "general"], "reason": "Personal iMessage/RCS assistant connected over HTTPS /mcp where supported."},
                ],
            },
            {
                "id": "hermes_bot",
                "label": "Hermes Agent",
                "kind": "free",
                "note": "Autonomous terminal coding and research agent.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "hermes", "label": "hermes-worker", "is_lead": False, "role_hint": ["tech", "backend", "docs", "general"], "reason": "Autonomous Hermes agent worker."},
                ],
            },
            {
                "id": "openclaw_bot",
                "label": "OpenClaw",
                "kind": "free",
                "note": "Multi-model autonomous workflow runtime.",
                "suggest_byok": False,
                "tools": [
                    {"harness": "openclaw", "label": "openclaw-worker", "is_lead": False, "role_hint": ["operations", "tech", "general"], "reason": "OpenClaw autonomous runtime worker."},
                ],
            },
        ],
    },
    {
        "provider": "byok_local",
        "name": "BYOK & Local Free Models",
        "tagline": "Bring one API key (OpenRouter) or run completely private free models (Ollama).",
        "accounts": [
            {
                "id": "openrouter_key",
                "label": "OpenRouter / Multi-Model API Key",
                "kind": "api",
                "note": "One key routes fast/standard/deep tiers across dozens of models via OpenCode or Aider.",
                "suggest_byok": True,
                "tools": [
                    {"harness": "opencode", "label": "openrouter-worker", "is_lead": False, "role_hint": ["general", "backend", "docs"], "reason": "BYOK multi-model worker routed through OpenRouter."},
                ],
            },
            {
                "id": "ollama_local",
                "label": "Local Free Models (Ollama)",
                "kind": "free",
                "note": "100% private zero-cost models running on your own computer via OpenCode or Aider.",
                "suggest_byok": True,
                "tools": [
                    {"harness": "opencode", "label": "ollama-local", "is_lead": False, "role_hint": ["general", "docs", "marketing"], "reason": "Private local Ollama worker with zero per-token cost."},
                ],
            },
        ],
    },
]

BYOK_PROVIDERS: List[Dict[str, Any]] = [
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "description": "Single API key routing to hundreds of models across providers with tier-based cost control.",
        "api_key_env": "OPENROUTER_API_KEY",
        "base_url_env": "OPENAI_API_BASE",
        "default_base_url": "https://openrouter.ai/api/v1",
        "opencode_models": {"fast": "openrouter/deepseek/deepseek-chat", "standard": "openrouter/anthropic/claude-sonnet-4", "deep": "openrouter/anthropic/claude-opus-4"},
        "aider_models": {"fast": "openrouter/deepseek/deepseek-chat", "standard": "openrouter/anthropic/claude-sonnet-4", "deep": "openrouter/anthropic/claude-opus-4"},
        "notes": "Ideal for mixing pennies-per-run draft models on fast/standard cards with frontier models on deep cards.",
    },
    {
        "id": "deepseek",
        "name": "DeepSeek API",
        "description": "Ultra-low-cost OpenAI-compatible API ideal for summaries, drafts, and routine tasks.",
        "api_key_env": "DEEPSEEK_API_KEY",
        "base_url_env": "OPENAI_API_BASE",
        "default_base_url": "https://api.deepseek.com/v1",
        "opencode_models": {"fast": "deepseek/deepseek-chat", "standard": "deepseek/deepseek-chat", "deep": "deepseek/deepseek-reasoner"},
        "aider_models": {"fast": "deepseek/deepseek-chat", "standard": "deepseek/deepseek-chat", "deep": "deepseek/deepseek-reasoner"},
        "notes": "Store your key only in ~/.config/agent-board/secrets.env (chmod 600), never in board comments.",
    },
    {
        "id": "gemini_api",
        "name": "Google Gemini API",
        "description": "Direct Google AI Studio API key for Gemini models (separate from Antigravity Pro/Ultra).",
        "api_key_env": "GEMINI_API_KEY",
        "base_url_env": "",
        "default_base_url": "",
        "opencode_models": {"fast": "google/gemini-2.5-flash", "standard": "google/gemini-2.5-pro", "deep": "google/gemini-2.5-pro"},
        "aider_models": {"fast": "gemini/gemini-2.5-flash", "standard": "gemini/gemini-2.5-pro", "deep": "gemini/gemini-2.5-pro"},
        "notes": "Use fast tier (Flash) for routine triage and standard/deep (Pro) for complex reasoning.",
    },
    {
        "id": "anthropic_api",
        "name": "Anthropic API",
        "description": "Direct Anthropic API key for pay-as-you-go Claude runs via OpenCode or Aider.",
        "api_key_env": "ANTHROPIC_API_KEY",
        "base_url_env": "",
        "default_base_url": "",
        "opencode_models": {"fast": "anthropic/claude-haiku-3-5", "standard": "anthropic/claude-sonnet-4", "deep": "anthropic/claude-opus-4"},
        "aider_models": {"fast": "anthropic/claude-haiku-3-5", "standard": "anthropic/claude-sonnet-4", "deep": "anthropic/claude-opus-4"},
        "notes": "Works alongside or instead of a Claude Pro/Max subscription.",
    },
    {
        "id": "openai_api",
        "name": "OpenAI API",
        "description": "Direct OpenAI API key for pay-as-you-go GPT/o-series runs.",
        "api_key_env": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_API_BASE",
        "default_base_url": "https://api.openai.com/v1",
        "opencode_models": {"fast": "openai/gpt-4o-mini", "standard": "openai/gpt-4.1", "deep": "openai/o3"},
        "aider_models": {"fast": "gpt-4o-mini", "standard": "gpt-4.1", "deep": "o3"},
        "notes": "Keep API keys outside git repos and pass via your worker's 0600 env file.",
    },
    {
        "id": "xai_api",
        "name": "xAI Grok API",
        "description": "Direct xAI API key routed through OpenAI-compatible endpoints.",
        "api_key_env": "XAI_API_KEY",
        "base_url_env": "OPENAI_API_BASE",
        "default_base_url": "https://api.x.ai/v1",
        "opencode_models": {"fast": "xai/grok-3-mini", "standard": "xai/grok-3", "deep": "xai/grok-3"},
        "aider_models": {"fast": "xai/grok-3-mini", "standard": "xai/grok-3", "deep": "xai/grok-3"},
        "notes": "Or use adapters/grok.sh directly if you have the Grok Build CLI installed.",
    },
    {
        "id": "ollama",
        "name": "Ollama (Local)",
        "description": "Run local open-weight models on your own hardware with zero API charges.",
        "api_key_env": "OLLAMA_API_BASE",
        "base_url_env": "OPENAI_API_BASE",
        "default_base_url": "http://127.0.0.1:11434/v1",
        "opencode_models": {"fast": "ollama/qwen2.5-coder:7b", "standard": "ollama/qwen2.5-coder:14b", "deep": "ollama/deepseek-r1:14b"},
        "aider_models": {"fast": "ollama_chat/qwen2.5-coder:7b", "standard": "ollama_chat/qwen2.5-coder:14b", "deep": "ollama_chat/deepseek-r1:14b"},
        "notes": "Ensure the host meets min_mem_mb before running larger local models.",
    },
    {
        "id": "custom_openai",
        "name": "Custom OpenAI-Compatible",
        "description": "Any LiteLLM proxy, vLLM, LM Studio, or self-hosted OpenAI-compatible gateway.",
        "api_key_env": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_API_BASE",
        "default_base_url": "http://127.0.0.1:8000/v1",
        "opencode_models": {"fast": "openai/fast-model", "standard": "openai/standard-model", "deep": "openai/deep-model"},
        "aider_models": {"fast": "openai/fast-model", "standard": "openai/standard-model", "deep": "openai/deep-model"},
        "notes": "Set OPENAI_API_BASE to your gateway URL and adjust model IDs for each tier.",
    },
]

