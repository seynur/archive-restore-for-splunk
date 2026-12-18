"""| archivelist [index=<a,b>] [names_only=t] — list archived indexes, or buckets in the range."""

import sys

import _bootstrap  # noqa: F401  (puts vendored splunklib on sys.path; must stay first)

# isort: split

from splunklib.binding import HTTPError
from splunklib.searchcommands import Boolean, Configuration, GeneratingCommand, Option, dispatch

from archive_restore import actions
from archive_restore import splunk_ctx as ctx
from archive_restore.config import ConfigError


@Configuration(type="reporting", distributed=False)
class ArchiveListCommand(GeneratingCommand):
    index = Option(require=False, doc="Comma-separated index names. Omit for a summary.")
    sizes = Option(
        require=False,
        validate=Boolean(),
        default=False,
        doc="Without index: also sum each archived index's bytes (reads every bucket; slow).",
    )
    names_only = Option(
        require=False,
        validate=Boolean(),
        default=False,
        doc="Without index: only the archived index names, no bucket is read (fast).",
    )

    def generate(self):
        try:
            settings = ctx.load_settings(self.service)
            if not self.index:
                if self.names_only:
                    yield from actions.list_index_names(settings.archive_root)
                else:
                    yield from actions.list_summary(settings.archive_root, self.sizes)
                return
            earliest, latest = ctx.time_range(self.metadata.searchinfo)
            guid = ctx.server_info(self.service)[1]
            yield from actions.list_buckets(
                settings.archive_root,
                ctx.parse_index_list(self.index),
                earliest,
                latest,
                lambda name: ctx.thawed_dir(self.service, name),
                lambda name: ctx.live_dirs(self.service, name),
                guid,
            )
        except (ctx.ContextError, ConfigError, OSError, ValueError, HTTPError) as exc:
            self.error_exit(exc, str(exc))


dispatch(ArchiveListCommand, sys.argv, sys.stdin, sys.stdout, __name__)
