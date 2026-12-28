# W06 · Reuse a moved wiki page's address

This optional diagnostic uses the [wiki versions fixture](wiki_versions.md)
and the same setup and output restrictions. It runs in its own project and
leaves the 45 history checks independent.

```sh
python3 scripts/compat.py run compat.benchmark.test_wiki_reuse --timeout 90
python3 tests/compat/benchmark/wiki_reuse_local.py \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256" --out "$OUT"
```

1. Move `Docs/Start-Here` to `Guide/Install`. Both roles must see a 302 from
   the old web address. The original article retains its ID at the new slug.
2. Create a different article at `Docs/Start-Here`. Its Git commit must
   remove the obsolete redirect. Check the new ID, Markdown, SSR page data
   and direct REST reads of both addresses.
3. Delete only the replacement. Its former web address must return 404.
   The original guide stays readable. Old mappings must remain absent in Git.
   Request a never-used address as each role to distinguish an editor's
   generic create-page redirect from a stale redirect to the guide.

There are 23 observations across four Git commits. The checks include
12 REST reads, one deletion, eight web responses without following redirects
and two post-reuse Git inspections. The map parser deliberately recognizes
only the known empty and single-entry fixture shapes. Other shapes block
the run. Exit 0 means a completed local match, 1 indicates differences and
2 indicates an incomplete run. The report awards zero CE parity credit.

In FOSS CE 19.6.2 (`1d622aeef067af01274e9569ac3760c8c15c7e1d`),
`app/models/wiki.rb:360-378,534-551` removes the newly created slug from
the redirects file. Deletion at lines 421–432 changes only the article.
`app/models/wiki_page/meta.rb:69-89` resolves the canonical page metadata.
`app/controllers/concerns/wiki_actions.rb:147-205,376-382` gives priority to
the current article and returns a missing page when no redirect applies.
See also `spec/support/shared_examples/controllers/wiki_actions_shared_examples.rb:546-559`.
