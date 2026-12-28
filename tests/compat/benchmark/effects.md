# W10 project effects diagnostic

Use Python 3.11+, Git, PostgreSQL 17 tools and an unprivileged Linux user. Supply a
trusted local server build, the independent binary digest and build commit, a GitLab
FOSS 19.6.2 checkout containing the pinned request and service specs, a directory
with the F01 lock and inventory, and a fresh output outside the source trees. Keep
temporary paths short for the private PostgreSQL socket.

```sh
python3 -B tests/compat/benchmark/effects_local.py \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" --out "$FRESH_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_effects
```

The driver creates a fresh private project and synthetic owner, Reporter and outsider.
The sole permitted local hook origin in this process is its own HTTP receiver on
127.0.0.1 and an ephemeral port. This follows the GitCrab fixture in
`tests/server/webhook_queue.rs`. There is no receiver or server URL argument, public
listener, mail service or external account. The application environment does not
inherit database or SMTP configuration.

* Check anonymous and outsider denials. Save custom project notification preferences,
  patch one event, and verify owner, global and Reporter isolation across restarts.
* Install a project issue hook and a push-only control. Create one synthetic issue.
  Stop only the verified lab child while the first complete request is still awaiting
  its acknowledgement. Check the pending delivery and absence of a completed log.
* Restart on the same socket, database and repository store. Return 503 on automatic
  replay, then check the recorded failure. Reject a Reporter resend before testing
  an owner resend and acknowledging it with 200.
* Restart once more. Reconcile one logical event, three distinct delivery attempts,
  two ordered journal entries and an empty pending queue. Check the stable idempotency
  key, exact payload, synthetic actor and target, request header redaction, event
  filters and durable IDs. Raw requests, responses, tokens and IDs stay in memory.

The output keeps the assigned W10 inventory, two borrowed W04 issue routes, source
bindings, per-step expectations, counts and differences. The observation window ends
after the last application process stops. Exit 0 means the selected local checks
held, 1 means a difference, blocked read or drift, and 2 indicates setup or transport
failure. The queue checks concern GitCrab's local schema. They cannot establish CE
behavior. Paired, swap and rollback legs, group and system hooks, actual mail,
external integrations, alerts, feature flags and periodic workers remain untested.
