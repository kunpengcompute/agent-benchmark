"""Unit tests for the shared create-launch gate."""

from __future__ import annotations

import threading

import pytest

from env_provider._pace import CreateGate


def test_claim_turn_spaces_consecutive_starts():
    gate = CreateGate(0.2)
    first = gate.claim_turn()
    second = gate.claim_turn()
    assert second - first == pytest.approx(0.2, abs=0.05)


def test_max_inflight_cap_blocks_until_release():
    gate = CreateGate(0.0, max_inflight=1)
    gate.acquire()
    acquired = threading.Event()

    def worker() -> None:
        gate.acquire()
        acquired.set()
        gate.release()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert not acquired.wait(0.05)
        gate.release()
        assert acquired.wait(1.0)
    finally:
        thread.join(timeout=1.0)
