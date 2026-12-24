# SPEC-001 — Archive restore app

Status: Accepted · 2026-11-24

## Problem

Restoring frozen Splunk buckets today means running `restore_archive_for_splunk` by hand on the
indexer. That script is broken for the restore path (wrong bucket-name parsing, undefined
variable with `--check_integrity`), runs `shell=True` with user input, has no timeouts, locks or
space checks, and restarts Splunk.

## Scope

A Splunk app for **one Splunk instance** (standalone indexer + search head) that has the frozen
archive **mounted locally**. Operators choose index(es) and a time range in a form, preview the
matching archived buckets, restore them into the **original index's thaweddb**, see what is
thawed, remove thawed buckets, and review the history.

Out of scope (v1): S3/GCS sources, indexer clusters / distributed restores, background queues,
restore into a different index, Dashboard Studio.

## Archive contract

`<archive_root>/<index>/<bucket>/rawdata/journal.*`, plus `rawdata/l1Hashes_<id>_<guid>.dat` and
`rawdata/l2Hash_<id>_<guid>.dat` when data integrity is on (a regular file starting `l2Hash` counts) — what
`org_frozen_app` and `coldToFrozenDir` write. Bucket names: `(db|rb)_<latest>_<earliest>_<id>[_<guid>]`.
Copies with the same `(earliest, latest, id, guid)` are one bucket; `db_` wins over `rb_`.
A restored bucket keeps its archived name, `rb_` included: on Splunk 9.4.8 an
`rb_<newest>_<oldest>_<id>_<other peer's guid>` rebuilt in thaweddb shows as `thawed` in
`dbinspect` and is searchable, before and after a restart, exactly like a `db_` one
(e2e verified), so it is not renamed to `db_`.
A bucket-like directory (`db_`/`rb_` name) that cannot be restored is **invalid** and is
reported, never restored: `not a bucket name` (the regex does not match), `newest < oldest`
(`<latest>` below `<earliest>`: Splunk 9.4.8 does not load such a bucket from thaweddb, it is
not in `dbinspect` and not searchable; both reported whatever the time range), `no rawdata
journal` (in range), `symlink, not followed`. Anything else under an index directory (files
such as `notes.txt`, other directories) is ignored and not counted. Symlinks are never
followed. A thawed `newest < oldest` bucket (put there by an earlier version) can still be
deleted by name.

## Commands

| Command | Behaviour |
|---|---|
| `\| archivelist [sizes=t]` | One row per archived index: `index buckets earliest latest bytes`, from directory names only (no bucket is opened; `bytes` is empty). `sizes=t` opens every bucket to fill in `bytes`. Ignores the time range. |
| `\| archivelist names_only=t` | One row per archived index directory: `index`. Reads no bucket (for index pickers). |
| `\| archivelist index=a,b` | One row per archived bucket overlapping the search time range: `index bucket earliest latest bytes has_l2hash state` where state ∈ `archived, thawed, conflict, index_missing, invalid` (see Restore contract 4), plus `reason` (set for `invalid`, see Archive contract, and for `conflict`: the same reason the restore's `failed` row would give). `conflict` is a bucket the restore would fail: something with its identity in thaweddb that is not a good thawed copy (Restore contract 4), or a bucket ID clash (Bucket IDs), judged among the buckets of this selection. Invalid entries come first. Buckets outside the range are never read. |
| `\| archiverestore index=a,b [dry_run=t]` | For each selected bucket: `restored`, `restored_unverified` (restored while `check_integrity` is on but the bucket has no `l2Hash` file; reason `no l2Hash file; integrity not verified`, logged at WARNING), `skipped` (already thawed), `would_restore` (dry run; carries that reason too) or `failed` + `reason`. A failed integrity check or rebuild gives Splunk's own words: the `Reason=` lines (check-integrity, whole line) or the text after `failReason=` (fsck, behind `splunk rebuild`), else the `checked=, succeeded=, failed=` summary, else the last ERROR/FATAL lines (health_reporter lines left out), else the output tail; capped at 500 characters, and a timeout says so. Invalid archive entries come first, one row `invalid` + `reason` each (logged at WARNING, dry run too). An index with no archived bucket in the time range gives one row `no_buckets` (empty `bucket`, reason `no archived buckets for index X in this time range`), logged at INFO, in a dry run too. Every row has the same fields: `action index bucket status bytes earliest latest duration_ms reason`. |
| `\| archivedelete index=a bucket=<name>\|* [confirm=t]` | Without `confirm=t`: a preview, `would_delete`, `not_found` or `failed` per bucket, and nothing changes. With it: `deleted`, `not_found` or `failed`. `*` = every thawed bucket overlapping the time range, including ones thawed by hand; it is refused for all time (earliest ≤ 0), preview included. Only touches thaweddb. |

Time range = the search's time range. A bucket is selected when `latest >= earliest_tr` and
`earliest <= latest_tr`.

### Status values

Every `status` the app writes, in result rows and in `archive_restore.log`:

| Status | Where | Meaning |
|---|---|---|
| `restored` | restore row, log INFO | Copied, checked when it has an `l2Hash` file, rebuilt, renamed into thaweddb. |
| `restored_unverified` | restore row, log WARNING | Restored with `check_integrity` on but no `l2Hash` file; reason `no l2Hash file; integrity not verified`. |
| `would_restore` | restore row (dry run) | Would be restored; carries the unverified reason too. |
| `skipped` | restore row, log INFO | Already thawed (by identity, contract 4). |
| `failed` | restore or delete row, log ERROR | This bucket failed (thaweddb conflict, bucket ID conflict, integrity, rebuild, timeout, I/O, invalid name on delete); `reason` says why. Other buckets go on. A conflict fails in a dry run too. |
| `invalid` | restore row, log WARNING | A bucket-like archive entry that cannot be restored (Archive contract); never restored. |
| `no_buckets` | restore row, log INFO | No archived bucket of that index in the time range. |
| `would_delete` | delete row (preview) | Would be deleted. Not logged. |
| `deleted` | delete row, log INFO | Removed from thaweddb. |
| `not_found` | delete row, log INFO when confirmed | No such thawed bucket. |
| `rejected` | log ERROR only | The whole run was refused before any change (contract 1, busy, config, capability). |
| `replayed` | log INFO only | A copy of one dispatch got the first copy's rows (One run per request). |
| `staging_cleared` | log INFO only | A killed run's leftover removed from `.archive_restore_staging`. |

`archivelist index=...` rows carry a `state`, not a status: `archived`, `thawed`, `conflict`,
`index_missing`, `invalid`.

## Command line (ADR 0002)

`bin/archive_restore_cli.py list|restore|delete`, run as the Splunk OS user via `splunk cmd`,
gives the same rows and contracts as the commands above (shared `actions` module, lock and log).
`--earliest/--latest` replace the search time range; they take an optional UTC offset and are
otherwise in the server's local time (`TZ`). `restore` and `delete` are dry runs unless
`--yes`. Exit codes: 0 ok, 1 some failed, 2 rejected, 3 dry run. Invalid archive entries (`invalid` rows, a `warning:` line each on stderr, also for `list`) do not change the exit code: they describe the archive, not a failed run, and would otherwise fail every later run over that range. Nothing to restore in the range (`no_buckets`, with a `note:` on stderr) is 0, or 3 in a dry run: no bucket failed and no precondition refused the run, so it is a completed run with nothing to do, like one where every bucket is `skipped`; a nightly script must not fail on an empty range. Settings and `thawedPath` come
from `splunk btool`; it refuses to run as a user other than the thaweddb owner.

## Restore contract

1. **Fail closed before any change** when any of these hold: the instance is not a standalone indexer — `server.conf [clustering] mode`, read with `splunk btool` by both front ends, is `searchhead`, `manager`/`master`, `peer`/`slave`, unknown or missing (no stanza, key or value: Splunk's default always sets `mode = disabled`, so absence means a broken config), `server.conf [shclustering] disabled` is false (a search head cluster member; its `mode` defaults to `member` even with SHC off, so only `disabled` tells) or is not a boolean or missing (Splunk's default sets `disabled = true`), or btool fails; the search command also reads `server/info` `server_roles` and refuses when it lacks `indexer`, has `cluster_slave`/`cluster_peer`, or has `search_head`/`shc_member`/`shc_captain` (even next to `indexer`), so a run goes ahead only when every source says standalone — refused unconditionally, with the reason and "indexer clusters are not supported" (Scope); the user lacks the `archive_restore` capability, `archive_restore.conf` is invalid, an index name is invalid or missing on the instance, the thaweddb is missing, a thaweddb and `archive_root` overlap, the bucket or byte cap is exceeded, on a partition that gets data free space − size × `space_factor` < `server.conf [diskUsage] minFreeSpace` (MB or % of the partition; read with `splunk btool` by both front ends, because REST `configs/conf-server` needs `list_settings`, an admin-only capability; not checked in a dry run, which writes nothing, nor for a partition where nothing is written, so a full disk never refuses a run that would only skip), or another restore/delete holds the lock. The lock is taken first; every check after it runs under the lock. Only buckets that will really be restored count towards caps and space: skipped ones and ones that fail on a conflict do not. A bucket ID conflict (see Bucket IDs) does not refuse the run: that bucket `failed`s with the reason, in a dry run too, and the others go on.
2. Per bucket (failures isolated): copy into `thaweddb/.archive_restore_staging/<bucket>` →
   `splunk check-integrity` when an `l2Hash` file exists and `check_integrity` is on (buckets
   without one are restored, as `restored_unverified`) → `splunk rebuild <path> <index>` →
   atomic rename into `thaweddb/<bucket>`. Staging is `thaweddb/.archive_restore_staging/<bucket>/<bucket>`
   so `rebuild`'s `<bucket>.rbsentinel` lands in a per-bucket directory that is always removed.
3. No restart and no index refresh. On Splunk 9.4 a renamed-in thawed bucket is searchable and a
   deleted one disappears without either (e2e verified, and again on 9.4.8 with an `rb_`
   bucket). Splunk removes leftover `.rbsentinel` files itself at its next restart.
   `rebuild-metadata-and-manifests` was dropped because it needs `indexes_edit`, which
   operators should not hold.
4. Idempotent, by identity: a bucket is thawed when a directory with its identity
   `(earliest, latest, id, guid)` is in thaweddb under either prefix and holds a non-empty
   regular `*.tsidx` file; it is `skipped`. Something with that identity that is a symlink, not a
   directory, or has no such tsidx (thawed by hand or half-made) is a `conflict`: the bucket
   `failed`s and the entry is left alone. A restore run (not a dry run) first removes, under the
   lock, the per-bucket leftovers of killed runs in `.archive_restore_staging`.
5. Every action is logged as KV to `$SPLUNK_HOME/var/log/splunk/archive_restore.log` with `user`
   (`cli:<os user>` for the command line).

## One run per request

A dashboard can dispatch the same search two or three times within milliseconds (seen on
9.4.8 in `_audit`: a confirmed `archivedelete` three times, `archiverestore` twice). The lock
kept the work single, but the copy shown could be a `not_found` or a busy rejection.

- `archiverestore` (both modes) and a confirmed `archivedelete` carry a request fingerprint:
  sha256 of user, action, indexes, earliest, latest and `dry_run` (delete: index, bucket,
  earliest, latest, `confirm`). The dashboards resolve the time range to epoch seconds once
  per Submit, so every copy carries the same range.
- Each request also has an arrival time, taken when the command starts. Two requests with
  one fingerprint are **copies of one dispatch** when they arrived at most 5 seconds
  (`DUPLICATE_WINDOW`) apart. The holder of the per-fingerprint slot lock in
  `$SPLUNK_HOME/var/run/splunk/archive_restore/` (0700, no symlinks followed) writes its
  arrival into the slot file. A copy that finds the slot held waits for it, up to an hour,
  instead of failing on the run lock; the same request arriving later than that is a
  deliberate repeat and gets busy, like any other request while one runs.
- The run stores its rows with its arrival time. A copy that gets the slot afterwards returns
  them (logged once as `replayed`) and runs nothing, however long it waited for the run.
  Anything else runs for real: the same request 30 seconds after the first, a damaged or
  unreadable stored result, or one of another request. Results are read and written under a
  short store mutex (`results.mutex`), so a copy never reads a half-replaced file.
- Why arrival, not the end of the run: copies come from one Submit and arrive within
  milliseconds, but the first run can take hours, so a window from the end either drops a copy
  that waited long or replays a deliberate repeat Submit with stale rows. Measured from
  arrival, the window only has to cover dispatch jitter; 5 seconds is far more than that and
  far less than the time a person needs to see a result and press Submit again. Another run
  in between does not stop a copy from replaying, since the copy must show what its own
  dispatch did.
- Stored results are housekeeping only: removed after 10 minutes (`RESULT_KEEP`), by any
  run under the run lock. Slot files unused for a day are removed too, but only when a
  non-blocking lock on them succeeds, so a slot a request holds or waits on is never removed.
- The delete preview takes no lock and changes nothing, so its copies all run.
- The CLI never replays: its runs are typed by a person and not dispatched twice, and a
  person who runs a command again wants it run.

## Bucket IDs

Splunk keys a bucket within an index by `id~guid`, and a guid-less name (`db_<..>_<id>`,
`hot_v1_<id>`) belongs to this instance, so it carries the instance's own GUID (search command:
`server/info` `guid`; CLI: `$SPLUNK_HOME/etc/instance.cfg` `[general] guid`; missing or
invalid fails closed). Two buckets with one key in an index are a conflict: on 9.4.8, with a
`db_` and an `rb_` copy of one bucket both in thaweddb, splunkd logs
`ERROR DatabaseDirectoryManager - Detecting bucket ID conflicts` at restart, disables one as
`DISABLED-<name>` and asks for it to be removed by hand (no duplicate events). That is why a
restore skips by identity (contract 4) and fails a bucket whose key is in use, alone:

- a guid-less archived bucket conflicts with a local bucket named with this instance's GUID, a
  guid-less one, and `hot_v1_<id>`;
- an archived bucket whose GUID is this instance's conflicts with guid-less local buckets and
  `hot_v1_<id>` too;
- the same id with another GUID is not a conflict. GUIDs compare case-insensitively: they are
  upper-cased when a name is parsed, so identity (contract 4) ignores case too.

A key counts as in use when an entry under another name has it in the index's homePath,
coldPath or thaweddb, or when two archived buckets of the selection share it; then both fail,
because which one is right cannot be told. Only buckets that would be restored are checked, so
a bucket already thawed under its own identity is `skipped`, not a conflict. The reason names
the clash: `bucket ID <id>~<guid> is already used by <path>` or `... is shared with archived
bucket <name>`, followed by `Splunk needs bucket IDs to be unique in an index`. `archivelist`
shows those buckets as `conflict` with the same reason. Before this, any clash refused the
whole run; one bad bucket blocked a range of good ones, with nothing gained.

## Open items

- Low priority: `server_roles` values on a real indexer cluster peer, search head and search
  head cluster member are not verified yet (no cluster available). The app follows the REST API
  reference (`cluster_slave`, `search_head`, `shc_member`, `shc_captain`) and also accepts
  `cluster_peer`; a standalone 9.4.8 shows `indexer, license_manager, deployment_server,
  kv_store`. This no longer decides whether a restore runs: both front ends also read
  `[clustering] mode` and `[shclustering] disabled` with btool and refuse unless they say
  standalone. Confirming the role names only affects which reason a refusal gives.

## UI safety

- Restore and Restored data dashboards: an *Action* radio, `preview` by default, and Submit.
  A run router search turns the submitted inputs into one set of `run_*` tokens: `dry_run=f` only when the action
  is exactly `restore` (`confirm=t` only when it is exactly `delete`), and the time range as
  epoch seconds. It unsets `run_go` first and sets it last. The one `archiverestore` /
  `archivedelete` search reads only `run_*` tokens and `depends` on `run_go`, so a Submit
  with a new index can never start a run in the previous mode. After done, error, fail or cancel it sets the radio
  (`form.action`) back to `preview` and leaves everything else, so the last run's table stays,
  titled with the mode that ran (*Preview results* / *Restore results*, *Delete preview* /
  *Delete results*). `<init>` unsets `action`: a page load never restores or deletes. Simple XML only, no JavaScript; a literal `$` in a query is written `$$`.
- These structural rules reduce repeated dispatches but are not relied on: see One run per
  request.
- Restored data lists every thawed bucket of the index (`dbinspect`, all time); the time
  range only narrows `bucket=*`. The list is read again after each delete run.
- The Restore dashboard's Selection counts `invalid` archive entries apart from `buckets`.
- Delete needs an explicit bucket name or `*`; an empty field never means "all".
- History (from `archive_restore.log` in `_internal`): activity by user; *Failures and
  rejections* (`failed`, `rejected`); *Warnings* (`restored_unverified`, `invalid`, the two
  statuses logged at WARNING). The last two list time, user, action, index, bucket, status
  and reason.

## Security

- App, views and commands readable only by `admin` and `archive_restore_admin`.
- Write commands also require the `archive_restore` capability (checked at run time).
- Processes are spawned argv-only with timeouts and an output cap; no shell.
- Index names `^[a-z0-9_][a-z0-9_-]{0,79}$`, bucket names per the regex above, all paths must be
  direct children of their root.

## Done when

- `make check` green (ruff + pytest), `make appinspect` has no failures.
- Manual e2e checklist in `docs/DEVELOPMENT.md` passes on a Splunk 9.x container.
