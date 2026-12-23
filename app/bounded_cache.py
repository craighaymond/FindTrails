from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Generic, Hashable, Iterator, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


class BoundedTTLCache(Generic[K, V]):
    """Thread-safe LRU cache with optional TTL.

    Dict-like enough for the adapter ``_cache`` call sites (``cache[k] = v``,
    ``cache.get(k)``, ``k in cache``, ``len``, ``clear``). A miss always means
    "refetch", never wrong data, so eviction is correctness-safe.
    """

    def __init__(self, maxsize: int = 500, ttl_seconds: float | None = 3600.0):
        self.maxsize = max(1, int(maxsize))
        self.ttl_seconds = ttl_seconds
        self._data: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._lock = threading.Lock()

    def _expired(self, ts: float, now: float) -> bool:
        return self.ttl_seconds is not None and (now - ts) > self.ttl_seconds

    def get(self, key: K, default: Any = None) -> Any:
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return default
            ts, value = item
            if self._expired(ts, now):
                del self._data[key]
                return default
            self._data.move_to_end(key)
            return value

    def __getitem__(self, key: K) -> V:
        sentinel = object()
        value = self.get(key, sentinel)
        if value is sentinel:
            raise KeyError(key)
        return value  # type: ignore[return-value]

    def __setitem__(self, key: K, value: V) -> None:
        now = time.monotonic()
        with self._lock:
            self._data[key] = (now, value)
            self._data.move_to_end(key)
            # Drop expired first, then LRU-evict down to the cap.
            if self.ttl_seconds is not None:
                expired = [k for k, (ts, _) in self._data.items() if self._expired(ts, now)]
                for k in expired:
                    del self._data[k]
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def __contains__(self, key: object) -> bool:
        sentinel = object()
        return self.get(key, sentinel) is not sentinel  # type: ignore[arg-type]

    def __len__(self) -> int:
        now = time.monotonic()
        with self._lock:
            if self.ttl_seconds is not None:
                expired = [k for k, (ts, _) in self._data.items() if self._expired(ts, now)]
                for k in expired:
                    del self._data[k]
            return len(self._data)

    def __iter__(self) -> Iterator[K]:
        with self._lock:
            return iter(list(self._data.keys()))

    def keys(self) -> list[K]:
        return list(iter(self))

    def pop(self, key: K, default: Any = None) -> Any:
        with self._lock:
            item = self._data.pop(key, None)
            return default if item is None else item[1]

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
