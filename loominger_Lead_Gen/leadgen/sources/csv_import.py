"""Manual leads.csv import source with validation and domain deduplication."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from leadgen.config import normalize_website_and_domain
from leadgen.models import LeadRecord


def load_csv_leads(
    csv_path: Path | str,
    *,
    limit: int = 0,
    default_city: str = "",
    default_industry: str = "",
    default_business_type: str = "",
) -> list[LeadRecord]:
    """Load leads from a manual CSV (company, website, phone, city, industry)."""
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"Manual CSV not found: {path}")

    df = pd.read_csv(path, dtype=str).fillna("")
    df.columns = [str(col).strip().lower() for col in df.columns]

    if "website" not in df.columns:
        raise ValueError("Input CSV must contain a 'website' column.")

    leads: list[LeadRecord] = []
    seen_domains: set[str] = set()

    for _, row in df.iterrows():
        normalized_url, domain = normalize_website_and_domain(row.get("website", ""))
        if not domain or domain in seen_domains:
            continue
        seen_domains.add(domain)

        company = row.get("company", "").strip() or domain
        phone = row.get("phone", "").strip()
        city = row.get("city", "").strip() or default_city
        industry = (row.get("industry", "").strip() or default_industry).lower()
        business_type = row.get("business_type", "").strip() or default_business_type

        leads.append(
            LeadRecord(
                domain=domain,
                company=company,
                website=normalized_url,
                source="csv",
                city=city,
                industry=industry,
                business_type=business_type,
                phone=phone,
            )
        )
        if limit > 0 and len(leads) >= limit:
            break

    return leads
