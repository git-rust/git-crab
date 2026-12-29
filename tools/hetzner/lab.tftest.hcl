mock_provider "hcloud" {}

variables {
  run_id        = "34123"
  attempt       = "2"
  born          = "1798548000"
  runner_ip     = "192.0.2.77"
  client_public = "mock-client"
  host_public   = "mock-host"
  host_private  = "mock-private"
}

run "single_lab" {
  command = plan
  assert {
    condition = alltrue([for r in [hcloud_server.bench, hcloud_ssh_key.bench, hcloud_firewall.bench, hcloud_primary_ip.bench] :
      r.name == "gc-e8-34123-2" && r.labels == tomap({
        managed_by = "gitcrab-e8"
        repository = "git-rust-git-crab"
        born       = "1798548000"
        run_id     = "34123"
        attempt    = "2"
      })
    ])
    error_message = "All resources must be discoverable by the independent sweeper."
  }
  assert {
    condition = length(hcloud_firewall.bench.rule) == 1 && alltrue([
      for rule in hcloud_firewall.bench.rule :
      rule.direction == "in" && rule.protocol == "tcp" && rule.port == "22" &&
      length(rule.source_ips) == 1 && one(rule.source_ips) == "192.0.2.77/32"
    ])
    error_message = "Allow SSH only from the orchestrator."
  }
  assert {
    condition = (hcloud_primary_ip.bench.auto_delete && !one(hcloud_server.bench.public_net).ipv6_enabled &&
    hcloud_server.bench.server_type == "ccx33" && hcloud_server.bench.location == "fsn1")
    error_message = "Unexpected network, class or location."
  }
}

run "reject_range" {
  command = plan
  variables { runner_ip = "0.0.0.0/0" }
  expect_failures = [var.runner_ip]
}

run "reject_invalid_labels" {
  command = plan
  variables {
    run_id  = "0"
    attempt = "-1"
    born    = "yesterday"
  }
  expect_failures = [var.run_id, var.attempt, var.born]
}
