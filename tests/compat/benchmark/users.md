# W01 user directory and preferences

This first [W01 subset](https://github.com/git-rust/git-crab/issues/866) uses five registered REST v4 operations, 35 named cases and 49 local observations. It runs one GitCrab process at a time. It compares with pinned **source contracts**. Paired, transfer, conversion, rollback and performance credit remain zero.

## Reproduce

Run the offline controls from the repository root with `python3 -B scripts/compat.py run compat.benchmark.test_users`. The manual diagnostic requires Python 3.11+, Git, PostgreSQL 17 tools on PATH, a local CE checkout with the pinned blobs, and a trusted, locally built server. Run as an unprivileged user. Use short paths for PostgreSQL sockets. Supply a fresh output directory outside both trees and unset `DATABASE_URL`, `BASE_URL` and `FORGE_REPOS`.

```sh
python3 -B tests/compat/benchmark/users_local.py \
  --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY" \
  --source-sha "$VERSION_SHA" --ce-source "$CE" --out "$OUT"
```

The driver checks the binary against the expected SHA-256. The builder supplies the source SHA and remains responsible for the binary's provenance. Output includes the driver commit and a dirty flag for its dependencies. Use a clean committed driver for reproduction. Exit 0 means every local assertion matched, 1 indicates an observed difference, 2 indicates a blocked or incomplete run. A local match cannot certify compatibility.

The smoke harness owns a temporary Unix-socket cluster and loopback server. A disposable provisioning identity creates two ordinary synthetic users through the DB Swap fixture. All measured writes are to the first user's own preferences. The driver checks distinct identities, reuses the database and in-memory credentials across a real process restart and verifies both identities again before readback. A second write after restart checks that settings remain editable. A readback that depends on a rejected write is marked blocked, even when the previous value already matched the request.

## Upstream anchors

GitLab FOSS CE 19.6.2 at `1d622aeef067af01274e9569ac3760c8c15c7e1d` supplies the following expectations. Each case records its precise example selector in `plan.json`.

| Source | Projection |
| --- | --- |
| [Current user](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/users_spec.rb#L3673) and [detail](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/users_spec.rb#L859) | Regular and anonymous current-user status, signed-in detail, numeric identity and username |
| [Directory](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/users_spec.rb#L399) and [signed-in lookup](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/users_spec.rb#L579) | Anonymous unfiltered denial, exact lookup, case folding, absent name, result cardinality and signed-in pagination header presence |
| [User preferences](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/users_preferences_spec.rb#L9) and [enum](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/models/user_preference.rb#L15) | Anonymous read denial, two diff settings, six string tones, exact invalid-tone error, missing, unknown and mistyped input, readback and independent peer |
| [API schemas](https://gitlab.com/gitlab-org/gitlab-foss/-/tree/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/fixtures/api/schemas/public_api/v4/user) | Digest-locked basic, basics and public JSON files, with type, nullability, required fields, enum, pattern and timestamp checks |

The anonymous username examples assume public visibility is allowed in CE. A restricted CE installation has different assertions starting at line 447. The driver uses stock local defaults and does not attest equivalent server settings. The signed-in peer is a regular synthetic user without external identity links. Preference values follow executable RSpec expectations and the Rails model. The two diff options cover a subset of the upstream write example. The reload proxy is a fresh GET. No Rails test process runs in this diagnostic.

## Evidence boundary

* `review.jsonl` contains proposed F01 links for these routes. The remaining W01 inventory and review are outstanding.
* `profile.json` declares F02 steps for all six legs, including those blocked. It does not contain pass events.
* `status.json` records only selectors, status, contract findings, dependency flags and provenance. Raw responses, fixture IDs, user data and credentials stay out of artifacts. Reproduce in a new directory and compare the two status documents for stability.
* No sign-in flow, account lifecycle, identity provider, PAT lifecycle, group or project permissions, browser sessions, live CE, post-transfer observations or performance assertions are covered here.
