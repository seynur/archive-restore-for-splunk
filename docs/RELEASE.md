# Releasing to Splunkbase

How to cut a version of Archive Restore for Splunk and upload it to Splunkbase. Run every
command from the repo root.

## Before you start

- A dev environment: `python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt`,
  then `export PATH=$PWD/.venv/bin:$PATH` (for `ruff`, `pytest` and `splunk-appinspect`).
- Publisher rights for the app on Splunkbase (Seynur organisation).
- The changes to release are merged into `main`, and you are on an up-to-date `main`.

## What ships

Only the `archive_restore/` folder goes into the package. `README.md`, `CHANGELOG.md`,
`docs/`, `tests/`, `scripts/` and the `Makefile` stay in the repo. Check the content at any time
with `make package-list`.

The version lives in three places, and Splunkbase reads it from the package, not from the file
name: `default/app.conf` (`[launcher]` and `[id]`) and `app.manifest`. `make bump` sets all
three; `make check` fails if they ever differ.

## Steps

1. **Choose the version** (`X.Y.Z`): Z for fixes only, Y for new features or behaviour
   changes, X for breaking changes (settings removed or renamed, a different archive layout).

2. **Set it:**

   ```bash
   make bump V=X.Y.Z
   ```

3. **Close the changelog.** In `CHANGELOG.md`, rename `## Unreleased` to
   `## X.Y.Z (YYYY-MM-DD)` and add a new, empty `## Unreleased` above it. For the first
   release, merge the `Unreleased` and `0.1.0 (unreleased)` sections into one `0.1.0` section.

4. **Commit and tag:**

   ```bash
   git commit -am "Release X.Y.Z"
   git tag vX.Y.Z
   ```

5. **Build the package:**

   ```bash
   make release
   ```

   It refuses a tree with uncommitted changes, runs `make check` (ruff, tests, versions agree)
   and `make appinspect` (0 failures required), and prints the file to upload:
   `dist/archive_restore-X.Y.Z.tgz`. If anything fails, fix it, commit, and run it again.

6. **Upload to Splunkbase.** On splunkbase.splunk.com, open the app's management page and add
   a new version (the first time: submit a new app):
   - Upload `dist/archive_restore-X.Y.Z.tgz`.
   - Release notes: paste the `X.Y.Z` section of `CHANGELOG.md`.
   - Compatibility: Splunk Enterprise 9.x on Linux. Not Splunk Cloud.
   - When `README.md` changed, paste it into the app's details (it is written to be the
     listing). Its links are absolute, so they work there once `main` is pushed.

   Splunkbase runs its own AppInspect on the upload. Wait for it to pass before you publish
   the version.

7. **Push:**

   ```bash
   git push origin main vX.Y.Z
   ```

## If something goes wrong

| Problem | Fix |
|---|---|
| `release: commit or stash your changes first` | Commit, or stash what does not belong in the release. |
| `test_versions_agree` fails | Run `make bump V=X.Y.Z` again; a version was edited by hand. |
| `bump: version must look like 1.2.3` | Use three numbers, no `v` prefix and no suffix. |
| AppInspect reports a failure | Fix it and start again from step 4 (amend the commit and move the tag). |
| Splunkbase rejects the upload as an existing version | A version can be uploaded only once. Bump to a new one. |
