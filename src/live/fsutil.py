"""Small file helpers for the live app."""
import os
import time
from itertools import count
from pathlib import Path


def replace_with_retry(src, dst, attempts: int = 10, delay: float = 0.05) -> None:
    """os.replace that waits out a brief Windows file lock (antivirus, indexer). Re-raises if it does not clear."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(min(delay * 2 ** i, 0.5))


def set_aside(path) -> Path:
    """Move a damaged file out of the way: name.damaged, then name.damaged-2, ... An earlier damaged copy is never overwritten."""
    for i in count(1):
        target = Path(path).with_suffix(".damaged" if i == 1 else f".damaged-{i}")
        if not target.exists():
            replace_with_retry(path, target)
            return target
