"""Outreach-ready CSV exporter for scored leads."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path
from typing import Any

import pandas as pd

from leadgen.models import ScoredLead


def scored_lead_to_row(item: ScoredLead) -> dict[str, Any]:
    """Flatten a ScoredLead into a single CSV-ready dictionary."""
    lead = item.lead
    crawl = item.crawl
    sig = item.signals

    dm_names = "; ".join(dm.name for dm in crawl.decision_makers)
    dm_titles = "; ".join(dm.title for dm in crawl.decision_makers)

    row: dict[str, Any] = {
        "score": item.score,
        "priority": item.priority,
        "company": lead.company,
        "domain": lead.domain,
        "website": lead.website,
        "source": lead.source,
        "city": lead.city,
        "industry": lead.industry,
        "business_type": lead.business_type,
        "best_email": crawl.best_email,
        "email_type": crawl.email_type,
        "mx_valid": "" if crawl.mx_valid is None else crawl.mx_valid,
        "mx_hosts": "; ".join(crawl.mx_hosts[:3]),
        "all_emails": "; ".join(crawl.emails),
        "phone": crawl.phones[0] if crawl.phones else lead.phone,
        "all_phones": "; ".join(crawl.phones),
        "address": lead.address,
        "decision_maker_name": dm_names,
        "decision_maker_title": dm_titles,
        "recommended_services": item.recommended_services,
        "pain_points": item.pain_points,
        "score_breakdown": item.score_breakdown,
    }

    for f in fields(sig):
        flag = getattr(sig, f.name)
        row[f.name] = flag.detected
        row[f"{f.name}_evidence"] = flag.evidence

    row.update(
        {
            "pages_crawled": crawl.pages_fetched,
            "avg_load_time_ms": crawl.avg_load_time_ms,
            "max_page_size_kb": crawl.max_page_size_kb,
            "crawl_status": crawl.status,
            "crawl_error": crawl.error,
        }
    )
    return row


def export_leads_csv(items: list[ScoredLead], output_path: Path | str) -> Path:
    """Sort leads by score descending and write outreach-ready CSV."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    sorted_items = sorted(
        items,
        key=lambda x: (x.score, 1 if x.crawl.email_type == "personal" else 0),
        reverse=True,
    )
    rows = [scored_lead_to_row(item) for item in sorted_items]
    df = pd.DataFrame(rows)
    df.to_csv(out, index=False, encoding="utf-8-sig")
    return out
