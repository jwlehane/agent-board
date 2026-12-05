# Contributing to Agent Board

Thank you for your interest in contributing!

## Principles
- **Zero external runtime dependencies:** Keep the core server, CLI, and test suite on Python 3 stdlib + SQLite + vanilla HTML/CSS/JS.
- **Vendor neutrality:** Never require a specific AI vendor, model, or proprietary orchestrator in core. Brand-specific flags belong in `adapters/<brand>.sh`.
- **Safe defaults:** Do not enable permissive execution flags (such as `--dangerously-skip-permissions`) by default.

## Development Workflow
1. Fork and create a feature branch off `main`.
2. Run the full test suite before opening a PR:
   ```bash
   python3 -m unittest discover -s tests -v
   ```
3. Ensure all shell scripts pass `bash -n` and `board/web/index.html` passes `node --check` (both are verified automatically by `tests/test_worker_and_scripts.py`).
4. Keep PRs focused and include tests for new endpoints, state transitions, or adapters.
