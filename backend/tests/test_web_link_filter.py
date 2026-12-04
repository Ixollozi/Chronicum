"""Service-link filtering before verify_links: page chrome out, real article links stay."""

from __future__ import annotations

import pytest

from app.pipelines.web_reader import (
    _clean_text,
    filter_service_links,
    is_service_url,
    strip_service_markdown,
)
from app.services.resources import harvest_resources

JUNK = [
    "https://github.com/login?return_to=https%3A%2F%2Fgithub.com%2Foctocat%2FHello-World",
    "https://github.com/signup?ref_cta=Sign+up&return_to=https%3A%2F%2Fgithub.com%2Foctocat",
    "https://github.githubassets.com/assets/light-3ee16b3ea60adc77.css",
    "https://github.githubassets.com/assets/core-f76ea97a310c9385.js",
    "https://github.githubassets.com/assets/social-card-default.webp",
    "https://github.githubassets.com/assets/mona-loading-dimmed.png",
    "https://avatars.githubusercontent.com/u/583231?s=60&v=4",
    "https://github.com/platform",
    "https://github.com/pricing",
    "https://github.com/features/copilot",
    "https://github.com/enterprise",
    "https://github.com/octocat/Hello-World/stargazers",
    "https://github.com/octocat/Hello-World/forks",
    "https://github.com/octocat/Hello-World/issues",
    "https://github.com/octocat/Hello-World#start-of-content",
    "https://docs.github.com/en",
    "https://docs.github.com/site-policy/github-terms/github-terms-of-service",
    "https://www.google-analytics.com/g/collect?v=2",
    "https://www.googletagmanager.com/gtm.js?id=GTM-XXXX",
    "https://mc.yandex.ru/metrika/tag.js",
    "https://example.com/static/fonts/inter.woff2",
    "https://example.com/app.min.js",
    "https://example.com/login?next=/dashboard&return_to=%2Fdashboard",
    "https://example.com/signup",
    "https://cdn.example.com/hero.jpg",
    "javascript:void(0)",
]

REAL = [
    "https://github.com/octocat/Spoon-Knife",
    "https://github.com/octocat/Hello-World/issues/12",
    "https://github.com/octocat/Hello-World/blob/master/README",
    "https://github.com/octocat",
    "https://git-scm.com/docs/git-commit",
    "https://example.com/blog/how-we-built-it",
    "https://example.com/pricing",
    "https://example.com/files/report.pdf",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://habr.com/ru/articles/123456/",
]


@pytest.mark.parametrize("url", JUNK)
def test_service_urls_are_detected(url):
    assert is_service_url(url) is True


@pytest.mark.parametrize("url", REAL)
def test_real_article_links_are_kept(url):
    assert is_service_url(url) is False


def test_filter_service_links_handles_dicts_strings_and_odd_items():
    items = [
        {"url": JUNK[0], "title": "Sign in"},
        {"url": REAL[0], "title": "Spoon-Knife", "source": "llm"},
        {"href": JUNK[2]},
        REAL[4],
        JUNK[7],
        None,
        42,
        {"title": "no url"},
    ]
    out = filter_service_links(items)
    assert out == [items[1], items[3]]


def test_strip_service_markdown_keeps_anchor_text_and_real_links():
    md = (
        "[Skip to content](https://github.com/octocat/Hello-World#start-of-content)\n"
        "[Sign in](https://github.com/login?return_to=https%3A%2F%2Fgithub.com%2Foctocat)\n"
        "![Mona](https://github.githubassets.com/assets/mona.webp)\n"
        "Read the [commit docs](https://git-scm.com/docs/git-commit) and the "
        "[example](https://example.com/blog/how-we-built-it).\n"
        "![diagram](https://example.com/files/diagram.png)\n"
    )
    out = strip_service_markdown(md)
    assert "login?return_to" not in out
    assert "githubassets.com" not in out
    assert "start-of-content" not in out
    assert "Sign in" in out and "Skip to content" in out
    assert "[commit docs](https://git-scm.com/docs/git-commit)" in out
    assert "[example](https://example.com/blog/how-we-built-it)" in out
    assert "![diagram](https://example.com/files/diagram.png)" in out


def test_clean_text_strips_chrome_links_so_harvest_does_not_collect_them():
    chrome = "\n".join(f"[x]({u})" for u in JUNK if u.startswith("http"))
    article = (
        "Hello World\n\nMy first repository.\n\n"
        "See [Spoon-Knife](https://github.com/octocat/Spoon-Knife) and "
        "[git docs](https://git-scm.com/docs/git-commit).\n\n" + chrome
    )
    before = harvest_resources(article).links
    after = filter_service_links(harvest_resources(_clean_text(article)).links)
    urls = {li["url"].rstrip("/") for li in after}
    assert len(before) >= 20
    assert len(after) <= 3
    assert "https://github.com/octocat/Spoon-Knife" in urls
    assert "https://git-scm.com/docs/git-commit" in urls
