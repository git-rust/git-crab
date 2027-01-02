# GitCrab alpha releases

[Docker Hub](../.github/workflows/dockerhub.yml) is the workflow name used by installation and deployment checks. PR runs build disposable evaluation packages. A separate, approved manual run on `main` publishes both registries and a GitHub prerelease. It never deploys, publishes to Cargo or advances `latest`.

## Verify CE replacement claims

Run the [paired candidate check](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/exchange.md#check-a-candidate-against-the-pinned-inventory). Link the sanitized summary with the GitCrab and benchmark commits and the CE version. Report schema diagnostics, direct startup, conversion, replay and performance separately. A successful conversion leaves failed direct starts unresolved. An alpha package may pass its installation checks while the CE replacement decision remains NO-GO.

## Verify a download

Use Linux with Git, Bash, jq, Python 3.12+, GNU Coreutils, Docker Buildx and a [GitHub CLI](https://cli.github.com/manual/gh_attestation_verify) with `--bundle`, `--signer-workflow`, `--source-ref` and `--source-digest` (for example 2.108.0). Pick the release from [GitHub Releases](https://github.com/git-rust/git-crab/releases). Obtain the reviewed 40-character commit ID independently, for example from the approved Quality push on main. Verify the checkout before trusting its scripts.

```bash
repo=git-rust/git-crab
: "${version:?set the published version without v, e.g. 0.1.0-alpha.4}"
: "${sha:?set the reviewed commit ID}"
git clone --branch "v$version" --depth 1 "https://github.com/$repo.git" gitcrab-source
test "$(git -C gitcrab-source rev-parse HEAD)" = "$sha" || exit 1
mkdir downloads
gh release download "v$version" --repo "$repo" --dir downloads
bash gitcrab-source/deploy/verify-release.sh downloads "$sha" "$version"
```

You can also download the eleven individual assets in a browser. Omit GitHub's automatic source archives. The verifier checks the signed `SHA256SUMS` and both archives against the main workflow. It checks every hash, archive, inventory and public manifest, including both registry bundles. The public index digest may differ between registries. Each platform's image config must match the one in its archive. Follow the [Linux](linux.md) or [Compose](../deploy/dockerhub.md) instructions only after verification.

For offline file verification, obtain GitHub's trusted root over a separate trusted channel ahead of time (`gh attestation trusted-root > trusted_root.jsonl`). Keep it outside the download. From the download directory, set `TRUSTED_ROOT` to its absolute path and export it. The full verifier above also needs live registry access.

```bash
for file in SHA256SUMS gitcrab-v*.tar.gz; do
  gh attestation verify "$file" --bundle files.jsonl --repo git-rust/git-crab \
    --signer-workflow git-rust/git-crab/.github/workflows/dockerhub.yml \
    --source-ref refs/heads/main --source-digest "$sha" \
    --custom-trusted-root "${TRUSTED_ROOT:?provide the trusted root}" || exit 1
done
sha256sum --strict --check SHA256SUMS
```

## Before the first dispatch

1. Confirm with the organization owner that `ghcr.io/git-rust/git-crab` is available or linked to this repository. Grant this repository Actions write access to that package and permit public reads. The image carries the repository source label. A 403 or 404 alone cannot establish ownership. For a first private upload, enable public visibility on the intended package before retrying verification.
2. Create the `release` environment, restrict deployments to the `main` branch, require approval and disable administrator bypass. Use an independent reviewer when available. With a sole maintainer, explicitly agree on self-approval first. Test protection with a separate harmless environment job. Never use a successful manual Docker Hub run as a dry run. The installer treats success as evidence of publication.
3. Put `RELEASE_DOCKER_PASSWORD` only in that environment. Scope the Docker Hub token to read and write `ruthercode/gitcrab` without delete access. Keep SSH and production secrets separate. Confirm the repository permits package publishing, OIDC, attestations and release creation. Protect `v*` tags against changes and deletion and allow creation only by the approved release identity. Confirm the workflow token can create the new tag under those rules.
4. Review the [changelog](../CHANGELOG.md), the Cargo package and lockfile, upstream licenses, the candidate SHA and the [recovery criteria](https://github.com/git-rust/git-crab/issues/41) for the [packaged restart and recovery rehearsal](operations.md#rehearse-a-packaged-restart-and-recovery). State the [fresh installation requirement](operations.md#database-requirements) in the release notes. Verify the tag is free on GitHub and both registries. Record the exact Quality, image and archive runs. Record CE revision, browser and Runner results and restore evidence separately. Mark missing comparisons as pending.

## Rehearse and publish

Run `bash qa/test-release.sh` for local failure cases, `bash qa/test-host.sh` for the host checks and `bash qa/test-install.sh` with an isolated Docker daemon. Review the PR's native amd64 and arm64 runs. Each starts PostgreSQL 17 and checks readiness, a password sign-in with CSRF and a session cookie, an authenticated HTTP push and persistent Git data after container replacement for both installation methods. Each builds the archive twice from the same image and compares bytes. SPDX inventories include declared Rust and UI dependencies from the lockfiles, including build dependencies. The image also includes installed Debian packages. Treat inventories as an aid to license review. The Rust notice directory lists the build's crates and hashes each included notice. Crates without a standalone license are handled explicitly in [the packaging script](../deploy/rust-notices.sh). Obtain the matching unmodified crate source from crates.io using the names, versions and checksums in the included Cargo.lock.

After merge, wait for a successful **Quality** push on the current main SHA. With explicit release approval, select **Actions → Docker Hub → Run workflow** on `main`. Enter the bare alpha version and the reviewed full SHA. Review both native tests before approving the environment. Keep main unchanged until completion.

The workflow loads only the current run's images and checks their IDs and labels. It writes `sha-<commit>-<arch>`, `sha-<commit>` and `v<version>` in Docker Hub and GHCR, then verifies them anonymously by digest. It signs the two indexes, archives and checksums, tags the reviewed SHA and downloads all draft assets for comparison before publishing a prerelease. The versioned changelog supplies the notes. The [category configuration](../.github/release.yml) is available when generating a draft changelog for review.

## Compatibility after publication

The [Docker Hub workflow](../.github/workflows/dockerhub.yml) calls the [companion benchmark](https://github.com/git-rust/git-crab-compat/tree/main/benchmark) after this attempt publishes a new GitHub prerelease. Keep the two reusable workflow references in `dockerhub.yml` and [compat-cleanup.yml](../.github/workflows/compat-cleanup.yml) at the same commit as `tools/ce`. The caller verifies the released GitCrab commit. The companion checks its own pin and the public tag before it can rent one Vultr VM.

Configure the `benchmark` environment for protected `main` in both repositories as described in the [runbook](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/vultr/README.md). Budget at least one hour for a short run. Use a disposable local Linux VM for routine checks. No cloud instance is needed for a pull request.

Review the filtered benchmark artifact for import, review, CI history and rollback results. File confirmed differences on [GitCrab](https://github.com/git-rust/git-crab/issues/new?template=compatibility.yml). Track runner failures and missing evidence in [the companion](https://github.com/git-rust/git-crab-compat/issues). Performance and two-way database exchange need separate evidence.

## Retry and recovery

If compatibility fails after publication, the prerelease still exists. Installation and deployment wait for a successful Docker Hub run. Check the original failure, filtered report and [cleanup](../.github/workflows/compat-cleanup.yml) before retrying. Replaying a completed publication does not rent another VM. A skipped benchmark on retry gives no compatibility credit.

Never start a second dispatch for the same commit. Installation and deployment require the newest manual run for that SHA to succeed. A later failed run blocks them even if an earlier run passed. Use the signed manifest's workflow URL to identify the original run. If a separate dispatch has superseded it, prepare a new revision and version.

Use **Re-run failed jobs** on the original manual run within seven days. Preserve the successful build, manifest and attestation jobs. Match the repository, workflow, run ID and commit in `release.json`. Identical registry objects and matching draft assets can be reused. If publishing succeeded but the runner lost its response, the retry verifies the complete existing prerelease from the same run without modifying it. A conflict, moved main, missing original, public-read error or failed Quality blocks completion. Registry writes can be partially visible. Inspect both registries and the draft before retrying. Never replace a tag or upload over an existing file. If the original inputs are lost, prepare a new version on a new commit.

After publication, verify anonymous downloads and pulls by digest on both platforms before announcing the release. Link the actual run and release from the README and compatibility checklist. If defective, document the failing scope on the release and issue a new version. Restore a tested backup with its matching application on fresh volumes before any cutover. See [operations](operations.md#backup-and-restore).
