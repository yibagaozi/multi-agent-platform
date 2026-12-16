"""Scene-local, bounded, thread-safe web observations; failures have a short TTL."""
import threading
import time
from collections import OrderedDict
from requests import ConnectionError, Timeout


class WebCache:
    def __init__(self, clock=time.monotonic, success_ttl=300, failure_ttl=60, capacity=128):
        self.clock, self.success_ttl, self.failure_ttl = clock, success_ttl, failure_ttl
        self.capacity = capacity
        self.lock = threading.RLock()
        self.entries = OrderedDict()
        self.inflight = {}
        self.failures = {}
        self.stats = {'remote_attempts': 0, 'cache_hits': 0, 'circuit_blocks': 0}

    def get(self, key, host, load, timeout=60):
        with self.lock:
            cached = self.entries.get(key)
            if cached and cached[0] > self.clock():
                self.stats['cache_hits'] += 1
                return self._value(cached, 'cache-hit')
            pending = self.inflight.get(key)
            if pending is None:
                count, until = self.failures.get(host, (0, 0))
                if count >= 3 and until > self.clock():
                    self.stats['circuit_blocks'] += 1
                    raise ConnectionError('Source temporarily unavailable after repeated failures; use supplied or cached evidence.')
                if until <= self.clock():
                    self.failures.pop(host, None)
                pending = self.inflight[key] = threading.Event()
                owner = True
            else:
                owner = False
        if not owner:
            if not pending.wait(timeout):
                raise Timeout('Timed out waiting for an in-flight source request; do not repeat immediately.')
            with self.lock:
                cached = self.entries.get(key)
                if cached:
                    self.stats['cache_hits'] += 1
                    return self._value(cached, 'shared-cache-hit')
            raise ConnectionError('Source observation unavailable')
        try:
            with self.lock:
                self.stats['remote_attempts'] += 1
            try:
                value, error = str(load()), False
            except Exception as exc:
                value, error = f'{type(exc).__name__}: {exc}', True
            with self.lock:
                ttl = self.failure_ttl if error else self.success_ttl
                entry = (self.clock() + ttl, value, error)
                self.entries[key] = entry
                self.entries.move_to_end(key)
                while len(self.entries) > self.capacity:
                    self.entries.popitem(last=False)
                if error:
                    count, _ = self.failures.get(host, (0, 0))
                    self.failures[host] = (count + 1, self.clock() + self.failure_ttl)
                else:
                    self.failures.pop(host, None)
                return self._value(entry, 'remote')
        finally:
            with self.lock:
                self.inflight.pop(key, None)
                pending.set()

    @staticmethod
    def _value(entry, origin):
        if entry[2]:
            raise ConnectionError(f'[unavailable; {origin}] {entry[1]}')
        return f'[source-status: available; {origin}]\n{entry[1]}'


_caches = {}
_lock = threading.Lock()


def scene_cache(root):
    with _lock:
        return _caches.setdefault(str(root), WebCache())
