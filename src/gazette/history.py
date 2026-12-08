"""Version the user's settings: commit each saved change, then push it in the background.

Active only when the user directory is a git repository, so a plain directory keeps working
exactly as before. Only sources.yaml and profile.yaml are ever staged; secrets.env, state/
and editions/ are left alone whatever .gitignore says. Failures never block a save: they are
appended to state/history.log.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

TRACKED = ("sources.yaml", "profile.yaml")


def _sources_by_id(data: dict | None) -> dict[str, dict]:
    return {str(s.get("id")): s for s in (data or {}).get("sources") or [] if isinstance(s, dict)}


def describe(old_sources: dict | None, new_sources: dict | None,
             old_profile: dict | None, new_profile: dict | None) -> str:
    """A one-line account of what changed between two versions of the settings."""
    parts: list[str] = []
    old, new = _sources_by_id(old_sources), _sources_by_id(new_sources)
    added = [i for i in new if i not in old]
    removed = [i for i in old if i not in new]
    changed = [i for i in new if i in old and new[i] != old[i]]
    if added:
        parts.append("add source " + ", ".join(added))
    if removed:
        parts.append("remove source " + ", ".join(removed))
    for sid in changed[:3]:
        keys = sorted(k for k in set(old[sid]) | set(new[sid]) if old[sid].get(k) != new[sid].get(k))
        bits = []
        for k in keys:
            v = new[sid].get(k)
            if k not in new[sid]:
                bits.append(f"{k}=default")
            else:
                bits.append(f"{k}={v}" if isinstance(v, (bool, int, float, str)) and len(str(v)) < 30 else k)
        parts.append(f"{sid}: " + ", ".join(bits))
    if len(changed) > 3:
        parts.append(f"{len(changed) - 3} more sources edited")
    if [s.get("id") for s in (old_sources or {}).get("sources") or []] != \
            [s.get("id") for s in (new_sources or {}).get("sources") or []] and not (added or removed):
        parts.append("reorder sources")
    op, np_ = old_profile or {}, new_profile or {}
    for key in sorted(set(op) | set(np_)):
        if op.get(key) == np_.get(key):
            continue
        if isinstance(op.get(key), dict) and isinstance(np_.get(key), dict):
            subs = sorted(k for k in set(op[key]) | set(np_[key]) if op[key].get(k) != np_[key].get(k))
            parts.append(f"{key}: " + ", ".join(subs))
        else:
            parts.append(f"{key} changed")
    return "; ".join(parts) or "settings edited"


def _git(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(home), *args], capture_output=True, text=True, timeout=30)


def _log(home: Path, message: str) -> None:
    log = home / "state" / "history.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} {message}\n")


def record(home: Path, summary: str, push: bool = True) -> str | None:
    """Commit the settings files if they changed; push in the background. Returns the commit
    hash, or None when there was nothing to commit or the directory is not versioned."""
    if not (home / ".git").exists():
        return None
    try:
        names = [n for n in TRACKED if (home / n).exists()]
        _git(home, "add", "--", *names)
        if _git(home, "diff", "--cached", "--quiet", "--", *names).returncode == 0:
            return None
        subject = summary if len(summary) <= 72 else summary[:69] + "..."
        body = [] if subject == summary else ["-m", summary]
        done = _git(home, "commit", "-q", "-m", f"desk: {subject}", *body, "--", *names)
        if done.returncode != 0:
            _log(home, f"commit failed: {done.stderr.strip()[:300]}")
            return None
        sha = _git(home, "rev-parse", "--short", "HEAD").stdout.strip()
        if push and _git(home, "rev-parse", "--abbrev-ref", "@{upstream}").returncode == 0:
            log = (home / "state" / "history.log")
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as out:
                # Detached, so neither a desk request nor a CLI command waits on the network;
                # serialized with flock, so quick successive saves push in order and the last
                # push always carries the newest commit.
                push_cmd = ["git", "-C", str(home), "push", "-q"]
                if shutil.which("flock"):
                    push_cmd = ["flock", str(home / "state" / "push.lock"), *push_cmd]
                subprocess.Popen(push_cmd, stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
        return sha
    except (OSError, subprocess.SubprocessError) as exc:
        _log(home, f"history error: {exc}")
        return None


def changes(home: Path, limit: int = 20) -> list[dict[str, Any]]:
    """Recent settings commits, newest first (for the desk)."""
    if not (home / ".git").exists():
        return []
    out = _git(home, "log", f"-{limit}", "--format=%h%x1f%cI%x1f%s", "--", *TRACKED)
    rows = []
    for line in out.stdout.splitlines():
        sha, when, subject = (line.split("\x1f") + ["", ""])[:3]
        rows.append({"sha": sha, "when": when, "subject": subject.removeprefix("desk: ")})
    return rows
