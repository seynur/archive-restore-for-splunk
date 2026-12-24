# Changelog

## Unreleased

Changes from the restore-flow review and end-to-end tests on Splunk 9.4.8.

### Behaviour changes you will notice

- **Restores are refused off a standalone indexer**: on an indexer cluster peer, a search head
  (search head cluster members included) or a cluster manager, with the reason and "indexer
  clusters are not supported". Both front ends read `server.conf [clustering] mode` and
  `[shclustering] disabled` with btool; the search command also checks `server/info`
  `server_roles` (`indexer` required; no peer role; no `search_head`, `shc_member` or
  `shc_captain`, even next to `indexer`). Any source that does not say standalone, an unknown
  or missing mode, a missing or non-boolean `[shclustering] disabled`, or a failing btool
  rejects the run.
- **Deleting thawed buckets needs a preview and an explicit Delete.** `archivedelete` only
  previews (`would_delete`) unless `confirm=t`, like the CLI without `--yes`. On the Restored
  data dashboard, the Delete action must be chosen. `bucket=*` with all time is refused by both
  the search command and the CLI, preview included.
- **Unsigned buckets are restored as `restored_unverified`.** With `check_integrity` on, a
  bucket without an `l2Hash` file is still restored, with reason
  `no l2Hash file; integrity not verified` and a WARNING log line. The CLI prints how many.
- **The integrity check now really runs.** Buckets were looked up for `rawdata/l2hash`, a name
  Splunk never writes, so `check-integrity` never ran for any bucket. The app now looks for
  Splunk's `l2Hash_<id>_<guid>.dat` (a regular file, not a symlink). A bucket whose hashes do
  not match now fails instead of being restored.
- **Invalid bucket names are no longer restored.** `db_<newest>_<oldest>_...` with newest <
  oldest was restored (as `restored_unverified`) although Splunk never loads it. It is now
  `invalid` and reported, never restored.
- **`archivedelete` reads `archive_restore.conf`.** It needs a valid `archive_root` and refuses
  a thaweddb that overlaps it, like the restore.

### Added

- **One run per request.** A dashboard Submit could dispatch a confirmed `archivedelete` three
  times and `archiverestore` twice (9.4.8 `_audit`). Copies of one request (same user, action,
  indexes, time range, bucket and mode) that arrive within 5 seconds of each other now wait
  for the first, however long it runs, and return its rows, stored under
  `$SPLUNK_HOME/var/run/splunk/archive_restore/` (`replayed` in the log). The same request
  submitted again later runs for real (busy while the first still runs); different requests
  are rejected as busy. The CLI never replays.
- **Invalid archive entries are reported.** Bucket-like directories that cannot be restored
  (`not a bucket name`, `newest < oldest`, `no rawdata journal`, symlink) come as `invalid`
  rows with the reason from `archivelist index=...` and restore (dry run too), are counted
  under *invalid* in the Restore dashboard's Selection, and are printed as `warning:` lines by
  the CLI. Other files are ignored. Such a bucket already in thaweddb can still be deleted by
  name.
- **An empty time range is reported**: one `no_buckets` row per index with no archived bucket
  in range, logged at INFO. The CLI prints a `note:` and exits 0 (3 in a dry run).
- **Bucket ID conflicts fail the bucket, not the run**, by Splunk's `id~guid` key: a bucket
  whose ID is already used under another name in the index's homePath, coldPath
  (`hot_v1_<id>` included) or thaweddb is `failed` with a reason naming that path; two
  archived buckets of the selection with one ID both fail. The other buckets are restored.
  `archivelist index=...`, the CLI `list` and the Restore dashboard (Selection's *conflict*
  count, archived table) show them as `conflict` with the same reason. A guid-less name
  carries this instance's GUID (`server/info` guid, or `etc/instance.cfg`); a missing or
  invalid GUID rejects the run. On 9.4.8, two buckets with one key make splunkd disable one
  at restart.
- **Free space keeps `server.conf [diskUsage] minFreeSpace`** (MB or %), read with btool by
  both front ends (REST `configs/conf-server` needs the admin-only `list_settings`). A failing
  btool rejects the run. Only partitions that really get data are checked, and not in a dry
  run, so a full disk never refuses a run that would only skip or an empty range.
- **A thaweddb overlapping `archive_root` is refused** for restore and delete.
- A restore (not a dry run) removes leftovers of killed runs from
  `thaweddb/.archive_restore_staging` under the lock.
- `archivelist names_only=t` / `cli list --names-only` (index names without reading any bucket;
  used by the dashboards' index pickers) and `archivelist sizes=t` / `cli list --sizes`.
- CLI times take a UTC offset (`2024-01-01T00:00:00+03:00`, `2024-01-01 00:00+03:00`, `...Z`);
  without one they are the server's local time, which `TZ=` can set. `--help` lists the exit
  codes.
- **History dashboard: a Warnings panel** lists `restored_unverified` and `invalid` entries
  (time, user, index, bucket, status, reason), next to the unchanged *Failures and
  rejections*.
- README: how to reload `local/archive_restore.conf` without a restart
  (`POST .../configs/conf-archive_restore/_reload`, password prompted).
- **Ready for Splunkbase.** The README is rewritten as the user guide and Splunkbase listing
  (features, compatibility, settings, permissions, statuses, troubleshooting, uninstall,
  support); development notes and the manual end-to-end checklist moved to
  `docs/DEVELOPMENT.md`. The app ships an `app.manifest` (standalone deployment, MIT). `make
  package-list` shows what the package would contain, `make bump V=X.Y.Z` sets the version in
  `app.conf` and `app.manifest` at once, and `make release` builds the upload only from a
  committed tree after `make check` and `make appinspect`. Tests keep the version and app id
  the same in both files. The release steps are in `docs/RELEASE.md`.

### Changed

- **Dashboards: an Action radio instead of a checkbox.** Restore offers *Preview – show what
  would happen, change nothing* (default) and *Restore – copy and rebuild buckets into
  thaweddb*; Restored data offers *Preview – show what would be deleted, change nothing* and
  *Delete – remove the listed thawed buckets*. A run router hands the changing search one
  consistent set of tokens. The results table is titled with the mode that ran and stays on
  screen. After any run the action returns to Preview, and a page load never restores or
  deletes. Simple XML only.
- **Restored data lists every thawed bucket** (all time) and reads the list again after each
  delete. The time range only narrows `bucket=*`.
- **Already-thawed buckets are matched by identity, not name.** A thawed `db_X` also covers an
  archived `rb_X` and the other way round. A bucket counts as thawed only when it holds a
  non-empty `.tsidx`; a same-identity file, symlink or unrebuilt directory makes that bucket
  `failed` and shows as `conflict` in `archivelist`. Caps and space count only buckets that
  will really be restored. Bucket GUIDs compare in any case: a lower-case thawed copy of an
  upper-case archived bucket is `skipped`. Restored `rb_` buckets keep their name (searchable on
  9.4.8 like `db_`).
- **Failure reasons show what Splunk said**: check-integrity's `Reason=` line, or for a rebuild
  the text after fsck's `failReason=`, else the `succeeded=/failed=` summary, else the last
  ERROR/FATAL lines; a timeout says so.
- **The archive overview opens fast**: `archivelist` and `cli list` summarise from directory
  names only; `sizes=t` / `--sizes` (*Sizes: Show* on the dashboard) sum the bytes.
- **Faster listing**: buckets outside the time range are not read, and only kept buckets are
  sized.
- The whole preflight runs under the run lock, so two runs cannot count the same free space.

### Fixed

- The integrity check never ran (see above).
- Ctrl+C no longer orphans `splunk rebuild`: any interruption kills and reaps the whole process
  group before cleanup and the lock release.
- The Restore dashboard hid its results table at the end of every run.
- The dashboard could show a duplicate copy's `not_found` or "in progress" instead of the real
  result (see One run per request).
- Failure reasons showed the last 500 characters of output, on 9.4.8 health_reporter lines.
- A restore over an empty range returned no row and logged nothing.
- The CLI now resolves `volume:` and `$_index_name` in indexes.conf paths.

### Removed

- The confirmation checkboxes on the Restore and Restored data dashboards (replaced by the
  Action radio).

### Known issues

- Low priority: `server_roles` values on a real cluster peer, search head and search head
  cluster member are not verified yet. These are refused by `[clustering] mode` and
  `[shclustering] disabled` whatever role names splunkd reports, so only the wording of a
  refusal's reason can differ.

## 0.1.0 (unreleased)

First release.

- Dashboards: **Restore** (preview, then confirm), **Restored data** (thawed buckets and
  delete) and **History**.
- Search commands: `archivelist`, `archiverestore` (with `dry_run`) and `archivedelete`.
- Command line: `bin/archive_restore_cli.py` with `list`, `restore` and `delete`. Restore and
  delete are dry runs unless you pass `--yes`.
- Each bucket goes through copy → integrity check (when `l2hash` exists) → `splunk rebuild` →
  atomic rename into `thaweddb`.
- Safety:
  - caps on bucket count and bytes per run
  - free-space check
  - a single run lock shared by the UI and the CLI
  - timeouts that kill the whole process group
- Path and name checks reject unsafe input, and symlinks are never followed.
- Capability `archive_restore` and role `archive_restore_admin`.
- Audit log `archive_restore.log`, indexed into `_internal`.
- Replaces the standalone `restore_archive_for_splunk` script that used to live in `seynur-tools`.
