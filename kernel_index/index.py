from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class IndexValidationError(ValueError):
    """Raised when an application index is structurally invalid."""


@dataclass(frozen=True)
class AppIndex:
    path: Path
    data: dict[str, Any]

    @property
    def app_id(self) -> str:
        return str(self.data["id"])

    @property
    def app_name(self) -> str:
        return str(self.data["app"]["name"])

    @property
    def width(self) -> int:
        return int(self.data["window"]["width"])

    @property
    def height(self) -> int:
        return int(self.data["window"]["height"])

    def region(self, name: str, origin: tuple[int, int]) -> tuple[int, int, int, int]:
        try:
            x, y, width, height = self.data["window"]["regions"][name]
        except KeyError as exc:
            raise KeyError(f"Unknown region: {name}") from exc
        return origin[0] + int(x), origin[1] + int(y), int(width), int(height)

    def anchor(self, name: str, origin: tuple[int, int]) -> tuple[int, int]:
        try:
            x, y = self.data["window"]["anchors"][name]
        except KeyError as exc:
            raise KeyError(f"Unknown anchor: {name}") from exc
        return origin[0] + int(x), origin[1] + int(y)


def validate_app(data: dict[str, Any], source: str = "<memory>") -> None:
    required = {"schema_version", "id", "app", "window", "targets", "workflows"}
    missing = sorted(required - data.keys())
    if missing:
        raise IndexValidationError(f"{source}: missing keys: {', '.join(missing)}")
    if data["schema_version"] != 1:
        raise IndexValidationError(f"{source}: unsupported schema_version")
    if not isinstance(data["id"], str) or not data["id"]:
        raise IndexValidationError(f"{source}: id must be a non-empty string")
    if not isinstance(data["app"], dict) or not data["app"].get("name"):
        raise IndexValidationError(f"{source}: app.name is required")
    window = data["window"]
    if not isinstance(window, dict):
        raise IndexValidationError(f"{source}: window must be an object")
    for dimension in ("width", "height"):
        if not isinstance(window.get(dimension), int) or window[dimension] <= 0:
            raise IndexValidationError(f"{source}: window.{dimension} must be positive")
    for group, size in (("regions", 4), ("anchors", 2)):
        values = window.get(group)
        if not isinstance(values, dict) or not values:
            raise IndexValidationError(f"{source}: window.{group} must be non-empty")
        for name, value in values.items():
            if not isinstance(value, list) or len(value) != size or not all(isinstance(n, int) for n in value):
                raise IndexValidationError(f"{source}: window.{group}.{name} must contain {size} integers")


def load_app(path: str | Path) -> AppIndex:
    app_path = Path(path)
    with app_path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    validate_app(data, str(app_path))
    return AppIndex(app_path, data)


def build_index(apps_dir: str | Path, output: str | Path) -> dict[str, Any]:
    source_dir = Path(apps_dir)
    applications: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for path in sorted(source_dir.glob("*.json")):
        raw = path.read_bytes()
        app = load_app(path)
        if app.app_id in applications:
            raise IndexValidationError(f"Duplicate application id: {app.app_id}")
        applications[app.app_id] = app.data
        sources[app.app_id] = hashlib.sha256(raw).hexdigest()
    if not applications:
        raise IndexValidationError(f"No application indexes found in {source_dir}")
    compiled = {
        "schema_version": 1,
        "applications": applications,
        "source_sha256": sources,
    }
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return compiled
