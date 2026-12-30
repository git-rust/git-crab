# Execute the three upstream Users API examples

The driver runs the original CE 19.6.2 `users_spec.rb` with its original
`Runtime::API::Request` and `Runtime::Address` classes. It verifies all
three Git blobs and the F01 scope, then extracts only the libraries from four
offline gems after checking their digests against `qa/Gemfile.lock`.
Use the [QA gem cache](rspec.md), a compatible Ruby 3.4 installation, Git,
Python, Linux and PostgreSQL 17 tools on the local PATH.

Run as an unprivileged user in a clean environment with enough temporary
space for a private database. Set the paths and recorded receipts outside the
source trees. The SHA identifies the supplied GitCrab build. Each invocation
creates its own database, repositories, operator and non-admin test user.

```bash
driver=tests/compat/benchmark/rspec_users_native.py
args=(--ce-source "$FOSS" --scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT"
      --gem-cache "$CACHE" --binary "$BINARY" --source-sha "$SOURCE_SHA"
      --binary-sha256 "$BINARY_SHA256")
python3 -B "$driver" "${args[@]}" --out "$OUT/users.json"
python3 -B "$driver" "${args[@]}" --change --out "$OUT/changed.json"
```

The Ruby process runs the three assertions in definition order. A small
fixture supplies the account and forwards only the ID and the relative URL
over a bounded pipe. The original request builder receives an empty token.
The parent validates each query against the expected example, removes the
empty parameter and authenticates a GET to the verified loopback receiver.
Only the status, result cardinality and username match needed by the original
assertions return to Ruby. The report keeps IDs, lines, statuses and results.
The test user's credentials, randomly generated search name, API responses
and RSpec failure text stay out of the report.

* Exit 0 requires the exact three IDs at lines 11, 18 and 27, three reads and
  three passing RSpec examples.
* Exit 1 preserves an expectation mismatch. With `--change`, drop the single
  matching user from a real HTTP 200 result before RSpec checks it. Only the
  second example must fail.
* Exit 2 indicates a blocked run, including missing dependencies, unexpected
  requests, an incomplete suite, a harness error or an invalid control.

This exercises original examples with a replacement transport. The complete
QA bundle, normal suite hooks, original HTTP transport, a CE peer and all
transfer legs remain unverified. These diagnostics leave the F02 profile
and behavioral votes unchanged.

## Select the nested repository file example

Use the same inputs with a fresh output for each run.

```bash
python3 -B "$driver" "${args[@]}" --repository-file --out "$OUT/file.json"
python3 -B "$driver" "${args[@]}" --repository-file --change --out "$OUT/changed-file.json"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_file_bridge --timeout 90
```

The selector is `./qa/specs/features/api/3_create/repository/files_spec.rb[1:1:1]`
at line 16. RSpec runs that original example alone under the original request
builder. The separate SVG example is filtered out. The account is a non-admin
owner on a fresh instance. The parent checks each method, path, query and body
before dispatch. The generated project name must agree with the namespace in
the creation response. The QA default branch fallback is `main`.

A passing run requires six exchanges in order. The project and file must be
created, then the repeated Unicode path must return the expected base64 bytes.
The file deletion must leave an empty tree before the owner requests project
deletion. A 202 response confirms acceptance only. The report omits the
generated name, request and response bodies, tokens and raw failure text.

With `--change`, the parent changes the content after checking a matching
HTTP 200. The original assertion must fail at the third request, with no
subsequent deletes. Expect exit 1. An earlier failure, missing selection
or unexpected command blocks the control with exit 2. The private database
and repositories are discarded on exit. Like the [translated example](rspec_repository.md),
this provides no credit for CE, the full QA environment or transfer legs.
