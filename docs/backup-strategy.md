# Backup Strategy

This document covers data protection across all layers: OCI block volume backups, GlusterFS redundancy, application-level considerations, and recovery procedures.

## Overview

```mermaid
flowchart TD
    subgraph Backup Layers
        L1[Layer 1: OCI Block Volume Backups<br/>Silver policy — daily, 5 retention]
        L2[Layer 2: GlusterFS Replica-3-Arbiter-1<br/>Real-time redundancy between 2 OCI bricks + GCP arbiter]
        L3[Layer 3: Application-Level<br/>Database dumps, config exports]
    end

    L1 -.->|Point-in-time recovery| RESTORE[Full Volume Restore]
    L2 -.->|Node failure tolerance| FAILOVER[Automatic Failover]
    L3 -.->|Granular recovery| APPDATA[Application Data Restore]
```

## Recovery Objectives (RPO/RTO)

Conservative recovery targets for current architecture:

| Scope | RPO Target | RTO Target | Notes |
|------|------------|------------|-------|
| Platform-wide stateful services | 24h | 8h | Anchored to OCI Silver daily backups plus manual restore workflow |
| Critical auth data path (Authelia + Vaultwarden DB) | 24h | 4h | Faster restore objective due to identity and credential dependency impact |

> These are operational targets for planning and incident handling, not hard availability guarantees.

## Layer 1: OCI Block Volume Backups

### Configuration

Each OCI worker has a 50 GB block volume (`/dev/sdb`) that stores the GlusterFS brick plus any node-local state directories for pinned write-heavy services. Terraform assigns OCI's **Silver backup policy** to both volumes:

```terraform
resource "oci_core_volume_backup_policy_assignment" "worker_volume_backup" {
  count     = 2
  asset_id  = oci_core_volume.worker_volume[count.index].id
  policy_id = data.oci_core_volume_backup_policies.silver.volume_backup_policies[0].id
}
```

### Silver Policy Details

| Property | Value |
|----------|-------|
| **Frequency** | Daily |
| **Retention** | 5 backups |
| **Type** | Incremental (after initial full) |
| **Scope** | Entire block volume (50 GB each) |
| **Schedule** | Managed by OCI — typically runs during off-peak hours |
| **Cost** | Included in OCI Always Free tier (within storage limits) |

### What's Backed Up

The block volumes contain `/mnt/app_data`, which holds the GlusterFS brick plus node-local service data:

```
/mnt/app_data/
├── gluster_brick/
│   ├── auth/{authelia/config,authelia-db}/
│   ├── ai-interface/{open-webui,openclaw/config}/
│   ├── observability/{prometheus_data,grafana_data,prometheus,loki,promtail,alertmanager,alertmanager_data}/
│   ├── gateway/traefik_acme/
│   ├── management/homarr/appdata/
│   ├── network/{vaultwarden/data,pihole/node*/etc-*}/
│   ├── uptime-kuma/data/
│   └── cloud/filebrowser/database/
├── backups/
│   └── portainer/        # primary manager only: Portainer reset archives (root, 0700/0600)
└── local/
    ├── ai-interface/open-webui-db/
    ├── auth/authelia-db/
    ├── management/homarr-db/
    ├── network/vaultwarden-db/
    ├── observability/grafana_data/
    ├── observability/grafana-db/
    ├── observability/loki_data/
    └── uptime/uptime-kuma-db/
```

GlusterFS-backed data exists on both worker volumes, but `/mnt/app_data/local/...` exists only on the worker that owns the pinned service. OCI block-volume backups still cover both layouts, but PostgreSQL/MariaDB dumps remain the safer recovery path for Vaultwarden, Authelia, Grafana, Open WebUI, Homarr, and Uptime Kuma.

> **Portainer data is not on the block volume.** `portainer-server` keeps its database in the node-local Docker volume `management_portainer_db` on the primary manager's boot disk (`app-worker-1`), so neither GlusterFS nor the Silver policy covers it. The only copies are the archives written by an explicit Portainer reset (`-e portainer_force_reset=true`) to `/mnt/app_data/backups/portainer/management_portainer_db-<UTC timestamp>.tar.gz` on that node; those archives are on the block volume and are covered. They contain secrets (stack environments, admin hash, API token digests), so they are root-only, and pruning them is manual. See [Reset or Restore Portainer](deployment-runbook.md#reset-or-restore-portainer).

### Restoring from Block Volume Backup

1. **In the OCI Console:** Navigate to Block Storage → Block Volumes → Select the volume → Backups
2. **Create a new volume from backup:** Click the backup, select "Restore as New Block Volume"
3. **Attach the new volume** to the affected instance (or a recovery instance)
4. **Mount and copy data:**
   ```bash
   # Mount the restored volume
   mkdir /mnt/restore
   mount /dev/sdc1 /mnt/restore  # Device name may vary

   # Copy data back to the active application-data volume
   rsync -av /mnt/restore/ /mnt/app_data/

   # Trigger GlusterFS heal to sync changes to the peer
   gluster volume heal swarm_data
   ```
5. **Detach and delete** the temporary restored volume

## Layer 2: GlusterFS Redundancy

> **Important:** Replica-3-arbiter-1 provides **real-time redundancy**, not **point-in-time backup**. If data is deleted or corrupted, the deletion/corruption replicates immediately. The GCP arbiter participates in quorum and prevents split-brain but does **not** store a full data copy.

### What It Provides

| Scenario | Protected? |
|----------|------------|
| Single OCI node failure | Yes — other OCI node has full copy, arbiter maintains quorum |
| Split-brain during network partition | Yes — arbiter provides tie-breaking vote |
| Accidental file deletion | **No** — deletion replicates to both OCI nodes immediately |
| Data corruption | **No** — corruption may replicate before detection |
| Ransomware / malicious modification | **No** — changes replicate immediately |

### GlusterFS Health Commands

```bash
# Check volume status
gluster volume status swarm_data

# Check replication status
gluster volume heal swarm_data info

# Check for split-brain files
gluster volume heal swarm_data info split-brain

# Trigger manual heal
gluster volume heal swarm_data

# Resolve split-brain (use with care)
gluster volume heal swarm_data split-brain bigger-file <path>
```

### Recovery After Node Failure

If one OCI node goes down and comes back:

1. GlusterFS automatically detects the returning peer
2. The `glusterd` service starts the heal process
3. Modified files are synced from the healthy node to the recovered one
4. Monitor with: `gluster volume heal swarm_data info`

If a node needs full replacement:

1. Provision a new instance via Terraform, replacing the instance and its Tailscale enrollment key in the same run (see [Replacing a Worker on Purpose](terraform/oci.md#replacing-a-worker-on-purpose))
2. Run Ansible provisioning against the new node
3. GlusterFS will perform a full resync from the surviving peer
4. Rejoin Docker Swarm from the new node

## Layer 3: Application-Level Backups

### Vaultwarden (PostgreSQL)

The most critical data. PostgreSQL runs in a container pinned to `app-worker-2` with data on `/mnt/app_data/local/network/vaultwarden-db`.

**Export (pg_dump):**
```bash
# Find the running container
docker ps --filter "name=network_vaultwarden-db" --format "{{.ID}}"

# Dump the database
docker exec $(docker ps -q --filter "name=network_vaultwarden-db") \
  pg_dump -U vaultwarden vaultwarden > vaultwarden_backup_$(date +%Y%m%d).sql
```

**Restore:**
```bash
# Drop and recreate (DESTRUCTIVE)
docker exec -i $(docker ps -q --filter "name=network_vaultwarden-db") \
  psql -U vaultwarden -d vaultwarden < vaultwarden_backup_YYYYMMDD.sql
```

### Authelia (PostgreSQL)

Authelia uses PostgreSQL 18.3 for session and authentication data. Follows the same pattern as Vaultwarden.

**Export (pg_dump):**
```bash
# Find the running container
docker ps --filter "name=auth_authelia-db" --format "{{.ID}}"

# Dump the database
docker exec $(docker ps -q --filter "name=auth_authelia-db") \
  pg_dump -U authelia authelia > authelia_backup_$(date +%Y%m%d).sql
```

**Restore:**
```bash
# Drop and recreate (DESTRUCTIVE)
docker exec -i $(docker ps -q --filter "name=auth_authelia-db") \
  psql -U authelia -d authelia < authelia_backup_YYYYMMDD.sql
```

### Grafana (PostgreSQL)

Grafana stores dashboards, users, and migration state in PostgreSQL (`observability_grafana-db`) pinned to `app-worker-2`, with `PGDATA` on `/mnt/app_data/local/observability/grafana-db`.

**Export (pg_dump):**
```bash
docker ps --filter "name=observability_grafana-db" --format "{{.ID}}"

docker exec $(docker ps -q --filter "name=observability_grafana-db") \
  pg_dump -U grafana grafana > grafana_backup_$(date +%Y%m%d).sql
```

**Restore:**
```bash
# DESTRUCTIVE: restore into the grafana database.
docker exec -i $(docker ps -q --filter "name=observability_grafana-db") \
  psql -U grafana -d grafana < grafana_backup_YYYYMMDD.sql
```

### Open WebUI (PostgreSQL)

Open WebUI stores LLM chat history and user preferences in PostgreSQL (`ai-interface_open-webui-db`) pinned to `app-worker-2`, with data on `/mnt/app_data/local/ai-interface/open-webui-db`.

**Export (pg_dump):**
```bash
docker exec $(docker ps -q --filter "name=ai-interface_open-webui-db") \
  pg_dump -U openwebui openwebui > openwebui_backup_$(date +%Y%m%d).sql
```

**Restore:**
```bash
docker exec -i $(docker ps -q --filter "name=ai-interface_open-webui-db") \
  psql -U openwebui -d openwebui < openwebui_backup_YYYYMMDD.sql
```

### Homarr (PostgreSQL)

Homarr stores dashboard configuration in PostgreSQL (`management_homarr-db`) pinned to `app-worker-1`, with data on `/mnt/app_data/local/management/homarr-db`.

**Export (pg_dump):**
```bash
docker exec $(docker ps -q --filter "name=management_homarr-db") \
  pg_dump -U homarr homarr > homarr_backup_$(date +%Y%m%d).sql
```

**Restore:**
```bash
docker exec -i $(docker ps -q --filter "name=management_homarr-db") \
  psql -U homarr -d homarr < homarr_backup_YYYYMMDD.sql
```

### Uptime Kuma (MariaDB)

Uptime Kuma stores monitor configuration and history in MariaDB (`uptime_uptime-kuma-db`) pinned to `app-worker-1`, with data on `/mnt/app_data/local/uptime/uptime-kuma-db`.

**Export (mysqldump):**
```bash
docker exec $(docker ps -q --filter "name=uptime_uptime-kuma-db") \
  mysqldump -u kuma -p"$MARIADB_PASSWORD" kuma > uptimekuma_backup_$(date +%Y%m%d).sql
```

**Restore:**
```bash
docker exec -i $(docker ps -q --filter "name=uptime_uptime-kuma-db") \
  mysql -u kuma -p"$MARIADB_PASSWORD" kuma < uptimekuma_backup_YYYYMMDD.sql
```

### Pi-hole Configuration

Pi-hole configs are stored on GlusterFS and synced between instances via Orbital Sync every 30 minutes.

**Export:**
```bash
# Pi-hole supports built-in Teleporter backup
# Access https://dns.example.com/admin → Settings → Teleporter → Export
```

**Restore:**
```bash
# Use the Teleporter import in the Pi-hole admin UI
# Orbital Sync will propagate changes to the secondary instance
```

### Grafana Dashboards

```bash
# Grafana app data is in /mnt/app_data/local/observability/grafana_data
# Grafana database data is in /mnt/app_data/local/observability/grafana-db
# For dashboard-only backup, use the Grafana API:
curl -H "Authorization: Bearer <api-key>" \
  https://grafana.example.com/api/dashboards/home > dashboard_backup.json
```

### Traefik ACME Certificates

Let's Encrypt certificates are stored in the GlusterFS-backed `traefik_acme` volume at `/mnt/swarm-shared/gateway/traefik_acme`. This data is replicated across both OCI nodes. If lost, Traefik will automatically re-request certificates on the next start, but be aware of Let's Encrypt rate limits (50 certificates per domain per week).

### Authelia Configuration

Authelia's config directory is bind-mounted from GlusterFS (`/mnt/swarm-shared/auth/authelia/config`). Back up the `configuration.yml` and any user database files if modified.

## Backup Schedule Summary

| Layer | What | Frequency | Retention | Automated |
|-------|------|-----------|-----------|-----------|
| OCI Block Volume | Full disk (GlusterFS brick) | Daily | 5 days | Yes (OCI policy) |
| GlusterFS | Real-time replication | Continuous | N/A (not a backup) | Yes |
| Vaultwarden DB | PostgreSQL dump | Manual | — | No |
| Authelia DB | PostgreSQL dump | Manual | — | No |
| Grafana DB | PostgreSQL dump | Manual | — | No |
| Open WebUI DB | PostgreSQL dump | Manual | — | No |
| Homarr DB | PostgreSQL dump | Manual | — | No |
| Portainer DB | Archive written by an explicit Phase 6 reset | Manual (reset only) | Manual pruning | No |
| Uptime Kuma DB | MariaDB dump | Manual | — | No |
| Pi-hole config | Teleporter export | Manual | — | No |
| Grafana dashboards | API export | Manual | — | No |

## Quarterly Restore Validation Checklist

Perform this checklist at least once per quarter and store evidence in your incident/change records.

| Step | Evidence | Owner | Pass/Fail Criteria |
|------|----------|-------|--------------------|
| Select a recent OCI block-volume backup and record backup OCID/timestamp | Screenshot or exported metadata with backup OCID and creation time | Platform | Pass when selected backup is <= 24h old at test start |
| Restore backup as a new temporary block volume and attach to a recovery host | OCI attachment screenshot + `lsblk` output | Platform | Pass when restored volume is attached and visible to OS |
| Mount restored filesystem and verify expected directories (`auth`, `network`, `observability`, etc.) | `find`/`ls` output captured in run log | Platform | Pass when critical service paths exist and are readable |
| Run sample integrity checks on restored artifacts (for example DB dump header/readability checks) | Command transcript showing successful checks | Operator | Pass when sample artifacts can be read and parsed without corruption errors |
| Rehydrate a non-production copy of at least one critical service data set | Command log + service status output | Platform | Pass when service starts and health check returns expected status |
| Validate DNS/auth-facing service health after restore rehearsal | `curl`/health endpoint output and timestamps | Operator | Pass when selected health checks return expected status codes |
| Trigger Gluster heal simulation command for restored copy workflow (`gluster volume heal ...`) | Command output in test log | Platform | Pass when command completes without fatal errors |
| Document test result, variance from RPO/RTO targets, and remediation actions | Quarterly report entry with owner sign-off | Security | Pass when report includes outcome, gaps, and action items with owners |

## Recommendations

1. **Automate Vaultwarden backups** — Add a cron job or script to run `pg_dump` daily and store dumps outside GlusterFS (e.g., upload to object storage)
2. **Test restores regularly** — Spin up a temporary volume from an OCI backup quarterly to verify data integrity
3. ~~Consider adding an arbiter~~ — **Done**: GCP witness now serves as the GlusterFS arbiter node, preventing split-brain without full replication overhead
4. **Monitor backup status** — Use the OCI Console or API to verify backup policy compliance; add an Uptime Kuma check for backup age if possible
