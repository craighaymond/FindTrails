"""Non-destructive in-place file replacement for user trail files.

Any code that rewrites a user's GPX in place (health autofix, elevation
enrich) must go through :func:`atomic_replace_with_backup`:

1. The new bytes are validated by the caller *before* this is invoked.
2. The current file is copied to ``<name>.bak`` (kept, not scanned as a
   trail because it does not end in ``.gpx``).
3. New bytes are written to a temp file in the same directory, fsynced,
   then atomically renamed over the original.

A failure at any step leaves the original byte-identical.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


def backup_path_for(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def atomic_replace_with_backup(path: Path, new_bytes: bytes) -> Path:
    """Replace ``path`` with ``new_bytes``, keeping ``<name>.bak``. Returns backup path."""
    path = Path(path)
    backup = backup_path_for(path)
    # Preserve the original first; if this fails we have not touched anything.
    shutil.copy2(path, backup)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(new_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return backup


def restore_from_backup(path: Path) -> bool:
    """Restore ``path`` from its ``.bak`` (used to roll back after a DB failure)."""
    backup = backup_path_for(Path(path))
    if not backup.exists():
        return False
    data = backup.read_bytes()
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return True
