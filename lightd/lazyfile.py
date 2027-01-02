"""Save small state files a moment later, off the path of whoever changed them.

Each save ends in an fsync on a spinning disk. A theme used to pay for one per light.
"""
import atexit
import threading

_lock = threading.Lock()
_due: dict[str, object] = {}
_timer: threading.Timer | None = None


def soon(key: str, write, delay: float = 0.5):
    global _timer
    with _lock:
        _due[key] = write
        if _timer is None:
            _timer = threading.Timer(delay, flush)
            _timer.daemon = True
            _timer.start()


def flush():
    global _timer
    with _lock:
        jobs, _timer = list(_due.values()), None
        _due.clear()
    for write in jobs:
        try:
            write()
        except Exception:
            pass


atexit.register(flush)
