# Disposable Vultr CE lab

[Vultr CE benchmark](../../.github/workflows/benchmark.yml) runs the synthetic
rehearsals for [#53](https://github.com/git-rust/git-crab/issues/53) and
[#55](https://github.com/git-rust/git-crab/issues/55) on one temporary
Ubuntu 24.04 x64 VM in Frankfurt. Pull requests run offline tests without
cloud credentials. Only a confirmed manual dispatch on protected `main`
can rent an instance.

## Before the first run

1. Use a dedicated Vultr account or organization. Check the
   [account limits](https://docs.vultr.com/platform/billing/manage-account-limits)
   for one available instance and enough **Max Instance Cost** for
   `voc-g-8c-32gb-160s-amd` (8 dedicated vCPUs, 32 GB RAM, 160 GB disk).
   The [plan catalog](https://api.vultr.com/v2/plans?per_page=500) lists
   $240/month and $0.329/hour in `fra`. Four billable hours cost about
   $1.32 before tax. The job checks availability and refuses a rate above
   $0.33/hour. Charges continue until destruction, including while stopped.
2. Grant the API key list, read, create and delete access to instances and
   firewall groups, including rules. Check [Vultr API access control](https://docs.vultr.com/platform/api/manage-api-access-control).
   Both the benchmark runner and a separate cleanup runner need access.
   GitHub-hosted runner IPs can change. Keep the key valid until cleanup
   finishes.
3. In **Settings → Environments → benchmark**, restrict deployments to
   the `main` branch. Avoid reviewers and wait timers that could stall
   unattended cleanup. Add the environment secret `VULTR_API_KEY`.
   Keep the key out of workflow inputs, logs and repository variables.

## Run

Select **Actions → Vultr CE benchmark → Run workflow**, choose `main`,
pick a mode and tick `confirm_cost`. Start with `smoke` and confirm that
the VM and firewall disappear afterwards. GitHub serializes paid jobs.
A previous instance tagged `gitcrab-e8` also blocks a new rental.

| Mode | Checks on the VM |
| --- | --- |
| `smoke` | Docker and host cgroup limits, PSI counters, PostgreSQL init and offline CE evidence controls |
| `compatibility` | Smoke plus the isolated CE import, external reviews, CI history and both rollback rehearsals |
| `performance` | Smoke plus the [paired E8 exchange](../e8/exchange.md) with capacity sampling |
| `full` | Compatibility followed by performance if all prior stages pass |

For `performance` and `full`, Actions checks the
[supported migrations](../e8/exchange.md#check-the-server-before-changing-the-lab),
builds the server and tests E8 before renting the VM. Migration 395 is
unsupported. Select `use_schema_387` to rehearse the pinned
[053c3b6e server](https://github.com/git-rust/git-crab/commit/053c3b6e35145867ce0d906c2d7ef1f03aa47f77).
The driver and compatibility cases still use the dispatch revision.
Report the two revisions separately.

The workflow uses the Vultr v2 API directly. It verifies a firewall rule
for SSH from the runner's IPv4 only, then creates the VM with that firewall.
Cloud-init installs an ephemeral host key and the client's public key.
The API token and client private key stay on the hosted runner.
The VM fetches the dispatch commit and pinned compatibility submodule.

The seven-day `benchmark.json` artifact identifies the plan, region,
driver revision and last workload stage. When available, it includes
the candidate digest, E8 A/B latency, throughput, errors, resource use
and recovery intervals. The collector verifies the four idle and load
windows against process samples. A failed gate stays red even if
measurements exist. Setup failures can leave no report. The report
excludes raw captures, database dumps and credentials. Complete CE parity,
write downtime and independent rollback evidence require further review.

## Cleanup and recovery

The workload has a 235-minute timeout. After provisioning, including
partial failures, the job attempts to delete the VM, waits for the
firewall to detach and deletes it. It verifies both are absent by API.
[Remove expired Vultr labs](../../.github/workflows/benchmark-cleanup.yml)
retries failed or cancelled runs on a separate runner. Scheduled sweeps
every 30 minutes and manual cleanup dispatches target labs at least six
hours old. GitHub can delay or disable schedules. These timeouts do not
cap total spend.

If cleanup fails, inspect Vultr immediately. Match the run ID and
attempt to the instance label and firewall description
`gitcrab-e8-RUNID-ATTEMPT`. Confirm the instance tags `gitcrab-e8` and
`git-rust-git-crab` and verify the run has ended. Destroy the matching
instance, then remove its detached firewall. Never reuse these names
or attach another server to a lab firewall.

## Local checks

Run from the repository root with Python 3.12 and ShellCheck.

```bash
python3 -B -m unittest discover -s tools/vultr
shellcheck -S warning -x -P . tools/vultr/*.sh
```

Tests simulate the provider and SSH locally. Keep paid operations inside
the protected workflow.
