"""
Desktop config endpoint tests — verifies runtime configurability.
"""
import pytest


async def test_desktop_config_returns_defaults(client):
    r = await client.get("/v1/config/desktop")
    assert r.status_code == 200
    d = r.json()
    assert d["chunk_interval_seconds"] == 30
    assert d["chunk_max_batch_size"] == 500
    assert d["api_version"] == "1.0"


async def test_desktop_config_reflects_changed_setting(client, monkeypatch):
    """
    Changing the env var (and restarting) propagates to desktop clients
    without a code deploy. This test verifies the endpoint reads from settings.
    """
    from app import config as cfg
    monkeypatch.setattr(cfg.settings, "chunk_interval_seconds", 60)

    r = await client.get("/v1/config/desktop")
    assert r.json()["chunk_interval_seconds"] == 60


async def test_desktop_config_max_batch_size_configurable(client, monkeypatch):
    from app import config as cfg
    monkeypatch.setattr(cfg.settings, "chunk_max_batch_size", 200)

    r = await client.get("/v1/config/desktop")
    assert r.json()["chunk_max_batch_size"] == 200
