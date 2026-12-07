"""Locate the user directory and keep it out of the (public) engine repository.

Everything private -- sources, interests, credentials references, the item
store and rendered editions -- lives in the user directory. The engine repo
only ever holds code and generic examples.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_HOME = "GAZETTE_HOME"
DEFAULT_HOME = Path("~/.config/gazette")


class UserDirError(RuntimeError):
    pass


def engine_root() -> Path | None:
    """Return the engine's source checkout root, or None when installed as a package."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        pyproject = parent / "pyproject.toml"
        if pyproject.is_file() and 'name = "gazette"' in pyproject.read_text(encoding="utf-8"):
            return parent
    return None


def user_dir(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the user directory: explicit arg > $GAZETTE_HOME > ~/.config/gazette."""
    raw = explicit or os.environ.get(ENV_HOME) or DEFAULT_HOME
    path = Path(raw).expanduser().resolve()
    check_outside_engine(path)
    return path


def check_outside_engine(path: Path) -> None:
    root = engine_root()
    if root is None:
        return
    if path == root or root in path.parents:
        raise UserDirError(
            f"user directory {path} is inside the engine checkout {root}; "
            "private configuration must live outside the public repository"
        )


def state_dir(home: Path) -> Path:
    d = home / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d
