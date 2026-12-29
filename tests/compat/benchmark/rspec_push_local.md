# T01. Inherited Developer pushes on a disposable GitCrab

This translates the [two CE CLI cases](rspec_push.md) to Git over HTTP on
a single GitCrab process. Use the same [local prerequisites and F01
scope](rspec_inherited_local.md) as the REST probe. Provide a trusted build,
a fresh output path and a temporary directory on Linux with 750 MiB free.
The driver checks the binary digest on disk and via each running process.
The supplied build commit and the scope's recorded commit are separate.

```sh
python3 -B tests/compat/benchmark/rspec_push_local.py \
  --scope "$SCOPE_DIR" --binary "$FORGE_BIN" --source-sha "$SOURCE_SHA" \
  --binary-sha256 "$BINARY_SHA256" --out "$OUT/inherited-push-local.json"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_push_local --timeout 90
```

The driver creates a fresh PostgreSQL 17 cluster on a private Unix socket
and starts its own GitCrab on loopback. It uses public README projects with
builds disabled in the same nested groups as the REST probe. Two synthetic
Developers receive separate group grants. The driver checks their direct and
effective memberships and the absence of direct project grants.

For each actor, GETs by numeric ID and encoded project path verify the
public project and main branch against the owner's Git refs. The actor clones
the project, creates a new branch and pushes the upstream test file and
commit message. Only a nonzero Git result with the original QA rejection text
satisfies the negative example. An HTTP denial without that text is a
contract difference. An unknown transport failure blocks the observation.
The output retains only fixed classifications, exit codes and assertions.

The authenticated subgroup Developer also requests the public parent
project's `info/refs?service=git-receive-pack` before the push and again
after restart. Both GETs must return HTTP 403 with a `text/plain` media
type and exactly `You are not allowed to push code to this project.`
The final period is required on the wire. The CLI example only checks a
substring. Some versions of Git render HTTP 404 as a missing repository.
This spelling counts as a difference only for the exact local URL, exit
128 and both HTTP checks returning 404. Other unknown errors stay blocked.

The reference is the [authenticated public project outside the team](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/git_http_spec.rb#L567-574).
Its [upload helper](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/support/helpers/git_http_helpers.rb#L34-42)
covers GET and POST. This diagnostic observes the GET response directly
and lets Git handle the rest of the push. It grants no separate POST
result because Git may stop after discovery.

After both pushes and again after a same-port process restart, the driver
checks the owner's heads and both Developers' independent fresh clones.
The parent Developer's new tip, parent, bytes and subject must match and
the REST file response must refer to that tip. The subgroup Developer's
push must leave no new branch in the parent project. Neither default branch
may move. The report includes all three sets of visibility checks per actor.
Each check needs both the numeric and path observations. A failed check
still requires the remaining fields, including file contents or absence of
a new branch. An incomplete receive-pack response blocks comparison even
when the first response already differed.

Exit 0 means `local_match`, 1 means `difference` and 2 means `blocked`.
No external origin is accepted. The upstream Ruby process, CE server,
SSH, direct DB Swap and performance are outside this diagnostic. Every
result gets zero paired credit. The automated test uses file-only Git
and simulated HTTP observations with no database or server.
