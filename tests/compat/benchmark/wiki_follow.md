# T04/W06 · Follow a renamed project wiki page

This local diagnostic covers a Reporter reading a private project wiki on
Chromium desktop (1440×900) and mobile (390×844) in English. It links to F01
`wiki/page` and `pages.projects.wikis.show`. The catalog's Guest role remains
untested here. No CE runtime, swap, conversion, rollback or performance
comparison runs. The result always contributes zero parity votes.

Use a clean checkout, the T04 browser dependencies, a disposable workspace
with PostgreSQL tools, Git and 700 MiB free, and an existing F01 scope.
The output must be a new private file outside the source and scope trees.
The CE checkout needs the pinned commit, trees and listed blobs locally.

```sh
python3 scripts/compat.py run compat.benchmark.test_wiki_follow --timeout 90
python3 tests/compat/benchmark/wiki_follow_local.py \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256" --out "$OUT"
```

The driver checks the binary digest against the running executable and verifies
that the declared source commit exists. Build provenance remains the caller's
responsibility. A private Unix socket serves PostgreSQL. HTTP and SSH bind to
loopback. Each viewport gets a new browser session restricted to the test origin.
The owner writes via the API. Only the Reporter signs in through the browser.

1. Open `home`, follow the rendered link to `Docs/Start-Here` and reload.
2. Rename the page to `Guide/Install`, edit the body and update the link via
   the REST API. Repeat the navigation, then open the old web address.
3. Restart the application with the same database and repositories. Repeat
   all checks in fresh sessions. Each phase clones the wiki, verifies the
   Markdown and checks the redirect mapping. The final Git HEAD must persist.

The 26 observations comprise 18 direct reads, clicks or reloads, four old web
addresses and four deliberate wrong-page controls. Each current page must
match the actual response URL, browser location, server page data, page
entrypoint, visible text and the REST read for the **visited** slug. The page
metadata ID must survive the move. The control opens `Other/Install`, a second
200 page with the same body and leaf title but a different ID.

The CE source pin is `1d622aeef067af01274e9569ac3760c8c15c7e1d` (19.6.2).
`app/controllers/concerns/wiki_actions.rb:169-197` specifies a 302 to the new
web address with `redirected_from` and a moved notice. See also
`spec/support/shared_examples/features/wiki/redirection_shared_examples.rb:129-159`
and `spec/requests/api/wikis_spec.rb:442-595`. The old REST slug's 404 follows
the separate project contract in `tests/compat/wiki_pages.py`.

Exit 0 means the local expectations held, 1 indicates completed observations
with differences, and 2 marks a blocked run. An incomplete sequence cannot
pass. Scope approval, source versions, failures and negative controls are
recorded independently. No HTML, credentials or response bodies are retained.
