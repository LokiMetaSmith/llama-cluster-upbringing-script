# Claude / Harness Entry Point

This repository is harness-agnostic. Do not keep project state, decisions,
or learnings in Claude (or any vendor's) cloud memory, chat history, or
hosted artifacts — write them to version-controlled files in this repo.

Before doing anything else, read and strictly follow **[AGENTS.md](AGENTS.md)**
(mandatory playbooks, oracles, security invariants). For the anti-lock-in
audit and harness-migration procedure, see
**[docs/ANTI_LOCKIN.md](docs/ANTI_LOCKIN.md)**.

Verify the decoupling still holds before submitting work:

```bash
python3 scripts/harness_inventory.py --strict
```
