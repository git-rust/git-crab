# R00 private contributor journey

[contributor.py](contributor.py) tests the links between accounts, membership,
Git, issues and reviews. The [local driver](contributor_local.py) uses the
[T05 client pins](clients.tsv), [Git transport](../db_swap/git_ops.py),
[W05 review contracts](reviews.py) and [temporary lab utilities](../../smoke.py).
Every request has one package owner and one selector. The composed journey
grants zero additional votes to its components. A local match gives zero
paired passes.

## Run the control and the deliberate failure

Use a non-root Linux worker with a short, private TMPDIR, 655 MiB free, Python
3.12, PostgreSQL 17 tools, Git 2.56.1, Git LFS 3.6.1 and a local checkout of
GitLab FOSS CE 19.6.2 at `1d622aeef067af01274e9569ac3760c8c15c7e1d`.
Unset BASE_URL, DATABASE_URL and FORGE_REPOS. The driver accepts no existing
service address. Provide a trusted build, its digest, the declared build SHA
and new output paths outside both source trees.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_contributor --timeout 90
driver=tests/compat/benchmark/contributor_local.py
args=(--binary "$bin" --binary-sha256 "$known_sha256" --source-sha "$build_commit"
      --ce-source "$ce" --lfs)
python3 -B "$driver" "${args[@]}" --out "$work/contributor.json"
rc=0
python3 -B "$driver" "${args[@]}" --fault wrong-issue \
    --out "$work/wrong-issue.json" || rc=$?
test "$rc" = 1
python3 -B - "$work/wrong-issue.json" <<'PY'
import json, sys
with open(sys.argv[1]) as source:
    report = json.load(source)
if report.get("failure") != {"owner": "W05", "step": "mr_to_issue"}:
    raise SystemExit("unexpected failure")
PY
```

Each invocation creates and retires its own socket-only PostgreSQL cluster,
two synthetic accounts and a private project. The server listens on loopback.
CI and Auto DevOps are disabled in the creation request. The commits skip CI.
No runner is started. The lab checks for empty pipeline and job tables.

## Handoffs

| Owner | Required evidence |
| --- | --- |
| W01 | Distinct ordinary user identities |
| W02 | Private project, advertised HTTP endpoint, Developer membership, removal and fresh denials |
| W03 | Contributor clone and push, source and target refs, exact guide bytes, merge parents, tree equality and four fresh clones |
| W03 with `--lfs` | Explicit upload of a generated attachment, committed pointer, fresh pull, byte comparison and fsck in each clone |
| W04 | Two distinct issues, contributor authorship, backlink to the MR only on the intended issue |
| W05 | Source SHA and diff refs, exact related issue, positioned discussion, reply, resolution and owner merge |
| W07 | No CI work created |

The first merge readback runs before restart. The next one confirms
persistence. After membership removal a push must fail with a specific Git
denial. The removed account must also lose access to the HTTP receive-pack
advertisement while the owner still gets 200. Fresh owner reads verify the
unchanged graph, source branch and target. A second restart repeats the denied
path and readback. The report retains synthetic digests, selectors and status
codes, excluding credentials, raw responses and Git stderr.

The deliberate failure changes only the issue number in the MR description.
The MR is valid and the focused POST and GET requests still succeed. The
composed check must stop at W05 `mr_to_issue` before discussion or merge.
Exit 0 requires the complete selected local trace. Exit 1 indicates an
observed difference. Exit 2 marks a blocked run or a lab failure. Omitting
`--lfs` leaves attachment coverage open.

## Remaining work

Paired CE, direct and converted exchanges, rollback, UI and GraphQL, CI and
runner behavior, publication, deployment, release, webhook and mail, the
namespace-transfer journey, independent workload baselines, performance and
full key reconciliation remain open. The LFS option tests a local Developer
upload and owner readback. The isolated T05 role matrix and restored stores
still require dedicated runs.
