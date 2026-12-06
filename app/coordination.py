"""Process-wide coordination primitives shared across workers, scheduler, and services.

Keeping locks, busy signals, and wakeup hooks in a leaf module eliminates
cross-module imports of private attributes like ``scheduler._bridge_lock`` or
``jobs._PROCESS_LOCK`` and breaks bidirectional scheduler/job import cycles.
"""
from __future__ import annotations

import threading
from typing import Any, Callable, Optional

# Serializes background job worker execution within this process.
PROCESS_LOCK = threading.Lock()

# Serializes MDC-NG bridge scans and published-file swap operations.
BRIDGE_LOCK = threading.Lock()


class PublishSlotBusy(RuntimeError):
    """A safe pre-publication wait, not an external CD2 failure."""

    def __init__(self, slot: dict[str, Any]):
        self.slot = slot
        self.reason = str(slot.get("reason") or "active")
        self.owner_code = str(slot.get("owner_code") or "")
        # Active owners can finish at any time; check periodically instead of
        # waiting their full timeout. Cooldowns have a known remaining interval.
        remaining = int(slot.get("remaining_seconds") or 15)
        self.delay_seconds = min(15, remaining) if self.reason == "active" else remaining + 1
        super().__init__("MDC 串行发布锁暂不可用")


_wakeup_lock = threading.Lock()
_publish_wakeup_handler: Optional[Callable[[int], Any]] = None


def register_publish_wakeup(handler: Optional[Callable[[int], Any]]) -> None:
    """Register the scheduler wakeup callback used when a publish slot frees."""
    global _publish_wakeup_handler
    with _wakeup_lock:
        _publish_wakeup_handler = handler


def request_publish_wakeup(delay_seconds: int = 0) -> None:
    """Ask the registered scheduler (if any) to schedule a near-term bridge pass."""
    with _wakeup_lock:
        handler = _publish_wakeup_handler
    if handler is not None:
        handler(delay_seconds)
