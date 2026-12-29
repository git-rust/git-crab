# Account for the pinned Jest sources

T01 records a source location for each recognized declaration. The native
Jest runner remains uncollected. No tests, application imports or setup
files from GitLab execute during this step. All six behavioral legs remain
blocked and the result contributes zero votes.

## Prepare the offline parser

Use the GitLab FOSS CE 19.6.2 checkout at
`1d622aeef067af01274e9569ac3760c8c15c7e1d`, a verified F01 scope directory,
its independently retained lock SHA-256, Git, Python 3.12 and Node. CE pins
Node 22.23.1 in `.nvmrc`. Static collection was also exercised on Node
24.22.3. An offline run needs only `package/lib/index.js` from the exact
`@babel/parser` 7.29.8 archive in CE's `yarn.lock`.

Point `ARCHIVE` at that cached tarball. Use a private temporary directory
outside both checkouts. Run in Bash from the GitCrab root.

```bash
set -euo pipefail
umask 077
work=$(mktemp -d)
expected='E8lTAYNB1KW+FH+VGJuZM1ioAx2E6oVlvQFRrf5P8ZZmsiJXYAD9vTFV7yyEURNzgh1dFqMZuO6tUwcARbqFCA=='
test "$(openssl dgst -sha512 -binary "$ARCHIVE" | openssl base64 -A)" = "$expected"
export BABEL_PARSER="$work/parser.cjs"
tar -xOzf "$ARCHIVE" package/lib/index.js > "$BABEL_PARSER"
test "$(sha256sum "$BABEL_PARSER" | cut -d' ' -f1)" = 6969920ae0610df927b6b3e675d1309372c268e36d391652af8e3e0183cbe8f8
b=tests/compat/benchmark
python3 -B scripts/compat.py run compat.benchmark.test_jest_sources --timeout 90
node --test "$b/jest_declarations.test.cjs"
args=(--ce-source "$CE" --scope "$SCOPE" --scope-receipt "$RECEIPT"
      --parser "$BABEL_PARSER" --out "$work/sources.json")
python3 -B "$b/jest_sources.py" write "${args[@]}"
python3 -B "$b/jest_sources.py" verify "${args[@]}"
```

The two commands must emit the same digest. Keep the report private. The
writer requires a new file. Verification reloads every input, rebuilds the
projection and compares the entire report. Missing parser bytes, a changed
source anchor, a partial parse or an altered result stops the run with exit 2.
Check this by replacing the private output with `{}` and rerunning verification
on a disposable copy.

## Interpret the counts

Git supplies the exact blobs and setup files. Each of the 4,473 frontend
paths must occur exactly once in the T01 scope with its original blob and
line anchor. Of these, 3,709 match the FOSS path pattern from
`jest.config.base.js` line 109 and 764 remain visible outside that glob.
The check does not apply runtime filters.

- 3,707 files contain direct or indirect test sites. The remaining two
  matches, `lib/utils/path_helpers/group_spec.js` and
  `lib/utils/path_helpers/snippets_spec.js` under `spec/frontend`, delegate
  to `sharedPathHelperTests`. Both retain the status `no_test_site`.
- There are 46,396 test sites and 23,783 suite sites. Among test sites
  46,376 have default selection, 11 inherit or specify skip and 9 specify
  todo. Locations use one-based lines and columns, including parent suites.
- Each of 3,133 table declarations counts once. Preserve literal row counts,
  computed inputs and tagged templates separately. Dynamic control flow
  or indirect callbacks flag 282 sites. Four further calls use a locally
  bound name. Keep their locations but exclude them from the totals.
- Binding detection is conservative across each file. Aliases, shared
  helpers, runtime-generated names and parameter expansion still require
  native enumeration. A site count cannot determine how many examples
  run or what expectations they check.

A pinned digest covers the complete file projection, including the sites
and their metadata. Review location changes against the original sources
before accepting an updated projection.
