"""Per-domain robots.txt fetcher and cache using stdlib urllib.robotparser."""

from __future__ import annotations

import logging
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

logger = logging.getLogger(__name__)


class RobotsGuard:
    """Caches robots.txt policies per origin and enforces can_fetch/crawl-delay."""

    def __init__(self, user_agent: str, timeout_seconds: float = 10.0) -> None:
        self.user_agent = user_agent
        self.timeout_seconds = timeout_seconds
        self._cache: dict[str, RobotFileParser] = {}

    def _get_parser(self, client: httpx.Client, url: str) -> RobotFileParser:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}".lower()
        if origin in self._cache:
            return self._cache[origin]

        rp = RobotFileParser()
        robots_url = f"{origin}/robots.txt"
        rp.set_url(robots_url)

        try:
            resp = client.get(
                robots_url,
                timeout=self.timeout_seconds,
                follow_redirects=True,
            )
            if resp.status_code == 200:
                rp.parse(resp.text.splitlines())
            elif resp.status_code in {401, 403}:
                rp.disallow_all = True
            else:
                rp.allow_all = True
        except httpx.HTTPError as exc:
            logger.debug("robots.txt unavailable for %s (%s); defaulting allow", origin, exc)
            rp.allow_all = True

        self._cache[origin] = rp
        return rp

    def can_fetch(self, client: httpx.Client, url: str) -> bool:
        """Return True if robots.txt allows fetching the target URL."""
        rp = self._get_parser(client, url)
        return rp.can_fetch(self.user_agent, url)

    def crawl_delay(self, client: httpx.Client, url: str) -> float | None:
        """Return robots.txt Crawl-delay if specified, else None."""
        rp = self._get_parser(client, url)
        delay = rp.crawl_delay(self.user_agent)
        return float(delay) if delay is not None else None
