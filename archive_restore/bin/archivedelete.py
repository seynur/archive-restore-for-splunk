"""| archivedelete index=<a> bucket=<name>|* [confirm=t] — remove thawed buckets from thaweddb.

Without confirm=t it only previews (would_delete), like the CLI without --yes.
"""

import sys
import time

import _bootstrap  # noqa: F401  (puts vendored splunklib on sys.path; must stay first)

# isort: split

from splunklib.binding import HTTPError
from splunklib.searchcommands import Boolean, Configuration, GeneratingCommand, Option, dispatch

from archive_restore import actions, ops
from archive_restore import splunk_ctx as ctx
from archive_restore.config import ConfigError
from archive_restore.log import kv_fields, setup_logger


@Configuration(type="reporting", distributed=False)
class ArchiveDeleteCommand(GeneratingCommand):
    index = Option(require=True, doc="One index name.")
    bucket = Option(
        require=True, doc="One bucket name, or * for every thawed bucket in the time range."
    )
    confirm = Option(
        require=False,
        validate=Boolean(),
        default=False,
        doc="Really delete. Without it the command only previews (would_delete).",
    )

    def generate(self):
        arrived = time.time()  # copies of one dispatch arrive within ops.DUPLICATE_WINDOW
        logger = setup_logger("delete")
        user = ctx.username(self.metadata.searchinfo)
        try:
            ctx.require_capability(self.service)
            settings = ctx.load_settings(self.service)
            names = ctx.parse_index_list(self.index)
            if len(names) != 1:
                raise ctx.ContextError("archivedelete takes exactly one index")
            index = names[0]
            thawed = ctx.thawed_dir(self.service, index)
            earliest, latest = ctx.time_range(self.metadata.searchinfo)
            targets = actions.delete_targets(thawed, self.bucket, earliest, latest)
            yield from actions.run_delete(
                index,
                thawed,
                targets,
                logger,
                user,
                settings.archive_root,
                dry_run=not self.confirm,
                # A dashboard may dispatch this search more than once: one run per request.
                request=actions.delete_fingerprint(
                    user, index, self.bucket, earliest, latest, self.confirm
                ),
                arrived=arrived,
            )
        except (
            ctx.ContextError,
            ConfigError,
            ops.PreflightError,
            OSError,
            ValueError,
            HTTPError,
        ) as exc:
            logger.error(
                kv_fields(
                    user=user, action="delete", index=self.index, status="rejected", reason=str(exc)
                )
            )
            self.error_exit(exc, str(exc))


dispatch(ArchiveDeleteCommand, sys.argv, sys.stdin, sys.stdout, __name__)
