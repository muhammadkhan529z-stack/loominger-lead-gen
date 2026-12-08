"""Transparent rule-based lead scoring and IT service recommendation."""

from __future__ import annotations

from leadgen.config import AppConfig
from leadgen.models import CrawlOutcome, LeadRecord, QualificationSignals, ScoredLead


def score_lead(
    lead: LeadRecord,
    crawl: CrawlOutcome,
    signals: QualificationSignals,
    config: AppConfig,
) -> ScoredLead:
    """Compute score from config.yaml weights and map detected gaps to IT services."""
    if crawl.status != "ok":
        return ScoredLead(
            lead=lead,
            crawl=crawl,
            signals=signals,
            score=0,
            priority="Low",
            score_breakdown=f"crawl_{crawl.status} (0)",
            recommended_services="Verify website manually",
            pain_points=crawl.error or crawl.status,
        )

    scoring_cfg = config.scoring
    weights = scoring_cfg.get("weights", {})
    high_threshold = int(scoring_cfg.get("high_threshold", 50))
    medium_threshold = int(scoring_cfg.get("medium_threshold", 25))

    score = 0
    breakdown: list[str] = []
    services: list[str] = []
    pain_points: list[str] = []

    def _add(label: str, pts: int) -> None:
        nonlocal score
        score += pts
        breakdown.append(f"{label}(+{pts})")

    if signals.ads.detected:
        _add("ads", int(weights.get("ads", 25)))

    if not signals.live_chat.detected:
        _add("no_chat", int(weights.get("no_chat", 20)))
        services.append("AI Chatbot / Automation")
        pain_points.append("No live chat or AI assistant on site")

    if not signals.crm.detected:
        _add("no_crm", int(weights.get("no_crm", 15)))
        services.append("CRM Setup")
        pain_points.append("No CRM tracking/capture script detected")

    if signals.weak_website.detected:
        _add("weak_website", int(weights.get("weak_website", 15)))
        services.append("Web Design & Development")
        pain_points.append(f"Weak site ({signals.weak_website.evidence})")

    if not signals.online_booking.detected and signals.has_form.detected:
        _add("no_booking_but_has_form", int(weights.get("no_booking_but_has_form", 5)))
        services.append("AI Booking Bot")
        pain_points.append("Uses static form instead of automated booking")

    # Recommend Mobile App Development for active businesses with customer-facing or ad signals
    if signals.ads.detected or signals.has_form.detected or signals.online_booking.detected:
        services.append("Mobile App Development")

    if crawl.decision_makers:
        _add("decision_maker", int(weights.get("decision_maker", 20)))

    if crawl.email_type == "personal":
        _add("personal_email", int(weights.get("personal_email", 20)))
    elif crawl.email_type == "generic":
        _add("generic_email", int(weights.get("generic_email", 8)))

    if signals.erp_candidate.detected:
        services.append("ERP Integration")
    if signals.cv_candidate.detected:
        services.append("Computer Vision")

    if score >= high_threshold:
        priority = "High"
    elif score >= medium_threshold:
        priority = "Medium"
    else:
        priority = "Low"

    return ScoredLead(
        lead=lead,
        crawl=crawl,
        signals=signals,
        score=score,
        priority=priority,
        score_breakdown=", ".join(breakdown) if breakdown else "none(0)",
        recommended_services="; ".join(dict.fromkeys(services)),
        pain_points="; ".join(pain_points),
    )


def filter_by_services(
    leads: list[ScoredLead],
    selected_services: list[str] | None,
) -> list[ScoredLead]:
    """Keep only leads whose recommended_services match at least one selected service."""
    if not selected_services:
        return leads
    wanted = {s.strip().lower() for s in selected_services if s and s.strip()}
    if not wanted:
        return leads
    filtered: list[ScoredLead] = []
    for item in leads:
        offered = {
            part.strip().lower()
            for part in (item.recommended_services or "").split(";")
            if part.strip()
        }
        if offered & wanted:
            filtered.append(item)
    return filtered
