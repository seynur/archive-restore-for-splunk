# Development

Notes for working on this repo. The user-facing documentation, also used as the Splunkbase
listing, is the [README](../README.md).

## Build and check

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
make check        # ruff check + ruff format --check + pytest
make package      # dist/archive_restore-<version>.tgz (the archive_restore/ folder)
make appinspect   # package + splunk-appinspect --mode precert
make vendor       # re-vendor splunklib (pinned splunk-sdk)
make package-list # what the package would contain, without building it
make bump V=X.Y.Z # set the version in app.conf ([launcher], [id]) and app.manifest
make release      # release gate: clean git tree, check, appinspect, package
```

To cut a version and upload it to Splunkbase, follow [RELEASE.md](RELEASE.md).

## Code layout

The repo has two parts. Only the `archive_restore/` folder ships, so the tests and docs stay
out of the package.

`archive_restore/bin/archive_restore/` holds the logic:

| Module | Role |
|---|---|
| `buckets`, `config`, `ops`, `log` | No Splunk SDK or REST. Tested with temporary archive trees and a stub `splunk` binary. |
| `actions` | The list, restore and delete flows. Both front ends call these. |
| `splunk_ctx` | Talks to splunkd over REST, for the search commands. |
| `local_ctx` | Reads settings and index paths with `splunk btool`, for the CLI. |

The `bin/archive*.py` commands and `bin/archive_restore_cli.py` are thin wrappers.

The design is in [SPEC-001](specs/SPEC-001-archive-restore.md),
[ADR 0001](adr/0001-sync-custom-commands.md) (synchronous search commands) and
[ADR 0002](adr/0002-cli-inside-the-app.md) (CLI).

## Manual end-to-end checklist (Splunk 9.x container)

1. Create the index `restore_test` and ingest events with a known `_time`. Set
   `coldToFrozenDir = <archive_root>/restore_test`, then roll and freeze its buckets.
2. Log in as a user without the role. The app and its commands are not visible.
3. Log in as `archive_restore_admin` and **Submit** a preview only. `archive_restore.log` must
   show no restore. Then choose *Restore* and **Submit**. `index=restore_test` should return
   the events in that range.
4. Restore the same range again with a second **Submit**. Every row should be `skipped`, and
   the log should show a run, not `replayed`.
5. Start two restores at the same time, one from the UI and one from the CLI. The second should
   be rejected with "in progress".
6. Corrupt a journal. That bucket should be `failed`, the others restored, and no staging
   directory left behind.
7. On Restored data, enter `*`, keep *Preview* and **Submit**: every thawed bucket in range
   is `would_delete`. Choose *Delete* and **Submit**. The data should disappear from search.
   History should show each action with its user (`cli:<os user>` for the CLI).
8. Put `db_<oldest>_<newest>_9` (newest < oldest), `db_bad_name` and a bucket directory without
   `rawdata/journal*` into the archive, plus a `notes.txt`. Restore *Preview* should list the
   first three as `invalid` with the reason. Selection should count them under `invalid`, not
   `buckets`. `notes.txt` should not be counted. The CLI should print a `warning:` line for
   each.

Simple XML run-time behaviour (not covered by the unit tests, which check structure only):

9. After **Submit**, `_audit` shows each `archiverestore` / `archivedelete` search. Repeated
   copies may still appear. Whatever copy the screen shows must be the real result: never
   `not_found` after a delete, never "in progress" after a restore. `archive_restore.log`
   should show one run plus `replayed` lines.
10. *Restore* then **Submit**: the radio returns to *Preview* when the run ends, and the
    *Restore results* table stays on screen. Reloading the page, or opening a URL with
    `form.action=restore`, restores nothing. Repeat on Restored data with *Delete*
    (*Delete results*, `form.action=delete`).
11. After a restore, change the index, keep *Preview* and **Submit**. Only a preview runs (check
    the log). The router sets `run_go` last, so no run starts with the old mode.
12. Restored data, default *last 7 days*: a bucket thawed months ago is listed. After a delete
    the list is read again and the bucket is gone. This depends on how soon `dbinspect` stops
    reporting a removed thawed bucket.
13. Time range *All time*: the run router turns it into 0 to now. A restore runs over every
    bucket, and `bucket=*` is refused.
