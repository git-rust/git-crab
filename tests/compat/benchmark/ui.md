# T04 browser inventory and isolated diagnostics

Generate the [F01 scope](inventory.md) for GitLab FOSS CE 19.6.2 first. Keep
the checkout at `1d622aeef067af01274e9569ac3760c8c15c7e1d`. Use a new private
directory outside GitCrab for each run. The offline catalog requires Python 3.12
and Git. Reading CE uses local objects with lazy fetching disabled.

```sh
python3 -B tests/compat/benchmark/ui.py \
  --scope "$SCOPE" --ce-source "$CE" --out "$OUT"
python3 -B scripts/compat.py run compat.benchmark.test_ui
```

The importer verifies the CE version, source paths and blobs, fixture digests,
inventory digest, counts, unique identities, E8 assignment count and required
web legs. Preserve the trusted F01 lock separately. An unapproved scope remains
diagnostic. Editing both the inventory and lock cannot establish provenance.

## What the two families measure

- `ui.jsonl` contains 358 page entries and 145 web states keyed by `(kind,id)`.
  Each state retains the original path, aliases, role, action, template, expected
  requests, handler, test and known differences. E8 assignments retain their
  original role and client separately. The proposed Chromium matrix is recorded
  alongside the actual locked clients and roles.
- 128 states map to 108 different page entries. In the route manifest, `=`
  selects the action and an explicit entry selects that bundle. The other 17
  states, including `explore/project topic`, have no declared page script.
  They still need a browser check. 250 entries await route review. A filename
  alone does not determine a URL. See CE `app/helpers/webpack_helper.rb` lines
  54–93 for action normalization, variant selection and parent lookup.
- `ui.json` records scope, catalog digest and unresolved work. A successful
  command means the diagnostic completed. The report always records zero paired
  matches and zero behavioral passes. Counts for pages and states are separate.

## Run the private GitCrab probe

On Linux, provide the server binary, PostgreSQL tools on PATH, fontconfig,
Chromium, Playwright and Pillow as in the [visual guide](../../visual/README.md).
Use a fresh output directory and a writable private temporary directory with
space for a disposable database. Do not use existing accounts or server URLs.

```sh
FORGE_BIN="$BIN" CHROMIUM="$BROWSER" python3 -B tests/compat/benchmark/ui.py \
  --scope "$SCOPE" --ce-source "$CE" --out "$PRIVATE_OUT" --local
```

The driver starts PostgreSQL on a private Unix socket and the server on
loopback. It verifies the executable digest via `/proc`, disables external
avatars and seeds one synthetic private project. Authentication uses disposable
accounts and checks the session via REST. Git and API fixture calls reject
redirects. Chromium uses the visual suite's closed proxy, exact HTTP and
WebSocket origin checks, and blocked service workers. Any blocked origin
requires investigation. No raw credentials, cookies, HTML or request bodies
belong in the output.

Each combination of 1440 × 900 or 390 × 844 and en-US or ru-RU runs in UTC,
light mode, reduced motion and scale 1. The report records Chromium version
and default font file hashes for review. Browser locale alone does not force
an account's language. There are 20 expected observations across four clients.

| State | Role | Probe |
| --- | --- | --- |
| sign-in/form | Anonymous | Tab from login to password, reload, anonymous API status |
| repository/text | Reporter | Jump by keyboard in README.md and README.ru.md, reload and compare contents with REST |
| wiki/page | Guest | Private project wiki and table of contents when available |
| wiki/page | Owner | Additional control for #804, never substitutes for the guest |

Inspect both snapshots, the issue list, status, failures and console counts.
Keyboard navigation to an anchor requires a matching fragment, a full heading
inside the viewport and an unobstructed center hit. A single visible pixel
fails. The trial click checks pointer actionability before Enter. The driver
checks the target again after reload. Screenshots are private, unmasked,
lossless WebP files with pixel digests. DOM evidence is limited to script
names, page ID, dimensions, anchor geometry and booleans. Review every missing
baseline and any drift manually before proposing masks.

## Remaining work

These three state adapters run only the GitCrab side of phase A. The other 142
states need adapters. Reference execution, paired image review, full keyboard
traversal, loading and mutation journeys, localization assertions, reviewed
runtime and asset pins, restoration after swaps and conversions, and verified
[F02 records](ledger.md) remain pending. A missing script on these three
routes is flagged even if fallback HTML happens to contain the expected text.
The diagnostics alone cannot authenticate packaged versus external assets.
