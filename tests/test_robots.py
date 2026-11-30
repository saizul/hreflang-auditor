import asyncio

import pytest

from hreflang_auditor.robots import MAX_BYTES, RobotsCache, RobotsRules, normalize_path, product_token


def make(responses):
    calls = []

    async def fetch(url):
        calls.append(url)
        await asyncio.sleep(0)
        return responses[url]

    return fetch, calls


def run(coro):
    return asyncio.run(coro)


def test_rules_are_applied_and_cached():
    fetch, calls = make({"https://a.com/robots.txt": (200, "User-agent: *\nDisallow: /private/\n")})
    cache = RobotsCache(fetch, "hreflang-auditor")

    async def go():
        results = await asyncio.gather(
            cache.allowed("https://a.com/en/"),
            cache.allowed("https://a.com/private/x"),
            cache.allowed("https://a.com/de/"),
        )
        return results

    assert run(go()) == [True, False, True]
    assert calls == ["https://a.com/robots.txt"]


def test_agent_specific_group():
    body = "User-agent: hreflang-auditor\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
    fetch, _ = make({"https://a.com/robots.txt": (200, body)})
    assert run(RobotsCache(fetch, "hreflang-auditor").allowed("https://a.com/x")) is False
    fetch, _ = make({"https://a.com/robots.txt": (200, body)})
    assert run(RobotsCache(fetch, "otherbot").allowed("https://a.com/x")) is True


def test_4xx_allows_everything():
    fetch, _ = make({"https://a.com/robots.txt": (404, "")})
    cache = RobotsCache(fetch, "x")
    assert run(cache.allowed("https://a.com/anything")) is True
    assert "404" in run(cache.policy("https://a.com/")).reason


def test_5xx_and_network_errors_disallow_everything():
    fetch, _ = make({"https://a.com/robots.txt": (503, ""), "https://b.com/robots.txt": (None, "")})
    cache = RobotsCache(fetch, "x")
    assert run(cache.allowed("https://a.com/x")) is False
    assert run(cache.allowed("https://b.com/x")) is False


def test_origins_are_separate():
    fetch, calls = make(
        {
            "https://a.com/robots.txt": (200, "User-agent: *\nDisallow: /\n"),
            "https://a.com:8443/robots.txt": (200, ""),
            "http://a.com/robots.txt": (200, ""),
        }
    )
    cache = RobotsCache(fetch, "x")
    assert run(cache.allowed("https://a.com/x")) is False
    assert run(cache.allowed("https://a.com:8443/x")) is True
    assert run(cache.allowed("http://a.com/x")) is True
    assert len(calls) == 3


# -- RFC 9309 / Google matching ------------------------------------------------


def allowed(body, url, agent="hreflang-auditor"):
    return RobotsRules(body).can_fetch(agent, url)


def test_longest_match_wins_not_the_first():
    # urllib.robotparser stops at the first matching line and would block /en/.
    body = "User-agent: *\nDisallow: /\nAllow: /en/\n"
    assert allowed(body, "https://a.com/en/page") is True
    assert allowed(body, "https://a.com/de/page") is False
    body = "User-agent: *\nAllow: /shop/\nDisallow: /shop/cart\n"
    assert allowed(body, "https://a.com/shop/cart/1") is False
    assert allowed(body, "https://a.com/shop/item") is True


def test_allow_wins_a_tie():
    assert allowed("User-agent: *\nDisallow: /page\nAllow: /page\n", "https://a.com/page") is True


@pytest.mark.parametrize(
    ("rule", "url", "expected"),
    [
        ("/*.pdf$", "https://a.com/files/report.pdf", False),
        ("/*.pdf$", "https://a.com/files/report.pdf?dl=1", True),
        ("/*?sort=", "https://a.com/shop?sort=asc", False),
        ("/*?sort=", "https://a.com/shop?page=2", True),
        ("/fr/*/print", "https://a.com/fr/article/print", False),
        ("/fr/*/print", "https://a.com/fr/print", True),
        ("/a$b", "https://a.com/a$b", False),  # '$' in the middle is literal
        ("/a$b", "https://a.com/ab", True),
        ("/search*", "https://a.com/search/x", False),  # trailing '*' is implied anyway
        ("/%7euser", "https://a.com/~user/page", False),
        ("/~user", "https://a.com/%7Euser/page", False),
        ("/café", "https://a.com/caf%C3%A9/menu", False),
        ("/caf%c3%a9", "https://a.com/café/menu", False),
        ("/private", "https://a.com/Private", True),  # paths are case-sensitive
    ],
)
def test_wildcards_anchors_and_encoding(rule, url, expected):
    assert allowed(f"User-agent: *\nDisallow: {rule}\n", url) is expected


def test_groups_for_the_same_agent_are_merged_and_star_is_only_a_fallback():
    body = (
        "User-agent: *\nDisallow: /star-only/\n\n"
        "User-agent: Googlebot\nDisallow: /a/\n\n"
        "User-agent: googlebot\nDisallow: /b/\n"
    )
    for agent in ("Googlebot", "Googlebot/2.1 (+http://www.google.com/bot.html)"):
        assert allowed(body, "https://a.com/a/x", agent) is False
        assert allowed(body, "https://a.com/b/x", agent) is False
        assert allowed(body, "https://a.com/star-only/x", agent) is True
    assert allowed(body, "https://a.com/star-only/x", "otherbot") is False
    assert allowed(body, "https://a.com/a/x", "otherbot") is True


def test_one_group_for_several_agents():
    body = "User-agent: Bingbot\nUser-agent: hreflang-auditor\nDisallow: /x\n"
    assert allowed(body, "https://a.com/x") is False
    assert allowed(body, "https://a.com/x", "otherbot") is True


def test_ignored_lines():
    body = (
        "\ufeffDisallow: /before-any-group\n"
        "User-agent: * # comment\n"
        "Disallow:\n"
        "Disallow: /a # trailing comment\n"
        "Sitemap: https://a.com/sitemap.xml\n"
        "nonsense line\n"
    )
    assert allowed(body, "https://a.com/before-any-group") is True
    assert allowed(body, "https://a.com/a") is False
    assert allowed(body, "https://a.com/b") is True


def test_robots_txt_itself_is_always_allowed():
    assert allowed("User-agent: *\nDisallow: /\n", "https://a.com/robots.txt") is True
    assert allowed("User-agent: *\nDisallow: /\n", "https://a.com/robots.txt.bak") is False


def test_content_after_500_kib_is_ignored():
    filler = "# " + "x" * (MAX_BYTES + 10) + "\n"
    assert allowed("User-agent: *\n" + filler + "Disallow: /\n", "https://a.com/x") is True


def test_cache_uses_the_rfc_matcher():
    body = "User-agent: *\nDisallow: /\nAllow: /en/\n"
    fetch, _ = make({"https://a.com/robots.txt": (200, body)})
    cache = RobotsCache(fetch, "hreflang-auditor")
    assert run(cache.allowed("https://a.com/en/")) is True
    assert run(cache.allowed("https://a.com/de/")) is False


def test_helpers():
    assert product_token("Googlebot/2.1 (+http://www.google.com/bot.html)") == "googlebot"
    assert product_token(" * ") == "*"
    assert product_token("/x") == ""
    assert normalize_path("/a%2fb%41 c/é") == "/a%2FbA%20c/%C3%A9"
    assert normalize_path("/100%") == "/100%"
