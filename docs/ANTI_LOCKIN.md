# Anti-Lock-In Policy

Vendor lock-in rarely lives in the model — frontier models are increasingly
drop-in replaceable. It lives in proprietary harnesses, hidden/cloud memory
systems, and hosted ecosystem features. This document audits this repo
against the five pillars and is the source of truth for keeping it
harness-agnostic. Enforced by `scripts/harness_inventory.py --strict`.

## 1. State, memory, and context live in the repo

- `AGENTS.md`, `README.md`, `TODO.md`, `docs/` are the source of truth —
  plaintext, version-controlled, readable by any harness.
- **Turn off vendor memory.** Agents must ignore built-in/cloud memory tools
  and write learnings to local files instead. Never rely on chat history,
  Artifacts/Gems, or scheduled-task state for project knowledge.
- Host generated reports/diagrams/sites yourself (Forgejo Pages, the
  cluster's own services) — not in vendor artifact systems.

## 2. Harness decoupled from model

- `AGENTS.md` is the single canonical instruction file. Thin shims point at
  it: `GEMINI.md`, `CLAUDE.md`, `.opencode/opencode.json` (Pi reads
  `AGENTS.md` natively; Codex likewise).
- Providers go through routers, not direct vendor keys in app code:
  LiteLLM proxy + OpenRouter, configured in `group_vars/` and
  `ansible/roles/pipecatapp/`. App code talks to the local router
  (`http://localhost:8081/v1` in `.opencode/opencode.json`).
- Self-hosted Forgejo (`ansible/roles/forgejo/`, `:3002`) is the forge of
  record; GitHub is a peer/mirror, not the only home.

## 3. Minimal, deterministic tooling

- **CLI over MCP** for repo automation: plain scripts with `--help`
  (e.g. `scripts/agent_worktree.sh`, `scripts/harness_inventory.py`), which
  any LLM or human can invoke. MCP servers are reserved for the cluster
  partner surface, not repo chores.
- Work is shifted into deterministic code (Ansible, Nomad templates,
  pytest) instead of recurring prompts. Cross-vendor validation: a model
  that writes code should not be the only model that reviews it.

## 4. Diversify providers; keep an open-weight fallback (3-2-1)

At least 3 models, 2 providers, 1 open-weight model. This repo's fallback
is self-hosted: `ansible/roles/llama_cpp` (llama.cpp) and
`ansible/roles/vllm` (vLLM) — see `group_vars/models.yaml`. Cloud
providers (OpenRouter-routed) are accelerators, never the only path.

## 5. Migrate harnesses by pointing them at the repo

Don't over-engineer migration tooling. To switch harnesses (Claude Code →
Pi / OpenCode / Codex): use `scripts/agent_worktree.sh` for an isolated
worktree, point the new harness at `AGENTS.md` (and any old harness config
folder, e.g. `.claude/`), and prompt it to migrate rules/context into
repo files. Most migration is minutes of prompting, not a new system.

## Known residual friction

Individual-dev lock-in is near zero here. The remaining friction is
org-level: non-technical users on polished vendor UIs (SSO, docs/slides/
email integrations) and approval pipelines for new vendors. Keep those
surfaces optional; the cluster's own portal/UI must never depend on them.
