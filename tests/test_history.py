"""Settings history: each save is committed (and pushed) when the user dir is a git repo."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from gazette import history, settings

SOURCES = "sources:\n  - {id: a, kind: rss, url: 'https://a.test/feed'}\n  - {id: b, kind: rss, url: 'https://b.test/feed'}\n"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


def versioned_home(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    home = tmp_path / "home"
    home.mkdir()
    (home / "sources.yaml").write_text(SOURCES)
    (home / "profile.yaml").write_text("editions:\n  morning: {window_hours: 14}\n")
    (home / "secrets.env").write_text("K=v\n")
    git(home, "init", "-q", "-b", "main")
    git(home, "config", "user.email", "t@test")
    git(home, "config", "user.name", "t")
    git(home, "add", "sources.yaml", "profile.yaml")
    git(home, "commit", "-qm", "init")
    git(home, "remote", "add", "origin", str(remote))
    git(home, "push", "-qu", "origin", "main")
    return home, remote


def test_describe_names_what_changed():
    old = {"sources": [{"id": "a", "enabled": True}, {"id": "b"}]}
    new = {"sources": [{"id": "a", "enabled": False}, {"id": "c"}]}
    assert history.describe(old, new, {"editions": {"morning": 1}}, {"editions": {"morning": 2}}) == \
        "add source c; remove source b; a: enabled=False; editions: morning"
    assert history.describe(old, old, {}, {}) == "settings edited"
    assert history.describe({"sources": [{"id": "a", "enabled": False}]}, {"sources": [{"id": "a"}]}, {}, {}) == \
        "a: enabled=default"


def test_a_save_is_committed_and_pushed(tmp_path):
    home, remote = versioned_home(tmp_path)
    ed = settings.Editor(home)
    ed.update_source("b", {"enabled": False})
    ed.save()
    assert git(home, "log", "-1", "--format=%s").strip() == "desk: b: enabled=False"
    assert git(home, "status", "--porcelain", "--", "sources.yaml") == ""
    assert "secrets.env" not in git(home, "ls-files")
    for _ in range(50):  # the push runs detached
        if git(remote, "log", "-1", "--format=%s", "main").strip() == "desk: b: enabled=False":
            break
        time.sleep(0.1)
    else:
        raise AssertionError("push did not reach the remote")
    assert history.changes(home)[0]["subject"] == "b: enabled=False"

    ed = settings.Editor(home)
    ed.save()  # nothing changed: no new commit
    assert git(home, "rev-list", "--count", "HEAD").strip() == "2"

    for n in range(4):  # quick successive saves: the remote must end at the newest commit
        ed = settings.Editor(home)
        ed.update_source("a", {"enabled": n % 2 == 1})
        ed.save()
    head = git(home, "rev-parse", "HEAD").strip()
    for _ in range(100):
        if git(remote, "rev-parse", "main").strip() == head:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("remote is behind after successive saves")


def test_an_unversioned_home_is_left_alone(tmp_path):
    (tmp_path / "sources.yaml").write_text(SOURCES)
    ed = settings.Editor(tmp_path)
    ed.update_source("a", {"enabled": False})
    ed.save()
    assert not (tmp_path / ".git").exists()
    assert history.changes(tmp_path) == []
