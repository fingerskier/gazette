"""Keyed sources: secrets.env, key redaction in errors, title relevance, keyed searchers."""

from __future__ import annotations

import os

import httpx
import pytest

from gazette import config as cfg
from gazette import credentials, search, sources
from gazette.models import Item


def test_secrets_file_fills_env_without_overriding(tmp_path, monkeypatch):
    monkeypatch.setenv("ALREADY_SET", "from-env")
    monkeypatch.delenv("FROM_FILE", raising=False)
    path = tmp_path / "secrets.env"
    path.write_text("# comment\nFROM_FILE='abc123'\nALREADY_SET=from-file\n\nexport OTHER_ONE=x1\n")
    path.chmod(0o600)
    try:
        loaded = credentials.load_file(tmp_path)
        assert loaded == ["FROM_FILE", "OTHER_ONE"]
        assert credentials.resolve("env:FROM_FILE") == "abc123"
        assert os.environ["ALREADY_SET"] == "from-env"
    finally:
        os.environ.pop("FROM_FILE", None)
        os.environ.pop("OTHER_ONE", None)


def test_secrets_file_readable_by_others_warns(tmp_path, capsys):
    (tmp_path / "secrets.env").write_text("")
    (tmp_path / "secrets.env").chmod(0o644)
    credentials.load_file(tmp_path)
    assert "chmod 600" in capsys.readouterr().err


def test_a_failed_keyed_request_never_reports_the_key(monkeypatch):
    monkeypatch.setenv("T_KEY", "sEcReT-KeY-12345")
    src = cfg.parse_sources({"sources": [{"id": "fred", "kind": "fred", "secret": "env:T_KEY"}]})[0]
    client = sources.make_client(httpx.MockTransport(lambda r: httpx.Response(500, text="boom")))
    items, errors = search.run("inflation", [], client, 5, sources=[src])
    assert items == [] and "fred" in errors
    assert "sEcReT" not in errors["fred"].lower() and "secret-key" not in errors["fred"].lower()
    assert "<secret>" in errors["fred"]
    assert credentials.redact("echo SECRET-KEY-12345 back", "sEcReT-KeY-12345") == "echo <secret> back"


def test_keyed_kinds_need_a_secret_and_may_be_declared_public():
    with pytest.raises(cfg.ConfigError, match="needs an API key"):
        cfg.parse_sources({"sources": [{"id": "g", "kind": "govinfo"}]})
    public, private = cfg.parse_sources({"sources": [
        {"id": "g", "kind": "govinfo", "secret": "env:K", "private": False},
        {"id": "p", "kind": "rss", "url": "https://x.test/feed", "secret": "env:K"}]})
    assert public.private is False and public.item_kind == "primary"
    assert private.private is True


def test_titled_keeps_on_topic_titles_best_first():
    items = [Item("s", f"https://x.test/{n}", t, "", "P", None) for n, t in enumerate([
        "Window covering cord requirements", "Modification to work requirements for SNAP recipients",
        "Unrelated appropriations act"])]
    kept = search.titled(items, "SNAP work requirements")
    assert [i.title for i in kept] == ["Modification to work requirements for SNAP recipients"]
    assert search.titled(items[:1], "vouchers") == []


def test_fred_reports_the_latest_value_and_openstates_skips_off_topic_bills(monkeypatch):
    monkeypatch.setenv("T_KEY", "k-123456")

    def h(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/series/search"):
            return httpx.Response(200, json={"seriess": [{
                "id": "HOUS448URN", "title": "Unemployment Rate in Houston", "units_short": "%",
                "frequency": "Monthly", "seasonal_adjustment_short": "NSA", "observation_start": "1990-01-01",
                "observation_end": "2099-10-01", "last_updated": "2026-12-02 08:01:03-06"}]})
        if path.endswith("/series/observations"):
            return httpx.Response(200, json={"observations": [{"date": "2026-10-01", "value": "4.6"}]})
        assert request.headers["X-API-KEY"] == "k-123456"
        return httpx.Response(200, json={"results": [
            {"identifier": "HB 1", "title": "Relating to education savings accounts.", "session": "90R",
             "openstates_url": "https://openstates.org/tx/bills/90R/HB1/", "latest_action_date": "2026-11-20",
             "latest_action_description": "Filed", "jurisdiction": {"name": "Texas"}},
            {"identifier": "HR 4", "title": "Adopting the House rules for Texas.", "session": "90R",
             "openstates_url": "https://openstates.org/tx/bills/90R/HR4/", "latest_action_date": "2026-11-20",
             "latest_action_description": "Filed", "jurisdiction": {"name": "Texas"}}]})
    client = sources.make_client(httpx.MockTransport(h))
    srcs = cfg.parse_sources({"sources": [
        {"id": "fred", "kind": "fred", "secret": "env:T_KEY"},
        {"id": "txleg", "kind": "openstates", "secret": "env:T_KEY"}]})
    items, errors = search.run("Texas education savings accounts", [], client, 5, sources=srcs)
    assert errors == {}
    fred = next(i for i in items if i.source_id == "fred")
    assert fred.kind == "data" and fred.summary.startswith("Latest: 4.6 (%) for 2026-10-01")
    assert fred.url == "https://fred.stlouisfed.org/series/HOUS448URN"
    bills = [i.title for i in items if i.source_id == "txleg"]
    assert bills == ["HB 1: Relating to education savings accounts."]
