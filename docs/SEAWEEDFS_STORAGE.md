# SeaweedFS Shared Distributed Storage

SeaweedFS (`v4.59`) provides self-replicating distributed POSIX storage (`/mnt/seaweedfs`) across the three primary cluster nodes (`pipecat`, `pipecat-1-worker`, and `pipecat-18n693`) outside of Nomad, so storage remains online during Nomad restarts and upgrades.

## Architecture & Placement

- **Nodes & Racks:**
  - `pipecat` (`100.64.0.1`, rack `pipecat`, `-max=3`)
  - `pipecat-1-worker` (`100.64.0.2`, rack `pipecat-1-worker`, `-max=40`)
  - `pipecat-18n693` (`100.64.0.3`, rack `pipecat-18n693`, `-max=20`, volume data on `/opt/data/seaweedfs`)
- **Replication Policy:** `-defaultReplication=010` (2 total copies across 2 distinct racks/nodes) on multi-node clusters; automatically falls back to `000` on 1-node `bootstrap.sh` MVP hosts and scales to `010` as additional nodes join.
- **Ports (Tailscale `100.64.x.x`):**
  - Master Raft quorum: `9333` (gRPC `19333`)
  - Volume server: `8180` (gRPC `18180`, avoids `8080` used by Traefik)
  - Filer: `8889` (gRPC `18889`, avoids `8888`)
  - Shared Filer Metadata (`seaweedfs-redis.service` on `100.64.0.1`, or `cluster_ip` on 1-node MVP): `6380`
- **FUSE Mount:** `weed-mount.service` mounts `/mnt/seaweedfs` (`-allowOthers`) on each storage node against its local filer.

## Migrated Workloads & Constraints

All six `seaweedfs_*` Nomad `host_volume`s are registered on `pipecat`, `pipecat-1-worker`, and `pipecat-18n693` (guarded by `seaweedfs_mount_stat` in `ansible/roles/nomad/templates/client.hcl.j2` so lightweight edge workers without `/mnt/seaweedfs` are unaffected):

- `seaweedfs_homebox_data` (`/mnt/seaweedfs/homebox_data`): `homebox` (spread-scheduled)
- `seaweedfs_paperless_media` (`/mnt/seaweedfs/paperless_media`): `paperless-app`
- `seaweedfs_paperless_consume` (`/mnt/seaweedfs/paperless_consume`): `paperless-app`
- `seaweedfs_mcp_config` (`/mnt/seaweedfs/mcp-config`): `mcp-server` and `tool-server-core` (spread-scheduled)
- `seaweedfs_memory_data` (`/mnt/seaweedfs/memory-data`): `memory-service` and `memory-graph` (spread-scheduled)
- `seaweedfs_radicle_data` (`/mnt/seaweedfs/radicle_data`): `radicle` (spread-scheduled; preserves `0600` key permissions on `/mnt/seaweedfs/radicle_data/keys/radicle`)

- **DO NOT place live relational/TSDB databases on FUSE:** `postgres`, `paperless-db`, `authentik-postgres`, `influxdb`, `prometheus`, and `paperless_data` (Celery Beat SQLite WAL + search index) remain on local SSD `host_volume`s.
- **Rollback copies:** Local `/opt/nomad/volumes/<vol>.bak` backups are preserved on `pipecat` during volume migrations.

## Provisioning & Verification

SeaweedFS is provisioned via `ansible/roles/seaweedfs/` and `playbooks/services/seaweedfs.yaml` (imported in `playbook.yaml` and `playbooks/controller.yaml` before `nomad.yaml`, and included in `./bootstrap.sh --cluster-only`).

Verify cluster quorum, replication, and Nomad volume registration:

```bash
printf 'cluster.status\nvolume.list\n' | /usr/local/bin/weed shell -master=100.64.0.1:9333,100.64.0.2:9333,100.64.0.3:9333
nomad node status -verbose <node_id> | grep seaweedfs_
```
