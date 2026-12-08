"""OpenStreetMap Overpass API lead source (free, no API key required)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from leadgen.config import AppConfig, normalize_website_and_domain
from leadgen.models import LeadRecord

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class OverpassStats:
    """Telemetry from an Overpass lead discovery run."""

    raw_elements: int = 0
    with_website: int = 0
    unique_domains: int = 0


def _request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    **kwargs: Any,
) -> httpx.Response:
    """Execute an HTTP request with exponential backoff for 429/5xx errors."""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = client.request(method, url, **kwargs)
            if resp.status_code in {429, 502, 503, 504} and attempt < max_retries:
                wait = backoff_base ** (attempt + 1)
                logger.warning(
                    "HTTP %s from %s; retrying in %.1fs", resp.status_code, url, wait
                )
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt < max_retries:
                wait = backoff_base ** (attempt + 1)
                logger.warning("Request error (%s); retrying in %.1fs", exc, wait)
                time.sleep(wait)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _resolve_city_region(
    client: httpx.Client, nominatim_url: str, city: str
) -> tuple[int | None, tuple[str, str, str, str] | None]:
    """Resolve a city name to an Overpass area ID or fallback (S, W, N, E) bbox."""
    params: dict[str, str] = {"q": city, "format": "jsonv2", "limit": "5"}
    if "," not in city:
        params["countrycodes"] = "us"

    resp = _request_with_retry(client, "GET", nominatim_url, params=params, timeout=20.0)
    results = resp.json()
    if not results:
        raise ValueError(f"Could not resolve city '{city}' via Nominatim.")

    # Prefer boundary/place relations, then ways, then boundingbox
    for item in results:
        osm_type = item.get("osm_type")
        osm_id = item.get("osm_id")
        if osm_type == "relation" and osm_id:
            return 3_600_000_000 + int(osm_id), None
        if osm_type == "way" and osm_id:
            return 2_400_000_000 + int(osm_id), None

    bbox = results[0].get("boundingbox")
    if bbox and len(bbox) == 4:
        # Nominatim returns [south, north, west, east]
        south, north, west, east = bbox
        return None, (str(south), str(west), str(north), str(east))

    raise ValueError(f"Nominatim returned no usable boundary for '{city}'.")


def build_overpass_query(
    tag_filters: list[dict[str, str]],
    area_id: int | None,
    bbox: tuple[str, str, str, str] | None,
    timeout_seconds: int = 60,
) -> str:
    """Build an Overpass QL query matching any of the industry tag filters."""
    if area_id is not None:
        scope_decl = f"area({area_id})->.searchArea;"
        loc_filter = "(area.searchArea)"
    elif bbox is not None:
        s, w, n, e = bbox
        scope_decl = ""
        loc_filter = f"({s},{w},{n},{e})"
    else:
        raise ValueError("Either area_id or bbox must be provided.")

    statements: list[str] = []
    for tag_pair in tag_filters:
        clauses = "".join(
            f'["{k}"]' if v == "*" else f'["{k}"="{v}"]'
            for k, v in tag_pair.items()
        )
        statements.append(f"  nwr{clauses}{loc_filter};")

    union_block = "\n".join(statements)
    return (
        f"[out:json][timeout:{timeout_seconds}];\n"
        f"{scope_decl}\n"
        f"(\n{union_block}\n);\n"
        "out center tags;"
    )


def _format_address(tags: dict[str, str]) -> str:
    parts = [
        " ".join(
            p for p in [tags.get("addr:housenumber", ""), tags.get("addr:street", "")] if p
        ),
        tags.get("addr:city", ""),
        tags.get("addr:state", ""),
        tags.get("addr:postcode", ""),
    ]
    return ", ".join(p for p in parts if p)


def _extract_lat_lon(element: dict[str, Any]) -> tuple[float | None, float | None]:
    if "lat" in element and "lon" in element:
        return float(element["lat"]), float(element["lon"])
    center = element.get("center") or {}
    if "lat" in center and "lon" in center:
        return float(center["lat"]), float(center["lon"])
    return None, None


def fetch_overpass_leads(
    city: str,
    industry: str,
    limit: int,
    config: AppConfig,
    *,
    business_type: str = "",
) -> tuple[list[LeadRecord], OverpassStats]:
    """Fetch businesses from OpenStreetMap Overpass API, keeping only websites."""
    industry_key = industry.strip().lower()
    if industry_key not in config.industries:
        available = ", ".join(sorted(config.industries))
        raise ValueError(
            f"Unknown industry '{industry}'. Available industries: {available}"
        )

    tag_filters = config.industries[industry_key]
    user_agent = config.crawler.get("user_agent", "LoomingerLeadGen/0.1")
    nominatim_url = config.sources.get(
        "nominatim_url", "https://nominatim.openstreetmap.org/search"
    )
    overpass_url = config.sources.get(
        "overpass_url", "https://overpass-api.de/api/interpreter"
    )
    overpass_mirrors = list(config.sources.get("overpass_mirrors", []))
    overpass_endpoints = [overpass_url, *[m for m in overpass_mirrors if m != overpass_url]]
    timeout_s = int(config.sources.get("overpass_timeout_seconds", 60))

    stats = OverpassStats()
    leads: list[LeadRecord] = []
    seen_domains: set[str] = set()

    with httpx.Client(
        headers={"User-Agent": user_agent, "Accept": "application/json"}
    ) as client:
        area_id, bbox = _resolve_city_region(client, nominatim_url, city)
        # Be polite to Nominatim before hitting Overpass
        time.sleep(1.0)
        query = build_overpass_query(tag_filters, area_id, bbox, timeout_s)
        resp: httpx.Response | None = None
        last_exc: Exception | None = None
        for endpoint in overpass_endpoints:
            try:
                resp = _request_with_retry(
                    client,
                    "POST",
                    endpoint,
                    data={"data": query},
                    timeout=float(timeout_s + 15),
                )
                break
            except httpx.HTTPError as exc:
                last_exc = exc
                logger.warning("Overpass endpoint %s failed (%s); trying fallback if available", endpoint, exc)
        if resp is None:
            assert last_exc is not None
            raise last_exc
        elements = resp.json().get("elements", [])

    stats.raw_elements = len(elements)
    for elem in elements:
        tags = elem.get("tags") or {}
        raw_site = tags.get("website") or tags.get("contact:website") or tags.get("url") or ""
        normalized_url, domain = normalize_website_and_domain(raw_site)
        if not domain:
            continue

        stats.with_website += 1
        if domain in seen_domains:
            continue
        seen_domains.add(domain)

        name = (tags.get("name") or tags.get("brand") or domain).strip()
        phone = (tags.get("phone") or tags.get("contact:phone") or "").strip()
        address = _format_address(tags)
        lat, lon = _extract_lat_lon(elem)

        leads.append(
            LeadRecord(
                domain=domain,
                company=name,
                website=normalized_url,
                source="overpass",
                city=city,
                industry=industry_key,
                business_type=business_type.strip(),
                phone=phone,
                address=address,
                lat=lat,
                lon=lon,
            )
        )
        if limit > 0 and len(leads) >= limit:
            break

    stats.unique_domains = len(leads)
    return leads, stats
