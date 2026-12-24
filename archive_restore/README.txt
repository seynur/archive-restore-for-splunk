Archive Restore for Splunk
==========================

Restores frozen (archived) Splunk buckets from a locally mounted archive into an index's
thaweddb, for the indexes and dates you choose. The data becomes searchable again without a
restart. You can also remove thawed data and review every action in the History view.

Full documentation: https://github.com/seynur/archive-restore-for-splunk#readme

Requirements
  * Splunk Enterprise 9.x on Linux (verified on 9.4 and 9.4.8), on one instance: a standalone
    server or an all-in-one restore box. Splunk Cloud, indexer clusters, search head clusters
    and Windows are not supported.
  * The archive mounted on that instance and readable by the splunk OS user, laid out as
    <archive_root>/<index>/<bucket>/rawdata/journal.*  (coldToFrozenDir layout).
  * Each restored index must exist on the instance under the same name.

Setup
  1. Create local/archive_restore.conf:
         [settings]
         archive_root = /mnt/frozen_archive
     The other settings (caps, timeouts, space_factor, check_integrity) are described in
     README/archive_restore.conf.spec.
     A later edit of local/archive_restore.conf takes effect for the dashboards and search
     commands only after a reload of that file or a restart; the CLI (btool) sees it at once.
     Reload without a restart, as an admin (curl asks for the password):
         curl -k -u admin -X POST \
           https://localhost:8089/servicesNS/nobody/archive_restore/configs/conf-archive_restore/_reload
  2. Give the archive_restore_admin role to the restore operators. admin already has the
     archive_restore capability.
  3. Make sure the splunk OS user can read archive_root and write each index's thaweddb.

Use
  * Dashboards: Restore (Action: Preview, then Restore), Restored data (thawed buckets;
    Action: Preview, then Delete) and History.
  * Search commands: | archivelist, | archiverestore index=<a,b> [dry_run=t],
    | archivedelete index=<a> bucket=<name>|* [confirm=t]
  * Command line, run on the instance as the splunk OS user:
        $SPLUNK_HOME/bin/splunk cmd python3 \
          $SPLUNK_HOME/etc/apps/archive_restore/bin/archive_restore_cli.py --help

Safety
  * Each run is capped by bucket count and by bytes, and checks free space (keeping
    server.conf minFreeSpace) before it starts. A bucket whose bucket ID is already in use
    fails alone; the others are restored.
  * Only one run at a time.
  * Buckets without an l2Hash file are restored but marked restored_unverified.
  * Deleting thawed data previews first and needs the Delete action (confirm=t); "*" is
    refused for all time.
  * Archive entries that look like buckets but cannot be restored (bad name, newest < oldest,
    no journal) are reported as invalid and never restored.
  * Refused on cluster peers, search heads (SHC members too) and cluster managers: indexer
    clusters are not supported.
  * Every bucket is copied, integrity-checked when it has an l2Hash file, rebuilt and then
    moved into place in a single rename. A failed bucket is cleaned up.
  * The archive itself is never modified.
  * Every action is logged with the user to $SPLUNK_HOME/var/log/splunk/archive_restore.log
    (index=_internal).

Support: https://github.com/seynur/archive-restore-for-splunk/issues
License: MIT (see LICENSE)
