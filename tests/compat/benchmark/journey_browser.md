# R00 private contributor through Chromium

Use the [contributor lab](contributor.md), the [UI prerequisites](ui.md) and
an F01 lock. Allow space for Chromium in the private temporary directory.
Keep BASE_URL, DATABASE_URL and FORGE_REPOS unset.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_journey_browser --timeout 90
CHROMIUM="$browser" python3 -B tests/compat/benchmark/journey_browser_local.py \
  --scope "$scope" --binary "$bin" --binary-sha256 "$known_sha256" \
  --source-sha "$build_commit" --ce-source "$ce" --out "$work/browser.json"
```

The optional observer receives the disposable fixture after each contributor
checkpoint. Only the two freshly created accounts get one-time lab passwords
on that cluster. A separate Python child imports the visual suite independently
of db_swap. The child receives credentials via stdin. Each role signs in through
the form in an isolated Chromium context. The REST readbacks use that context's
cookies and check the same actor IDs. Service workers are blocked. The visual
suite restricts HTTP and WebSocket traffic to the owner's loopback listener.

| Checkpoint | Browser contexts |
| --- | --- |
| Merged | Owner desktop and developer mobile |
| Server restarted | Developer desktop |
| Developer removed | Developer desktop |
| Server restarted again | Owner mobile and removed developer mobile |

The 32 observations include fresh loads and selected reloads. They cross-check
the issue and merge request routes, author, REST identities, rendered titles,
Git content and commit link. The MR description must contain a working local
issue reference both in the initial response and the rendered DOM. The CE
description template uses `markdown_field` in
`app/views/projects/merge_requests/_description.html.haml` lines 2–6.
`spec/lib/banzai/filter/references/issue_reference_filter_spec.rb` lines 59–63
require the issue URL. The negative control opens another real issue with
HTTP 200 while the target REST read remains successful. The wrong route and
object must be detected. Control results are separate from regular observations.

The output includes no passwords, tokens, cookies, HTML or screenshots.
Exit codes are 0 for local agreement, 1 for differences and 2 for an incomplete
run. These extra roles and screens do not close any required T04 or paired
leg. This checks visible state in en-US and selected associations. It does
not certify all client-side interactions, other browser engines, visual
parity, the deployed website, a running CE instance or a database swap.
