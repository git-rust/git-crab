# W06 · REST reads across an explicit wiki move and deletion

The local regression for [#1009](https://github.com/git-rust/git-crab/issues/1009)
checks whether omitting `version` gives the same answer as requesting the
current wiki commit. It uses the [private wiki fixture](wiki_follow.md), its
T04 Python imports, a disposable GitCrab server and socket-only PostgreSQL.
It launches no browser. Supply the same F01 scope, pinned CE checkout,
binary and declared candidate commit as for that fixture.

```sh
python3 scripts/compat.py run compat.benchmark.test_wiki_versions --timeout 90
python3 tests/compat/benchmark/wiki_versions_local.py \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256" --out "$OUT"
```

The owner moves `Docs/Start-Here` to `Guide/Install`, revises the body and
updates the home link. Independent clones establish the original and moved
wiki HEADs. After the owner deletes `Guide/Install`, a fetch must show a
third commit without either article. Both roles read the same project.
Every historical request uses the full commit ID obtained from Git.

| Read state | Old slug | New slug |
| --- | --- | --- |
| Original | 200, original body and ID | 404 |
| Moved | 404 | 200, revised body and original ID |
| Deleted | 404 | 404 |

There are 44 GETs across Owner and Reporter, plus one Owner DELETE.
In each phase both roles read both live addresses, a missing page and
`Other/Install`, a separate ID with the same revised body. After the move,
each role also checks both addresses at both known commits. After deletion
the same matrix includes all three commits. The older versions must remain
readable. A 404 assertion covers the status only. The driver validates the
slug, ID, Markdown and format on expected 200 responses.

For GitLab FOSS 19.6.2 at `1d622aeef067af01274e9569ac3760c8c15c7e1d`,
`lib/api/wikis.rb:95-106` and `lib/api/helpers/wikis_helpers.rb:26-27`
select `Wiki#find_page`. In `app/models/wiki.rb:319-324,611-638` the lookup
matches a file title or its normalized slug at that revision. The space
normalization case from #220 differs from this move between directories.
See also `tests/compat/wiki_pages.py:33-50`.

Exit 0 reports a local match, 1 reports completed differences and 2 marks a
blocked run. Failed deletion blocks the remaining checks. The command records
the actual reads, separate Git commits and role bindings. Setup is outside the
45 observations. No paired, swap, performance or general coverage credit is
assigned. The web redirect and browser reload remain separate checks.
