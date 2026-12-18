"""Bounded tool observations for one root task, shared across its attempts."""
import threading
from dataclasses import dataclass, field


@dataclass
class EvidenceData:
    entries: dict = field(default_factory=dict)
    serial: int = 0
    bytes_used: int = 0


class EvidenceStore:
    """FIFO by insertion, with no ID recycling. Never keep a partial observation."""

    MAX_ITEMS = 256
    MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, data=None):
        # Standalone agents keep just the plain entries in their resumable state.
        self._data = data or EvidenceData()
        self._lock = threading.Lock()

    def add(self, item):
        size = sum(len(value.encode('utf-8')) for value in item.values() if isinstance(value, str))
        if size > self.MAX_BYTES:
            return None
        with self._lock:
            data = self._data
            data.serial += 1
            eid = f'e{data.serial}'
            data.entries[eid] = {**item, 'size': size}
            data.bytes_used += size
            while len(data.entries) > self.MAX_ITEMS or data.bytes_used > self.MAX_BYTES:
                data.bytes_used -= data.entries.pop(next(iter(data.entries)))['size']
            return eid

    def snapshot(self):
        # Entries are immutable after insertion. Never hold the lock during compaction.
        with self._lock:
            return self._data.entries.copy()


def recent_evidence(entries, limit=12, *, include_errors=False):
    return [{'id': eid, 'tool': item['name'], 'detail': item.get('detail') or 'tool output'}
            for eid, item in entries.items() if (item['ok'] or include_errors) and item['name'] != 'read_evidence'][-limit:]
