"""Extract public emails, US phones, decision makers, and MX records."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import dns.exception
import dns.resolver
from bs4 import BeautifulSoup

from leadgen.config import DECISION_MAKER_TITLES, GENERIC_EMAIL_PREFIXES
from leadgen.models import CrawlOutcome, DecisionMaker, PageSnapshot

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,15}\b"
)
OBFUSCATED_EMAIL_REGEX = re.compile(
    r"\b([A-Za-z0-9._%+-]+)\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\})\s*"
    r"([A-Za-z0-9.-]+)\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|\.)\s*([A-Za-z]{2,15})\b",
    re.IGNORECASE,
)

US_PHONE_REGEX = re.compile(
    r"(?<!\d)(?:\+?1[-.\s]?)?\(?([2-9]\d{2})\)?[-.\s]?([2-9]\d{2})[-.\s]?(\d{4})(?!\d)"
)

INVALID_EMAIL_TLDS = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "gif",
        "svg",
        "webp",
        "ico",
        "css",
        "js",
        "woff",
        "woff2",
        "ttf",
        "eot",
        "pdf",
        "mp4",
        "mp3",
        "zip",
    }
)

NOISE_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "yourdomain.com",
        "domain.com",
        "email.com",
        "sentry.io",
        "ingest.sentry.io",
        "wixpress.com",
        "sentry-next.wixpress.com",
        "squarespace.com",
    }
)

TITLE_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(t) for t in DECISION_MAKER_TITLES) + r")\b",
    re.IGNORECASE,
)

# Matches 2-4 capitalized words suitable for a person's name
NAME_REGEX = re.compile(
    r"^([A-Z][a-zA-Z'’-]{1,20}(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-zA-Z'’-]{1,20}){1,2})$"
)

NON_NAME_WORDS = frozenset(
    {
        "about",
        "contact",
        "team",
        "our",
        "company",
        "services",
        "home",
        "privacy",
        "policy",
        "terms",
        "learn",
        "more",
        "click",
        "here",
        "read",
        "llc",
        "inc",
        "corp",
        "logistics",
        "hvac",
        "solutions",
        "group",
    }
)


def _is_valid_public_email(email: str) -> bool:
    email = email.strip().lower().rstrip(".")
    if "@" not in email or email.count("@") != 1:
        return False
    local, domain = email.split("@", 1)
    if not local or not domain or "." not in domain:
        return False
    if "2x" in local or "3x" in local or local.startswith("."):
        return False
    tld = domain.rsplit(".", 1)[-1]
    if tld in INVALID_EMAIL_TLDS:
        return False
    if domain in NOISE_EMAIL_DOMAINS or domain.endswith(".sentry.io"):
        return False
    return True


def extract_emails_from_html(html: str) -> list[str]:
    """Extract and deduplicate valid public emails from mailto links, text, and obfuscations."""
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        cleaned = candidate.strip().lower()
        if cleaned not in seen and _is_valid_public_email(cleaned):
            seen.add(cleaned)
            found.append(cleaned)

    # 1. Explicit mailto: links
    for a_tag in soup.find_all("a", href=True):
        href = str(a_tag["href"]).strip()
        if href.lower().startswith("mailto:"):
            raw = href[7:].split("?", 1)[0]
            for part in raw.split(","):
                _add(part)

    # 2. Visible text (including decoded HTML entities)
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)

    for match in EMAIL_REGEX.findall(text):
        _add(match)

    # 3. Simple obfuscations like "name [at] domain.com"
    for local, host, tld in OBFUSCATED_EMAIL_REGEX.findall(text):
        _add(f"{local}@{host}.{tld}")

    return found


def classify_email(email: str) -> str:
    """Classify an email address as 'personal', 'generic', or 'none'."""
    if not email or "@" not in email:
        return "none"
    local = email.split("@", 1)[0].lower()
    base_local = local.split("+", 1)[0]
    if base_local in GENERIC_EMAIL_PREFIXES:
        return "generic"
    # Generic role patterns like info2@, sales-us@
    prefix_token = re.split(r"[._-]", base_local)[0]
    if prefix_token in GENERIC_EMAIL_PREFIXES:
        return "generic"
    return "personal"


def pick_best_email(emails: list[str], site_domain: str) -> tuple[str, str]:
    """Select the highest-value email (prefer personal + same-domain over generic)."""
    if not emails:
        return "", "none"

    def _rank(email: str) -> tuple[int, int]:
        etype = classify_email(email)
        personal_score = 2 if etype == "personal" else 1
        email_domain = email.split("@", 1)[1].lower()
        domain_match = 1 if (email_domain == site_domain or email_domain.endswith(f".{site_domain}")) else 0
        return (personal_score, domain_match)

    best = max(emails, key=_rank)
    return best, classify_email(best)


def extract_us_phones(html: str) -> list[str]:
    """Extract US-format phone numbers from tel: links and visible text."""
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    seen_digits: set[str] = set()

    def _add_digits(area: str, exch: str, line: str) -> None:
        digits = f"{area}{exch}{line}"
        if digits in seen_digits:
            return
        # Reject dummy repeating numbers like 555-555-5555 or 0000
        if len(set(digits)) <= 2:
            return
        seen_digits.add(digits)
        found.append(f"({area}) {exch}-{line}")

    for a_tag in soup.find_all("a", href=True):
        href = str(a_tag["href"]).strip()
        if href.lower().startswith("tel:"):
            for m in US_PHONE_REGEX.finditer(href):
                _add_digits(m.group(1), m.group(2), m.group(3))

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    for m in US_PHONE_REGEX.finditer(text):
        _add_digits(m.group(1), m.group(2), m.group(3))

    return found


def _looks_like_person_name(text: str) -> str | None:
    cleaned = " ".join(text.strip().split())
    if not NAME_REGEX.match(cleaned):
        return None
    tokens = {t.lower().strip(".") for t in cleaned.split()}
    if tokens & NON_NAME_WORDS:
        return None
    return cleaned


def _extract_json_ld_people(soup: BeautifulSoup, source_url: str) -> list[DecisionMaker]:
    results: list[DecisionMaker] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return

        node_type = node.get("@type", "")
        types = node_type if isinstance(node_type, list) else [node_type]
        if any(str(t).lower() == "person" for t in types):
            name = str(node.get("name", "")).strip()
            title = str(node.get("jobTitle", "")).strip()
            if name and title and TITLE_PATTERN.search(title):
                results.append(DecisionMaker(name=name, title=title, source_url=source_url))

        for val in node.values():
            if isinstance(val, (dict, list)):
                _walk(val)

    for script in soup.find_all("script", type=lambda t: t and "ld+json" in t.lower()):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        _walk(data)

    return results


def _extract_text_decision_makers(soup: BeautifulSoup, source_url: str) -> list[DecisionMaker]:
    results: list[DecisionMaker] = []
    # Inline patterns like "John Smith, Founder" or "Jane Doe - CEO"
    inline_re = re.compile(
        r"\b([A-Z][a-zA-Z'’-]{1,20}(?:\s+[A-Z]\.?)?\s+[A-Z][a-zA-Z'’-]{1,20})\s*[,|\-–—:]\s*"
        r"([^.;\n]{2,60})"
    )

    # Check headings/strong names paired with adjacent role text
    for heading in soup.find_all(["h1", "h2", "h3", "h4", "h5", "strong", "b"]):
        candidate = _looks_like_person_name(heading.get_text(" ", strip=True))
        if not candidate:
            continue
        sibling = heading.find_next_sibling(["p", "span", "div", "small"])
        if sibling:
            sib_text = " ".join(sibling.get_text(" ", strip=True).split())
            if len(sib_text) <= 80:
                title_match = TITLE_PATTERN.search(sib_text)
                if title_match:
                    results.append(
                        DecisionMaker(
                            name=candidate,
                            title=title_match.group(1),
                            source_url=source_url,
                        )
                    )

    # Fallback line scan on clean text blocks
    for el in soup.find_all(["p", "li", "div", "span"]):
        txt = " ".join(el.get_text(" ", strip=True).split())
        if not txt or len(txt) > 160:
            continue
        for m in inline_re.finditer(txt):
            name = _looks_like_person_name(m.group(1))
            role_chunk = m.group(2).strip()
            title_match = TITLE_PATTERN.search(role_chunk)
            if name and title_match:
                results.append(
                    DecisionMaker(
                        name=name,
                        title=title_match.group(1),
                        source_url=source_url,
                    )
                )

    return results


def extract_decision_makers(html: str, source_url: str) -> list[DecisionMaker]:
    """Extract decision makers from schema.org JSON-LD and team/about HTML."""
    soup = BeautifulSoup(html, "lxml")
    combined = _extract_json_ld_people(soup, source_url)
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    combined.extend(_extract_text_decision_makers(soup, source_url))

    deduped: list[DecisionMaker] = []
    seen: set[str] = set()
    for dm in combined:
        key = dm.name.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(dm)
    return deduped


def check_domain_mx(domain: str) -> tuple[bool, list[str]]:
    """Verify domain email capability via DNS MX lookup (no SMTP probing)."""
    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=5.0)
        hosts = sorted(
            str(rdata.exchange).rstrip(".").lower()
            for rdata in answers
            if str(rdata.exchange).strip(".")
        )
        return bool(hosts), hosts
    except (dns.exception.DNSException, ValueError):
        return False, []


def build_crawl_outcome(
    domain: str,
    status: str,
    error: str,
    pages: list[PageSnapshot],
    *,
    osm_phone: str = "",
    check_mx: bool = True,
) -> CrawlOutcome:
    """Aggregate extracted contacts, metrics, and MX validation across crawled pages."""
    all_emails: list[str] = []
    seen_emails: set[str] = set()
    all_phones: list[str] = []
    seen_phones: set[str] = set()
    all_dms: list[DecisionMaker] = []
    seen_dms: set[str] = set()

    for page in pages:
        for email in extract_emails_from_html(page.html):
            if email not in seen_emails:
                seen_emails.add(email)
                all_emails.append(email)

        for phone in extract_us_phones(page.html):
            digits = re.sub(r"\D", "", phone)[-10:]
            if digits not in seen_phones:
                seen_phones.add(digits)
                all_phones.append(phone)

        for dm in extract_decision_makers(page.html, page.final_url):
            key = dm.name.lower()
            if key not in seen_dms:
                seen_dms.add(key)
                all_dms.append(dm)

    if osm_phone:
        osm_digits = re.sub(r"\D", "", osm_phone)[-10:]
        if osm_digits and osm_digits not in seen_phones:
            all_phones.append(osm_phone)

    best_email, email_type = pick_best_email(all_emails, domain)

    mx_valid: bool | None = None
    mx_hosts: list[str] = []
    if check_mx and all_emails:
        email_domain = best_email.split("@", 1)[1].lower()
        mx_valid, mx_hosts = check_domain_mx(email_domain)
    elif check_mx and pages:
        mx_valid, mx_hosts = check_domain_mx(domain)

    final_url = pages[0].final_url if pages else ""
    https_ok = final_url.startswith("https://")
    avg_load = (
        round(sum(p.load_time_ms for p in pages) / len(pages), 1) if pages else 0.0
    )
    max_kb = round(max((p.size_kb for p in pages), default=0.0), 1)

    return CrawlOutcome(
        domain=domain,
        status=status,
        error=error,
        pages_fetched=len(pages),
        final_url=final_url,
        https_ok=https_ok,
        avg_load_time_ms=avg_load,
        max_page_size_kb=max_kb,
        emails=all_emails,
        best_email=best_email,
        email_type=email_type,
        mx_valid=mx_valid,
        mx_hosts=mx_hosts,
        phones=all_phones,
        decision_makers=all_dms,
        pages=pages,
    )
