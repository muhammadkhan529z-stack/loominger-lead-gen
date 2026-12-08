"""Typed data models shared across the lead generation pipeline."""

from dataclasses import dataclass, field, fields


@dataclass(slots=True)
class LeadRecord:
    """Normalized business lead from OpenStreetMap or manual CSV."""

    domain: str
    company: str
    website: str
    source: str
    city: str
    industry: str
    business_type: str = ""
    phone: str = ""
    address: str = ""
    lat: float | None = None
    lon: float | None = None


@dataclass(slots=True)
class PageSnapshot:
    """Single fetched web page with local timing and payload size."""

    url: str
    final_url: str
    status_code: int
    html: str
    load_time_ms: float
    size_kb: float
    used_js_fallback: bool = False


@dataclass(slots=True)
class DecisionMaker:
    """Publicly listed leadership contact extracted from website."""

    name: str
    title: str
    source_url: str = ""


@dataclass(slots=True)
class CrawlOutcome:
    """Aggregated crawl and contact extraction result for a single domain."""

    domain: str
    status: str  # "ok", "robots_blocked", "failed", "no_pages"
    error: str = ""
    pages_fetched: int = 0
    final_url: str = ""
    https_ok: bool = False
    avg_load_time_ms: float = 0.0
    max_page_size_kb: float = 0.0
    emails: list[str] = field(default_factory=list)
    best_email: str = ""
    email_type: str = "none"  # "personal", "generic", "none"
    mx_valid: bool | None = None
    mx_hosts: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    decision_makers: list[DecisionMaker] = field(default_factory=list)
    pages: list[PageSnapshot] = field(default_factory=list)


@dataclass(slots=True)
class SignalFlag:
    """Every signal is stored as a boolean plus an evidence string."""

    detected: bool
    evidence: str = ""


@dataclass(slots=True)
class QualificationSignals:
    """All HTML-derived and industry-derived signals for a lead."""

    ads: SignalFlag
    meta_pixel: SignalFlag
    google_ads: SignalFlag
    linkedin_insight: SignalFlag
    live_chat: SignalFlag
    crm: SignalFlag
    online_booking: SignalFlag
    has_form: SignalFlag
    weak_website: SignalFlag
    no_https: SignalFlag
    no_mobile_viewport: SignalFlag
    outdated_copyright: SignalFlag
    slow_or_heavy: SignalFlag
    erp_candidate: SignalFlag
    cv_candidate: SignalFlag

    def as_dict(self) -> dict[str, dict[str, bool | str]]:
        """Serialize all signals to a JSON-friendly dictionary."""
        result: dict[str, dict[str, bool | str]] = {}
        for f in fields(self):
            val = getattr(self, f.name)
            if isinstance(val, SignalFlag):
                result[f.name] = {"detected": val.detected, "evidence": val.evidence}
        return result


@dataclass(slots=True)
class ScoredLead:
    """Final outreach-ready lead record combining source, crawl, signals, and score."""

    lead: LeadRecord
    crawl: CrawlOutcome
    signals: QualificationSignals
    score: int
    priority: str  # "High", "Medium", "Low"
    score_breakdown: str
    recommended_services: str
    pain_points: str
