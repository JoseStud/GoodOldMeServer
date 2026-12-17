terraform {
  required_providers {
    oci = { source = "oracle/oci", version = "~> 5.0" }
  }
}

# ──────────────────────────────────────────────
# Variables
# ──────────────────────────────────────────────

variable "oci_compartment_ocid" {
  description = "OCI compartment OCID where all resources will be created"
  type        = string

  validation {
    condition     = can(regex("^ocid1\\.compartment\\.oc1\\..*$", var.oci_compartment_ocid))
    error_message = "Must be a valid OCI compartment OCID (ocid1.compartment.oc1...)."
  }
}

variable "ssh_ca_public_key" {
  description = "SSH CA public key injected into instances via cloud-init for certificate-based auth"
  type        = string
  sensitive   = true
}

variable "oci_image_ocid" {
  description = "OCI image OCID for the worker instances (Ubuntu aarch64)"
  type        = string
  # No default — must be explicitly provided to avoid stale/placeholder values

  validation {
    condition     = can(regex("^ocid1\\.image\\.oc1\\..*$", var.oci_image_ocid))
    error_message = "Must be a valid OCI image OCID (ocid1.image.oc1...)."
  }
}

variable "tailscale_auth_keys" {
  description = "Single-use, pre-authorized tag:server Tailscale auth keys, one per worker in instance order, used by first-boot cloud-init to join the tailnet"
  type        = list(string)
  sensitive   = true

  validation {
    condition     = length(var.tailscale_auth_keys) == 2
    error_message = "tailscale_auth_keys must hold exactly one key per worker (2)."
  }
}

variable "ssh_enabled" {
  description = "Whether public SSH ingress is open for OCI worker instances (operator break-glass only)"
  type        = bool
  default     = true
}

variable "ssh_allowed_cidrs" {
  description = "IPv4 CIDR blocks allowed to SSH into instances during an operator break-glass window (narrow /32s)"
  type        = list(string)

  validation {
    condition = (
      alltrue([for cidr in var.ssh_allowed_cidrs : can(cidrhost(cidr, 0)) && !strcontains(cidr, ":")]) &&
      (!var.ssh_enabled || length(var.ssh_allowed_cidrs) > 0)
    )
    error_message = "ssh_allowed_cidrs must contain valid IPv4 CIDRs and must be non-empty when ssh_enabled=true."
  }
}

locals {
  common_tags = {
    project    = "goodoldme"
    managed_by = "terraform"
  }
}

# ──────────────────────────────────────────────
# Networking — VCN, Internet Gateway, Subnet
# ──────────────────────────────────────────────

resource "oci_core_vcn" "main_vcn" {
  compartment_id = var.oci_compartment_ocid
  display_name   = "production-vcn"
  cidr_block     = "10.0.0.0/16"
  freeform_tags  = local.common_tags
}

resource "oci_core_internet_gateway" "igw" {
  compartment_id = var.oci_compartment_ocid
  vcn_id         = oci_core_vcn.main_vcn.id
  display_name   = "production-igw"
  enabled        = true
  freeform_tags  = local.common_tags
}

resource "oci_core_default_route_table" "default_rt" {
  manage_default_resource_id = oci_core_vcn.main_vcn.default_route_table_id
  display_name               = "production-default-rt"
  freeform_tags              = local.common_tags

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.igw.id
  }
}

resource "oci_core_subnet" "dmz_subnet" {
  compartment_id = var.oci_compartment_ocid
  vcn_id         = oci_core_vcn.main_vcn.id
  cidr_block     = "10.0.1.0/24"
  display_name   = "dmz-subnet"
  route_table_id = oci_core_default_route_table.default_rt.id
  freeform_tags  = local.common_tags
}

# ──────────────────────────────────────────────
# Compute — Ampere A1.Flex Workers
# ──────────────────────────────────────────────

data "oci_identity_availability_domains" "ads" {
  compartment_id = var.oci_compartment_ocid
}

resource "oci_core_instance" "app_worker" {
  count               = 2
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[count.index % length(data.oci_identity_availability_domains.ads.availability_domains)].name
  compartment_id      = var.oci_compartment_ocid
  shape               = "VM.Standard.A1.Flex"
  display_name        = "app-worker-${count.index + 1}"

  shape_config {
    ocpus         = 2
    memory_in_gbs = 12
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.dmz_subnet.id
    assign_public_ip = true
    nsg_ids          = [oci_core_network_security_group.gateway_nsg.id]
  }

  # First boot only (cloud-init runcmd runs once per instance): trust the SSH CA,
  # then join the tailnet with this worker's single-use key. runcmd is executed
  # by /bin/sh, so the Tailscale steps stay POSIX.
  metadata = {
    user_data = base64encode(<<-EOF
      #cloud-config
      runcmd:
        - echo '${var.ssh_ca_public_key}' > /etc/ssh/trusted-user-ca-keys.pem
        - echo 'TrustedUserCAKeys /etc/ssh/trusted-user-ca-keys.pem' >> /etc/ssh/sshd_config
        - systemctl restart sshd
        - |
          if ! command -v tailscale >/dev/null 2>&1; then
            for attempt in 1 2 3; do
              if curl -fsSL --ipv4 -o /tmp/tailscale-install.sh https://tailscale.com/install.sh && sh /tmp/tailscale-install.sh; then
                break
              fi
              if [ "$${attempt}" -eq 3 ]; then
                echo "Failed to install Tailscale after $${attempt} attempts" >&2
                exit 1
              fi
              sleep 10
            done
          fi
        - systemctl enable --now tailscaled
        - timeout 60 sh -c 'until systemctl is-active --quiet tailscaled && [ -S /run/tailscale/tailscaled.sock ]; do sleep 2; done'
        - |
          for attempt in 1 2 3; do
            if tailscale up --authkey='${var.tailscale_auth_keys[count.index]}' --ssh --hostname=app-worker-${count.index + 1} --advertise-tags=tag:server --accept-dns=false --timeout=120s; then
              break
            fi
            if [ "$${attempt}" -eq 3 ]; then
              echo "Failed to authenticate app-worker-${count.index + 1} with Tailscale after $${attempt} attempts" >&2
              exit 1
            fi
            systemctl restart tailscaled || true
            sleep 10
          done
    EOF
    )
  }

  freeform_tags = local.common_tags

  source_details {
    source_type             = "image"
    source_id               = var.oci_image_ocid
    boot_volume_size_in_gbs = 50
  }

  # MANDATORY: the oracle/oci provider forces replacement when metadata
  # (user_data, ssh_authorized_keys) changes, and replacing a worker deletes its
  # boot volume and breaks the GlusterFS bricks addressed by its Tailscale IP.
  # Existing workers keep the user_data they booted with. To rebuild a worker on
  # purpose, replace the instance and its key in one run (docs/terraform/oci.md).
  lifecycle {
    ignore_changes = [metadata]
  }
}

# ──────────────────────────────────────────────
# Network Security Group + Rules
# ──────────────────────────────────────────────

resource "oci_core_network_security_group" "gateway_nsg" {
  compartment_id = var.oci_compartment_ocid
  vcn_id         = oci_core_vcn.main_vcn.id
  display_name   = "gateway-nsg"
  freeform_tags  = local.common_tags
}

resource "oci_core_network_security_group_security_rule" "gateway_http" {
  network_security_group_id = oci_core_network_security_group.gateway_nsg.id
  direction                 = "INGRESS"
  protocol                  = "6" # TCP
  source                    = "0.0.0.0/0"
  source_type               = "CIDR_BLOCK"
  tcp_options {
    destination_port_range {
      max = 80
      min = 80
    }
  }
}

resource "oci_core_network_security_group_security_rule" "gateway_https" {
  network_security_group_id = oci_core_network_security_group.gateway_nsg.id
  direction                 = "INGRESS"
  protocol                  = "6" # TCP
  source                    = "0.0.0.0/0"
  source_type               = "CIDR_BLOCK"
  tcp_options {
    destination_port_range {
      max = 443
      min = 443
    }
  }
}

# Outbound traffic (package mirrors, Tailscale coordination/DERP, ACME, ...) is
# allowed here as well as in the default security list, so egress never
# depends on a single resource.
resource "oci_core_network_security_group_security_rule" "gateway_egress_all" {
  network_security_group_id = oci_core_network_security_group.gateway_nsg.id
  direction                 = "EGRESS"
  protocol                  = "all"
  destination               = "0.0.0.0/0"
  destination_type          = "CIDR_BLOCK"
  description               = "All egress, independent of the VCN default security list"
}

# Operator break-glass only: rules exist while network_access_policy.oci_ssh is
# enabled for specific /32s. Automated SSH goes over Tailscale.
resource "oci_core_network_security_group_security_rule" "ssh" {
  for_each                  = toset(nonsensitive(var.ssh_enabled) ? nonsensitive(var.ssh_allowed_cidrs) : [])
  network_security_group_id = oci_core_network_security_group.gateway_nsg.id
  direction                 = "INGRESS"
  protocol                  = "6" # TCP
  source                    = each.value
  source_type               = "CIDR_BLOCK"
  description               = "SSH access — restricted to approved runner CIDRs"
  tcp_options {
    destination_port_range {
      max = 22
      min = 22
    }
  }
}

# ──────────────────────────────────────────────
# VCN Default Security List
# ──────────────────────────────────────────────

# dmz-subnet sets no security_list_ids, so the VCN default security list applies
# to every worker VNIC in addition to gateway-nsg. Managing it here drops the
# stock TCP 22 from 0.0.0.0/0 rule. Never delete this resource to change the
# posture: edit its rules instead (docs/terraform/oci.md).
resource "oci_core_default_security_list" "default_sl" {
  manage_default_resource_id = oci_core_vcn.main_vcn.default_security_list_id
  freeform_tags              = local.common_tags

  egress_security_rules {
    destination      = "0.0.0.0/0"
    destination_type = "CIDR_BLOCK"
    protocol         = "all"
    stateless        = false
  }

  # Path MTU discovery (fragmentation needed) from anywhere.
  ingress_security_rules {
    protocol    = "1" # ICMP
    source      = "0.0.0.0/0"
    source_type = "CIDR_BLOCK"
    stateless   = false

    icmp_options {
      type = 3
      code = 4
    }
  }

  # Destination unreachable from inside the VCN.
  ingress_security_rules {
    protocol    = "1" # ICMP
    source      = "10.0.0.0/16"
    source_type = "CIDR_BLOCK"
    stateless   = false

    icmp_options {
      type = 3
    }
  }

  depends_on = [oci_core_network_security_group_security_rule.gateway_egress_all]
}

# ──────────────────────────────────────────────
# Block Storage + Backups
# ──────────────────────────────────────────────

resource "oci_core_volume" "worker_volume" {
  count               = 2
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[count.index % length(data.oci_identity_availability_domains.ads.availability_domains)].name
  compartment_id      = var.oci_compartment_ocid
  display_name        = "worker-volume-${count.index}"
  size_in_gbs         = 50
  freeform_tags       = local.common_tags
}

data "oci_core_volume_backup_policies" "silver" {
  filter {
    name   = "display_name"
    values = ["silver"]
  }
}

resource "oci_core_volume_backup_policy_assignment" "worker_volume_backup" {
  count     = 2
  asset_id  = oci_core_volume.worker_volume[count.index].id
  policy_id = data.oci_core_volume_backup_policies.silver.volume_backup_policies[0].id
}

resource "oci_core_volume_attachment" "worker_volume_attachment" {
  count           = 2
  attachment_type = "paravirtualized"
  instance_id     = oci_core_instance.app_worker[count.index].id
  volume_id       = oci_core_volume.worker_volume[count.index].id
}

output "public_worker_ips" {
  description = "List of public IPv4 addresses for both OCI worker instances"
  value       = oci_core_instance.app_worker[*].public_ip
}
