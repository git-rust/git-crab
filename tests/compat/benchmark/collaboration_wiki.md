# Private project wiki lifecycle

W06 reuses the [T02 client and disposable roles](rest.md) for a single
GitCrab process at a time. This test checks the HTML returned by REST.
Browser navigation, screenshots and viewport behavior belong to [T04](ui.md).

## Run

Use a non-root account, Linux with `/proc`, Python 3.12, Git and PostgreSQL
17 tools. Follow the [private scratch setup](snapshot.md). The script checks
for 680 MiB free before starting a Unix-socket-only database. It creates a
loopback HTTP and SSH server, then replaces that process using the same
repositories, database and HTTP port. It accepts no external service URL.
Unset `DATABASE_URL`, `BASE_URL` and `FORGE_REPOS` before invoking it.

Supply a trusted local executable, its independently recorded digest and
its full build revision. The script checks the Git objects, executable
bytes and running processes. Keep independent build provenance with the
result. The CE checkout needs the pinned API and RSpec blobs locally.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_collaboration_wiki --timeout 90
umask 077
python3 -B tests/compat/benchmark/collaboration_wiki.py \
  --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256" \
  --source-sha "$CANDIDATE_SHA" --ce-source "$CE_CHECKOUT" \
  > "$(mktemp "$TMPDIR/w06-XXXXXX")"
```

Exit 0 indicates a local match. Exit 1 preserves an observed rendering
difference. Exit 2 indicates an incomplete scenario or unavailable fixture.
Read the last stage on an incomplete run. All paired and transfer legs
remain blocked, including when every local check passes.

## Selectors and controls

The case ID is `collaboration.wiki.project.lifecycle`. FOSS CE 19.6.2
at `1d622aeef067af01274e9569ac3760c8c15c7e1d` supplies the static
[wiki API](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/wikis.rb#L88-106)
and [reference example](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/wikis_spec.rb#L294-311).
The script verifies both file digests before setup.

| Selector | Evidence |
| --- | --- |
| `POST /projects/:id/wikis` | Developer creates four pages. Reporter creation and a duplicate page fail. |
| `GET /projects/:id/wikis` | Basic listing and full content agree in schema, order and distinct page identities. |
| `GET /projects/:id/wikis/:slug` | Read private pages, an encoded nested slug and historical versions. Outsider and anonymous requests fail. |
| `?render_html=true` | A Developer reads an existing issue, then renders a page containing only its local reference. Require a single matching label, local origin, project and IID. Record whether the target uses `issues` or `work_items`. Check the serialized `<a href="…"` form from `spec/requests/api/wikis_spec.rb` independently. Also check a Russian link, heading fragment, table and code block. |
| `.wiki.git` | Reporter clones. Owner pushes two commits to move a page, revise its text, update a relative link and remove a page. Fresh clones must match API bytes. Main project refs remain unchanged. |
| `GET /projects/:id/search?scope=wiki_blobs` | Require one current hit in the expected project and path and no stale hit. Start a bounded check after the push. |

Repeat reads before and after the process restart. Compare commit IDs,
page identities, content and HTML digests, response statuses and rendering
findings. Search timings include HTTP round trips. They do not measure
internal indexing work in isolation. No passwords, tokens, cookies, HTML,
Git transport logs or raw response bodies are emitted.
