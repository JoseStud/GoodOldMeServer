# Network Architecture

This document describes the networking layer underpinning the GoodOldMeServer environment: how nodes communicate across cloud providers, how the Docker Swarm cluster is structured, how storage replicates, and how traffic reaches services.

## Overview

```mermaid
graph TB
    subgraph Internet
        USER[Users / DNS]
    end

    subgraph OCI [Oracle Cloud — OCI]
        OCI1[app-worker-1<br/>A1.Flex · 2 OCPU · 12 GB<br/>Ubuntu]
        OCI2[app-worker-2<br/>A1.Flex · 2 OCPU · 12 GB<br/>Ubuntu]
        VCN[VCN 10.0.0.0/16<br/>DMZ Subnet 10.0.1.0/24]
        NSG[Gateway NSG<br/>TCP 80 + 443]
        BLK1[Block Vol 50 GB]
        BLK2[Block Vol 50 GB]
        OCI1 --- BLK1
        OCI2 --- BLK2
        VCN --- OCI1
        VCN --- OCI2
        NSG -.-> OCI1
        NSG -.-> OCI2
    end

    subgraph GCP [Google Cloud — GCP]
        GCP1[swarm-witness<br/>e2-micro · Debian 12<br/>IPv6 only (external)]
        GVPC[VPC hybrid-swarm-network<br/>IPv6 Subnet]
        GVPC --- GCP1
    end

    subgraph Tailscale [Tailscale Mesh — Encrypted WireGuard]
        TS1[OCI1 ↔ OCI2 ↔ GCP1]
    end

    OCI1 <-->|Tailscale| TS1
    OCI2 <-->|Tailscale| TS1
    GCP1 <-->|Tailscale| TS1

    USER -->|HTTPS :443| NSG
    NSG --> OCI1
    NSG --> OCI2

    OCI1 <-.->|GlusterFS replica-3-arbiter-1<br/>over Tailscale| OCI2
```

## Port and Protocol Matrix

| Source | Destination | Protocol/Port | Purpose | Enforcement point |
|--------|-------------|---------------|---------|-------------------|
| Internet clients | OCI workers (`app-worker-1`, `app-worker-2`) | TCP `80`, `443` | Public HTTP/HTTPS ingress to Traefik entrypoints | OCI Gateway NSG ingress rules (`gateway_http`, `gateway_https`) |
| `ubuntu-latest` GHA runner (ephemeral tailnet node, `tag:ci`) | OCI workers and GCP witness (Tailscale IPs) | TCP `22` over Tailscale (`tag:ci`→`tag:server`) | Ansible/SSH administrative access to every node, on every run | Tailscale ACL and SSH policy. No public TCP 22: the VCN default security list has no SSH rule |
| Operator workstation (break-glass window only) | OCI workers (public IPv4) | TCP `22` | Emergency SSH when a node is off the tailnet or Tailscale SSH is broken | `gateway-nsg` `ssh` rule per operator `/32`, present only while the operator has enabled `network_access_policy.oci_ssh` (see [SSH break-glass](#ssh-break-glass)) |
| Dagger pipeline container (via Tailscale SOCKS5 proxy) | `app-worker-1` Tailscale IP, TCP `9000` | TCP `9000` | Terraform Portainer provider calls and webhook automation traffic | Tailscale mesh ACL (WireGuard) — no public IP allowlist. `portainer-api.<BASE_DOMAIN>` Traefik route removed. |
| Swarm manager nodes (all 3) | Swarm manager nodes (all 3) | TCP `2377`, TCP/UDP `7946`, UDP `4789` | Swarm control-plane, gossip, and overlay networking | Docker Swarm over Tailscale mesh; nodes are joined with Tailscale advertise addresses |
| OCI workers + GCP witness | GlusterFS peers/bricks | TCP `24007` + GlusterFS brick ports | GlusterFS peer management and replicated storage traffic | GlusterFS daemon configuration over Tailscale private network |
| LAN/Tailscale clients | Pi-hole services on OCI nodes | TCP/UDP `53` (host mode) | DNS resolution via Pi-hole pair | Host-mode port binding in `stacks/network/docker-compose.yml` + node pinning |
| Traefik service | `socket-proxy` service | TCP `2375` | Read-only Docker API access for dynamic routing discovery | Internal `socket-proxy` overlay network + docker-socket-proxy capability flags |
| Traefik service | Stack backends (Authelia, Grafana, etc.) | Internal service ports over overlay (for example `9091`, `3000`, `9093`) | Reverse proxy routing to application services | `traefik_proxy` overlay membership + explicit `traefik.enable=true` labels |

## Tailscale Mesh Networking

All 3 nodes (2 OCI workers + 1 GCP witness) are connected via a [Tailscale](https://tailscale.com/) mesh network built on WireGuard. This provides:

- **Encrypted point-to-point tunnels** between every node pair, regardless of cloud provider or network topology
- **Stable private IPs** (`100.x.x.x` range) that don't change when public IPs rotate
- **SSH over Tailscale** (`--ssh` flag) for secure node access

### How It's Provisioned

1. Terraform (`terraform/infra`) creates one Tailscale auth key per instance with the `tailscale/tailscale` provider: single-use, pre-authorized, tagged `tag:server`, expiring one hour after creation, and never recreated. The provider authenticates with an OAuth client (`auth_keys` scope, `tag:server`) stored in Infisical `/infrastructure` as `TAILSCALE_OAUTH_CLIENT_ID` / `TAILSCALE_OAUTH_CLIENT_SECRET`. No reusable key lands on any VM.
2. Every node joins the tailnet at first boot with its own key, so no node ever needs public SSH: OCI workers through cloud-init `runcmd` (`--hostname=app-worker-N`), the GCP witness through its instance startup script (`--hostname=swarm-witness`), both with `--ssh --advertise-tags=tag:server --accept-dns=false`. The witness script re-runs on every boot but skips `tailscale up` once the backend is `Running`.
3. Ansible Phase 3 runs the `tailscale` role across all nodes as a verification pass. Only a node whose backend is not already `Running` re-authenticates with `tailscale up --authkey=$TAILSCALE_AUTH_KEY --ssh` (Infisical `/infrastructure`; used by this role only).
4. After authentication, nodes discover each other through Tailscale's coordination server.
5. Direct WireGuard tunnels are established, or traffic is relayed through Tailscale DERP when direct connectivity is not possible.

### What Uses Tailscale IPs

| Component | Why Tailscale IPs |
|-----------|-------------------|
| **Docker Swarm** | `swarm init` and `swarm join` use `--advertise-addr <tailscale_ip>` so all Raft and gossip traffic flows over encrypted tunnels |
| **GlusterFS** | Brick endpoints use Tailscale IPv4 addresses — replication traffic is encrypted without needing separate TLS configuration |

Every node bootstraps Tailscale at first boot (OCI cloud-init, witness startup script) before Ansible connects, and CI Ansible reaches every node only over Tailscale. On a healthy run, Ansible Phase 3 is a verification pass; if a node's registration drifted while it stays reachable, the same role can re-authenticate it.

## Docker Swarm Topology

The cluster runs a **3-manager Docker Swarm** — an odd number is required for Raft consensus (fault tolerance for 1 node failure).

```mermaid
flowchart LR
    subgraph SM [Swarm Managers — Raft Consensus]
        M1[OCI Worker 1<br/>Manager + Worker<br/>label: location=cloud]
        M2[OCI Worker 2<br/>Manager + Worker<br/>label: location=cloud]
        M3[GCP Witness<br/>Manager only<br/>label: role=witness]
    end

    M1 <-->|Raft over Tailscale| M2
    M2 <-->|Raft over Tailscale| M3
    M1 <-->|Raft over Tailscale| M3

    subgraph WL [Workloads]
        direction TB
        W1[Services on OCI1]
        W2[Services on OCI2]
    end

    M1 --> W1
    M2 --> W2
    M3 -.->|No workloads<br/>quorum only| SM
```

### Why 3 Managers?

- Docker Swarm uses [Raft consensus](https://raft.github.io/) which requires a majority (quorum) of managers to be available
- With 2 managers, losing 1 = loss of quorum = cluster becomes read-only
- With 3 managers, losing 1 = still have 2/3 quorum = cluster remains fully operational
- The GCP witness is a lightweight `e2-micro` instance — it only participates in Raft voting, never runs application containers

### Node Labels

Labels are applied by the Ansible `swarm` role and used in `deploy.placement.constraints`:

| Label | Value | Applied To | Purpose |
|-------|-------|-----------|---------|
| `location` | `cloud` | OCI workers | Identifies workload-eligible nodes |
| `role` | `witness` | GCP instance | Identifies quorum-only node |
| *(built-in)* | `node.role == manager` | All 3 nodes | Manager-scoped services such as `socket-proxy` and `portainer-server` |
| *(built-in)* | `node.hostname` | Per-instance | Pi-hole pinning (`app-worker-1`, `app-worker-2`) |

Global services such as `portainer-agent`, `promtail`, and `node-exporter` do not rely on labels at all.

### Overlay Networks

Docker overlay networks span all Swarm nodes and provide encrypted service-to-service communication.

| Network | Created By | Scope | Attachable | Used By |
|---------|-----------|-------|------------|---------|
| `traefik_proxy` | Ansible `swarm` role | Global | Yes | All stacks — the primary mesh for Traefik to discover and route to services |
| `socket-proxy` | Gateway stack | Stack | No | Traefik ↔ docker-socket-proxy (isolated Docker API access) |
| `portainer_agent` | Management stack | Stack | No | Portainer server ↔ agent communication |
| `vaultwarden_internal` | Network stack | Stack | No | Vaultwarden ↔ PostgreSQL |
| `authelia_internal` | Auth stack | Stack | No | Authelia ↔ PostgreSQL (authelia-db) |
| `pihole_internal` | Network stack | Stack | No | Orbital Sync ↔ Pi-hole instances |
| `management_internal` | Management stack | Stack | No | Homarr ↔ PostgreSQL (homarr-db) |
| `openwebui_internal` | AI Interface stack | Stack | No | Open WebUI ↔ PostgreSQL (open-webui-db) |
| `uptime_internal` | Uptime stack | Stack | No | Uptime Kuma ↔ MariaDB (uptime-kuma-db) |
| `observability_internal` | Observability stack | Stack | No | Prometheus, Loki, Grafana ↔ PostgreSQL, Alertmanager |

## GlusterFS Replication

GlusterFS provides a **replicated distributed filesystem** between the 2 OCI workers and the GCP witness arbiter, ensuring the GlusterFS-backed subset of Docker bind-mount data is available on both nodes regardless of which one a service is scheduled on, while preventing split-brain.

```mermaid
flowchart LR
    subgraph OCI1 ["OCI Worker 1"]
        BD1[/"/dev/sdb -> /mnt/app_data"/]
        BR1[/"/mnt/app_data/gluster_brick"/]
        MT1[/"/mnt/swarm-shared"/]
    end

    subgraph OCI2 ["OCI Worker 2"]
        BD2[/"/dev/sdb -> /mnt/app_data"/]
        BR2[/"/mnt/app_data/gluster_brick"/]
        MT2[/"/mnt/swarm-shared"/]
    end

    subgraph GCP ["GCP Witness"]
        BR3[/"/mnt/arbiter_brick"/]
    end

    BR1 <-->|"replica 3 arbiter 1 over Tailscale"| BR2
    BR1 <--> BR3
    BR2 <--> BR3
    BD1 --> BR1
    BD2 --> BR2
    BR1 --> MT1
    BR2 --> MT2
```

### Volume Configuration

| Property | Value |
|----------|-------|
| **Volume name** | `swarm_data` |
| **Type** | Replica 3 Arbiter 1 |
| **Transport** | TCP (over Tailscale) |
| **Brick locations** | `<oci1_ts_ip>:/mnt/app_data/gluster_brick` + `<oci2_ts_ip>:/mnt/app_data/gluster_brick` + `<gcp_witness_ts_ip>:/mnt/arbiter_brick` |
| **Mount point** | `/mnt/swarm-shared` (on both OCI nodes) |
| **Mount options** | `defaults,_netdev` |

### How It Works

1. The OCI block volumes (`/dev/sdb`, 50 GB each) are partitioned, formatted ext4, and mounted at `/mnt/app_data` by the Ansible `storage` role
2. GlusterFS creates a "brick" directory at `/mnt/app_data/gluster_brick` on each OCI node, and an "arbiter brick" at `/mnt/arbiter_brick` on the GCP witness.
3. The `swarm_data` volume is created as `replica 3 arbiter 1` — every write to either OCI brick is synchronously replicated to the other, while the arbiter node only stores metadata to break ties.
4. Both OCI nodes mount the GlusterFS volume at `/mnt/swarm-shared` via localhost
5. Most Docker services bind-mount subdirectories of `/mnt/swarm-shared` for persistent data
6. Write-heavy exceptions (`vaultwarden-db`, Loki) use node-pinned local block-volume paths under `/mnt/app_data/local/...` to avoid GlusterFS fsync latency

### Split-Brain Considerations

With the `replica 3 arbiter 1` configuration, the GCP witness node acts as a tie-breaker. This prevents the **split-brain** state that can occur in a simple two-node setup if both nodes write conflicting data during a network partition.

- The arbiter brick does not store file data, making it lightweight and suitable for the e2-micro instance.
- Swarm typically schedules each service on one node at a time (`replicas: 1`) — concurrent writes are rare
- Services that are especially sensitive to synchronous-write latency (`vaultwarden-db`, Loki) use node-pinned local block-volume mounts instead of GlusterFS for their write-ahead logs and database files
- If an issue occurs, manual resolution can be checked with: `gluster volume heal swarm_data info`


> **Important:** GlusterFS replica-3-arbiter-1 provides **redundancy** (data replicated across both OCI nodes with GCP arbiter for quorum), not **backup** (point-in-time recovery). For backups, see [Backup Strategy](backup-strategy.md).

## DNS & Ingress Flow

### CI Runner Egress Requirements

The `dagger-pipeline` job in `orchestrator.yml` runs on `ubuntu-latest` with the Tailscale action connected to the tailnet. The Dagger pipeline phases require the following outbound connectivity from the GHA runner:

| Destination | Protocol/Port | Purpose |
|-------------|---------------|---------|
| All inventory hosts (OCI workers + GCP witness, resolved to their Tailscale IPs) | TCP 22 over Tailscale | Ansible SSH (Tailscale SSH, `tag:ci`→`tag:server`); there is no public-IPv4 fallback |
| `app-worker-1` Tailscale IP, port `9000` (via SOCKS5 proxy) | HTTP (9000) | Portainer API preflight and `portainer-apply` (Terraform Portainer provider) — accessed over the Tailscale mesh, not via a public Traefik route |

If the self-hosted runner has egress restrictions (firewall, security group, etc.), these destinations **must** be allow-listed, together with the Tailscale coordination and DERP endpoints the Tailscale action needs.

### External Traffic

```mermaid
flowchart TD
    DNS[DNS: *.example.com → OCI Public IPs] --> FW[OCI Gateway NSG<br/>Allow TCP 80, 443]
    FW --> T[Traefik :80 / :443<br/>host-mode ports on OCI workers]
    T -->|HTTP→HTTPS redirect| T443[Traefik :443 TLS termination]
    T443 -->|Host header match| R{Router}
    R -->|auth.domain| AUTH[Authelia :9091]
    R -->|home.domain| HOM[Homarr :7575]
    R -->|vault.domain| VW[Vaultwarden :80]
    R -->|status.domain| UK[Uptime Kuma :3001]
    R -->|grafana.domain| GF[Grafana :3000]
    R -->|ai.domain| OW[Open WebUI :8080]
    R -->|files.domain| FB[Filebrowser :80]

    HOM -.->|Forward Auth| AUTH
    UK -.->|Forward Auth| AUTH
    FB -.->|Forward Auth| AUTH
```

### DNS Traffic (Pi-hole)

Pi-hole instances use **host-mode** port 53 (UDP/TCP) to bypass Docker Swarm's ingress mesh:

- Docker Swarm's IPVS-based load balancing adds connection tracking overhead that is unreliable for high-frequency, short-lived DNS queries
- Host-mode publishes ports directly on the node's network interface, bypassing IPVS entirely
- Each Pi-hole is pinned to a specific node (`app-worker-1`, `app-worker-2`) for deterministic DNS resolution
- Clients configure both node IPs as DNS servers for failover

### Traefik Routing Details

| Feature | Configuration |
|---------|--------------|
| **Swarm provider endpoint** | Connects to `docker-socket-proxy` at `tcp://tasks.socket-proxy:2375` instead of mounting Docker socket directly |
| **Swarm mode** | `--providers.swarm=true` — reads labels from Swarm service definitions |
| **Default exposure** | `exposedbydefault=false` — services must opt in with `traefik.enable=true` |
| **Entrypoints** | `web` (:80) and `websecure` (:443) |
| **Port mode** | Both entrypoints use `mode: host` — no Swarm ingress mesh for HTTP traffic |
| **Forward auth** | Services reference `authelia@docker` middleware for SSO enforcement |

## SSH Break-Glass

Public TCP 22 is closed on every node: the OCI VCN default security list has no SSH rule, `gateway-nsg` has an SSH rule only during an operator break-glass window, and the witness has no SSH firewall rule. No pipeline stage writes the Terraform Cloud `network_access_policy` variable; the owner keeps it at `{"oci_ssh":{"enabled":false,"source_ranges":[]}}`. When Tailscale is unavailable, work down this ladder:

1. **Tailscale coordination-plane outage.** Existing WireGuard tunnels between enrolled nodes keep carrying Swarm, GlusterFS and Portainer traffic, and public 80/443 is unaffected. CI cannot enroll its ephemeral runner, so the orchestrator fails at "Connect to Tailnet" before it changes anything. Wait it out.
2. **One OCI node off the tailnet, or Tailscale SSH broken.** Open a break-glass window for your own `/32`:
   ```bash
   # Dry run: validates the policy, writes nothing to Terraform Cloud
   SHADOW_MODE=true BREAK_GLASS_POLICY_JSON='{"oci_ssh":{"enabled":true,"source_ranges":["<operator IPv4>/32"]}}' \
     bash .github/scripts/stages/network_policy_sync.sh
   # Real write (needs Infisical and TFC credentials: TFC_TOKEN, TFC_ORGANIZATION, TFC_WORKSPACE_INFRA, INFISICAL_PROJECT_ID)
   BREAK_GLASS_POLICY_JSON='{"oci_ssh":{"enabled":true,"source_ranges":["<operator IPv4>/32"]}}' \
     bash .github/scripts/stages/network_policy_sync.sh
   ```
   Or edit the variable in the Terraform Cloud UI. Writing the variable opens nothing by itself: queue and confirm an infra run (target `module.oci.oci_core_network_security_group_security_rule.ssh` if other diffs are pending). Then SSH to the worker's public IPv4 with a certificate signed by the SSH CA (sshd listens on all interfaces and trusts the CA). Close the window with `bash .github/scripts/stages/network_policy_revoke_ssh.sh` (or the UI) and another confirmed infra run, which destroys the SSH rules.
3. **sshd or networking broken on an OCI worker.** Use the OCI Console Connection (serial console) and boot GRUB into single-user mode. Ubuntu cloud users have no password.
4. **Witness unreachable.** It is quorum-only, so the cluster keeps 2 of 3 managers. Use the GCP serial console (requires `serial-port-enable` metadata and a local password). Alternatively, temporarily wire the gcp module's IPv6 `allow-ssh` inputs (`ssh_enabled`, `ssh_allowed_cidrs`, unwired at the infra root) together with an `ssh-keys` metadata entry, because the witness's sshd does not trust the SSH CA.

> `network_policy_sync.sh` and `network_policy_revoke_ssh.sh` are operator tools; the orchestrator never runs them. `PORTAINER_AUTOMATION_ALLOWED_CIDRS` (Infisical allowlist sync) was removed earlier: the Portainer API is accessed directly over the Tailscale mesh (`http://<ts_ip>:9000`), with no public Traefik route or IP allowlist.
