"""Private state storage for this POSIX hardening fork."""

import os
import stat
from pathlib import Path


def private_directory(path: Path) -> None:
    if os.name != "posix":
        raise OSError("This hardened fork requires POSIX file permissions (macOS/Linux)")
    if path.absolute() in (Path.home(), Path("/")):
        raise OSError("Use a dedicated application data directory")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise OSError("State directory belongs to another user")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def read_private(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise OSError("State must be a regular, unshared file owned by this user")
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, encoding="utf-8", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)
