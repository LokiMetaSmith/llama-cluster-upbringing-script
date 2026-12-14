# Pirateface Swarm Seeding

**Status**: Implemented (opt-in, additive Layer 3 extension — default off)

Optional BitTorrent distribution layer for cluster models, built on the
[pirateface](https://github.com/pirateface/pirateface_cli) CLI and its
[Packing Specification](https://github.com/pirateface/pirateface_cli/blob/main/docs/PACKING_SPEC.md).
It **complements** the existing HuggingFace → IPFS → Consul distribution path;
it never replaces or modifies it.

## Why

The primary distribution path (HF download → IPFS pin → CID in Consul KV →
nodes pull via IPFS) requires every node to reach LAN IPFS or HuggingFace.
Seeding already-listed models to the pirateface swarm adds a public P2P
fallback so nodes that cannot reach the LAN path can still fetch models, and
gives back to the swarm for models this cluster already hosts.

Seeding an **already-listed** file is pure contribution: no new listing is
created, nothing is published, and the action is outbound-only.

## Architecture

```text
seed_models_to_ipfs.yaml (existing, untouched)
        |
        +-- post_tasks: pirateface_seeder role  (no-op unless pirateface_enabled=true)
                |
                +-- install pinned pf CLI (uv tool install, isolated Python 3.12 env)
                +-- render seed_manifest.json + credential-free Nomad batch job
                +-- nomad job run -detach (cli.cert.pem/cli.key.pem via nomad_cli_env)
                +-- optional: collect seed_results.jsonl -> Consul KV
                        models/pirateface/<repo>  (mirrors models/ipfs/<...> pattern)
```

Standalone entry point: `playbooks/services/pirateface_seeding.yaml`.

## Safety invariants (enforced by tests)

1. **Opt-in master switch**: `pirateface_enabled` defaults to `false`; every
   task is gated. With the flag off (the default), the role is a complete
   no-op and the IPFS/HF path is bit-for-bit unaffected.
2. **No credentials in the job**: the Nomad batch job and the seeder driver
   (`ansible/roles/pirateface_seeder/files/pirateface_seed.py`) carry no
   tokens, no Consul/Nomad management creds, and no SSH keys. Only the
   Ansible collect step (controller-side) touches Consul, using the standard
   mTLS client certs + management token.
3. **TLS invariant**: the `nomad job run` task uses `nomad_cli_env`
   (`cli.cert.pem`/`cli.key.pem`) and runs as `target_user` (nomad group) —
   never `become`, never daemon certs, never verification bypasses.
4. **Never seed the repo tree**: targets come exclusively from
   `pirateface_seed_targets` (list of `{repo, filename}`); state lives under
   `{{ nomad_models_dir }}/pirateface/`.
5. **Graceful failure** (AGENTS.md Level 3): missing `uv` → warn + skip;
   missing `pf` binary at runtime → per-target `status: error`, job continues;
   empty target list → no job submitted.
6. **Seed-only, never submit**: the driver only runs `pf seed` on existing
   listings; `pf submit` (a public act) is deliberately never invoked.
7. **Pinned dependency**: `pirateface_version` is pinned (`0.3.0`) and
   installed via `uv tool install` into an isolated env — the repo venv
   (Python 3.10) is never touched, since pirateface requires Python ≥ 3.12.

## Enabling

```yaml
# group_vars/all.yaml (or -e on the command line)
pirateface_enabled: true
pirateface_seed_targets:
  - repo: "DevinMox/Qwen3.5-9B-GGUF"     # existing pirateface listing id
    filename: Qwen3.5-9B-Q4_K_M.gguf
pirateface_seed_budget: 10GiB            # optional cap passed to pf seed
pirateface_collect_results: true         # publish results to Consul KV
```

Then run:

```bash
uvx --from ansible-core ansible-playbook playbooks/services/pirateface_seeding.yaml
# or, folded into the normal seeding flow:
uvx --from ansible-core ansible-playbook playbooks/services/seed_models_to_ipfs.yaml
```

## Consul KV layout (results)

| Key | Value |
| :--- | :--- |
| `models/pirateface/<sanitized-repo>` | JSON: `{status, infohash, exit_code, detail, ts}` |

`status` is one of `seeded`, `failed`, `missing`, `error`. This mirrors the
existing `models/ipfs/...` CID keys so future consumer roles can resolve a
model through IPFS first and the swarm as fallback.

## Verification

`tests/unit/test_pirateface_integration.py` covers template rendering,
credential-freedom of the job, stdlib-only seeder driver behavior (seed,
missing target, timeout, missing binary, Consul mapping), safe defaults,
TLS-invariant task structure, and additive playbook wiring.
