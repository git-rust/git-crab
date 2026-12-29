# Disposable Hetzner CE lab

[Hetzner CE benchmark](../../.github/workflows/benchmark.yml) runs a synthetic
lab for [#53](https://github.com/git-rust/git-crab/issues/53) and
[#55](https://github.com/git-rust/git-crab/issues/55). Each confirmed dispatch
can incur charges for a CCX33 (8 dedicated vCPU, 32 GB RAM) and one IPv4 in
Falkenstein. Check availability, project limits and pricing before dispatch.
The public repository's pull requests run offline checks without a cloud token.

## Set up once

1. Create a dedicated empty Hetzner Cloud project. Under **Security → API tokens**
   generate a **Read & Write** token. Keep production resources out of this project.
2. In GitHub open **Settings → Environments → hetzner-benchmark**. Under
   **Deployment branches and tags** select **Selected branches and tags** and
   allow only the branch `main`. Leave required reviewers and wait timers off
   for this environment so automated cleanup can start unattended.
3. Add **one environment secret** named `HCLOUD_TOKEN`. Do not put it in a
   repository variable or in workflow inputs. Keep it valid until all four
   resources are gone. No runner registration, external state store or permanent
   SSH keys are needed.

## Run

Select **Actions → Hetzner CE benchmark → Run workflow**, choose protected
`main`, pick a mode and tick `confirm_cost`. Start with `smoke` and check
the project is empty afterwards. Only one benchmark job runs at a time.

| Mode | Checks on the VM |
| --- | --- |
| `smoke` | Docker and host cgroup limits, PSI counters, PostgreSQL init and offline CE evidence controls |
| `compatibility` | Smoke plus the isolated CE import, external reviews, CI history and both rollback rehearsals |
| `performance` | Smoke plus the [paired E8 exchange](../e8/exchange.md) with capacity sampling |
| `full` | Compatibility followed by performance if all prior stages pass |

E8 checks the [supported migration trees](../e8/exchange.md#check-the-server-before-changing-the-lab)
before provisioning. Migration 395 on main is currently unsupported. To
rehearse a known tree, tick `use_schema_387` for `performance` or `full`.
Only the E8 server then uses [053c3b6e](https://github.com/git-rust/git-crab/commit/053c3b6e35145867ce0d906c2d7ef1f03aa47f77).
The driver and all compatibility cases still use the dispatch revision. Do
not attribute the earlier server's results to the current build.

Actions builds the release candidate and tests the E8 tools on Ubuntu 24.04
before renting the server. The VM fetches the dispatch commit and its
pinned compatibility submodule. The driver checks the revision and the
server digest from the hosted build. All modes stop on a failed prerequisite.
The SSH firewall admits the hosted runner's IPv4 only. Terraform state,
one-use keys and diagnostics stay in private temporary storage. The host
key is provisioned through cloud-init. Neither the cloud token nor the SSH
client private key goes to the VM.

The seven-day `benchmark.json` artifact records the last workload stage and
status. When available, it includes the candidate digest, E8 A/B latency,
throughput, errors, resource use and recovery intervals. The E8 collector
checks the four idle and load windows against the original process samples
before the report includes database and cgroup counters. A failed gate stays red, even
when measurements exist. A failed setup may have no report. Check the
separate cleanup steps regardless of workload status. Raw captures, database
dumps and credentials are discarded. The summary cannot establish complete
CE parity or certify a cutover. The write downtime objective and independent
rollback evidence still need operator review.

## Cleanup and recovery

The workload has a 235-minute limit. On normal exit or failure, Terraform
targets the VM for destruction. The IPv4 has automatic deletion enabled.
The cleanup script then checks the exact run ID and attempt against the
Hetzner API and removes any remaining owned resources. It waits for the
firewall and IPv4 to detach before deleting them.

[Remove expired Hetzner labs](../../.github/workflows/benchmark-cleanup.yml)
also retries a failed or cancelled dispatch from a different hosted runner.
Every 30 minutes it looks for groups at least **six hours** old, including
partial applies with no saved state. Manual dispatch of the cleanup workflow
only sweeps expired groups. GitHub may delay schedules or disable them in
inactive repositories. Six hours is an eligibility threshold, not a billing cap.

If teardown fails, inspect the dedicated project immediately. Match the
server, Primary IP, firewall and SSH key named `gc-e8-RUNID-ATTEMPT` against
the run link and attempt. Check their `managed_by=gitcrab-e8`,
`repository=git-rust-git-crab`, `run_id`, `attempt` and `born` labels.
After confirming that the run ended, remove the server and any unassigned
remnants. Stopping the server alone continues to incur charges. Never reuse
the labels or attach a lab resource to a different machine.

## Local checks

With Terraform 1.12.2 installed, run from the repository root.

```bash
python3 -B -m unittest discover -s tools/hetzner
shellcheck -S warning -x -P . tools/hetzner/*.sh
terraform -chdir=tools/hetzner init -backend=false -lockfile=readonly
terraform -chdir=tools/hetzner validate
terraform -chdir=tools/hetzner test
```

The tests use mocked cloud resources. Keep the provisioning and host scripts
inside the dedicated workflow.
