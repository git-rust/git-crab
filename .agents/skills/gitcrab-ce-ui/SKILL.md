---
name: gitcrab-ce-ui
description: Use when a GitCrab change affects browser pages, templates, frontend dependencies or bundled GitLab CE assets.
---

# Check browser changes

Start with `./scripts/doctor ui`, [tools/frontend/README.md](../../../tools/frontend/README.md) and [Quality](../../../.github/workflows/quality.yml) on the current branch. Match the page and role to the handler and test in [the route inventory](../../../tests/fixtures/ce-19.6.2/ce-web-routes.tsv).

- For the pinned CE sources, run `npm --prefix tools/frontend run upstream` from the repository root. Check the GraphQL fixtures and license with `node tools/frontend/verify_sources.mjs tools/frontend/upstream`. Follow the [packaging guide](../../../docs/ce-assets.md) to update bundled assets.
- For a checkout containing `scripts/package-ce.py` and `web/ce.zip`, run `python3 scripts/package-ce.py` and `node --check tools/frontend/verify_sources.mjs`. Rebuild the server after changing embedded assets. If an archive file or upstream license is missing, stop and investigate the manifest.
- If neither build layout matches the checkout, consult the current workflow before changing generated files.

Exercise the affected page using [the browser guide](../../../tests/visual/README.md). Check navigation, submitted state, keyboard focus and the denied role with disposable data. Keep captures private. Describe which checks reached a browser, for example “The asset build matched. Browser verification is pending because Chromium is unavailable.”
