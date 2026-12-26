from __future__ import annotations

import importlib
from collections.abc import Mapping
from dataclasses import dataclass
from types import ModuleType


@dataclass(frozen=True)
class ProviderSpec:
    cli_name: str
    module_name: str
    config_block: str
    produces_mapping: bool = False
    module: ModuleType | None = None

    def load(self) -> ModuleType:
        return self.module if self.module is not None else importlib.import_module(self.module_name)


REGISTRY: dict[str, ProviderSpec] = {
    "aenv": ProviderSpec("aenv", "template_builder.providers.aenv", "aenv"),
    "aenv-go": ProviderSpec("aenv-go", "template_builder.providers.aenv", "aenv"),
    "cubesandbox": ProviderSpec(
        "cubesandbox", "template_builder.providers.cubesandbox", "cubesandbox", produces_mapping=True
    ),
    "e2b": ProviderSpec("e2b", "template_builder.providers.e2b", "e2b"),
}


def get_spec(name: str, registry: Mapping[str, ProviderSpec] = REGISTRY) -> ProviderSpec:
    try:
        return registry[name]
    except KeyError as exc:
        raise ValueError(f"Unknown provider {name!r}; available: {sorted(registry)}") from exc
