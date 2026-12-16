# Pirateface Swarm Seeding

**Status**: Implemented (opt-in, additive Layer 3 extension — default off)

Public BitTorrent distribution layer for cluster models that conforms to the
[pirateface](https://pirateface.co) swarm and its
[Packing Specification](https://github.com/pirateface/pirateface_cli/blob/main/docs/PACKING_SPEC.md)
(hybrid v1+v2 torrents, BEP 47 zero padding, BEP 52 v2 merkle hashes).
Seeding runs directly on **libtorrent** — no aria2c, no external torrent
client — so the cluster can seed without standing up qBittorrent/Transmission.
The seeder queries the Pirate Face API read-only, stages complete listings
from the local model store, and seeds them to the public swarm.

This **complements** the existing HuggingFace → IPFS → Consul distribution
path: IPFS remains the internal-network layer, and the torrent layer is the
external-swarm complement. It never replaces or modifies the IPFS/HF path.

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
                +-- install pinned pirateface CLI into an isolated uv tool env
                |     (Python 3.12; bundles libtorrent + the canonical PACKING_SPEC
                |      packer; UV_PYTHON_INSTALL_DIR=/opt/uv-python is made
                |      world-readable so the job user can execute the env python)
                +-- render seed_manifest.json + credential-free Nomad batch job
                |     (runs under the tool env's python, as target_user)
                +-- nomad job run -detach (cli.cert.pem/cli.key.pem via nomad_cli_env)
                +-- optional: collect seed_results.jsonl -> Consul KV
                        models/pirateface/<repo>  (mirrors models/ipfs/<...> pattern)
```

The seeder (`ansible/roles/pirateface_seeder/files/pirateface_seed.py`) is
stdlib-only at the top level; `libtorrent` and `pirateface.seed.hybrid` are
imported lazily inside the seeding functions, so the controller-side Consul
collect step (`--emit-consul`) runs under a plain system Python. Listings
seeded from the API are already PF-standard (pirateface builds them); torrents
we package ourselves are built with `pirateface.seed.hybrid.build()` — the
canonical PACKING_SPEC implementation — so their `info` dict is byte-identical
to what pirateface produces. The seeder verifies v1/v2 infohashes against the
canonical packer in its unit tests.

Standalone entry point: `playbooks/services/pirateface_seeding.yaml`.

## IPFS web-seed bridge (BEP 19)

After staging the PF-standard tree, the seeder can also make each torrent
fetchable over IPFS so a file streams from the swarm as seamlessly as over
IPFS. It adds the staged tree to the **node-local IPFS daemon** with
`ipfs add --nocopy -Q -r` (the daemon is a Nomad *system* job on every node, so
this is purely local — nothing is uploaded) and records the root CID.

That CID is used two ways:

- **Consul `web_seeds`** — an internal gateway URL
  (`http://<cluster_ip>:<ipfs_gateway_port>/ipfs/<cid>/`) lands in the result
  record so in-cluster consumers can resolve the torrent's content through IPFS.
- **BEP 19 `url-list`** — only when `pirateface_public_gateway_url` is set (an
  externally-routable gateway) is the CID-specific URL injected into the
  torrent's top-level `url-list`. It is injected **outside** the `info` dict, so
  the infohash stays stable and the torrent still matches the pirateface
  listing (verified in unit tests).

The bridge is **strictly best-effort** (AGENTS.md Level 3): if the IPFS CLI,
daemon, or API is unavailable the seeder logs it, skips the web seed, and keeps
seeding. Each DAG is pinned on the node-local daemon and recorded in
`{{ nomad_models_dir }}/pirateface/ipfs_pins.txt` so `scripts/ipfs_cleanup.sh`
never garbage-collects a live web-seed DAG. The internal gateway URL is
RFC1918/Tailscale-only, so it lives in Consul `web_seeds` rather than the
torrent `url-list`; the public `url-list` is written only on explicit operator
configuration.

## Safety invariants (enforced by tests)

1. **Opt-in master switch**: `pirateface_enabled` defaults to `false`; every
   task is gated. With the flag off (the default), the role is a complete
   no-op and the IPFS/HF path is bit-for-bit unaffected.
2. **No credentials in the job**: the Nomad batch job carries no tokens, no
   Consul/Nomad management creds, and no SSH keys. The optional pirateface
   account key is referenced by **path only** (`PF_KEY_FILE`) and read at
   runtime from a host file provisioned out-of-band (e.g. SOPS-decrypted,
   mode 0600) — never templated into the job spec or git. Only the Ansible
   collect step (controller-side) touches Consul, using the standard mTLS
   client certs + management token.
3. **TLS invariant**: the `nomad job run` task uses `nomad_cli_env`
   (`cli.cert.pem`/`cli.key.pem`) and runs as `target_user` (nomad group) —
   never `become`, never daemon certs, never verification bypasses.
4. **Never seed the repo tree**: targets come exclusively from
   `pirateface_seed_targets` (list of `{repo, filename}`); state lives under
   `{{ nomad_models_dir }}/pirateface/`. The job also runs as `target_user`,
   never root.
5. **Graceful failure** (AGENTS.md Level 3): missing `uv` → warn + skip; empty
   target list → no job submitted; per-target failures are recorded in the
   results JSONL and never abort the whole run.
6. **Seed-only, never submit**: the seeder only seeds listings that already
   exist on Pirate Face (a repo that is not listed is recorded as
   `status: not_listed` and refused); `pf submit` — a public act requiring
   human confirmation — is never invoked. The seeder issues only GET requests
   against the API (no request body, no method override).
7. **Pinned dependency + isolated interpreter**: `pirateface_version` is
   pinned (`0.3.0`) and installed via `uv tool install` into an isolated
   Python 3.12 env — the repo venv (Python 3.10) is never touched. The Nomad
   job runs under that tool env's python (which bundles libtorrent), resolved
   from the `pf` shim shebang, not the system python.
8. **PF-standard conformance**: hybrid v1+v2 torrents (aria2c was v1-only);
   self-packaged torrents use the canonical `pirateface.seed.hybrid` packer so
   the infohash matches the spec exactly.

## Enabling

```yaml
# group_vars/all.yaml (or -e on the command line)
pirateface_enabled: true
pirateface_seed_targets:
  - repo: "jc-builds/Qwen3.5-9B-Q4_K_M-GGUF"   # existing pirateface listing id
    filename: Qwen3.5-9B-Q4_K_M.gguf
pirateface_collect_results: true                # publish results to Consul KV
```

Optional tuning (all have safe defaults):

```yaml
pirateface_key_file: /etc/pirateface/api_key  # account key, by path (unattributed if absent)
pirateface_enable_dht: true                   # stay discoverable when trackers flap
pirateface_fetch_missing: true                # fetch small missing listing files from HF
pirateface_seed_timeout: 0                    # per-target recheck cap (0 = 30 min safety cap)
pirateface_max_runtime: 0                     # 0 = seed until stopped

# IPFS web-seed bridge (BEP 19) — see "IPFS web-seed bridge" above
pirateface_gateway_base: "http://10.0.0.5:8092"  # internal gateway -> web_seeds (defaults to cluster_ip:ipfs_gateway_port)
pirateface_public_gateway_url: ""                 # set only if externally routable (enables torrent url-list)
# pirateface_listen_port (static BitTorrent listen port) lives in group_vars/all.yaml
```

Provision the account key out-of-band (never in git), mode 0600:

```bash
# on the controller, e.g. SOPS-decrypted at deploy time:
install -d -m 0755 /etc/pirateface
install -m 0600 -o root -g root decrypted_key_file /etc/pirateface/api_key
```

Then run:

```bash
uvx --from ansible-core ansible-playbook playbooks/services/pirateface_seeding.yaml
# or, folded into the normal seeding flow:
uvx --from ansible-core ansible-playbook playbooks/services/seed_models_to_ipfs.yaml
```

Stop a long-running seed session with `nomad job stop pirateface-seed` (the
batch job holds and keeps seeding until stopped).

## Consul KV layout (results)

| Key | Value |
| :--- | :--- |
| `models/pirateface/<sanitized-repo>` | JSON: `{status, infohash, v2_infohash, staged, missing, detail, ts, ipfs_root_cid?, web_seeds?}` |

`status` is one of `seeding` (actively seeding), `staged` (staged, awaiting
recheck), `failed`, `not_listed` (refused — not on Pirate Face), `error`, or
`built` (self-packaged torrent). This mirrors the existing `models/ipfs/...`
CID keys so future consumer roles can resolve a model through IPFS first and
the swarm as fallback.

## Verification

`tests/unit/test_pirateface_integration.py` covers template rendering
(credential-free job, env-python command, bounded resources), PF-standard
infohash conformance against the canonical hybrid packer (skipped cleanly
when no libtorrent-capable interpreter is present), the stdlib-only top level
+ lazy libtorrent import, GET-only read-only API access, the never-submit
invariant, safe defaults, TLS-invariant task structure, and additive playbook
wiring.