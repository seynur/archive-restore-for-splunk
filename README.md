# Archive Restore for Splunk

A Splunk app that restores **frozen (archived) buckets** from a mounted archive into an
index's `thaweddb`, for the indexes and dates you choose. You can drive it from dashboards
and search commands, or from a command line on the instance. Both use the same code, the same
lock and the same audit log.

It reads the layout that `coldToFrozenDir` and Seynur's `org_frozen_app` write:

```text
<archive_root>/<index>/<bucket>/rawdata/journal.<ext>
    (+ rawdata/l1Hashes_<id>_<guid>.dat and l2Hash_<id>_<guid>.dat when data integrity is on)
```

The design is documented in [SPEC-001](docs/specs/SPEC-001-archive-restore.md),
[ADR 0001](docs/adr/0001-sync-custom-commands.md) (synchronous search commands) and
[ADR 0002](docs/adr/0002-cli-inside-the-app.md) (CLI).

## Scope

- **Splunk Enterprise, one instance.** This can be a standalone server or an all-in-one
  restore box that can read the archive path. Each index you restore must exist on that
  instance under the same name.
- **Not supported:** Splunk Cloud (the app starts processes and writes to index storage),
  indexer clusters, and S3/GCS archives. A restore is refused on an indexer cluster peer
  (thawed buckets are never replicated), a search head (search head cluster members too) or a
  cluster manager.

## Install

1. Install `archive_restore-<version>.tgz` from Splunkbase or from `make package`, then restart
   Splunk.
2. Create `$SPLUNK_HOME/etc/apps/archive_restore/local/archive_restore.conf`:

   ```ini
   [settings]
   archive_root = /mnt/frozen_archive
   ```

   Every setting and its default is in `README/archive_restore.conf.spec`. That covers the
   caps, timeouts, `space_factor` and `check_integrity`.

   A later edit of `local/archive_restore.conf` takes effect for the dashboards and search
   commands only after splunkd reloads that file, or after a restart. Until then they keep the
   old values. To reload without a restart (verified on 9.4.8), as an admin:

   ```bash
   curl -k -u admin -X POST \
     https://localhost:8089/servicesNS/nobody/archive_restore/configs/conf-archive_restore/_reload
   ```

   `-u admin` with no password makes curl ask for it, so it stays out of the shell history.
   The CLI reads the file with `splunk btool` and sees the change at once.
3. Give the `archive_restore_admin` role to the restore operators. `admin` already has the
   `archive_restore` capability. The role inherits index access from `user` and adds
   `_internal` for the History view. If `user` cannot search the restored indexes, add them in
   `local/authorize.conf`.
4. Make sure the `splunk` OS user can read `archive_root` and write each index's `thaweddb`.

## Use: dashboards

| View | What it does |
|---|---|
| **Restore** | Pick indexes, a time range and an *Action*, then **Submit**. *Preview* (the default) changes nothing: it lists the archived buckets in range (size, already thawed, conflicts, buckets without an `l2Hash` file as `no_l2hash`, and `invalid` archive entries with the reason) and, under *Preview results*, what a restore would do to each bucket (`would_restore`, `skipped`, `failed` with the reason). *Restore* runs the real restore; its table is titled *Restore results* and stays on screen. After every run the action goes back to *Preview*, so another **Submit** or a page reload never restores twice. Submitting *Restore* again with the same indexes and time range does nothing; change the selection, or reload the page. The archive overview shows bucket counts and time spans; choose *Show* under *Sizes* to also sum bytes, which reads every archived bucket. |
| **Restored data** | Shows every thawed bucket of an index (`dbinspect`, all time), read again after each delete. To remove data, enter a bucket name, or `*` for every thawed bucket overlapping the time range (the time range is used only for `*`; this includes buckets thawed by hand; `*` is refused for all time), keep *Action: Preview* and **Submit** to see what would be deleted. Then choose *Delete* and **Submit**. The results table is titled with the mode that ran and stays on screen; the action then goes back to *Preview*. |
| **History** | Lists every restore and delete, from the UI or the CLI, by user. *Failures and rejections* shows `failed` and `rejected` entries. *Warnings* shows `restored_unverified` (restored without an integrity check) and `invalid` (an archive entry that cannot be restored) entries. Each table shows time, user, index, bucket, status and reason. |

The same commands work in the app's Search view:

```spl
| archivelist                                         ``` summary of each archived index ```
| archivelist sizes=t                                 ``` the same, with bytes (reads every bucket) ```
| archivelist names_only=t                            ``` archived index names only (fast) ```
| archivelist index=wineventlog                       ``` buckets in the search time range ```
| archiverestore index=wineventlog dry_run=t          ``` what would be restored ```
| archiverestore index=wineventlog,firewall
| archivedelete index=wineventlog bucket=db_1700000000_1690000000_12            ``` preview ```
| archivedelete index=wineventlog bucket=db_1700000000_1690000000_12 confirm=t  ``` delete ```
```

## Use: command line

Run the CLI on the instance **as the Splunk OS user**. Splunk access control does not apply
here, so whoever can use that account can restore. Without `--yes`, `restore` and `delete`
only show what they would do.

```bash
cli() { "$SPLUNK_HOME/bin/splunk" cmd python3 \
          "$SPLUNK_HOME/etc/apps/archive_restore/bin/archive_restore_cli.py" "$@"; }

cli list                                             # summary of each archived index
cli list --names-only                                # archived index names only (fast)
cli list --sizes                                     # summary with bytes (reads every bucket)
cli list --index wineventlog --earliest 2024-01-01 --latest 2024-02-01
cli restore --index wineventlog,firewall --earliest 2024-01-01 --latest 2024-02-01         # preview
cli restore --index wineventlog,firewall --earliest 2024-01-01 --latest 2024-02-01 --yes
cli delete --index wineventlog --bucket '*' --earliest 2024-01-01 --latest 2024-02-01 --yes
```

**Times** are epoch seconds or `YYYY-MM-DD`, optionally followed by `THH:MM[:SS]` or
` HH:MM[:SS]`. Add a UTC offset (`+03:00`, `-0530`, `Z`) to give an exact instant, for example
`--earliest 2024-01-01T00:00:00+03:00`. Without an offset the time is the server's local time.
To use another zone, set `TZ` for the run:

```bash
TZ=Europe/Istanbul "$SPLUNK_HOME/bin/splunk" cmd python3 \
  "$SPLUNK_HOME/etc/apps/archive_restore/bin/archive_restore_cli.py" list --index wineventlog \
  --earliest 2024-01-01 --latest 2024-02-01
```

If you leave `--earliest` out it is 0, and if you leave `--latest` out it is now. A bucket is
selected when its time span overlaps the range. `delete --bucket '*'` needs `--earliest`: it is
refused for all time.

A restore prints a warning with the number of buckets restored without integrity
verification (no `l2Hash` file); their rows have status `restored_unverified`. `list --index`
and `restore` print a `warning:` line for each archive entry that cannot be restored (status
or state `invalid`), and `restore` prints a `note:` for an index with nothing in the range
(`no_buckets`). Neither changes the exit code.

`--json` prints one JSON object per line.

**Exit codes:**

| Code | Meaning |
|---|---|
| 0 | OK |
| 1 | Some buckets failed |
| 2 | Rejected: usage, config, preflight, or another run in progress |
| 3 | Dry run only |

The CLI reads settings and index paths with `splunk btool`. It refuses to run as any user
other than the owner of the index's `thaweddb`, so it cannot leave root-owned buckets behind.

## How a restore works

A restore works through each bucket in turn:

1. Copy the bucket to `thaweddb/.archive_restore_staging/`.
2. Run `splunk check-integrity` if the bucket has an `l2Hash_<id>_<guid>.dat` file and
   `check_integrity` is on. Buckets without one are restored without the check.
3. Run `splunk rebuild`.
4. Atomically rename the bucket into `thaweddb/<bucket>`.

A bucket that fails is cleaned up and does not affect the others. Directories in the archive
that look like buckets but cannot be restored are listed as `invalid` with the reason (`not a
bucket name`, `newest < oldest`, `no rawdata journal`) and never restored. Splunk does not load
a `newest < oldest` bucket. Other files, such as `notes.txt`, are ignored.

Restoring again skips buckets that are already thawed, matched by identity: a thawed `db_X`
also covers an archived `rb_X`. A thawed bucket counts only if it was rebuilt (it has a
`.tsidx` file). If something with the bucket's identity is there but is not a rebuilt bucket
directory, that bucket fails and the entry is left for you to move away. A restore also
removes what killed runs left in `thaweddb/.archive_restore_staging`.

A dashboard may dispatch the same search more than once for one Submit. Copies of one Submit
arrive within 5 seconds of each other: they wait for the first one and show its results
(`replayed` in the log), however long it ran. The same request submitted again later is a new
run: it runs for real, or is rejected as busy while the first still runs. A different request
that arrives while one runs is rejected as busy.

Splunk picks up a thawed bucket once it is renamed into place, and drops it once it is deleted.
**No restart is needed** (verified on Splunk 9.4 and 9.4.8).

**Safety limits:**
- A run stops before it starts if it exceeds the bucket cap or the byte cap.
- The free space required is size × `space_factor` (default 5), and what is left must stay
  above `server.conf [diskUsage] minFreeSpace`. Only partitions that really get data are
  checked, and not in a preview: a run that would only skip is never refused for space.
- A bucket fails (the others go on) if it would reuse a bucket ID already in the index's
  homePath, coldPath or thaweddb, or if two buckets to restore share an ID (then both fail).
  Preview and `archivelist` show it as `conflict` with the same reason. Splunk keys buckets
  by `id~guid`, and a name without a GUID (including `hot_v1_<id>`) has this instance's GUID,
  read from `server/info` or `etc/instance.cfg`. Another indexer's bucket with the same id is
  not a conflict. GUIDs compare in any case.
- Restored `rb_` buckets keep their name; Splunk 9.4.8 searches them like `db_` buckets.
- A run is rejected if a thaweddb and `archive_root` overlap.
- Only one restore or delete runs at a time. The UI and the CLI share the same file lock.
- `splunk` runs as argv only, with timeouts. Index names, bucket names and paths are
  validated, and symlinks are never followed.

Every action is written to `$SPLUNK_HOME/var/log/splunk/archive_restore.log` and lands in
`index=_internal`.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
make check        # ruff check + ruff format --check + pytest
make package      # dist/archive_restore-<version>.tgz (the archive_restore/ folder)
make appinspect   # package + splunk-appinspect --mode precert
make vendor       # re-vendor splunklib (pinned splunk-sdk)
```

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

## License

MIT. See [LICENSE](LICENSE).
