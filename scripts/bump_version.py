#!/usr/bin/env python3
"""Set the app version everywhere Splunk and Splunkbase read it.

    python3 scripts/bump_version.py 0.2.0      (or: make bump V=0.2.0)

Updates archive_restore/default/app.conf ([launcher] version and [id] version) and
archive_restore/app.manifest (info.id.version). Nothing is written unless every place was
found. Dev-only: this file never ships.
"""

import json
import re
import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "archive_restore"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")  # Splunkbase wants X.Y.Z
STANZAS = ("launcher", "id")


class BumpError(ValueError):
    pass


def bump_app_conf(text: str, version: str) -> str:
    """app.conf text with version set in [launcher] and [id]; comments and order kept."""
    out, stanza, done = [], None, set()
    for line in text.splitlines(keepends=True):
        m = re.match(r"^\s*\[([^\]]+)\]", line)
        if m:
            stanza = m.group(1).strip()
        elif stanza in STANZAS and re.match(r"^\s*version\s*=", line):
            if stanza in done:
                raise BumpError("app.conf [%s] has more than one version line" % stanza)
            line = "version = %s%s" % (version, "\n" if line.endswith("\n") else "")
            done.add(stanza)
        out.append(line)
    missing = [s for s in STANZAS if s not in done]
    if missing:
        raise BumpError("app.conf has no version in [%s]" % "], [".join(missing))
    return "".join(out)


def bump_manifest(text: str, version: str) -> str:
    data = json.loads(text)
    try:
        data["info"]["id"]["version"] = version
    except (KeyError, TypeError):
        raise BumpError("app.manifest has no info.id") from None
    return json.dumps(data, indent=2) + "\n"


def bump(app_dir: Path, version: str) -> None:
    if not VERSION_RE.match(version):
        raise BumpError("version must look like 1.2.3, not %r" % version)
    conf, manifest = app_dir / "default" / "app.conf", app_dir / "app.manifest"
    new_conf = bump_app_conf(conf.read_text(), version)
    new_manifest = bump_manifest(manifest.read_text(), version)
    conf.write_text(new_conf)
    manifest.write_text(new_manifest)


def main(argv) -> int:
    if len(argv) != 1:
        print("usage: bump_version.py X.Y.Z", file=sys.stderr)
        return 2
    try:
        bump(APP, argv[0])
    except BumpError as exc:
        print("bump: %s" % exc, file=sys.stderr)
        return 1
    print("version set to %s in default/app.conf and app.manifest" % argv[0])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
