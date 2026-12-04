"""Abbreviations and path words must not become fake github.com/<a>/<b> links."""

from __future__ import annotations

import pytest

from app.services.resources import extract_github_slugs, harvest_resources


@pytest.mark.parametrize(
    "text",
    [
        "Build pipelines with CI/CD on one platform",
        "github.com\nCI/CD and TCP/IP basics, I/O and B2B/B2C",
        "Hello World\nmaster / README",
        "branch master/README and main/docs",
    ],
)
def test_abbreviations_and_path_words_are_not_links(text):
    assert extract_github_slugs(text) == []
    urls = [li["url"] for li in harvest_resources(text).links]
    assert not any(u.rstrip("/").endswith(("/CI/CD", "/master/README", "/TCP/IP", "/I/O")) for u in urls)
    assert not any("github.com/master" in u or "github.com/main/" in u for u in urls)


def test_real_slugs_still_extracted():
    text = "Try octocat/Hello-World and anthropics/claude-code, also https://github.com/Ixollozi/Chronicum"
    urls = {li["url"] for li in harvest_resources(text).links}
    assert "https://github.com/octocat/Hello-World" in urls
    assert "https://github.com/anthropics/claude-code" in urls
    assert any(u.startswith("https://github.com/Ixollozi/Chronicum") for u in urls)
