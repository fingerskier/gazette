"""Resolve credential references. Config files name a secret; they never contain one.

Supported references:
    env:NAME      environment variable NAME, or NAME in <user dir>/secrets.env

secrets.env holds NAME=value lines (mode 600, outside any repository). It exists because a
scheduler may scrub secrets from the environment of the jobs it runs (Hermes cron does), so
a scheduled brief could not otherwise reach its keys. A real environment variable wins.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

SECRETS_FILE = "secrets.env"


class SecretError(RuntimeError):
    pass


def load_file(home: Path) -> list[str]:
    """Put NAME=value lines from <home>/secrets.env into the environment, without overriding
    variables already set. Returns the names loaded (never the values)."""
    path = home / SECRETS_FILE
    if not path.exists():
        return []
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"gazette: warning: {path} is readable by other users; chmod 600 it", file=sys.stderr)
    loaded = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip().strip("'\"")
        if name and value and name not in os.environ:
            os.environ[name] = value
            loaded.append(name)
    return loaded


def redact(text: str, *secrets: str | None) -> str:
    """Text with any of the given secret values blanked out (case-insensitively: some APIs
    echo a key back upper-cased)."""
    import re
    for s in secrets:
        if s and len(s) >= 6:
            text = re.sub(re.escape(s), "<secret>", text, flags=re.IGNORECASE)
    return text


def resolve(ref: str | None) -> str | None:
    if not ref:
        return None
    scheme, _, name = ref.partition(":")
    if scheme == "env" and name:
        value = os.environ.get(name)
        if value is None:
            raise SecretError(f"{name} is not set (environment or secrets.env)")
        return value
    raise SecretError(f"unsupported secret reference {ref!r} (use env:NAME)")


def fill(template: str, secret: str | None) -> str:
    """Substitute {secret} in a URL or header template."""
    if "{secret}" not in template:
        return template
    if secret is None:
        raise SecretError("template uses {secret} but the source declares no secret")
    return template.replace("{secret}", secret)
