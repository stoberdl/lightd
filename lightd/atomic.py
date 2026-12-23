"""Replace a small file in one step.

Every store here used to be overwritten in place. A power cut or a reader at the
wrong moment then found half a file, and several loaders answer that with "empty",
which the next save makes permanent.
"""
import os
import tempfile
from pathlib import Path


def write_text(path: Path, text: str, encoding: str = "utf-8"):
    path = Path(path)
    fd, part = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(part, path.stat().st_mode & 0o777 if path.exists() else 0o600)
        os.replace(part, path)
    except BaseException:
        Path(part).unlink(missing_ok=True)
        raise
