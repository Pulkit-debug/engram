"""Where operating systems differ: how a shell writes a path, and the text in a pipe."""

from __future__ import annotations

import ntpath
import os
import re
import sys

# Git Bash writes C:\Users as /c/Users, and Cygwin as /cygdrive/c/Users.
_DRIVE = re.compile(r"/(?:cygdrive/)?([A-Za-z])(?=/|$)|([A-Za-z]):(?=[\\/])")


def local_path(path: str, *, windows: bool = os.name == "nt") -> str:
    """A path from a command, a config file or an agent, as Python can open it here."""
    path = os.path.expanduser(path)
    drive = _DRIVE.match(path) if windows else None
    if drive:
        path = ntpath.normpath(f"{(drive[1] or drive[2]).upper()}:\\{path[drive.end():]}")
    try:
        os.fsencode(path)
    except UnicodeEncodeError:  # LANG=C on Linux: names on disk are UTF-8 all the same
        path = os.fsdecode(path.encode("utf-8", "surrogateescape"))
    return path


def utf8_pipes() -> None:
    """Write UTF-8 when an agent or a file reads our output.

    Windows gives a pipe the legacy code page, which turns names and dashes into noise.
    """
    if os.name != "nt" or os.environ.get("PYTHONIOENCODING"):
        return
    for stream in (sys.stdout, sys.stderr):
        if stream and hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
