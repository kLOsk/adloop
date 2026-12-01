"""Files that hold credentials: owner-only, and replaced in one step.

The OAuth token files (Google, Reddit Ads, Microsoft Advertising) hold
refresh tokens, and the Google one the OAuth client secret as well. On a
shared machine a file created with the usual umask (0644) is readable by
every other local user, so all of them are written through here.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any


def write_private_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so that only the owner can read it.

    The content goes into a temporary file next to the target, created with
    mode 0600 from the start, and then replaces the target in one step. So
    the secret never sits in a file other users can read, not even between
    writing and tightening the mode, and a reader never sees half a file.
    The temporary file gets a fresh random name and is opened with O_EXCL,
    so a file or symlink planted at that name is never written through.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_private_json(path: Path, data: Any, *, indent: int | None = None) -> None:
    """``write_private_text`` for a JSON document."""
    write_private_text(path, json.dumps(data, indent=indent))


def restrict_to_owner(path: Path) -> None:
    """Take group and other access away from an existing credentials file.

    For files written by versions that used the default umask. Best effort:
    a file we do not own, or a filesystem without POSIX modes, is left as
    it is.
    """
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            path.chmod(mode & 0o700)
    except OSError:
        pass
