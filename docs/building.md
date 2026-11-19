# Building

## Quick build

```bash
npm install
npm run build
```

This produces `dist/index.js`. The Decky plugin loader expects it next to `main.py`. If you're zipping the plugin for upload, copy it to the root:

```bash
cp dist/index.js .
```

On the Deck itself the build is not required — the loader will build automatically on first load if `dist/` is missing and `npm` is available.

## One-shot build & package

For a distributable zip (ready to upload to Decky Loader), run:

```bash
python build.py
```

This:
1. Builds the frontend (`npm run build` → `dist/index.js`)
2. Runs the Python test suite
3. Packages everything into `dist/deckcast-<version>.zip`

The zip is laid out as `deckcast/` at the root, containing `main.py`, `plugin.json`, `requirements.txt`, `dist/index.js`, and `backend/*.py` — exactly what Decky expects.

Skip the test step with `--skip-tests`, or override the version with `--version X.Y.Z`.

## Continuous integration / release

A GitHub Action (`.github/workflows/build-release.yml`) builds and tests on every relevant push and pull request, and **releases only after the tests pass**. The version is read from `package.json` (single source of truth). Three lanes:

| Trigger | Result |
|---|---|
| **PR to `main`** | build + test + package → zip uploaded as a **workflow artifact** (no tag, no release). |
| **Push to `feat/*` or `fix/*`** | → **pre-release** `v<base>-pre.<N>` (orange badge on GitHub). `<N>` auto-increments per base version — no manual bump. |
| **Push to `main`** | → **stable release** `v<base>` (the `package.json` version, which you bump in a commit). |

**How versions increment (Model A):**

- **Stable (main):** you choose the number. Bump `package.json` in the PR/commit (e.g. `0.1.0 → 0.2.0` for a new feature, `0.1.0 → 0.1.1` for a fix) and merge. The CI ships exactly that number as `v0.2.0`. This is the *only* manual versioning step.
- **Pre-release (feature branch):** fully automatic. CI takes the *current* `package.json` base and appends `-pre.1`, `-pre.2`, … so an unstable build sorts *below* the stable it will become (`0.2.0-pre.3 < 0.2.0`). You never hand-edit a prerelease number.
- **Rolled-up notes:** each release's notes list the commit messages since the previous release (`git log <last>..HEAD`, merges excluded).

No extra secrets are needed — `GITHUB_TOKEN` is provided automatically for the current repository.
