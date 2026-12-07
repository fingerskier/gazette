"""Resolve credential references. Config files name a secret; they never contain one.

Supported references:
    env:NAME      environment variable NAME
"""

from __future__ import annotations

import os


class SecretError(RuntimeError):
    pass


def resolve(ref: str | None) -> str | None:
    if not ref:
        return None
    scheme, _, name = ref.partition(":")
    if scheme == "env" and name:
        value = os.environ.get(name)
        if value is None:
            raise SecretError(f"environment variable {name} is not set")
        return value
    raise SecretError(f"unsupported secret reference {ref!r} (use env:NAME)")


def fill(template: str, secret: str | None) -> str:
    """Substitute {secret} in a URL or header template."""
    if "{secret}" not in template:
        return template
    if secret is None:
        raise SecretError("template uses {secret} but the source declares no secret")
    return template.replace("{secret}", secret)
