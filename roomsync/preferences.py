"""Persistent user preferences for the RoomSync desktop runtime."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any

VALID_FIXTURE_KEYS = ('h6076', 'h617a', 'zengge')
VALID_MODES = ('concert', 'album-art')
DEFAULT_PREFERENCES_PATH = Path.home() / '.roomsync' / 'preferences.json'


def _valid_rgb(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 3
        and all(type(c) is int and 0 <= c <= 255 for c in value)
    )


def validate_preferences(raw: Any) -> dict[str, Any]:
    """Extract only valid preference keys and values from parsed JSON."""
    if not isinstance(raw, dict):
        return {}
    prefs: dict[str, Any] = {}
    if type(raw.get('autopilot')) is bool:
        prefs['autopilot'] = raw['autopilot']
    if raw.get('selected_mode') in VALID_MODES:
        prefs['selected_mode'] = raw['selected_mode']
    if type(raw.get('chill')) is bool:
        prefs['chill'] = raw['chill']
    master = raw.get('master_brightness')
    if type(master) is int and 0 <= master <= 100:
        prefs['master_brightness'] = master
    trims_raw = raw.get('fixture_trims')
    if isinstance(trims_raw, dict):
        trims = {
            k: v
            for k, v in trims_raw.items()
            if k in VALID_FIXTURE_KEYS and type(v) is int and 0 <= v <= 100
        }
        if trims:
            prefs['fixture_trims'] = trims
    locks_raw = raw.get('fixture_color_locks')
    if isinstance(locks_raw, dict):
        locks = {
            k: (list(v) if v is not None else None)
            for k, v in locks_raw.items()
            if k in VALID_FIXTURE_KEYS and (v is None or _valid_rgb(v))
        }
        if locks:
            prefs['fixture_color_locks'] = locks
    return prefs


def load_preferences(path: Path | str | None) -> dict[str, Any]:
    """Load and validate preferences from disk; return {} if missing or invalid."""
    if path is None:
        return {}
    target = Path(path)
    try:
        if not target.is_file():
            return {}
        data = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return {}
    return validate_preferences(data)


def save_preferences(path: Path | str | None, data: dict[str, Any]) -> bool:
    """Atomically persist validated preferences to disk."""
    if path is None:
        return False
    target = Path(path)
    cleaned = validate_preferences(data)
    temp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_name = tempfile.mkstemp(
            prefix='.prefs-', suffix='.tmp', dir=str(target.parent)
        )
        temp_path = Path(raw_name)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(cleaned, stream, indent=2, sort_keys=True)
            stream.flush()
        os.replace(temp_path, target)
        return True
    except (OSError, ValueError, TypeError):
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def snapshot_autopilot_preferences(runner: Any) -> dict[str, Any]:
    """Collect current user preferences from an Autopilot instance."""
    generation = getattr(runner, 'automatic_generation', None)
    trims = {
        k: v
        for k, v in getattr(runner, 'fixture_trims', {}).items()
        if k in VALID_FIXTURE_KEYS and type(v) is int and 0 <= v <= 100
    }
    locks = {
        k: (list(v) if v is not None else None)
        for k, v in getattr(runner, 'fixture_color_locks', {}).items()
        if k in VALID_FIXTURE_KEYS
    }
    snapshot: dict[str, Any] = {
        'selected_mode': runner.selected_mode,
        'chill': bool(runner.chill),
        'master_brightness': int(runner.master_brightness),
        'fixture_trims': trims,
        'fixture_color_locks': locks,
    }
    if generation is not None:
        snapshot['autopilot'] = bool(getattr(generation, 'enabled', False))
    return validate_preferences(snapshot)


def apply_preferences_to_autopilot(runner: Any, prefs: dict[str, Any]) -> None:
    """Apply previously saved user preferences onto a newly constructed Autopilot."""
    cleaned = validate_preferences(prefs)
    if 'selected_mode' in cleaned:
        runner.selected_mode = cleaned['selected_mode']
    if 'chill' in cleaned:
        runner.chill = cleaned['chill']
    if 'master_brightness' in cleaned:
        runner.master_brightness = cleaned['master_brightness']
        if runner.master_brightness != 100:
            runner._master_changed = True
    if 'fixture_trims' in cleaned:
        for key, value in cleaned['fixture_trims'].items():
            runner.fixture_trims[key] = value
            if value != 100:
                runner._trim_changed.add(key)
    if 'fixture_color_locks' in cleaned:
        for key, rgb in cleaned['fixture_color_locks'].items():
            unsafe = any(
                d.output_key == key and getattr(d.device, 'double_send', False)
                for d in getattr(getattr(runner, 'lease', None), 'devices', ())
            )
            if rgb is not None and unsafe:
                continue
            runner.fixture_color_locks[key] = tuple(rgb) if rgb is not None else None
            if rgb is not None:
                runner._color_changed[key] = -math.inf
    generation = getattr(runner, 'automatic_generation', None)
    if generation is not None:
        if 'autopilot' in cleaned and hasattr(generation, 'set_enabled'):
            generation.set_enabled(cleaned['autopilot'])
            runner.generation_enabled_at_startup = bool(cleaned['autopilot'])
