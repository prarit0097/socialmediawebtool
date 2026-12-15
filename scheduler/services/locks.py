from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import os

from django.conf import settings


@contextmanager
def process_lock(key):
    """Hold a lock shared by web and scheduler processes on this host."""
    directory = Path(settings.CACHES["default"]["LOCATION"]) / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / sha256(key.encode()).hexdigest()
    # Keep the file in place so overlapping processes always lock the same inode.
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
            else:
                yield True
        else:
            import fcntl

            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
