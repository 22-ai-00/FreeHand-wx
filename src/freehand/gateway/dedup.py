"""Bounded LRU/TTL deduplication cache for inbound messaging events."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict


class DedupCache:
    """Thread-safe bounded cache that suppresses duplicate event deliveries during reconnects."""

    def __init__(self, max_entries: int = 4096, ttl_s: float = 3600.0) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl_s = max(0.0, float(ttl_s))
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, float] = OrderedDict()

    def _prune(self, now: float) -> None:
        if self.ttl_s <= 0:
            self._entries.clear()
            return
        cutoff = now - self.ttl_s
        while self._entries:
            oldest_key, ts = next(iter(self._entries.items()))
            if ts > cutoff:
                break
            self._entries.pop(oldest_key, None)

    def seen(self, key: str) -> bool:
        """Return True if *key* was already recorded within TTL; otherwise record it and return False."""
        if not key:
            return False
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            if key in self._entries:
                self._entries.move_to_end(key)
                return True
            self._entries[key] = now
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            return False

    def __len__(self) -> int:
        with self._lock:
            self._prune(time.monotonic())
            return len(self._entries)
