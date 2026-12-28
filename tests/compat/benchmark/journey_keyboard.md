# R00 keyboard path from a private MR to its issue

This is a focused part of [#864](https://github.com/git-rust/git-crab/issues/864)
and [#888](https://github.com/git-rust/git-crab/issues/888). It uses the
[contributor lab](contributor.md) and [browser prerequisites](journey_browser.md).
The page IDs and source entries come from a CE 19.6.2 F01 inventory.
The reference originates in `app/views/projects/merge_requests/_description.html.haml`
lines 2–6. See `spec/lib/banzai/filter/references/issue_reference_filter_spec.rb`
lines 59–63 for the upstream URL assertion.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_journey_keyboard --timeout 90
CHROMIUM="$browser" python3 -B tests/compat/benchmark/journey_keyboard_local.py \
  --scope "$scope" --binary "$bin" --binary-sha256 "$known_sha256" \
  --source-sha "$build_commit" --ce-source "$ce" --out "$work/keyboard.json"
```

Leave `BASE_URL`, `DATABASE_URL` and `FORGE_REPOS` unset. Use a fresh private
output outside the repository. The transport verifies a loopback origin, blocks
external browser traffic and only uses the two disposable users. The browser
records no credentials, response bodies, screenshots or raw URLs.

| Checkpoint | Owner | Developer |
| --- | --- | --- |
| Merged | Desktop 1440 × 900 | Mobile 390 × 844 |
| First restart | Mobile 390 × 844 | Desktop 1440 × 900 |

Each context signs in before the keyboard path begins. From the MR the probe
tabs to the description's accessible issue link and verifies actual focus and
the viewport hit target. It presses Enter, observes the final navigation,
reloads the issue, then checks the MR after browser Back. It checks active URL,
rendered title, author, REST identity and reference, with a separate signal
for focus restoration. The History API triggers one Back action. A history-only
return may lack a network response. The recorded status stays null in that
case and the active entry, URL, DOM and MR API must still match. The tab limit bounds the test and does not specify a
required tab order.

Each issue view obtains both the originally expected object and the issue
selected by the active URL. Both must identify the same project, global ID
and IID. A real second issue is opened as a separate control while the expected
API read remains successful. The control must detect a different active object
even with three HTTP 200 responses. It adds no normal observations.

The 16 UI steps are independent of the contributor's HTTP and Git trace.
Exit codes are 0 for local agreement, 1 for a difference and 2 for incomplete
evidence or a lab failure. An incomplete path cannot be treated as successful.
No paired legs or component votes are awarded. Other locales, native mobile
devices, CE execution, screenshots, post-swap reads and browser history across
revocation are outside this check. The [browser path](journey_browser.md)
separately checks direct access after revocation.

An observed failure to restore focus remains a diagnostic difference. A browser
can also focus the document body on a plain two-page site after a reload and
Back. Repeat that control with the same Chromium configuration and compare a
live CE session before assigning such a difference to the application.
