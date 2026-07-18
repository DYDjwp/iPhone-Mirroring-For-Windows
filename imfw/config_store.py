"""Project-local JSON configuration storage for IMFW."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any


def _merge_defaults(defaults: dict[str, Any], values: object) -> dict[str, Any]:
    result = deepcopy(defaults)
    if not isinstance(values, dict):
        return result
    for key, value in values.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _merge_defaults(result[key], value)
        else:
            result[key] = value
    return result


class ConfigStore:
    """Load and atomically save the project's data/config.json."""

    def __init__(self, path: Path, defaults: dict[str, Any], project_dir: Path) -> None:
        self.path = path.resolve()
        self.project_dir = project_dir.resolve()
        self.defaults = deepcopy(defaults)
        self.data = self._load()
        self.save()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return deepcopy(self.defaults)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Unable to read {self.path.name}: {exc}") from exc
        return _merge_defaults(self.defaults, raw)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(self.data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def resolve_project_path(self, value: str) -> Path:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = self.project_dir / path
        return path.resolve()
