# CE replacement rehearsal for alpha.4

**Decision for the full scope on 26 December 2026 — NO-GO.** Both direct database swaps failed before the first replay request. Neither conversion nor rollback has paired evidence for this candidate. Keep the existing CE installation and its storage intact. This decision covers migration readiness only.

## Scope for the next run

Start with GitCrab [eda33c9](https://github.com/git-rust/git-crab/commit/eda33c9f21818e3fee254a71198eeadeddec878e) on Linux x86_64 and [GitLab FOSS CE 19.6.2](upstream.md) at `1d622aeef067af01274e9569ac3760c8c15c7e1d`. Record the server binary digest, client versions, enabled features and fixture manifest before starting. The candidate binary digest and deployment capacity target remain unmeasured. Pin a fresh candidate and repeat both rounds if the build changes.

- Use the four synthetic projects per side in the [two-way exchange](../tools/e8/exchange.md). Keep independent PostgreSQL clusters, Git storage, LFS, uploads, CI artifacts, package storage, registry data and encryption keys. Record project, ref, object and file counts and byte totals at the same frozen checkpoint. Production data and production credentials are excluded.
- Run Git over HTTPS and SSH, REST, GraphQL, upstream QA, Chromium, Runner, artifact and package clients, private Registry reads and writes, and the isolated callback receiver. Keep the [full inventory](../tests/fixtures/ce-19.6.2/) in scope, including contracts without a client. No narrower pilot is approved.
- Require zero missing objects, lost acknowledgements, unexpected grants, duplicate deliveries, failed samples or unexplained contract differences. Apply the [per-operation resource checks](../tools/e8/exchange.md#interpret-the-verdict) independently in both rounds. Report time to the first verified read and write, and time to verified rollback. Without an agreed downtime limit, downtime acceptance remains blocked.
- Before a replay, prove both original stores are isolated and independently restorable. Verify opposite origins, protected reads, deletes, IDs, digests and queue receipts on each target. Evaluate direct boot and conversion separately. Rehearse rollback before writes, after a confirmed write and after a lost response. Preserve the original snapshots through both replays.

## Evidence available before the run

The [direct exchange baseline](../tests/compat/db_swap/compat_report.md) tested `58ccee643db4f43a16f5182710dc3d08058a76d7`. Its binary and reference image digests are recorded there. It cannot certify the newer candidate.

| Baseline observation | Result | Consequence |
| --- | --- | --- |
| Clean CE fixture | 126 passed, 1 failed, 0 skipped | Investigate the failed reference assertion |
| Clean GitCrab fixture | 124 passed, 3 failed, 0 skipped | Keep failing cases in the next run |
| Paired clean observations | 89 matched, 38 differed | Passing side-specific checks can still hide differences |
| Direct CE to GitCrab | Startup failed | The [schema guard](https://github.com/git-rust/git-crab/pull/256) prevents a write on refusal |
| Direct GitCrab to CE | Startup failed | CE could not load its settings |
| After direct exchange | 0 of 118 planned replay cases ran per side | All replay results remain blocked |
| Candidate conversion, rollback and downtime | Missing | No switchover decision can rely on these results |

The [five-fix comparison](https://github.com/git-rust/git-crab/pull/259) recorded 93 of 127 matching observations on a separate integration build. Its fresh web latency samples exclude the database and auxiliary services from the process memory measurements. They cannot establish matched single-node capacity or post-conversion performance.

## Evidence still required

Keep each candidate summary separate. Link the exact input identity and redacted results for [contract coverage](https://github.com/git-rust/git-crab/issues/26), [storage](https://github.com/git-rust/git-crab/issues/34), [registry](https://github.com/git-rust/git-crab/issues/35), [freeze](https://github.com/git-rust/git-crab/issues/36), [delivery](https://github.com/git-rust/git-crab/issues/37), [rollback](https://github.com/git-rust/git-crab/issues/38), [effective access](https://github.com/git-rust/git-crab/issues/39), [Runner](https://github.com/git-rust/git-crab/issues/40), [QA](https://github.com/git-rust/git-crab/issues/43) and [capacity](https://github.com/git-rust/git-crab/issues/53). Record the resulting decision under [#55](https://github.com/git-rust/git-crab/issues/55). The [replacement tracker](https://github.com/git-rust/git-crab/issues/22) remains open while required evidence is missing.
