"""HTML-only qualification signal detectors returning (boolean, evidence) pairs."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from leadgen.config import AppConfig
from leadgen.models import CrawlOutcome, LeadRecord, QualificationSignals, SignalFlag

# (label, compiled regex) tuples evaluated uniformly across raw HTML
META_PIXEL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fbq()", re.compile(r"\bfbq\s*\(", re.IGNORECASE)),
    ("connect.facebook.net/fbevents", re.compile(r"connect\.facebook\.net/[^\"'\s]*fbevents", re.IGNORECASE)),
    ("facebook.com/tr", re.compile(r"facebook\.com/tr\?id=", re.IGNORECASE)),
)

GOOGLE_ADS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AW-tag", re.compile(r"(?:[='\"/?&\s]|^)\bAW-\d{6,}\b")),
    ("googleadservices", re.compile(r"googleadservices\.com/pagead", re.IGNORECASE)),
    ("gtag AW-", re.compile(r"gtag\s*\(\s*['\"]config['\"]\s*,\s*['\"]AW-", re.IGNORECASE)),
)

LINKEDIN_INSIGHT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("snap.licdn.com", re.compile(r"snap\.licdn\.com/li\.lms-analytics", re.IGNORECASE)),
    ("_linkedin_partner_id", re.compile(r"_linkedin_partner_id", re.IGNORECASE)),
)

LIVE_CHAT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Tawk.to", re.compile(r"embed\.tawk\.to", re.IGNORECASE)),
    ("Intercom", re.compile(r"widget\.intercom\.io|intercomSettings", re.IGNORECASE)),
    ("Drift", re.compile(r"js\.driftt\.com|drift\.load", re.IGNORECASE)),
    ("Tidio", re.compile(r"code\.tidio\.co", re.IGNORECASE)),
    ("LiveChat", re.compile(r"cdn\.livechatinc\.com|LiveChatWidget", re.IGNORECASE)),
    ("Crisp", re.compile(r"client\.crisp\.chat", re.IGNORECASE)),
    ("HubSpot Chat", re.compile(r"HubSpotConversations|hs-conversations", re.IGNORECASE)),
    ("Zendesk Chat", re.compile(r"static\.zdassets\.com|zE\s*\(", re.IGNORECASE)),
    ("Freshchat", re.compile(r"wchat\.freshchat\.com", re.IGNORECASE)),
    ("Podium", re.compile(r"connect\.podium\.com", re.IGNORECASE)),
)

CRM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("HubSpot", re.compile(r"js\.hs-scripts\.com|js\.hsforms\.net|hs-script-loader", re.IGNORECASE)),
    ("Salesforce/Pardot", re.compile(r"pardot\.com|force\.com/servlet|salesforce\.com/servlet", re.IGNORECASE)),
    ("Zoho", re.compile(r"salesiq\.zoho|zohocrm|maillist-manage\.com", re.IGNORECASE)),
    ("Pipedrive", re.compile(r"leadbooster-chat\.pipedrive\.com|webforms\.pipedrive\.com", re.IGNORECASE)),
    ("GoHighLevel", re.compile(r"msgsndr\.com|leadconnectorhq\.com|gohighlevel", re.IGNORECASE)),
    ("ActiveCampaign", re.compile(r"trackcmp\.net|activehosted\.com", re.IGNORECASE)),
)

BOOKING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Calendly", re.compile(r"calendly\.com", re.IGNORECASE)),
    ("Acuity Scheduling", re.compile(r"acuityscheduling\.com", re.IGNORECASE)),
    ("Setmore", re.compile(r"setmore\.com", re.IGNORECASE)),
    ("Square Appointments", re.compile(r"squareup\.com/appointments|square\.site", re.IGNORECASE)),
    ("SimplyBook", re.compile(r"simplybook\.me", re.IGNORECASE)),
    ("JaneApp", re.compile(r"janeapp\.com", re.IGNORECASE)),
    ("Housecall Pro", re.compile(r"housecallpro\.com", re.IGNORECASE)),
    ("ServiceTitan", re.compile(r"servicetitan\.com", re.IGNORECASE)),
    ("Jobber", re.compile(r"getjobber\.com", re.IGNORECASE)),
    ("OpenTable", re.compile(r"opentable\.com", re.IGNORECASE)),
    ("Zocdoc", re.compile(r"zocdoc\.com", re.IGNORECASE)),
)

COPYRIGHT_YEAR_RE = re.compile(
    r"(?:©|&copy;|copyright(?:\s*©)?)\s*(?:20\d{2}\s*[-–—]\s*)?(20\d{2})",
    re.IGNORECASE,
)


def _match_patterns(
    html_blobs: list[str], patterns: tuple[tuple[str, re.Pattern[str]], ...]
) -> SignalFlag:
    hits: list[str] = []
    seen: set[str] = set()
    for html in html_blobs:
        for label, regex in patterns:
            if label in seen:
                continue
            m = regex.search(html)
            if m:
                seen.add(label)
                hits.append(f"{label} ({m.group(0)[:60]})")
    if hits:
        return SignalFlag(detected=True, evidence="; ".join(hits))
    return SignalFlag(detected=False, evidence="none")


def _detect_form(html_blobs: list[str]) -> SignalFlag:
    for html in html_blobs:
        soup = BeautifulSoup(html, "lxml")
        for form in soup.find_all("form"):
            role = str(form.get("role", "")).lower()
            classes = " ".join(form.get("class", [])).lower()
            form_id_attr = str(form.get("id", "")).lower()
            action = str(form.get("action", "")).lower()
            if (
                "search" in role
                or "search" in classes
                or "search" in form_id_attr
                or "?s=" in action
            ):
                continue
            if form.find(["input", "textarea", "select"]):
                form_id = form.get("id") or form.get("name") or classes or "html-form"
                return SignalFlag(detected=True, evidence=f"<form> detected ({str(form_id)[:50]})")
        # Known embedded form builders
        for marker, label in (
            ("wpforms", "WPForms"),
            ("wpcf7", "Contact Form 7"),
            ("gform_wrapper", "Gravity Forms"),
            ("hbspt.forms.create", "HubSpot Form"),
        ):
            if marker in html.lower():
                return SignalFlag(detected=True, evidence=f"{label} markup")
    return SignalFlag(detected=False, evidence="none")


def _detect_viewport(html_blobs: list[str]) -> SignalFlag:
    if not html_blobs:
        return SignalFlag(detected=False, evidence="no HTML fetched")
    for html in html_blobs:
        soup = BeautifulSoup(html, "lxml")
        meta = soup.find("meta", attrs={"name": re.compile(r"^viewport$", re.IGNORECASE)})
        if meta and meta.get("content"):
            return SignalFlag(detected=False, evidence=f"viewport present ({str(meta['content'])[:50]})")
    return SignalFlag(detected=True, evidence="missing <meta name='viewport'>")


def _detect_outdated_copyright(
    html_blobs: list[str], max_age_years: int, current_year: int
) -> SignalFlag:
    years: list[int] = []
    for html in html_blobs:
        for match in COPYRIGHT_YEAR_RE.findall(html):
            yr = int(match)
            if 1995 <= yr <= current_year + 1:
                years.append(yr)
    if not years:
        return SignalFlag(detected=False, evidence="no copyright year found")
    newest_year = max(years)
    if current_year - newest_year >= max_age_years:
        return SignalFlag(
            detected=True,
            evidence=f"latest copyright year {newest_year} (>= {max_age_years} yrs old)",
        )
    return SignalFlag(detected=False, evidence=f"copyright year {newest_year}")


def detect_signals(
    lead: LeadRecord,
    crawl: CrawlOutcome,
    config: AppConfig,
    *,
    current_year: int | None = None,
) -> QualificationSignals:
    """Run all HTML-based and industry-based qualification signal detectors."""
    year = current_year or datetime.now(timezone.utc).year
    html_blobs = [p.html for p in crawl.pages]

    meta_pixel = _match_patterns(html_blobs, META_PIXEL_PATTERNS)
    google_ads = _match_patterns(html_blobs, GOOGLE_ADS_PATTERNS)
    linkedin_insight = _match_patterns(html_blobs, LINKEDIN_INSIGHT_PATTERNS)

    ads_parts = [
        f.evidence for f in (meta_pixel, google_ads, linkedin_insight) if f.detected
    ]
    ads = SignalFlag(
        detected=bool(ads_parts),
        evidence=" | ".join(ads_parts) if ads_parts else "none",
    )

    live_chat = _match_patterns(html_blobs, LIVE_CHAT_PATTERNS)
    crm = _match_patterns(html_blobs, CRM_PATTERNS)
    online_booking = _match_patterns(html_blobs, BOOKING_PATTERNS)
    has_form = _detect_form(html_blobs)

    if crawl.pages:
        no_https = SignalFlag(
            detected=not crawl.https_ok,
            evidence="served over HTTP" if not crawl.https_ok else f"HTTPS ({crawl.final_url[:50]})",
        )
        no_mobile_viewport = _detect_viewport(html_blobs)
        max_age = int(config.crawler.get("copyright_max_age_years", 3))
        outdated_copyright = _detect_outdated_copyright(html_blobs, max_age, year)

        slow_ms = float(config.crawler.get("slow_load_ms", 3000))
        heavy_kb = float(config.crawler.get("heavy_page_kb", 1500))
        perf_reasons: list[str] = []
        if crawl.avg_load_time_ms > slow_ms:
            perf_reasons.append(f"avg_load={crawl.avg_load_time_ms:.0f}ms > {slow_ms:.0f}ms")
        if crawl.max_page_size_kb > heavy_kb:
            perf_reasons.append(f"max_size={crawl.max_page_size_kb:.0f}KB > {heavy_kb:.0f}KB")
        slow_or_heavy = SignalFlag(
            detected=bool(perf_reasons),
            evidence="; ".join(perf_reasons)
            if perf_reasons
            else f"avg_load={crawl.avg_load_time_ms:.0f}ms, max_size={crawl.max_page_size_kb:.0f}KB",
        )
    else:
        no_https = SignalFlag(detected=False, evidence="not crawled")
        no_mobile_viewport = SignalFlag(detected=False, evidence="not crawled")
        outdated_copyright = SignalFlag(detected=False, evidence="not crawled")
        slow_or_heavy = SignalFlag(detected=False, evidence="not crawled")

    weak_reasons = [
        f.evidence
        for f in (no_https, no_mobile_viewport, outdated_copyright, slow_or_heavy)
        if f.detected
    ]
    weak_website = SignalFlag(
        detected=bool(weak_reasons),
        evidence=" | ".join(weak_reasons) if weak_reasons else "healthy",
    )

    erp_set = {s.lower() for s in config.service_hints.get("erp_industries", [])}
    cv_set = {s.lower() for s in config.service_hints.get("cv_industries", [])}
    ind = lead.industry.strip().lower()

    erp_candidate = SignalFlag(
        detected=ind in erp_set,
        evidence=f"industry={ind}" if ind in erp_set else "none",
    )
    cv_candidate = SignalFlag(
        detected=ind in cv_set,
        evidence=f"industry={ind}" if ind in cv_set else "none",
    )

    return QualificationSignals(
        ads=ads,
        meta_pixel=meta_pixel,
        google_ads=google_ads,
        linkedin_insight=linkedin_insight,
        live_chat=live_chat,
        crm=crm,
        online_booking=online_booking,
        has_form=has_form,
        weak_website=weak_website,
        no_https=no_https,
        no_mobile_viewport=no_mobile_viewport,
        outdated_copyright=outdated_copyright,
        slow_or_heavy=slow_or_heavy,
        erp_candidate=erp_candidate,
        cv_candidate=cv_candidate,
    )
