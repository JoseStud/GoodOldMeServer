# OCI Infrastructure

This module provisions the primary application infrastructure on Oracle Cloud Infrastructure (OCI) — two Ampere A1.Flex worker instances that run all Docker Swarm workloads, along with networking, security, and block storage.

## Architecture

The module creates:
- A **VCN** (`production-vcn`, `10.0.0.0/16`) with a **DMZ subnet** (`10.0.1.0/24`)
- **2\u00d7 VM.Standard.A1.Flex instances** (`app-worker-1`, `app-worker-2`) \u2014 each with 2 OCPUs, 12 GB RAM, and 50 GB boot volume. Instances are spread across availability domains using `count.index % length(ads)` for AD-level resilience
- A **Gateway NSG** with ingress rules allowing TCP port 80 (HTTP) and 443 (HTTPS) from `0.0.0.0/0`, plus an all-protocol egress rule
- The VCN **default security list**, managed by Terraform with no TCP 22 rule (see [Default Security List](#default-security-list))
- **2\u00d7 50 GB block volumes** (`worker-volume-0`, `worker-volume-1`) co-located in the same AD as their attached instance
- **Silver backup policy** assignments on both block volumes (daily backups, 5 retention)

> **OCI Free Tier caveat:** A1.Flex capacity may only be available in a single AD per tenancy. If provisioning fails due to capacity limits in AD-2, consider temporarily overriding to a single AD or retrying until capacity is available.

### SSH CA Integration

Each instance receives the SSH CA public key via **cloud-init** `user_data`:
1. Writes the CA key to `/etc/ssh/trusted-user-ca-keys.pem`
2. Adds `TrustedUserCAKeys` directive to `/etc/ssh/sshd_config`
3. Restarts sshd

This enables [certificate-based SSH authentication](../ansible.md#ssh-certificate-authentication) — Ansible presents a signed certificate instead of distributing individual SSH keys. sshd still listens on all interfaces, so the same certificate works over the [break-glass](#ssh-allowed-cidrs-guidance) public path.

### First-Boot Tailscale Enrollment

After the SSH CA steps, the same cloud-init `runcmd` joins the worker to the tailnet, so a fresh worker never needs public SSH:

1. Installs Tailscale from `https://tailscale.com/install.sh` over IPv4 (up to 3 attempts, 10 seconds apart)
2. Runs `systemctl enable --now tailscaled` and waits up to 60 seconds for its socket
3. Runs `tailscale up --authkey=<key> --ssh --hostname=app-worker-N --advertise-tags=tag:server --accept-dns=false --timeout=120s` (up to 3 attempts, restarting `tailscaled` between them)

The key comes from the `tailscale_auth_keys` input: the infra root creates one `tailscale_tailnet_key` per worker (single-use, pre-authorized, non-ephemeral, `tag:server`, 1 hour expiry) with the `tailscale/tailscale` provider, authenticated by the OAuth client in Infisical `/infrastructure` (`TAILSCALE_OAUTH_CLIENT_ID`, `TAILSCALE_OAUTH_CLIENT_SECRET`). The keys are never recreated once used or expired, so later plans show no key or metadata diff. `runcmd` runs once per instance. The first-boot log is `/var/log/cloud-init-output.log`.

### Worker Replacement Protection

`oci_core_instance.app_worker` sets `lifecycle { ignore_changes = [metadata] }`. The `oracle/oci` provider forces replacement whenever `metadata` (`user_data`, `ssh_authorized_keys`) changes, and replacing a worker deletes its boot volume and breaks the GlusterFS bricks, which are addressed by Tailscale IP. The workers that existed before this enrollment step keep their original `user_data` (which holds no key). Their keys are created anyway and expire unused after an hour.

Do not remove this `lifecycle` block. A provider-forced replacement for another reason (for example a new `OCI_IMAGE_OCID`) still shows up in the plan, so check every infra plan for `app_worker` or `worker_volume_attachment` replacements before confirming it.

#### Replacing a Worker on Purpose

A worker's key is consumed (or has expired) long before the worker is rebuilt, so replace the instance **and** its key in the same run:

```bash
terraform -chdir=terraform/infra apply \
  -replace='module.oci.oci_core_instance.app_worker[0]' \
  -replace='tailscale_tailnet_key.oci_worker[0]'
```

Use index `1` for `app-worker-2`. In Terraform Cloud, start the run with both resource addresses in the "Replace resources" option. A worker replaced without its key boots with an expired key, never joins the tailnet, and the orchestrator's Ansible stage fails on peer resolution (fail closed: no public SSH is opened). Rerun with the paired replacement to recover. Then continue with the node replacement steps in [Backup Strategy](../backup-strategy.md#recovery-after-node-failure).

### Storage Layout

After Ansible runs the `storage` role:
- Block volume `/dev/sdb` → partitioned, formatted ext4 → mounted at `/mnt/app_data`
- GlusterFS brick created at `/mnt/app_data/gluster_brick`
- GlusterFS volume mounted at `/mnt/swarm-shared` (replica 3 arbiter 1 — 2 OCI workers + GCP witness arbiter)

> See [Backup Strategy](../backup-strategy.md) for details on the Silver backup policy.

## NSG Rule Rationale

The OCI module attaches every worker VNIC to `gateway-nsg` and applies these rules:

| Rule | Direction | Source / Destination | Port/Protocol | Rationale | Risk posture |
|------|-----------|----------------------|---------------|-----------|--------------|
| `gateway_http` | Ingress | `0.0.0.0/0` | TCP `80` | Required for HTTP entrypoint and redirect-to-HTTPS behavior in Traefik | Public by design; limited to web ingress only |
| `gateway_https` | Ingress | `0.0.0.0/0` | TCP `443` | Required for TLS-terminated service ingress via Traefik | Public by design; service access further constrained at app/middleware layer |
| `gateway_egress_all` | Egress | `0.0.0.0/0` | All | Outbound traffic (package mirrors, Tailscale coordination and DERP, ACME) that does not depend on the default security list alone | Egress only; admits no inbound connection |
| `ssh` | Ingress | `ssh_allowed_cidrs` only | TCP `22` | **Operator break-glass only.** Exists only while the operator has enabled `network_access_policy.oci_ssh` for specific /32s | Absent by default; automated SSH goes over Tailscale |

## Default Security List

`dmz-subnet` sets no `security_list_ids`, so the VCN default security list applies to every worker VNIC in addition to `gateway-nsg`. OCI admits the union of both. The module manages that list as `oci_core_default_security_list.default_sl` and keeps exactly these rules:

| Direction | Source / Destination | Protocol | Purpose |
|-----------|----------------------|----------|---------|
| Egress (stateful) | `0.0.0.0/0` | All | Outbound traffic (kept alongside the NSG egress rule) |
| Ingress | `0.0.0.0/0` | ICMP type 3 code 4 | Path MTU discovery |
| Ingress | `10.0.0.0/16` | ICMP type 3 | Destination unreachable inside the VCN |

The stock TCP 22 from `0.0.0.0/0` rule is gone, so public SSH is closed unless the break-glass NSG rule exists. The list `depends_on` `gateway_egress_all`, so egress is never carried by one resource only.

> **Warning:** Never delete `oci_core_default_security_list.default_sl` from the configuration, and never roll back by removing it. What OCI does with a default resource that leaves Terraform management was not verified, and it may reset or empty the rules. To change the posture, edit its rules and keep the egress rule.

## SSH Allowed CIDRs Guidance

Automated SSH (CI Ansible) always goes over Tailscale, and no pipeline stage writes `network_access_policy`. Keep the Terraform Cloud infra workspace variable at `{"oci_ssh":{"enabled":false,"source_ranges":[]}}`.

`ssh_enabled` and `ssh_allowed_cidrs` come from that variable and exist only for an operator break-glass window, when a node is off the tailnet or Tailscale SSH is broken (see [SSH break-glass](../network-architecture.md#ssh-break-glass)). Then:

- Enable it for your own public IPv4 as a single `/32` (for example `203.0.113.10/32`). Never use `0.0.0.0/0` or a broad range.
- Write it with `network_policy_sync.sh` and `BREAK_GLASS_POLICY_JSON` (dry run with `SHADOW_MODE=true` first) or in the Terraform Cloud UI, then queue and confirm an infra run. Writing the variable alone opens nothing.
- Close the window with `network_policy_revoke_ssh.sh` (or the UI) and another confirmed infra run, which destroys the `ssh` rules.

## Regenerating Docs

```bash
terraform-docs markdown table terraform/oci/ > docs/terraform/oci.md
```

## Requirements

| Name | Version |
|------|---------|
| <a name="requirement_oci"></a> [oci](#requirement\_oci) | ~> 5.0 |

## Providers

| Name | Version |
|------|---------|
| <a name="provider_oci"></a> [oci](#provider\_oci) | 5.47.0 |

## Modules

No modules.

## Resources

| Name | Type |
|------|------|
| [oci_core_default_route_table.default_rt](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_default_route_table) | resource |
| [oci_core_default_security_list.default_sl](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_default_security_list) | resource |
| [oci_core_instance.app_worker](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_instance) | resource (count=2) |
| [oci_core_internet_gateway.igw](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_internet_gateway) | resource |
| [oci_core_network_security_group.gateway_nsg](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_network_security_group) | resource |
| [oci_core_network_security_group_security_rule.gateway_egress_all](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_network_security_group_security_rule) | resource |
| [oci_core_network_security_group_security_rule.gateway_http](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_network_security_group_security_rule) | resource |
| [oci_core_network_security_group_security_rule.gateway_https](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_network_security_group_security_rule) | resource |
| [oci_core_network_security_group_security_rule.ssh](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_network_security_group_security_rule) | resource |
| [oci_core_subnet.dmz_subnet](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_subnet) | resource |
| [oci_core_vcn.main_vcn](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_vcn) | resource |
| [oci_core_volume.worker_volume](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_volume) | resource (count=2) |
| [oci_core_volume_attachment.worker_volume_attachment](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_volume_attachment) | resource (count=2) |
| [oci_core_volume_backup_policy_assignment.worker_volume_backup](https://registry.terraform.io/providers/oracle/oci/latest/docs/resources/core_volume_backup_policy_assignment) | resource (count=2) |
| [oci_core_volume_backup_policies.silver](https://registry.terraform.io/providers/oracle/oci/latest/docs/data-sources/core_volume_backup_policies) | data source |
| [oci_identity_availability_domains.ads](https://registry.terraform.io/providers/oracle/oci/latest/docs/data-sources/identity_availability_domains) | data source |

## Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|:--------:|
| <a name="input_oci_compartment_ocid"></a> [oci\_compartment\_ocid](#input\_oci\_compartment\_ocid) | OCI compartment OCID where all resources will be created | `string` | n/a | yes |
| <a name="input_oci_image_ocid"></a> [oci\_image\_ocid](#input\_oci\_image\_ocid) | OCI image OCID for the worker instances (Ubuntu aarch64) | `string` | n/a | yes |
| <a name="input_ssh_allowed_cidrs"></a> [ssh\_allowed\_cidrs](#input\_ssh\_allowed\_cidrs) | IPv4 CIDR blocks allowed to SSH into instances during an operator break-glass window (narrow /32s) | `list(string)` | n/a | yes |
| <a name="input_ssh_ca_public_key"></a> [ssh\_ca\_public\_key](#input\_ssh\_ca\_public\_key) | SSH CA public key injected into instances via cloud-init for certificate-based auth | `string` | n/a | yes |
| <a name="input_ssh_enabled"></a> [ssh\_enabled](#input\_ssh\_enabled) | Whether public SSH ingress is open for OCI worker instances (operator break-glass only) | `bool` | `true` | no |
| <a name="input_tailscale_auth_keys"></a> [tailscale\_auth\_keys](#input\_tailscale\_auth\_keys) | Single-use, pre-authorized tag:server Tailscale auth keys, one per worker in instance order, used by first-boot cloud-init to join the tailnet | `list(string)` | n/a | yes |

## Outputs

| Name | Description |
|------|-------------|
| <a name="output_public_worker_ips"></a> [public\_worker\_ips](#output\_public\_worker\_ips) | List of public IPv4 addresses for both OCI worker instances |
