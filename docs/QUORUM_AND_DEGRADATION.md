# 3-Controller Raft Quorum Promotion, Graceful Degradation & Re-Merge

This document captures the verified procedure and operational learnings from promoting the live cluster (`pipecat`, `pipecat-18n693`, `pipecat-1-worker`) from a single-controller setup (`bootstrap_expect = 1`) to a 3-voter Consul + Nomad Raft quorum (`bootstrap_expect = 3`) over Tailscale, with `pipecat-jawhaw` remaining a dedicated client/worker.

Helper CLI: [`scripts/promote_quorum.sh`](../scripts/promote_quorum.sh)

## 1. Key Learnings (Why Not Run `promote_to_controller.yaml` Blindly)

1. **TLS role wipe hazard:** `ansible/roles/consul/tasks/tls.yaml` and `ansible/roles/nomad/tasks/tls.yaml` unconditionally clear `/etc/consul.d/*` and `/etc/nomad.d/tls/*` when run outside check mode. Always sign new server mTLS leaf certs (`CN=server.dc1.consul` / `CN=server.global.nomad`) from the **existing** cluster CAs and transfer only the leaf cert + key.
2. **Scoped Consul ACL tokens:** Every client/server needs an ACL token in `/etc/consul.d/acl_token.hcl` (`0640 consul:consul`) minted via `consul acl token create -node-identity "<node>:dc1"`.
3. **Never use broad `sed` on `server.hcl`:** Replacing `"100.64.0.1"` globally corrupts `bind_addr`, `addresses`, and `advertise`. Only update `bootstrap_expect` and `retry_join` (use `scripts/promote_quorum.sh update-expect` or targeted Python regex).
4. **`systemctl reload consul` is unsupported:** The Consul systemd unit does not implement `ExecReload` as a systemd reload job. Restart Consul cleanly (or send `SIGHUP`) after config updates.
5. **Autopilot voter promotion is asynchronous:** Newly joined followers appear briefly as `Voter=false` while catching up Raft commits (`Trails Leader By: N commits`). Wait until **both** followers report `0 commits` and `Voter=true` before updating `bootstrap_expect = 3` on the leader.

## 2. Live Promotion Order (Zero-Downtime)

1. Back up `/etc/consul.d/consul.hcl` and `/etc/nomad.d/server.hcl` on the leader.
2. Sign server mTLS certs (`server.*`, `client.*`, `localhost`, `127.0.0.1`, Tailscale IP, LAN IP) for nodes #2 and #3 using the leader's existing CA keys.
3. Promote **Consul** one node at a time (`server = true`, `bootstrap_expect = 3`, `retry_join = ["100.64.0.1", "100.64.0.2", "100.64.0.3"]`). Remove old client-mode Raft/serf snapshots before starting in server mode. Verify `consul operator raft list-peers` shows 3 voters with `0 commits` lag.
4. Promote **Nomad** one node at a time (add `server { enabled = true, bootstrap_expect = 3, server_join { retry_join = [...] } }` alongside `client { enabled = true }`). Verify `nomad operator raft list-peers` shows 3 voters.
5. Update `bootstrap_expect = 3` and `retry_join` on the original leader last, then verify `scripts/promote_quorum.sh status` and cluster health (`/api/cluster/topology`).

## 3. Graceful Degradation (Fallback to Single Controller)

If 2 of the 3 controllers go offline or lose mesh connectivity, the remaining survivor loses Raft quorum and stops accepting writes. To safely fall back to **single-controller operation** without losing Raft state:

1. Confirm the other 2 controllers are powered off or isolated (prevents split-brain).
2. On the surviving controller, run:
   ```bash
   sudo ./scripts/promote_quorum.sh degrade-to-single
   ```
   This backs up configs, sets `bootstrap_expect = 1`, writes single-voter `peers.json` files for both Consul (`/opt/consul/raft/peers.json`) and Nomad (`/opt/nomad/server/raft/peers.json`), restarts both services, and prints Raft status.
3. Workloads continue running locally on the survivor and any reachable clients.

## 4. Re-Merge When the Network Stabilizes

When a previously degraded/offline controller returns to the Tailscale mesh:

1. **Do NOT just power it on with its old Raft log** — it may attempt to form a competing quorum.
2. On the returning controller, run:
   ```bash
   sudo ./scripts/promote_quorum.sh remerge <current_leader_ts_ip>
   ```
   This stops `nomad` and `consul`, removes its stale local Raft logs and serf snapshots, points `retry_join` at the active leader, and restarts cleanly so it catches up from the authoritative leader.
3. On the active leader, run `scripts/promote_quorum.sh status` and wait until all returning peers show `Voter=true` and `0 commits` lag, then run `update-expect 3 <all_three_ts_ips>` on the leader to re-lock 3-node quorum.
