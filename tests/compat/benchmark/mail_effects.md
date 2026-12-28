# W10 outgoing issue notifications

This diagnostic starts a disposable GitCrab application, PostgreSQL 17 on a private
socket and a receiving SMTP server on an ephemeral IPv4 loopback port. Use Python
3.11+, an unprivileged Linux account, a short executable temporary directory,
a trusted local binary with an independent digest and build revision, a local
GitLab FOSS 19.6.2 source checkout and a fresh output outside both source trees.

```sh
python3 -B tests/compat/benchmark/mail_effects_local.py \
  --binary "$FORGE_BIN" --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" \
  --ce-source "$CE" --out "$FRESH_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_mail_effects
```

GitCrab supplies the notification to `FORGE_SENDMAIL -i -t`. A temporary adapter
forwards it to the driver's own SMTP receiver. The envelope permits only one
synthetic recipient at `example.invalid`. The process inherits no outside mail
configuration. The receiver has no forwarding capability. The adapter exits
unsuccessfully on malformed mail, an additional address or an unexpected recipient.

1. An owner mentions a Developer twice and an outsider once in a private issue.
   Return 451 after DATA. Record a single deferred row and stop the verified sender.
2. Restart and receive the retry with the same Message-ID. Return 250. Compare
   the recipient, reason, content, issue URL and normalized message bytes with
   the app's recorded payload digest. Check To-Do identity and recipient isolation.
3. Accept the first note but drop the connection before acknowledgement.
   Terminate only the adapter, as in `tests/server/notification_mail.rs`.
   Confirm that the ambiguous delivery is parked. Disable project mail, post
   another note and check that no new message was queued.
4. Restart again. Verify settings through REST and authenticated server-rendered
   HTML and check the dashboard shell and the email link’s redirect to the API work item URL. Unsubscribe, post
   a muted note, resubscribe and post a fresh note. Expect one new accepted
   message and no duplicate of the uncertain message, including at shutdown.

The report records statuses, counts, states and pinned source references.
Mail contents, addresses, identifiers for delivery, unsubscribe links, cookies
and credentials stay outside the report. An exit code of 0 means the selected
local checks held, 1 indicates an observed difference, and 2 a blocked run.
A parked delivery still requires reconciliation. No native SMTP transport,
JavaScript rendering, inbound reply, bounce, Service Desk, CE execution,
database swap or performance claim follows from this exercise.
