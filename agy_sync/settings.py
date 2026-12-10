"""Persistent user settings for AGY-Sync stored under %USERPROFILE%/.agy-sync/settings.json."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from .paths import AntigravityPaths


DEFAULT_MAX_SNAPSHOTS = 20
MAX_ALLOWED_SNAPSHOTS = 200


def load_settings(paths: AntigravityPaths) -> dict[str, Any]:
    """Load persisted AGY-Sync settings with safe defaults."""
    defaults = {
        "max_snapshots": DEFAULT_MAX_SNAPSHOTS,
    }
    sf = paths.settings_file
    if not sf.exists():
        return defaults
    try:
        raw = json.loads(sf.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return defaults
    except Exception:
        return defaults

    max_snaps = raw.get("max_snapshots", DEFAULT_MAX_SNAPSHOTS)
    try:
        max_snaps = int(max_snaps)
    except (TypeError, ValueError):
        max_snaps = DEFAULT_MAX_SNAPSHOTS
    if max_snaps < 0:
        max_snaps = 0
    elif max_snaps > MAX_ALLOWED_SNAPSHOTS:
        max_snaps = MAX_ALLOWED_SNAPSHOTS
    defaults["max_snapshots"] = max_snaps
    return defaults


def save_settings(paths: AntigravityPaths, updates: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically persist AGY-Sync settings."""
    cur = load_settings(paths)
    if "max_snapshots" in updates:
        try:
            val = int(updates["max_snapshots"])
        except (TypeError, ValueError) as exc:
            raise ValueError("快照上限必须为整数（0 表示不限制，或 3 ~ 200）。") from exc
        if val != 0 and (val < 3 or val > MAX_ALLOWED_SNAPSHOTS):
            raise ValueError(f"快照上限需为 0（不限制）或 3 ~ {MAX_ALLOWED_SNAPSHOTS} 之间的整数。")
        cur["max_snapshots"] = val

    sf = paths.settings_file
    sf.parent.mkdir(parents=True, exist_ok=True)
    tmp = sf.with_name(f".{sf.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, sf)
    return cur
