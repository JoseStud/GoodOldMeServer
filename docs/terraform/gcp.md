# GCP Terraform Module

This module provisions a lightweight GCP instance that serves as the **3rd Docker Swarm manager** (witness/tiebreaker). It provides Raft quorum for the Swarm cluster — the witness node does not run application workloads.

## Architecture

The module creates:
- A **VPC** (`hybrid-swarm-network`) with no auto-created subnets
- An **IPv6-enabled subnet** (`hybrid-swarm-ipv6-subnet`) with dual-stack (`IPV4_IPV6`) and external IPv6 access
- **Three firewall rules:**
  - `allow_icmp` — ICMPv4 ping from all IPv4 sources (`0.0.0.0/0`)
  - `allow_icmpv6` — ICMPv6 ping from all IPv6 sources (`::/0`)
  - `allow_ssh` — TCP port 22 from explicit IPv6 `ssh_allowed_cidrs` with `ssh-access` target tag (only when `ssh_enabled=true`)
- A single **e2-micro** Debian 12 instance (`swarm-witness`) with dual-stack networking and premium-tier IPv6

Tailscale is installed at first boot via the Terraform-managed instance startup script (using the `tailscale_auth_key` input). The script ensures the `debian` user exists, retries Tailscale installation and authentication, enables `tailscaled`, and brings the witness onto the mesh as `swarm-witness` (`tag:server`, Tailscale SSH) before Ansible targets it through Tailscale MagicDNS. After provisioning, Ansible connects to the witness via that MagicDNS hostname and joins it to the Docker Swarm as a manager. The witness communicates with OCI workers over the Tailscale mesh.

### Enrollment Key

`tailscale_auth_key` is the witness's own enrollment key, `tailscale_tailnet_key.witness` in the infra root. It is created by the `tailscale/tailscale` provider (authenticated by the OAuth client in Infisical `/infrastructure`) as single-use, pre-authorized, non-ephemeral, tagged `tag:server`, and expiring one hour after creation. It is never recreated once used or expired. The infra root no longer reads the reusable Infisical `TAILSCALE_AUTH_KEY`.

The key is interpolated into `metadata["startup-script"]`, which any process on the VM can read from the metadata server, including Swarm global services such as `portainer-agent`, `node-exporter` and `cadvisor`. That is acceptable only because the key is single-use and short-lived: once the witness has enrolled, or an hour has passed, nothing in metadata can enroll a device. A change of the key updates `metadata["startup-script"]` in place, with no reboot and no replacement. Keep it in `metadata["startup-script"]`: the separate `metadata_startup_script` attribute forces a recreate.

### Boot-Time Guard

GCE re-runs the startup script on every boot. After `tailscaled` is active, the script polls `tailscale status --json` for up to 60 seconds until `BackendState` leaves `NoState`/`Starting`. When it is `Running`, the script exits 0 without `tailscale up`, so a used or expired key is never presented. Only a witness that is not connected runs `tailscale up` with the key (3 attempts, 10 seconds apart). The script log is in `journalctl -u google-startup-scripts`.

If the witness ever has to re-enroll after its key was used or expired (for example after its Tailscale state was lost), replace only its key (`terraform -chdir=terraform/infra apply -replace='tailscale_tailnet_key.witness'`, or the Terraform Cloud "Replace resources" option). The new key reaches `metadata["startup-script"]` in place; then reboot the witness within the hour so the startup script joins with it. If the witness itself is recreated, replace its key in the same run.

> **Note:** The witness instance has no external IPv4 `access_config` — it is reachable only via its external IPv6 address or through the Tailscale mesh.

> See [Network Architecture](../network-architecture.md#docker-swarm-topology) for the 3-manager quorum rationale.

## SSH Access

SSH to the GCP witness is **disabled by default** (`ssh_enabled=false`). The infra root module intentionally omits `ssh_enabled` and `ssh_allowed_cidrs` when calling the GCP module — Ansible connects via Tailscale MagicDNS (`witness_tailscale_hostname`), not via the external IPv6 address. The Ansible playbook therefore waits on the witness in a dedicated Tailscale-based bootstrap play instead of treating it like a public-SSH-reachable host.

The GCP module accepts `ssh_enabled` and `ssh_allowed_cidrs` inputs for break-glass scenarios, but these are not wired into `TF_VAR_network_access_policy` at the infra root level. To enable SSH, pass these inputs directly when calling the module, together with an `ssh-keys` metadata entry: the witness's sshd does not trust the SSH CA. The GCP serial console (`serial-port-enable` metadata plus a local password) is the other way in. See [SSH break-glass](../network-architecture.md#ssh-break-glass).

## Common Validation Errors

| Validation source | Error pattern | Why it fails | Fix |
|-------------------|--------------|-------------|-----|
| `terraform/gcp/main.tf` (`ssh_allowed_cidrs`) | `ssh_allowed_cidrs must contain valid IPv6 CIDRs and must be non-empty when ssh_enabled=true.` | One or more CIDRs are invalid, IPv4, or list is empty while SSH is enabled | Provide valid IPv6 CIDRs (for example `/128` runner egress) and keep list non-empty when enabled |

## Regenerating Docs

```bash
terraform-docs markdown table terraform/gcp/ > docs/terraform/gcp.md
```

## Requirements

No requirements.

## Providers

| Name | Version |
|------|---------|
| <a name="provider_google"></a> [google](#provider\_google) | 5.45.2 |

## Modules

No modules.

## Resources

| Name | Type |
|------|------|
| [google_compute_firewall.allow_icmp](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/compute_firewall) | resource |
| [google_compute_firewall.allow_icmpv6](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/compute_firewall) | resource |
| [google_compute_firewall.allow_ssh](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/compute_firewall) | resource |
| [google_compute_instance.witness](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/compute_instance) | resource |
| [google_compute_network.vpc_network](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/compute_network) | resource |
| [google_compute_subnetwork.ipv6_subnet](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/compute_subnetwork) | resource |

## Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|:--------:|
| <a name="input_gcp_project"></a> [gcp\_project](#input\_gcp\_project) | GCP project ID (injected from Infisical) | `string` | n/a | yes |
| <a name="input_gcp_region"></a> [gcp\_region](#input\_gcp\_region) | GCP region for the subnet and resources | `string` | `"us-central1"` | no |
| <a name="input_gcp_zone"></a> [gcp\_zone](#input\_gcp\_zone) | GCP zone for the compute instance | `string` | `"us-central1-a"` | no |
| <a name="input_ssh_allowed_cidrs"></a> [ssh\_allowed\_cidrs](#input\_ssh\_allowed\_cidrs) | List of IPv6 CIDR blocks allowed to SSH into the witness instance | `list(string)` | `[]` | no |
| <a name="input_ssh_enabled"></a> [ssh\_enabled](#input\_ssh\_enabled) | Whether SSH ingress should be managed for the witness instance | `bool` | `false` | no |
| <a name="input_tailscale_auth_key"></a> [tailscale\_auth\_key](#input\_tailscale\_auth\_key) | Single-use, pre-authorized tag:server Tailscale auth key for the witness's first-boot enrollment (expires within an hour; never presented once the node is Running) | `string` | n/a | yes |

## Outputs

| Name | Description |
|------|-------------|
| <a name="output_witness_tailscale_hostname"></a> [witness\_tailscale\_hostname](#output\_witness\_tailscale\_hostname) | Tailscale MagicDNS hostname of the Swarm witness instance |
