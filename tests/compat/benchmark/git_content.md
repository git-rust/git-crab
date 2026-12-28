# W03 Git object graph and REST readback

[W03](https://github.com/git-rust/git-crab/issues/868) starts with one disposable private project and one deterministic object graph. The Git HTTP and OpenSSH clients, synthetic owner and Reporter, loopback listeners and PostgreSQL 17 cluster use the same prerequisites as [T05](clients.md). Use a non-root worker with no external traffic, a short private TMPDIR, a pinned local GitLab FOSS tree and a trusted GitCrab binary. Unset BASE_URL, DATABASE_URL and FORGE_REPOS. The output must be a fresh file outside the checkouts.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_git_content
python3 -B tests/compat/benchmark/git_content_local.py \
    --ce-source "$CE" --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY" \
    --source-sha "$VERSION_SHA" --out "$OUT"
```

The digest verifies the binary against the builder's record. Its source revision is declared by the caller. Check the recorded driver commit and dirty flag separately. Exit 0 requires the entire local timeline. A difference returns 1. Incomplete runs and lab errors return 2. Compare two clean runs using separate paths.

| Stage | Owner | Reporter |
| --- | --- | --- |
| seed | Atomic HTTP push of main, topic, feature/content, a lightweight tag and an annotated tag | Verify the empty repository before the push, then clone over SSH |
| restarted | Server restarts with the original database, repository root, account credentials and host key | Fresh SSH clone before any mutation |
| advanced | Fast-forward feature/content over HTTP with a binary change, a text change and a mode-only change | Fresh SSH clone with the original tag and historical objects |

Each clone uses a pinned SSH host key, verifies its origin, checks object connectivity with Git, validates commit ancestry and compares file modes, raw bytes and digests against the local fixture. No checkout or fixture code execution is needed. A rejected Reporter HTTP push must leave all advertised refs unchanged.

The Reporter makes 19 REST observations per stage. The report maps each to an example at GitLab FOSS CE 19.6.2 (`1d622aeef067af01274e9569ac3760c8c15c7e1d`). It records the profile, eleven proposed REST mappings, synthetic object IDs, content digests, Git exit codes, HTTP status codes and mismatched contract fields. Raw response data and credential material stay out of the report.

* The blob JSON contract checks the exact binary and symbolic link objects, including base64 bytes and object ID. Blame checks the unchanged first line and the second line separately and together. Contributor reads distinguish the main commit from the two, then three, commits reachable on the feature branch. The separate topic branch must never inflate that count. These assertions extend `spec/requests/api/repositories_spec.rb:262,1474,1503` and `spec/requests/api/files_spec.rb:879,904` at the same pin. Preserve previous captures with their own profile hashes.
* [Branch](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L714) and [tag](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/tags_spec.rb#L595) readbacks distinguish the annotated tag object and peeled commit. GET returns an empty lightweight message through [Gitaly](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/git/tag.rb#L138-150), as recorded in [#250](https://github.com/git-rust/git-crab/issues/250). The null value documented for creation applies to a different operation.
* [Files](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/files_spec.rb#L504-536) cover an immutable revision, a mode change from 100755 to 100644, a binary blob with non-UTF-8 bytes and the raw-file and raw-blob endpoints. A relative symbolic link is checked in Git and the tree response only.
* [Tree](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/repositories_spec.rb#L45) checks two ordered pages and pagination fields. [Compare](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/repositories_spec.rb#L964-1010) checks paths, modes, patch content, parents and commit IDs. File changes are compared by path. Git supplies the expected common ancestor.

## Protected branch transitions

The optional `--protected-refs` mode uses the same prerequisites and isolation
as the content run. Each invocation creates a separate private project and
two synthetic accounts. The driver accepts no project path, repository URL,
credentials or external database. Git HTTP writes use a fixed loopback
destination with redirects disabled. The Owner uses SSH with the fixture's
pinned host key for independent readback.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_protected_refs
python3 -B tests/compat/benchmark/git_content_local.py \
    --ce-source "$CE" --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY" \
    --source-sha "$VERSION_SHA" --out "$POLICY_OUT" --protected-refs
python3 -B tests/compat/benchmark/git_content_local.py \
    --ce-source "$CE" --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY" \
    --source-sha "$VERSION_SHA" --out "$CONTROL_OUT" --protected-refs --fault moved-ref
```

Use different fresh output paths. The ordinary run requires exit 0. The
control must exit 1 with only `w03.deny_force` reporting `clone_refs`. It
changes the observed tip of `release/one` in a private in-memory copy **after**
the genuine rejected push and clone. The server and subsequent checks keep
the actual refs. A nonzero Git exit on its own cannot establish a denial.

| Point | Required checks |
| --- | --- |
| Seed | Push main, topic, a lightweight tag and two release branches atomically. Protect `release/*` with Developer push, Maintainer merge and force disabled. Promote the Reporter to Developer. |
| Developer | Fast-forward `release/one`. Reject its rewind at the remote hook. Allow creation and deletion of the similar `releases/control`. Reject Git deletion of `release/two` even by the Owner. |
| Policy change | Enable force via PATCH. Repeat the previously rejected rewind with the same explicit lease. The expected old object ID comes from the seeded topic commit. |
| First restart | Check the original rule and refs before writing. Rewind the sibling branch under the same wildcard, disable force, fast-forward again and require another rejected rewind. |
| Access change | Demote the Developer to Reporter, then remove membership. Push discovery must change from 403 to 404. The original account must still authenticate. Repeat the revoked push after a second restart. |

After each transition, compare every advertised ref, a fresh SSH clone
and REST branch identities. Check the default HEAD, both commits and their
parent relationship, object integrity, guide contents and file mode. The
report retains the expected and observed ref digests, Git exit codes,
REST statuses, policy transitions, and example locations in the pinned CE
source. Each `w03.*` selector belongs to this ordered scenario. Later
observations that cannot run are listed in `blocked_cases`.

This is single-engine evidence. All paired and transfer legs remain blocked. Live CE, HTTPS, the UI, DB Swap, LFS, fork moves, mirroring, signatures, deploy keys, protected tags, performance and the remaining W03 inventory need independent runs.
