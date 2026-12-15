from __future__ import annotations

import pytest

from app.config import Settings, get_settings

# Hostnames tests use with mocked transports; SSRF tests override `resolve_host` themselves.
_FAKE_PUBLIC_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def _isolate_settings_from_dotenv(monkeypatch: pytest.MonkeyPatch):
    """Prevent tests from accidentally reading the developer's live .env file."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _offline_dns_and_no_rate_limit(monkeypatch: pytest.MonkeyPatch):
    """Keep the suite offline (SSRF guard resolves hosts) and free of cross-test rate limits."""
    from app import net_safety
    from app.security_middleware import reset_rate_limits
    from app.services.auth import reset_auth_rate_limits

    from app.pipelines.youtube import reset_browser_cookies_pause
    from app.search.embeddings import reset_google_embed_pause

    monkeypatch.setattr(net_safety, "resolve_host", lambda host, port: {_FAKE_PUBLIC_IP})
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    reset_rate_limits()
    reset_auth_rate_limits()
    reset_google_embed_pause()
    reset_browser_cookies_pause()
    yield
    reset_rate_limits()
    reset_auth_rate_limits()
    reset_google_embed_pause()
    reset_browser_cookies_pause()
