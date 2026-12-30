mock_provider "vultr" {
  mock_resource "vultr_firewall_group" {
    defaults = { id = "test-firewall" }
  }
  mock_resource "vultr_firewall_rule" {
    defaults = { source = "8.8.8.8/32" }
  }
  mock_resource "vultr_instance" {
    defaults = { main_ip = "192.0.2.10" }
  }
}

variables {
  run_id        = "123"
  attempt       = "2"
  runner_ip     = "8.8.8.8"
  client_public = "ssh-ed25519 test-client\n"
  host_public   = "ssh-ed25519 test-host\n"
  host_private  = "synthetic host key\n"
}

run "no_implicit_consent" {
  command         = plan
  expect_failures = [vultr_firewall_group.bench]
}

run "no_unconfirmed_firewall" {
  command = plan
  variables {
    firewall_only = true
  }
  expect_failures = [vultr_firewall_group.bench]
}

run "standalone_check_cannot_enable_compute" {
  command = plan
  variables {
    check_firewall = true
  }
  expect_failures = [vultr_firewall_group.bench]
}

run "standalone_firewall_without_keys" {
  command = apply
  variables {
    check_firewall = true
    firewall_only  = true
    host_private   = ""
    host_public    = ""
    client_public  = ""
  }
  assert {
    condition     = length(vultr_instance.bench) == 0 && output.ipv4 == null && vultr_firewall_rule.ssh.source == "8.8.8.8/32"
    error_message = "The standalone check can only manage the runner's firewall."
  }
}

run "invalid_run" {
  command = plan
  variables {
    confirmed = true
    run_id    = "0123"
    attempt   = "2-other"
  }
  expect_failures = [var.run_id, var.attempt]
}

run "reject_network" {
  command = plan
  variables {
    confirmed = true
    runner_ip = "0.0.0.0/0"
  }
  expect_failures = [var.runner_ip]
}

run "reject_ipv6" {
  command = plan
  variables {
    confirmed = true
    runner_ip = "2001:db8::1"
  }
  expect_failures = [var.runner_ip]
}

run "no_vm_without_keys" {
  command = plan
  variables {
    confirmed    = true
    host_private = ""
  }
  expect_failures = [vultr_instance.bench]
}

run "verify_firewall_before_billing" {
  command = apply
  variables {
    confirmed     = true
    firewall_only = true
  }
  assert {
    condition     = length(vultr_instance.bench) == 0 && output.ipv4 == null && vultr_firewall_rule.ssh.port == "22"
    error_message = "The firewall stage must never include a VM."
  }
}

run "confirmed_lab" {
  command = apply
  variables {
    confirmed = true
  }

  assert {
    condition = (
      vultr_firewall_group.bench.description == "gitcrab-e8-123-2" &&
      vultr_instance.bench[0].label == "gitcrab-e8-123-2" &&
      vultr_instance.bench[0].hostname == "gitcrab-e8-123-2" &&
      vultr_instance.bench[0].tags == toset(["gitcrab-e8", "git-rust-git-crab"])
    )
    error_message = "The VM and firewall must identify the exact run and attempt for cleanup."
  }

  assert {
    condition = (
      vultr_firewall_rule.ssh.firewall_group_id == vultr_firewall_group.bench.id &&
      vultr_instance.bench[0].firewall_group_id == vultr_firewall_group.bench.id &&
      vultr_firewall_rule.ssh.ip_type == "v4" &&
      vultr_firewall_rule.ssh.protocol == "tcp" &&
      vultr_firewall_rule.ssh.port == "22" &&
      vultr_firewall_rule.ssh.subnet == var.runner_ip &&
      vultr_firewall_rule.ssh.subnet_size == 32 &&
      vultr_firewall_rule.ssh.source == "${var.runner_ip}/32"
    )
    error_message = "Restrict SSH to the runner IPv4 on the attached firewall."
  }

  assert {
    condition = (
      vultr_instance.bench[0].plan == "voc-g-8c-32gb-160s-amd" &&
      vultr_instance.bench[0].region == "fra" &&
      vultr_instance.bench[0].os_id == 2284 &&
      !vultr_instance.bench[0].enable_ipv6 &&
      vultr_instance.bench[0].backups == "disabled" &&
      !vultr_instance.bench[0].ddos_protection &&
      !vultr_instance.bench[0].activation_email &&
      output.ipv4 == "192.0.2.10"
    )
    error_message = "Expected the approved Frankfurt Ubuntu VM without paid add-ons."
  }

  assert {
    condition = (
      vultr_instance.bench[0].user_scheme == "root" &&
      issensitive(vultr_instance.bench[0].user_data) &&
      startswith(vultr_instance.bench[0].user_data, "#cloud-config\n") &&
      jsondecode(trimprefix(vultr_instance.bench[0].user_data, "#cloud-config\n")) == {
        ssh_deletekeys = true
        ssh_keys = {
          ed25519_private = "synthetic host key\n"
          ed25519_public  = "ssh-ed25519 test-host"
        }
        allow_public_ssh_keys = false
        ssh_pwauth            = false
        disable_root          = false
        users                 = [{ name = "root", ssh_authorized_keys = ["ssh-ed25519 test-client"] }]
      }
    )
    error_message = "Cloud-init must install only the pinned host key and the client's public key."
  }
}
