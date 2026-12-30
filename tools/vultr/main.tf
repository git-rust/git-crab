terraform {
  required_version = "= 1.12.2"

  required_providers {
    vultr = {
      source  = "vultr/vultr"
      version = "= 2.34.1"
    }
  }
}

provider "vultr" {
  # Zero keeps the SDK's default retries. Never repeat an ambiguous VM create.
  retry_limit = -1
}

variable "confirmed" {
  type     = bool
  default  = false
  nullable = false
}

variable "firewall_only" {
  description = "Stop before renting compute so the runner can verify all live firewall rules."
  type        = bool
  default     = false
  nullable    = false
}

variable "check_firewall" {
  description = "Authorize only a standalone firewall check without permission to rent a VM."
  type        = bool
  default     = false
  nullable    = false
}

variable "run_id" {
  type     = string
  nullable = false

  validation {
    condition     = can(regex("^[1-9][0-9]{0,19}$", var.run_id))
    error_message = "Expected a positive Actions run ID of up to 20 digits."
  }
}

variable "attempt" {
  type     = string
  nullable = false

  validation {
    condition     = can(regex("^[1-9][0-9]{0,9}$", var.attempt))
    error_message = "Expected a positive run attempt of up to 10 digits."
  }
}

variable "runner_ip" {
  type     = string
  nullable = false

  validation {
    condition = try(
      cidrnetmask("${var.runner_ip}/32") == "255.255.255.255" &&
      cidrhost("${var.runner_ip}/32", 0) == var.runner_ip,
      false
    )
    error_message = "Expected a single runner IPv4 address without a prefix."
  }
}

variable "client_public" {
  type     = string
  nullable = false
}

variable "host_public" {
  type     = string
  nullable = false
}

variable "host_private" {
  type      = string
  nullable  = false
  sensitive = true
}

locals {
  name = "gitcrab-e8-${var.run_id}-${var.attempt}"
  cloud_config = {
    ssh_deletekeys = true
    ssh_keys = {
      ed25519_private = var.host_private
      ed25519_public  = trimspace(var.host_public)
    }
    disable_root          = false
    allow_public_ssh_keys = false
    ssh_pwauth            = false
    users = [{
      name                = "root"
      ssh_authorized_keys = [trimspace(var.client_public)]
    }]
  }
}

resource "vultr_firewall_group" "bench" {
  description = local.name

  lifecycle {
    precondition {
      condition     = var.check_firewall ? (var.firewall_only && !var.confirmed) : var.confirmed
      error_message = "Select a standalone firewall check or explicitly confirm the VM cost."
    }
  }
}

resource "vultr_firewall_rule" "ssh" {
  firewall_group_id = vultr_firewall_group.bench.id
  ip_type           = "v4"
  protocol          = "tcp"
  subnet            = var.runner_ip
  subnet_size       = 32
  port              = "22"
  # Vultr can populate the computed source with the requested host CIDR.
  # Setting source to "" forces replacement during the subsequent VM plan.

  lifecycle {
    postcondition {
      condition = (
        self.firewall_group_id == vultr_firewall_group.bench.id &&
        self.ip_type == "v4" && self.protocol == "tcp" && self.port == "22" &&
        self.subnet == var.runner_ip && self.subnet_size == 32 &&
        (self.source == null || self.source == "" || self.source == "${var.runner_ip}/32")
      )
      error_message = "Vultr must report a single-host SSH rule for the runner before VM creation."
    }
  }
}

resource "vultr_instance" "bench" {
  count = var.firewall_only ? 0 : 1

  # An empty Vultr firewall allows incoming traffic.
  depends_on        = [vultr_firewall_rule.ssh]
  firewall_group_id = vultr_firewall_group.bench.id
  label             = local.name
  hostname          = local.name
  tags              = ["gitcrab-e8", "git-rust-git-crab"]
  region            = "fra"
  plan              = "voc-g-8c-32gb-160s-amd"
  os_id             = 2284
  user_scheme       = "root"
  enable_ipv6       = false
  backups           = "disabled"
  ddos_protection   = false
  activation_email  = false

  # The provider encodes the cloud-init document as base64.
  user_data = "#cloud-config\n${jsonencode(local.cloud_config)}\n"

  lifecycle {
    precondition {
      condition     = alltrue([for key in [var.client_public, var.host_public, var.host_private] : trimspace(key) != ""])
      error_message = "Provide one-use SSH host and client keys before renting the VM."
    }
  }
}

output "ipv4" {
  value     = one(vultr_instance.bench[*].main_ip)
  sensitive = true
}
