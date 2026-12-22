"""Fleet-shared work queue for fixed exec_ephemeral replay runs.

The static per-shell assignment drains raggedly: a shell that drew short
trajectories sits idle while a sibling is still on a long one. Here every
shell claims from one first-come list instead, so a free shell refills
immediately. The work set and per-trajectory coverage are identical to the
static assignment (see :meth:`TrajectoryQueue.from_pool`); only who runs what
is dynamic, so every downstream metric is unchanged.

Dispatch state, not a value type -- hence its own module rather than
:mod:`bench_core.task_runner.replay_types`.
"""
from __future__ import annotations

import threading

from bench_core.payload.replay_payload import Trajectory, template_at, within_template_rank


class TrajectoryQueue:
    """Thread-safe, fleet-shared trajectory list for fixed exec_ephemeral runs.

    One lock, held only for an index read + increment: a claim costs ~hundreds
    of nanoseconds and happens once per trajectory (never on the per-step
    path), so the queue cannot become a throughput bottleneck.
    """

    def __init__(self, tasks: tuple[Trajectory, ...] | list[Trajectory]) -> None:
        self._tasks = tuple(tasks)
        self._claimed = 0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._tasks)

    def claim(self) -> Trajectory | None:
        """The next unclaimed trajectory, or ``None`` once the fleet's work is done."""
        with self._lock:
            if self._claimed >= len(self._tasks):
                return None
            trajectory = self._tasks[self._claimed]
            self._claimed += 1
            return trajectory

    @classmethod
    def from_pool(cls, pool: tuple[Trajectory, ...], total_count: int, multiplier: int) -> TrajectoryQueue:
        """The fleet's ``total_count * multiplier`` work set, template-balanced.

        Wave-major: the first ``total_count`` entries are every shell's first
        trajectory (the shared start, still balanced by ``template_at`` /
        ``within_template_rank``), the next ``total_count`` its second, and so
        on -- the same pairs the static per-shell assignment produced.
        """
        if not pool:
            return cls(())
        by_template: dict[str | None, list[Trajectory]] = {}
        for template in {t.template for t in pool}:
            by_template[template] = [t for t in pool if t.template == template]
        tasks: list[Trajectory] = []
        for pass_index in range(multiplier):
            for shell in range(1, total_count + 1):
                trajectories = by_template[template_at(pool, shell)]
                rank = within_template_rank(pool, shell)
                tasks.append(trajectories[(rank + pass_index) % len(trajectories)])
        return cls(tasks)