"""Small file helpers for the live app."""
import os
import time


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
