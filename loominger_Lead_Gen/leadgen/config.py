"""Configuration loader and shared normalization helpers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"

GENERIC_EMAIL_PREFIXES: frozenset[str] = frozenset(
    {
        "info",
        "contact",
        "hello",
        "hi",
        "support",
        "sales",
        "admin",
        "office",
        "team",
        "help",
        "billing",
        "service",
        "services",
        "inquiries",
        "inquiry",
        "marketing",
        "jobs",
        "careers",
        "hr",
        "noreply",
        "no-reply",
        "webmaster",
        "dispatch",
        "quotes",
        "quote",
        "estimates",
        "appointments",
        "booking",
        "bookings",
        "reception",
        "frontdesk",
    }
)

DECISION_MAKER_TITLES: tuple[str, ...] = (
    "Chief Executive Officer",
    "Chief Operating Officer",
    "Chief Technology Officer",
    "Managing Director",
    "Co-Founder",
    "Founder",
    "President",
    "Owner",
    "CEO",
    "COO",
    "CTO",
)


@dataclass(slots=True)
class AppConfig:
    """Loaded configuration from config.yaml."""

    crawler: dict[str, Any]
    sources: dict[str, Any]
    scoring: dict[str, Any]
    service_hints: dict[str, list[str]]
    industries: dict[str, list[dict[str, str]]]


def load_config(path: Path | str | None = None) -> AppConfig:
    """Load and validate config.yaml from the given path or project root."""
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    return AppConfig(
        crawler=raw.get("crawler", {}),
        sources=raw.get("sources", {}),
        scoring=raw.get("scoring", {}),
        service_hints=raw.get("service_hints", {}),
        industries=raw.get("industries", {}),
    )


def normalize_website_and_domain(raw_url: str) -> tuple[str, str]:
    """Return (normalized_url, root_domain) or ('', '') if invalid."""
    text = (raw_url or "").strip()
    if not text:
        return "", ""

    # Handle multiple semicolon-separated URLs sometimes found in OSM tags
    if ";" in text:
        text = text.split(";", 1)[0].strip()

    if not text.startswith(("http://", "https://")):
        text = f"https://{text}"

    parsed = urlparse(text)
    host = (parsed.hostname or "").lower().strip(".")
    if not host or "." not in host:
        return "", ""

    domain = host[4:] if host.startswith("www.") else host
    scheme = parsed.scheme if parsed.scheme in {"http", "https"} else "https"
    netloc = parsed.netloc.lower()
    path = parsed.path if parsed.path and parsed.path != "/" else ""
    normalized_url = f"{scheme}://{netloc}{path}"
    return normalized_url, domain
