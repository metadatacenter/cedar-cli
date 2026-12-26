"""Extracting a tar archive so that nothing in it can land outside its destination."""
from __future__ import annotations

import copy
import os
import posixpath
import tarfile
from pathlib import Path

# tarfile gained `extractall(filter=...)` in 3.12, backported to 3.10.12 and 3.11.4. The macOS
# runner image resolves "3.10" to 3.10.11, where the keyword is a TypeError, so the refusals that
# matter for the archives the CLI unpacks are made by hand there.
HAS_DATA_FILTER = hasattr(tarfile, "data_filter")


class UnsafeArchive(tarfile.TarError):
    """An archive member that would land outside the destination, or is not an ordinary file."""


def extract_within(content: tarfile.TarFile, destination: Path | str) -> None:
    """Extract every member under `destination`, refusing any member or link that leaves it."""
    if HAS_DATA_FILTER:
        content.extractall(destination, filter="data")
        return
    # The names are checked as they are written, and each member again as it is extracted. A link
    # that stays inside by its name can still lead outside through a link extracted before it.
    members = content.getmembers()
    for member in members:
        if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
            raise UnsafeArchive(f"holds a special file: {member.name}")
        targets = [member.name]
        if member.issym():
            targets.append(posixpath.join(posixpath.dirname(member.name), member.linkname))
        elif member.islnk():
            targets.append(member.linkname)
        for target in targets:
            resolved = posixpath.normpath(target)
            if posixpath.isabs(target) or resolved == ".." or resolved.startswith("../"):
                raise UnsafeArchive(f"leaves its destination: {member.name}")
    root = os.path.realpath(destination)
    for member in members:
        parent = os.path.join(root, posixpath.dirname(member.name))
        paths = [os.path.join(root, member.name)]
        if member.issym():
            paths = [parent, os.path.join(parent, member.linkname)]
        elif member.islnk():
            paths.append(os.path.join(root, member.linkname))
        for path in paths:
            resolved = os.path.realpath(path)
            if resolved != root and not resolved.startswith(root + os.sep):
                raise UnsafeArchive(f"leaves its destination: {member.name}")
        content.extract(_ordinary(member), root)


def _ordinary(member: tarfile.TarInfo) -> tarfile.TarInfo:
    """The member under the modes the data filter gives it, owned by whoever extracts it."""
    member = copy.copy(member)
    member.mode = 0o755 if member.isdir() else (member.mode & 0o755) | 0o600
    member.uid, member.gid, member.uname, member.gname = os.getuid(), os.getgid(), "", ""
    return member
