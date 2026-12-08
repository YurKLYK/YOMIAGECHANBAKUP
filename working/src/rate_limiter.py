from collections import defaultdict, deque
from time import time


class SlidingWindowLimiter:
    """Small in-memory limiter for bounded per-user/per-guild events."""

    def __init__(self, window_seconds: int, limits: dict[str, int]):
        self.window_seconds = window_seconds
        self.limits = limits
        self._buckets = defaultdict(deque)

    def allow(self, *identifiers: object) -> bool:
        now = time()
        keys = list(zip(self.limits, identifiers, strict=False))
        for key_type, identifier in keys:
            bucket = self._buckets[(key_type, identifier)]
            while bucket and now - bucket[0] >= self.window_seconds:
                bucket.popleft()
            if len(bucket) >= self.limits[key_type]:
                return False
        for key_type, identifier in keys:
            self._buckets[(key_type, identifier)].append(now)
        self._prune(now)
        return True

    def _prune(self, now: float) -> None:
        stale = [
            key for key, bucket in self._buckets.items()
            if not bucket or now - bucket[-1] >= self.window_seconds
        ]
        for key in stale:
            self._buckets.pop(key, None)
