"""Single-flight lock shared by the scheduler, the web 'Run now' button and the CLI."""
from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path


class Busy(Exception):
    pass


@contextmanager
def run_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy("another sync run is in progress") from exc
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
