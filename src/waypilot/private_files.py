"""Owner-only files for the desktop daemons, including the system-Python overlay."""
from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO


@contextmanager
def atomic_binary(path: Path) -> Iterator[BinaryIO]:
    """Publish only complete files. The temporary inode is private even under umask 000."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            yield stream
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def private_text(path: Path, text: str) -> None:
    with atomic_binary(path) as stream:
        stream.write(text.encode("utf-8"))


@contextmanager
def private_stream(path: Path, *, append: bool) -> Iterator[BinaryIO]:
    """Keep the same inode for locks, append-only logs and reusable RGB buffers."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_APPEND if append else 0), 0o600)
    with os.fdopen(fd, "ab" if append else "wb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise PermissionError(f"Unsafe output file: {path}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        if not append:
            stream.truncate(0)
        yield stream
