"""File helpers that behave the same on Windows, macOS and Linux.

Windows differs in two ways that matter here:

* A file cannot be replaced while anything has it open. API requests read ``status.json``
  while a run updates it, and virus scanners briefly open new files.
  Reads and replacements in this process therefore share a lock, and a refused replacement
  is retried for a short time.
* Paths over 260 characters fail unless they use the extended-length form (``\\\\?\\C:\\...``).
  Nested webMethods namespaces reach that limit easily. The extended form also keeps names
  that end in a dot or space, which Windows would otherwise change silently.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

_LOCK = threading.RLock()
_ATTEMPTS = 20
_DELAY_SECONDS = 0.05


def extended_path(absolute: str) -> str:
    """Extended-length form of an absolute Windows path (idempotent)."""
    if absolute.startswith("\\\\?\\"):
        return absolute
    if absolute.startswith("\\\\"):  # network share: \\server\share\...
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def long_path(path: Path) -> Path:
    """``path`` made safe for deep folder trees on Windows; unchanged on other systems."""
    if sys.platform != "win32":
        return path
    return Path(extended_path(str(path.resolve())))


def is_file(path: Path) -> bool:
    """Existence check under the lock: on Windows even this briefly opens the file."""
    with _LOCK:
        return path.is_file()


def read_text(path: Path) -> str:
    with _LOCK:
        return path.read_text(encoding="utf-8")


def replace_file(source: Path, target: Path) -> None:
    """Atomically move ``source`` over ``target``, waiting briefly if the target is in use."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            with _LOCK:
                source.replace(target)
            return
        except PermissionError:
            if attempt == _ATTEMPTS:
                raise
            time.sleep(_DELAY_SECONDS)


def write_text(path: Path, text: str) -> None:
    """Write through a temporary file, so readers never see a partial file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    replace_file(tmp, path)
