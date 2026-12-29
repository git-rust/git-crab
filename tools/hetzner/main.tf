terraform {
  required_version = "= 1.12.2"
  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "= 1.72.0"
    }
  }
}

variable "run_id" {
  type = string
  validation {
    condition     = can(regex("^[1-9][0-9]{0,19}$", var.run_id))
    error_message = "Expected a GitHub run ID."
  }
}

variable "attempt" {
  type = string
  validation {
    condition     = can(regex("^[1-9][0-9]{0,9}$", var.attempt))
    error_message = "Expected a GitHub run attempt."
  }
}

variable "runner_ip" {
  type = string
  validation {
    condition     = can(cidrnetmask("${var.runner_ip}/32"))
    error_message = "Expected one IPv4 address."
  }
}

variable "born" {
  type = string
  validation {
    condition     = can(regex("^[1-9][0-9]{9}$", var.born))
    error_message = "Expected Unix seconds."
  }
}

variable "client_public" { type = string }
variable "host_public" { type = string }
variable "host_private" {
  type      = string
  sensitive = true
}

locals {
  name = "gc-e8-${var.run_id}-${var.attempt}"
  labels = {
    managed_by = "gitcrab-e8"
    repository = "git-rust-git-crab"
    run_id     = var.run_id
    attempt    = var.attempt
    born       = var.born
  }
}

resource "hcloud_ssh_key" "bench" {
  name       = local.name
  labels     = local.labels
  public_key = var.client_public
}

resource "hcloud_firewall" "bench" {
  name   = local.name
  labels = local.labels
  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "22"
    source_ips = ["${var.runner_ip}/32"]
  }
}

resource "hcloud_primary_ip" "bench" {
  name        = local.name
  labels      = local.labels
  type        = "ipv4"
  location    = "fsn1"
  auto_delete = true
}

resource "hcloud_server" "bench" {
  name         = local.name
  labels       = local.labels
  image        = "ubuntu-24.04"
  location     = "fsn1"
  server_type  = "ccx33"
  ssh_keys     = [hcloud_ssh_key.bench.id]
  firewall_ids = [hcloud_firewall.bench.id]
  public_net {
    ipv4         = hcloud_primary_ip.bench.id
    ipv4_enabled = true
    ipv6_enabled = false
  }
  user_data = "#cloud-config\n${yamlencode({
    ssh_deletekeys = true
    ssh_keys = {
      ed25519_private = var.host_private
      ed25519_public  = var.host_public
    }
  })}"
}

output "ipv4" {
  value = hcloud_server.bench.ipv4_address
}
