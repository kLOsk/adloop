"""Files that hold credentials: owner-only, and replaced in one step.

The OAuth token files hold refresh tokens, ``config.yaml`` holds the
developer tokens, API keys and app secrets, and ``credentials.json`` the
Google OAuth client secret. On a shared machine a file created with the
usual umask (0644) is readable by every other local user, so all of them
are written through here, and AdLoop's own folder, ``~/.adloop``, is
closed to other users as well.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any


def adloop_home() -> Path | None:
    """AdLoop's own folder in the user's home directory.

    None where there is no home directory, as for a container user without
    one that has all its paths set in the config.
    """
    try:
        return Path.home() / ".adloop"
    except RuntimeError:
        return None


def make_folder(folder: Path) -> None:
    """Create ``folder``; if it is, or lies in, ``~/.adloop``, that one is owner-only.

    Whatever AdLoop writes first creates ``~/.adloop``: the wizard, the
    rules, the audit log or an upload. All of them create it through here.
    """
    home = adloop_home()
    if home is not None and (folder == home or home in folder.parents):
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(parents=True, exist_ok=True)


def protect_adloop_home() -> None:
    """Close a ``~/.adloop`` that an older version left readable to others.

    Versions before 0.70.1 created the folder, ``config.yaml`` and the copy
    of ``credentials.json`` with the default umask. A link is left alone:
    whoever set one up keeps those files in a place of their own choosing.
    """
    home = adloop_home()
    if home is None or home.is_symlink():
        return
    restrict_to_owner(home)
    for name in ("config.yaml", "credentials.json"):
        if not (home / name).is_symlink():
            restrict_to_owner(home / name)


def write_private_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so that only the owner can read it.

    The content goes into a temporary file next to the target, created with
    mode 0600 from the start, and then replaces the target in one step. So
    the secret never sits in a file other users can read, not even between
    writing and tightening the mode, and a reader never sees half a file.
    The temporary file gets a fresh random name and is opened with O_EXCL,
    so a file or symlink planted at that name is never written through.
    """
    _write_private(path, text, "w")


def copy_private(source: Path, target: Path) -> None:
    """Copy a credentials file so that only the owner can read the copy."""
    _write_private(target, source.read_bytes(), "wb")


def _write_private(path: Path, content: str | bytes, mode: str) -> None:
    make_folder(path.parent)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(fd, mode) as handle:
            handle.write(content)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_private_json(path: Path, data: Any, *, indent: int | None = None) -> None:
    """``write_private_text`` for a JSON document."""
    write_private_text(path, json.dumps(data, indent=indent))


def restrict_to_owner(path: Path) -> None:
    """Take group and other access away from an existing file or folder.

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
