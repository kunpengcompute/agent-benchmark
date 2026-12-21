from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TemplateCase:
    template: str
    replays: tuple[str, ...]
    remote: str
    arch: str


@dataclass(frozen=True)
class PhaseOutcome:
    code: int
    error: str = ""
    log_path: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TerminalCommand:
    name: str
    help: str
    handler: Callable[[list[TemplateCase], BuildContext], int]
    needs_cases: bool = True
    validation_phases: tuple[str, ...] = ()


@dataclass
class BuildContext:
    scenario: str | None
    scenario_dir: Path | None
    traces_dir: Path | None
    images_dir: Path | None
    artifacts_root: Path
    arch: str
    provider: str
    config_block: str
    phases: tuple[str, ...]
    options: Mapping[str, Any]
    dry_run: bool
    force: bool
    jobs: int
    runner: Any
    logs_dir: Path | None = None
    build_dir: Path | None = None
    mapping_out: Path | None = None
    provider_state: Any = None
    provider_module: Any = None
    _outcomes: dict[tuple[str, str], PhaseOutcome] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def target(self, case: TemplateCase) -> str:
        target_ref = getattr(self.provider_module, "target_ref", None)
        if target_ref is not None:
            return target_ref(case, self.options)
        return self.runner.default_target_ref(case, self.options)

    def log_path(self, case: TemplateCase) -> Path | None:
        if self.logs_dir is None:
            return None
        return self.logs_dir / f"{case.template}.log"

    def record_outcome(self, template: str, phase: str, outcome: PhaseOutcome) -> None:
        with self._lock:
            self._outcomes[(template, phase)] = outcome

    def outcome(self, template: str, phase: str) -> PhaseOutcome | None:
        with self._lock:
            return self._outcomes.get((template, phase))

    def outcomes_for(self, template: str) -> dict[str, PhaseOutcome]:
        with self._lock:
            return {phase: out for (tpl, phase), out in self._outcomes.items() if tpl == template}
