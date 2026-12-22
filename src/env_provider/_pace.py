"""Shared create-launch pacing for sandbox creation dispatch.

Both creation paths read the same ``create_batch`` config section:

- pre-create: :meth:`BaseSandboxManager.create_all` submits the fleet's creates.
- ``exec_ephemeral``: replay runners call ``provider.create_one`` per trajectory.

:class:`CreateGate` owns the two orthogonal controls:

- ``interval_sec`` -- global spacing between consecutive create START times
  (no catch-up: a late caller never shortens the next gap).
- ``max_inflight`` -- optional cap on concurrent create calls in flight.
"""

from __future__ import annotations

import threading
import time


class CreateGate:
    """Fleet-shared create launch gate (rate spacing + optional in-flight cap).

    One instance is shared across every worker that creates sandboxes. The
    no-catch-up deadline cell is shared so workers cannot burst-create in the
    same instant: a per-worker field would let each worker read its own ``0.0``.

    ``claim_turn`` / ``wait_turn`` space create STARTS; ``acquire`` /
    ``release`` bound concurrent creates in flight. Callers must wait their turn
    BEFORE acquiring an in-flight permit -- never hold a permit while parked.
    """

    def __init__(self, interval_sec: float = 0.0, max_inflight: int | None = None) -> None:
        self.interval_sec = max(0.0, interval_sec or 0.0)
        self._lock = threading.Lock()
        self._next_at = 0.0
        self._semaphore = threading.BoundedSemaphore(max_inflight) if max_inflight and max_inflight > 0 else None

    def claim_turn(self) -> float:
        """Reserve the next launch slot; return the monotonic deadline to wait until.

        No-op-equivalent when ``interval_sec <= 0`` (returns ``time.monotonic()``,
        i.e. no wait).
        """
        if self.interval_sec <= 0:
            return time.monotonic()
        with self._lock:
            now = time.monotonic()
            wait_until = max(now, self._next_at)
            self._next_at = wait_until + self.interval_sec
        return wait_until

    def wait_turn(self, stop_event: threading.Event | None = None) -> bool:
        """Sleep until this caller's launch slot. Returns False if stopped."""
        if stop_event is not None and stop_event.is_set():
            return False
        delay = self.claim_turn() - time.monotonic()
        if delay > 0:
            if stop_event is not None:
                if stop_event.wait(delay):
                    return False
            else:
                time.sleep(delay)
        return True

    def acquire(self) -> None:
        """Take an in-flight create permit (no-op when max_inflight is unset)."""
        if self._semaphore is not None:
            self._semaphore.acquire()

    def release(self) -> None:
        """Return an in-flight create permit (no-op when max_inflight is unset)."""
        if self._semaphore is not None:
            self._semaphore.release()
