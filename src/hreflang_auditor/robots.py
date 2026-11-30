"""robots.txt handling with one cached parser per origin.

Rules are evaluated as RFC 9309 and Google describe them, not first-match as in
``urllib.robotparser``: every group that names the crawler's product token is
merged (the ``*`` group is the fallback), the longest matching rule wins, an
``allow`` wins a tie, ``*`` matches any run of characters and a trailing ``$``
anchors the end of the URL. Paths and URLs are compared after percent-encoding
normalisation, and ``/robots.txt`` itself is always allowed.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, List, Optional, Pattern, Tuple
from urllib.parse import urlsplit

from .urls import origin

#: ``fetch(url) -> (status, text)``; status is ``None`` on a network error.
RobotsFetcher = Callable[[str], Awaitable[Tuple[Optional[int], str]]]

#: Google ignores everything after the first 500 KiB of a robots.txt file.
MAX_BYTES = 500 * 1024

_TOKEN = re.compile(r"[A-Za-z_-]+")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_HEX = frozenset("0123456789abcdefABCDEF")


def product_token(value: str) -> str:
    """The lower-cased product token of a user-agent value (``*`` for the global group).

    ``Googlebot/2.1 (+http://...)`` becomes ``googlebot``; ``""`` means no valid token.
    """
    value = value.strip()
    if value == "*" or value.startswith("* "):
        return "*"
    match = _TOKEN.match(value)
    return match.group(0).lower() if match else ""


def normalize_path(path: str) -> str:
    """Percent-encoding normalisation for comparing rule paths and URLs (RFC 9309 2.2.2).

    Non-ASCII characters, controls and spaces are encoded as UTF-8 octets, the hex
    digits of escapes are upper-cased, and escapes of unreserved characters are
    decoded, so ``/%7euser`` and ``/~user`` compare equal. Other escapes are kept.
    """
    data = path.encode("utf-8")
    out: List[str] = []
    i = 0
    while i < len(data):
        byte = data[i]
        if byte == 0x25 and i + 2 < len(data) and chr(data[i + 1]) in _HEX and chr(data[i + 2]) in _HEX:
            char = chr(int(data[i + 1 : i + 3], 16))
            out.append(char if char in _UNRESERVED else "%" + data[i + 1 : i + 3].decode("ascii").upper())
            i += 3
            continue
        if byte >= 0x7F or byte <= 0x20:
            out.append(f"%{byte:02X}")
        else:
            out.append(chr(byte))
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class RobotsRule:
    allow: bool
    pattern: str  # normalised
    line: int
    regex: Pattern[str] = field(compare=False, repr=False)

    @classmethod
    def build(cls, allow: bool, path: str, line: int) -> RobotsRule:
        pattern = normalize_path(path)
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        regex = ".*".join(re.escape(part) for part in body.split("*")) + (r"\Z" if anchored else "")
        return cls(allow, pattern, line, re.compile(regex, re.DOTALL))

    @property
    def precedence(self) -> Tuple[int, bool]:
        """Longer patterns win; on equal length ``allow`` wins."""
        return (len(self.pattern), self.allow)

    def matches(self, path: str) -> bool:
        return self.regex.match(path) is not None


@dataclass
class _Group:
    tokens: List[str] = field(default_factory=list)
    rules: List[RobotsRule] = field(default_factory=list)


class RobotsRules:
    """A parsed robots.txt file, answering ``can_fetch(agent, url)``."""

    def __init__(self, text: str) -> None:
        self.groups: List[_Group] = []
        raw = text.encode("utf-8")
        if len(raw) > MAX_BYTES:
            text = raw[:MAX_BYTES].decode("utf-8", "ignore")
        current: Optional[_Group] = None
        seen_rule = False
        for number, line in enumerate(text.lstrip("\ufeff").splitlines(), 1):
            line = line.split("#", 1)[0]
            key, sep, value = line.partition(":")
            if not sep:
                continue
            key = key.strip().lower()
            value = value.strip()
            if key == "user-agent":
                if current is None or seen_rule:
                    current = _Group()
                    self.groups.append(current)
                    seen_rule = False
                token = product_token(value)
                if token:
                    current.tokens.append(token)
            elif key in ("allow", "disallow"):
                if current is None:
                    continue  # rules before the first user-agent line belong to no group
                seen_rule = True
                if value:  # an empty rule is ignored
                    current.rules.append(RobotsRule.build(key == "allow", value, number))

    def rules_for(self, agent: str) -> List[RobotsRule]:
        """The merged rules of every group for ``agent``, or of the ``*`` groups when none names it."""
        token = product_token(agent)
        named = [g for g in self.groups if token and token != "*" and token in g.tokens]
        chosen = named or [g for g in self.groups if "*" in g.tokens]
        return [rule for group in chosen for rule in group.rules]

    def decide(self, agent: str, url: str) -> Optional[RobotsRule]:
        """The deciding rule for ``url`` (longest match, allow on a tie), or ``None`` if none matches."""
        parts = urlsplit(url)
        path = normalize_path((parts.path or "/") + ("?" + parts.query if parts.query else ""))
        best: Optional[RobotsRule] = None
        for rule in self.rules_for(agent):
            # Patterns are ASCII after normalisation, so the length is the number of octets.
            if rule.matches(path) and (best is None or rule.precedence > best.precedence):
                best = rule
        return best

    def can_fetch(self, agent: str, url: str) -> bool:
        if (urlsplit(url).path or "/") == "/robots.txt":
            return True
        rule = self.decide(agent, url)
        return rule is None or rule.allow


class RobotsPolicy:
    """The parsed rules for one origin."""

    def __init__(self, parser: Optional[RobotsRules], allow_all: bool, reason: str = "") -> None:
        self.parser = parser
        self.allow_all = allow_all
        self.reason = reason

    def can_fetch(self, agent: str, url: str) -> bool:
        if self.parser is None:
            return self.allow_all
        return self.parser.can_fetch(agent, url)


class RobotsCache:
    """Fetch robots.txt once per origin and answer ``allowed(url)``.

    Status handling follows Google's documented behaviour: a 4xx response means
    there are no restrictions, while a 5xx response or a network failure means
    the whole origin is treated as disallowed.
    """

    def __init__(self, fetcher: RobotsFetcher, agent: str) -> None:
        self._fetcher = fetcher
        self._agent = agent
        self._policies: Dict[str, RobotsPolicy] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    async def policy(self, url: str) -> RobotsPolicy:
        key = origin(url)
        if key in self._policies:
            return self._policies[key]
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key not in self._policies:
                self._policies[key] = await self._load(key)
        return self._policies[key]

    async def allowed(self, url: str) -> bool:
        return (await self.policy(url)).can_fetch(self._agent, url)

    async def _load(self, key: str) -> RobotsPolicy:
        status, text = await self._fetcher(f"{key}/robots.txt")
        if status is None:
            return RobotsPolicy(None, allow_all=False, reason="robots.txt could not be fetched")
        if status >= 500:
            return RobotsPolicy(None, allow_all=False, reason=f"robots.txt returned {status}")
        if status >= 400:
            return RobotsPolicy(None, allow_all=True, reason=f"robots.txt returned {status}")
        return RobotsPolicy(RobotsRules(text), allow_all=True)
