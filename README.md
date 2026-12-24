# Archive Restore for Splunk

Restore **frozen (archived) Splunk buckets** from a mounted archive back into an index's
`thaweddb`, for the indexes and dates you choose, and make the data searchable again **without
a Splunk restart**. Preview every restore and delete before it runs, remove thawed data when you
are done, and review who restored or deleted what.

You can work from dashboards, from search commands, or from a command line on the instance.
All three use the same code, the same lock and the same audit log.

## Features

- **Restore by index and time range.** Pick one or more indexes and a time range. Every
  archived bucket that overlaps the range is copied, integrity-checked, rebuilt and moved into
  `thaweddb` in one rename.
- **Preview first.** A preview lists what a restore or delete would do to each bucket and
  changes nothing. On the dashboards a real run must be chosen explicitly each time.
- **Safe to run again.** Buckets that are already thawed are skipped, so overlapping ranges
  restore only what is new.
- **Remove thawed data** one bucket at a time, or every thawed bucket in a time range.
- **Integrity check.** With Splunk's data integrity on, each bucket passes
  `splunk check-integrity` before it is rebuilt. Buckets without hash files are restored and
  clearly marked as unverified.
- **Guard rails.** Caps per run (bucket count and bytes), a free-space check that keeps
  `minFreeSpace`, one run at a time, bucket ID conflict detection, and a refusal to run
  anywhere but a standalone indexer.
- **Audit trail.** Every action, from the UI or the CLI, is logged with the user to
  `archive_restore.log` (`index=_internal`) and shown in the History dashboard.
- **No restart and no index refresh.** Splunk picks up a thawed bucket once it is in place,
  and drops it once it is deleted.

## Requirements and compatibility

| | |
|---|---|
| Splunk platform | Splunk Enterprise 9.x. Verified on 9.4 and 9.4.8. |
| Deployment | One instance that has the indexes: a standalone server, or an all-in-one restore box that can read the archive path. |
| Operating system | Linux. The app uses POSIX file locks; Windows is not supported. |
| Python | The Python 3 bundled with Splunk. No other dependency; the Splunk SDK for Python is included. |
| Archive | A file system path mounted on the instance and readable by the `splunk` OS user (local disk, NFS, SMB and similar). |

**Not supported:** Splunk Cloud (the app starts processes and writes to index storage),
indexer clusters, and object-store archives (S3, GCS, Azure Blob). A restore is refused on an
indexer cluster peer (thawed buckets are never replicated), a search head (search head cluster
members too) or a cluster manager.

### Archive layout

The app reads the layout that `coldToFrozenDir` writes, one directory per index:

```text
<archive_root>/<index>/<bucket>/rawdata/journal.<ext>
    (+ rawdata/l1Hashes_<id>_<guid>.dat and l2Hash_<id>_<guid>.dat when data integrity is on)
```

`<bucket>` is Splunk's own name, `db_<newest>_<oldest>_<id>[_<guid>]` or `rb_...`. Each index
you restore must exist on the instance under the same name.

## Install

1. Install the app from Splunkbase (*Apps > Find More Apps*), or upload
   `archive_restore-<version>.tgz` under *Apps > Manage Apps > Install app from file*.
   Restart Splunk when asked.
2. Set the archive path. Create `$SPLUNK_HOME/etc/apps/archive_restore/local/archive_restore.conf`:

   ```ini
   [settings]
   archive_root = /mnt/frozen_archive
   ```

3. Give the `archive_restore_admin` role to the people who restore (see
   [Permissions](#permissions)).
4. Make sure the `splunk` OS user can read `archive_root` and write each index's `thaweddb`.

Open the app (*Archive Restore*) and start on the **Restore** dashboard.

## Configure

All settings are in the `[settings]` stanza of `local/archive_restore.conf`. The full reference
ships with the app in `README/archive_restore.conf.spec`.

| Setting | Default | Meaning |
|---|---|---|
| `archive_root` | (required) | Absolute path of the archive root. |
| `max_buckets_per_run` | `200` | Most buckets one restore may restore. A larger selection is refused; narrow the time range. |
| `max_bytes_per_run` | `536870912000` (500 GB) | Most archived bytes one restore may restore. |
| `space_factor` | `5` | Free space needed on the `thaweddb` partition, as a multiple of the archived size (rebuilt buckets also hold index files). `server.conf [diskUsage] minFreeSpace` must still be left free on top. |
| `rebuild_timeout` | `3600` | Seconds allowed for one `splunk rebuild`. |
| `integrity_timeout` | `3600` | Seconds allowed for one `splunk check-integrity`. |
| `check_integrity` | `true` | Check buckets that have Splunk's hash files before rebuilding them. |

The command line reads the file at once. The dashboards and search commands see a change only
after splunkd reloads the file, or after a restart. To reload without a restart, as an admin:

```bash
curl -k -u admin -X POST \
  https://localhost:8089/servicesNS/nobody/archive_restore/configs/conf-archive_restore/_reload
```

`-u admin` without a password makes curl ask for it, so it stays out of the shell history.

## Permissions

| Role or capability | What it gives |
|---|---|
| `archive_restore` capability | Run restores and deletes. Checked by the search commands every time they run. |
| `archive_restore_admin` role | The capability, the app and its views. Inherits `user` and adds `_internal` for the History dashboard. |
| `admin` role | Already has the capability. |

Only `admin` and `archive_restore_admin` can see the app and its commands. If the `user` role
cannot search the indexes you restore, add them to `archive_restore_admin` in
`local/authorize.conf`. The command line is not covered by Splunk roles (see
[the command line](#use-the-command-line)).

## Use: dashboards

| Dashboard | What it does |
|---|---|
| **Restore** | Pick indexes, a time range and an *Action*, then **Submit**. *Preview* (the default) changes nothing: it lists the archived buckets in range (size, already thawed, conflicts, buckets without hash files, and archive entries that cannot be restored, with the reason) and what a restore would do to each one. *Restore* runs the real restore. Its results stay on screen, and the action goes back to *Preview* after every run, so another **Submit** or a page reload never restores twice. The archive overview shows bucket counts and time spans; *Sizes: Show* also sums bytes, which reads every archived bucket. |
| **Restored data** | Lists every thawed bucket of an index. To remove data, enter a bucket name, or `*` for every thawed bucket overlapping the time range (this includes buckets thawed by hand; `*` is refused for all time). Keep *Preview* and **Submit** to see what would be deleted, then choose *Delete* and **Submit**. |
| **History** | Every restore and delete, from the UI or the CLI, with the user. *Failures and rejections* and *Warnings* (buckets restored without an integrity check, archive entries that cannot be restored) show time, user, index, bucket, status and reason. |

## Use: search commands

The same work can be done from the app's Search view. The search time range selects the
buckets.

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

`archiverestore` and `archivedelete` need the `archive_restore` capability. `archivedelete`
only previews unless `confirm=t`.

## Use: the command line

For scripted or very large restores, run the CLI on the instance **as the `splunk` OS user**.
Splunk roles do not apply here: whoever can use that account can restore. Without `--yes`,
`restore` and `delete` only show what they would do.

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
` HH:MM[:SS]`. Add a UTC offset (`+03:00`, `-0530`, `Z`) for an exact instant, for example
`--earliest 2024-01-01T00:00:00+03:00`. Without one, the time is the server's local time; set
`TZ` for the run to use another zone. `--earliest` defaults to 0 and `--latest` to now. A
bucket is selected when its time span overlaps the range. `delete --bucket '*'` needs
`--earliest`.

`--json` prints one JSON object per line. Warnings (`warning:`, `note:`) go to stderr.

| Exit code | Meaning |
|---|---|
| 0 | OK, including a range with nothing to restore |
| 1 | Some buckets failed |
| 2 | Rejected before any change: usage, configuration, preflight, or another run in progress |
| 3 | Dry run only |

The CLI reads settings and index paths with `splunk btool`, and refuses to run as any user
other than the owner of the index's `thaweddb`, so it never leaves root-owned buckets behind.

## How a restore works

Before anything changes, a restore takes the run lock and checks the instance role, the caps
and the free space. Then it works through each bucket in turn:

1. Copy the bucket to `thaweddb/.archive_restore_staging/`.
2. Run `splunk check-integrity` when the bucket has Splunk's hash file and `check_integrity`
   is on.
3. Run `splunk rebuild`.
4. Rename the bucket into `thaweddb/<bucket>` in one step.

A bucket that fails is cleaned up and does not stop the others. Each bucket gets one result:

| Status | Meaning |
|---|---|
| `restored` | Copied, checked, rebuilt and in place. |
| `restored_unverified` | Restored, but it has no hash file, so it was not integrity-checked. |
| `skipped` | Already thawed (matched by bucket identity, so `db_` and `rb_` copies count as one). |
| `failed` | This bucket failed; `reason` gives Splunk's own words. The others go on. |
| `invalid` | An archive entry that looks like a bucket but cannot be restored (bad name, newest < oldest, no journal). Never restored. |
| `no_buckets` | Nothing archived for that index in the time range. |
| `would_restore`, `would_delete` | Preview only. |

A bucket fails on its own, without stopping the run, when:

- something with its identity is in `thaweddb` but is not a rebuilt bucket (shown as
  `conflict` in the preview; move that entry away);
- its bucket ID is already used in the index's hot, warm, cold or thawed buckets, or another
  bucket in the selection has the same ID. Splunk needs bucket IDs to be unique in an index
  and would disable one of the two at its next restart.

Thawed buckets stay until you delete them; Splunk does not freeze them again.

## Safety

- **The archive is never modified.** Data is written only inside an index's `thaweddb`. A run
  is refused if a `thaweddb` and `archive_root` overlap.
- **Fail closed.** A run is refused before any change when the instance is not a standalone
  indexer, the user lacks the capability, the configuration is invalid, an index does not
  exist, a cap is exceeded, or the free space would drop below `minFreeSpace`.
- **One run at a time.** The UI and the CLI share one lock. A dashboard search dispatched more
  than once for one **Submit** runs once; every copy shows the same result.
- **Processes are started safely.** `splunk` runs without a shell and with a timeout. Index
  names, bucket names and paths are validated, and symlinks are never followed.
- **No restart and no index refresh.** The app never restarts Splunk or calls refresh
  endpoints.

## Troubleshooting

Look in `index=_internal source=*archive_restore.log` or the **History** dashboard first: every
refusal and failure is logged with its reason.

| Message or symptom | What to do |
|---|---|
| `the 'archive_restore' capability is required` | Give the user the `archive_restore_admin` role. |
| `this instance is a search head / cluster peer / cluster manager ...` | Run the app on the standalone indexer that holds the indexes. Indexer clusters are not supported. |
| `another archive restore or delete is in progress` | Wait for the other run to finish (History shows it). The lock is released automatically, even when a run is killed. |
| `N buckets to restore, max_buckets_per_run is ...` (or bytes) | Narrow the time range, or raise the cap in `local/archive_restore.conf`. |
| `need ~N bytes free ... plus minFreeSpace ...` | Free space on the `thaweddb` partition, or restore a shorter range. |
| `index X does not exist on this instance` | Create the index (same name as the archive directory) before restoring. |
| A bucket shows `conflict`, or fails with `bucket ID ... is already used by ...` | The reason names the entry it clashes with. Move that entry away, or leave the bucket out. |
| `restored_unverified` | The bucket was archived without Splunk's data integrity hashes. Its data is restored but could not be verified. |
| Settings changes do not show on the dashboards | Reload the configuration (see [Configure](#configure)) or restart Splunk. |
| Restored events do not show up in search | Check that your role can search the index and that the search time range covers the bucket. |
| CLI: `run as the user that owns ...` | Run the CLI as the `splunk` OS user that owns `thaweddb`. |

## Uninstall

Delete the thawed data you no longer need first (Restored data dashboard or `cli delete`), then
remove the app under *Apps > Manage Apps*, or delete `$SPLUNK_HOME/etc/apps/archive_restore`
and restart Splunk. Buckets left in `thaweddb` stay searchable until you remove them.

## Support

Archive Restore for Splunk is developed by Seynur. Report issues and ask questions at
<https://github.com/seynur/archive-restore-for-splunk/issues>. Please include your Splunk
version and the matching lines from `archive_restore.log`.

## Release notes

See [CHANGELOG.md](https://github.com/seynur/archive-restore-for-splunk/blob/main/CHANGELOG.md).
For development, tests and the design documents, see
[docs/DEVELOPMENT.md](https://github.com/seynur/archive-restore-for-splunk/blob/main/docs/DEVELOPMENT.md).

## License

MIT. See [LICENSE](https://github.com/seynur/archive-restore-for-splunk/blob/main/LICENSE).
