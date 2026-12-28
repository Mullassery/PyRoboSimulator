"""Measuring speed in tests without measuring the rest of the machine."""

import time
from typing import Any, Callable


def cpu_seconds(work: Callable[[], Any], tries: int = 3) -> float:
    """Processor time `work` needs: the least of a few tries.

    Unlike elapsed time, it does not count waiting while other programs run.
    """
    best = float("inf")
    for _ in range(tries):
        start = time.process_time()
        work()
        best = min(best, time.process_time() - start)
    return best
