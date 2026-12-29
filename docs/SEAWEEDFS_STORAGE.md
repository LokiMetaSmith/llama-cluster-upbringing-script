# SeaweedFS Shared Distributed Storage

SeaweedFS (`v4.59`) provides self-replicating distributed POSIX storage (`/mnt/seaweedfs`) across the three primary cluster nodes (`pipecat`, `pipecat-1-worker`, and `pipecat-18n693`) outside of Nomad, so storage remains online during Nomad restarts and upgrades.

## Architecture & Placement

- **Nodes & Racks:**
  - `pipecat` (`100.64.0.1`, rack `pipecat`, `-max=3`)
  - `pipecat-1-worker` (`100.64.0.2`, rack `pipecat-1-worker`, `-max=40`)
  - `pipecat-18n693` (`100.64.0.3`, rack `pipecat-18n693`, `-max=20`, volume data on `/opt/data/seaweedfs`)
- **Replication Policy:** `-defaultReplication=010` (2 total copies across 2 distinct racks/nodes).
- **Ports (Tailscale `100.64.x.x`):**
  - Master Raft quorum: `9333` (gRPC `19333`)
  - Volume server: `8180` (gRPC `18180`, avoids `8080` used by Traefik)
  - Filer: `8889` (gRPC `18889`, avoids `8888`)
  - Shared Filer Metadata (`seaweedfs-redis.service` on `100.64.0.1`): `6380`
- **FUSE Mount:** `weed-mount.service` mounts `/mnt/seaweedfs` (`-allowOthers -replication=010`) on each node against its local filer.

## Workload Constraints (What Belongs Here)

- **Allowed on SeaweedFS (`seaweedfs_*` Nomad `host_volume`s):** `homebox_data`, `paperless_media`, `paperless_consume`, `memory-data`, `mcp-config`, `radicle_data`, and non-DB shared assets.
- **DO NOT place live databases on FUSE:** `postgres`, `paperless-db`, `authentik-postgres`, `influxdb`, and `prometheus` must remain on local SSD `host_volume`s to avoid FUSE/network-induced WAL or TOAST corruption.

## Provisioning & Verification

SeaweedFS is provisioned via `ansible/roles/seaweedfs/` and `playbooks/services/seaweedfs.yaml` (imported in `playbook.yaml` before `nomad.yaml` so `/mnt/seaweedfs/*` exists before Nomad starts).

Verify cluster quorum, replication, and Nomad volume registration:

```bash
printf 'cluster.status\nvolume.list\n' | /usr/local/bin/weed shell -master=100.64.0.1:9333,100.64.0.2:9333,100.64.0.3:9333
nomad node status -verbose <node_id> | grep seaweedfs_
```
