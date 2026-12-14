"""Small, recoverable JSON state-file helpers used by the desktop UI and pipeline."""
from __future__ import annotations

import json
import logging
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any


_LOG = logging.getLogger(__name__)


def load_json(
    path: Path,
    fallback: Any,
    *,
    label: str,
    validate: Callable[[Any], bool] | None = None,
) -> Any:
    """Load a JSON state file, preserving malformed data before fallback.

    Missing files are normal on first launch. Existing files that cannot be
    parsed or fail validation are copied beside the original with a unique
    ``.corrupt-*`` suffix so the user can recover or inspect them later.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if validate is not None and not validate(data):
            raise ValueError("unexpected JSON shape")
        return data
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError, TypeError) as exc:
        backup = path.with_name(f"{path.name}.corrupt-{uuid.uuid4().hex[:12]}")
        try:
            if path.is_file():
                shutil.copy2(path, backup)
        except OSError as backup_exc:
            _LOG.warning("Could not preserve corrupt %s file %s: %s", label, path, backup_exc)
        else:
            _LOG.warning("Invalid %s file %s; preserved as %s (%s)", label, path, backup, exc)
        return fallback
