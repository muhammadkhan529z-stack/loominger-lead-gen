"""Polite, rate-limited website fetcher with retry/backoff and optional JS fallback."""

from __future__ import annotations

import logging
import random
import time
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from leadgen.config import AppConfig
from leadgen.crawler.robots import RobotsGuard
from leadgen.models import PageSnapshot

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})


def _visible_text_length(html: str) -> int:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return len(" ".join(soup.get_text(" ", strip=True).split()))


class PoliteFetcher:
    """Fetches up to N pages per domain obeying robots.txt, delays, and backoff."""

    def __init__(self, config: AppConfig, *, js_fallback: bool = False) -> None:
        self.config = config
        c = config.crawler
        self.user_agent: str = str(c.get("user_agent", "LoomingerLeadGen/0.1"))
        self.delay_min: float = float(c.get("delay_min_seconds", 1.0))
        self.delay_max: float = float(c.get("delay_max_seconds", 2.0))
        self.max_pages: int = min(int(c.get("max_pages_per_site", 7)), 7)
        self.timeout_s: float = float(c.get("timeout_seconds", 15.0))
        self.max_retries: int = int(c.get("max_retries", 3))
        self.backoff_base: float = float(c.get("backoff_base_seconds", 1.5))
        self.min_static_text_chars: int = int(c.get("min_static_text_chars", 200))
        self.crawl_paths: list[str] = list(
            c.get(
                "crawl_paths",
                ["/", "/contact", "/contact-us", "/about", "/about-us", "/team", "/our-team"],
            )
        )[: self.max_pages]

        self.js_fallback = js_fallback
        self._playwright_missing_warned = False
        self._last_request_ts: dict[str, float] = {}
        self.robots = RobotsGuard(self.user_agent, timeout_seconds=min(self.timeout_s, 10.0))

    def _wait_for_domain_slot(self, domain: str, min_delay: float | None = None) -> None:
        target_delay = random.uniform(self.delay_min, self.delay_max)
        if min_delay is not None:
            target_delay = max(target_delay, min_delay)

        last_ts = self._last_request_ts.get(domain)
        if last_ts is not None:
            elapsed = time.monotonic() - last_ts
            if elapsed < target_delay:
                time.sleep(target_delay - elapsed)
        self._last_request_ts[domain] = time.monotonic()

    def _get_with_backoff(
        self, client: httpx.Client, domain: str, url: str, min_delay: float | None
    ) -> tuple[httpx.Response | None, float, str]:
        last_err = ""
        for attempt in range(self.max_retries + 1):
            self._wait_for_domain_slot(domain, min_delay=min_delay)
            t0 = time.perf_counter()
            try:
                resp = client.get(url, timeout=self.timeout_s, follow_redirects=True)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if resp.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                    wait = self.backoff_base ** (attempt + 1)
                    logger.debug("Retryable %s for %s; sleeping %.1fs", resp.status_code, url, wait)
                    time.sleep(wait)
                    continue
                return resp, elapsed_ms, ""
            except httpx.HTTPError as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    wait = self.backoff_base ** (attempt + 1)
                    time.sleep(wait)
                    continue
        return None, 0.0, last_err

    def _render_with_playwright(self, url: str) -> tuple[str, float] | None:
        """Optional JS rendering fallback when static HTML has almost no text."""
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError:
            if not self._playwright_missing_warned:
                logger.warning(
                    "--js-fallback requested, but Playwright is not installed. "
                    "Install optional extra `uv sync --extra js` to enable it."
                )
                self._playwright_missing_warned = True
            return None

        t0 = time.perf_counter()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(user_agent=self.user_agent)
                page.goto(url, wait_until="networkidle", timeout=int(self.timeout_s * 1000))
                html = page.content()
                browser.close()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return html, elapsed_ms
        except Exception as exc:
            logger.debug("Playwright fallback failed for %s: %s", url, exc)
            return None

    def fetch_site(
        self, website: str, domain: str
    ) -> tuple[list[PageSnapshot], str, str]:
        """Crawl up to max_pages for a business domain.

        Returns (snapshots, status, error_message).
        Status is one of: 'ok', 'robots_blocked', 'failed', 'no_pages'.
        """
        snapshots: list[PageSnapshot] = []
        seen_final_urls: set[str] = set()
        requests_made = 0
        robots_blocked_count = 0
        last_error = ""

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

        with httpx.Client(headers=headers) as client:
            base_url = website.rstrip("/")
            parsed_base = urlparse(base_url)
            origin = f"{parsed_base.scheme}://{parsed_base.netloc}"

            for idx, rel_path in enumerate(self.crawl_paths):
                if requests_made >= self.max_pages:
                    break

                target_url = origin if rel_path == "/" else urljoin(f"{origin}/", rel_path.lstrip("/"))

                if not self.robots.can_fetch(client, target_url):
                    robots_blocked_count += 1
                    logger.debug("Blocked by robots.txt: %s", target_url)
                    continue

                robots_delay = self.robots.crawl_delay(client, target_url)
                requests_made += 1
                resp, elapsed_ms, err = self._get_with_backoff(
                    client, domain, target_url, min_delay=robots_delay
                )

                # If HTTPS homepage fails at transport/TLS level, fall back once to HTTP
                if resp is None and idx == 0 and origin.startswith("https://"):
                    http_origin = "http://" + origin[len("https://") :]
                    http_target = http_origin if rel_path == "/" else urljoin(f"{http_origin}/", rel_path.lstrip("/"))
                    if self.robots.can_fetch(client, http_target):
                        resp, elapsed_ms, err = self._get_with_backoff(
                            client, domain, http_target, min_delay=robots_delay
                        )
                        if resp is not None:
                            origin = http_origin

                if resp is None:
                    last_error = err
                    # Stop early if the homepage itself is unreachable
                    if idx == 0:
                        return [], "failed", last_error
                    continue

                if resp.status_code >= 400:
                    last_error = f"HTTP {resp.status_code}"
                    if idx == 0 and resp.status_code >= 500:
                        return [], "failed", last_error
                    continue

                content_type = resp.headers.get("content-type", "").lower()
                if "html" not in content_type and "text" not in content_type:
                    continue

                final_url = str(resp.url)
                if final_url in seen_final_urls:
                    continue
                seen_final_urls.add(final_url)

                html = resp.text
                size_kb = len(resp.content) / 1024.0
                used_js = False

                if self.js_fallback and _visible_text_length(html) < self.min_static_text_chars:
                    self._wait_for_domain_slot(domain, min_delay=robots_delay)
                    rendered = self._render_with_playwright(final_url)
                    if rendered is not None:
                        html, js_ms = rendered
                        elapsed_ms = max(elapsed_ms, js_ms)
                        size_kb = max(size_kb, len(html.encode("utf-8")) / 1024.0)
                        used_js = True

                snapshots.append(
                    PageSnapshot(
                        url=target_url,
                        final_url=final_url,
                        status_code=resp.status_code,
                        html=html,
                        load_time_ms=round(elapsed_ms, 1),
                        size_kb=round(size_kb, 1),
                        used_js_fallback=used_js,
                    )
                )

        if snapshots:
            return snapshots, "ok", ""
        if robots_blocked_count > 0 and requests_made == 0:
            return [], "robots_blocked", "All candidate paths disallowed by robots.txt"
        return [], "no_pages", last_error or "No HTML pages returned 200 OK"
