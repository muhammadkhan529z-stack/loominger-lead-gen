"""CLI entrypoint for the free lead generation and qualification pipeline."""

from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from leadgen.config import load_config
from leadgen.crawler.extractor import build_crawl_outcome
from leadgen.crawler.fetcher import PoliteFetcher
from leadgen.exporter import export_leads_csv
from leadgen.models import LeadRecord, ScoredLead
from leadgen.scoring import filter_by_services, score_lead
from leadgen.signals.detector import detect_signals
from leadgen.sources.csv_import import load_csv_leads
from leadgen.sources.overpass import OverpassStats, fetch_overpass_leads
from leadgen.storage import LeadStore

logger = logging.getLogger("leadgen")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="leadgen",
        description="Free, zero-API-key US SMB lead generation & qualification pipeline.",
    )
    parser.add_argument(
        "--source",
        choices=("overpass", "csv"),
        default="overpass",
        help="Lead source: OpenStreetMap 'overpass' (default) or manual 'csv'.",
    )
    parser.add_argument("--city", default="Dallas", help="Target US city (for overpass).")
    parser.add_argument(
        "--industry",
        default="logistics",
        help="Target industry key from config.yaml (e.g. logistics, hvac, dental).",
    )
    parser.add_argument(
        "--business-type",
        default="",
        help="Optional business type / segment tag (e.g. 'B2B / Industrial', 'Local Service').",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum unique business domains to process (default: 50).",
    )
    parser.add_argument(
        "--input-csv",
        default="leads.csv",
        help="Path to manual CSV when --source csv is selected.",
    )
    parser.add_argument(
        "--output",
        default="output/leads_qualified.csv",
        help="Output CSV file path.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to custom config.yaml.",
    )
    parser.add_argument(
        "--db",
        default="data/leadgen.db",
        help="SQLite database path for caching & --resume.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip domains already crawled and scored in SQLite.",
    )
    parser.add_argument(
        "--no-mx",
        action="store_true",
        help="Disable DNS MX record verification (enabled by default).",
    )
    parser.add_argument(
        "--js-fallback",
        action="store_true",
        help="Enable optional Playwright rendering when static HTML has minimal content.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def _print_summary(
    *,
    source: str,
    city: str,
    industry: str,
    overpass_stats: OverpassStats | None,
    leads: list[LeadRecord],
    results: list[ScoredLead],
    output_path: Path,
) -> None:
    status_counts = Counter(r.crawl.status for r in results)
    email_counts = Counter(r.crawl.email_type for r in results)
    priority_counts = Counter(r.priority for r in results)
    mx_true = sum(1 for r in results if r.crawl.mx_valid is True)
    dm_found = sum(1 for r in results if r.crawl.decision_makers)
    phone_found = sum(1 for r in results if r.crawl.phones or r.lead.phone)

    ok_results = [r for r in results if r.crawl.status == "ok"]
    ads_count = sum(1 for r in ok_results if r.signals.ads.detected)
    no_chat_count = sum(1 for r in ok_results if not r.signals.live_chat.detected)
    no_crm_count = sum(1 for r in ok_results if not r.signals.crm.detected)
    weak_site_count = sum(1 for r in ok_results if r.signals.weak_website.detected)
    no_book_form_count = sum(
        1
        for r in ok_results
        if (not r.signals.online_booking.detected and r.signals.has_form.detected)
    )

    print("\n" + "=" * 64)
    print(f"LEADGEN RUN SUMMARY ({source.upper()} | {city} | {industry})")
    print("=" * 64)
    if overpass_stats is not None:
        print(f"Raw OSM elements returned : {overpass_stats.raw_elements}")
        print(f"OSM entries with website  : {overpass_stats.with_website}")
    print(f"Unique domains queued     : {len(leads)}")
    print(f"Crawl status breakdown    : {dict(status_counts)}")
    print(
        f"Emails found              : personal={email_counts['personal']}, "
        f"generic={email_counts['generic']}, none={email_counts['none']}"
    )
    print(f"Domains with valid MX     : {mx_true}/{len(results)}")
    print(f"Leads with US phone       : {phone_found}/{len(results)}")
    print(f"Leads with decision maker : {dm_found}/{len(results)}")
    if ok_results:
        print(
            f"Signals (among {len(ok_results)} crawled): "
            f"ads={ads_count}, no_chat={no_chat_count}, no_crm={no_crm_count}, "
            f"weak_site={weak_site_count}, form_no_booking={no_book_form_count}"
        )
    print(
        f"Priority tiers            : High={priority_counts['High']}, "
        f"Medium={priority_counts['Medium']}, Low={priority_counts['Low']}"
    )
    print(f"Output CSV written to     : {output_path}")
    print("=" * 64 + "\n")


def execute_pipeline(
    *,
    source: str = "overpass",
    city: str = "Dallas",
    industry: str = "logistics",
    business_type: str = "",
    limit: int = 50,
    input_csv: str | Path = "leads.csv",
    output: str | Path = "output/leads_qualified.csv",
    config_path: str | Path | None = None,
    db_path: str | Path = "data/leadgen.db",
    resume: bool = False,
    check_mx: bool = True,
    js_fallback: bool = False,
    selected_services: list[str] | None = None,
    skip_duplicates: bool = True,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Run the full lead discovery, crawl, signal, scoring, and CSV export pipeline."""
    config = load_config(config_path)
    store = LeadStore(db_path)
    overpass_stats: OverpassStats | None = None

    try:
        if source == "overpass":
            logger.info(
                "Querying OpenStreetMap Overpass API for city=%r, industry=%r, limit=%d",
                city,
                industry,
                limit,
            )
            leads, overpass_stats = fetch_overpass_leads(
                city, industry, limit, config, business_type=business_type
            )
        else:
            logger.info("Loading manual CSV from %s", input_csv)
            leads = load_csv_leads(
                input_csv,
                limit=limit,
                default_city=city,
                default_industry=industry,
                default_business_type=business_type,
            )

        duplicates_skipped = 0
        if leads:
            deduped: list[LeadRecord] = []
            seen_domains: set[str] = set()
            seen_phones: set[str] = set()
            seen_companies: set[str] = set()
            for lead in leads:
                dom = (lead.domain or "").strip().lower()
                if dom.startswith("www."):
                    dom = dom[4:]
                p_norm = LeadStore.normalize_phone(lead.phone)
                c_key = LeadStore.normalize_company(lead.company)
                in_run_dup = (
                    (dom and dom in seen_domains)
                    or (len(p_norm) >= 7 and p_norm in seen_phones)
                    or (len(c_key) >= 4 and c_key in seen_companies)
                )
                cross_run_dup = skip_duplicates and store.is_duplicate(
                    lead.domain, lead.phone, lead.company
                )
                if in_run_dup or cross_run_dup:
                    duplicates_skipped += 1
                    continue
                if dom:
                    seen_domains.add(dom)
                if len(p_norm) >= 7:
                    seen_phones.add(p_norm)
                if len(c_key) >= 4:
                    seen_companies.add(c_key)
                deduped.append(lead)
            if duplicates_skipped:
                logger.info(
                    "Duplicate detection skipped %d duplicate lead(s).",
                    duplicates_skipped,
                )
            leads = deduped

        if not leads:
            logger.warning("No usable leads with websites found.")
            out = export_leads_csv([], output)
            _print_summary(
                source=source,
                city=city,
                industry=industry,
                overpass_stats=overpass_stats,
                leads=[],
                results=[],
                output_path=out,
            )
            return {
                "source": source,
                "city": city,
                "industry": industry,
                "business_type": business_type,
                "raw_osm_elements": overpass_stats.raw_elements if overpass_stats else 0,
                "osm_with_website": overpass_stats.with_website if overpass_stats else 0,
                "total_leads": 0,
                "priority_counts": {"High": 0, "Medium": 0, "Low": 0},
                "status_counts": {},
                "email_counts": {"personal": 0, "generic": 0, "none": 0},
                "mx_valid_count": 0,
                "output_path": str(out),
                "results": [],
            }

        fetcher = PoliteFetcher(config, js_fallback=js_fallback)
        results: list[ScoredLead] = []

        for idx, lead in enumerate(leads, start=1):
            store.upsert_lead(lead)
            if progress_callback:
                progress_callback(idx, len(leads), lead.domain)

            if resume:
                cached = store.get_cached_scored(lead.domain)
                if cached is not None:
                    logger.info("[%d/%d] %s (cached)", idx, len(leads), lead.domain)
                    results.append(cached)
                    continue

            logger.info("[%d/%d] Crawling %s (%s)", idx, len(leads), lead.domain, lead.website)
            pages, status, err = fetcher.fetch_site(lead.website, lead.domain)
            crawl = build_crawl_outcome(
                lead.domain,
                status,
                err,
                pages,
                osm_phone=lead.phone,
                check_mx=check_mx,
            )
            signals = detect_signals(lead, crawl, config)
            scored = score_lead(lead, crawl, signals, config)

            store.save_crawl(crawl)
            store.save_scored(scored)
            if crawl.status == "ok":
                logger.info(
                    "[%d/%d] Scored %s -> %d (%s) | email=%s (%s) | mx=%s | services=%s",
                    idx,
                    len(leads),
                    lead.domain,
                    scored.score,
                    scored.priority,
                    crawl.best_email or "none",
                    crawl.email_type,
                    crawl.mx_valid,
                    scored.recommended_services or "-",
                )
            else:
                logger.warning(
                    "[%d/%d] Failed %s -> status=%s (%s)",
                    idx,
                    len(leads),
                    lead.domain,
                    crawl.status,
                    crawl.error or "no details",
                )
            results.append(scored)

        if selected_services:
            before_count = len(results)
            results = filter_by_services(results, selected_services)
            logger.info(
                "Service filter (%s) kept %d/%d leads.",
                ", ".join(selected_services),
                len(results),
                before_count,
            )

        if results:
            store.mark_seen([r.lead for r in results])

        out_path = export_leads_csv(results, output)
        _print_summary(
            source=source,
            city=city,
            industry=industry,
            overpass_stats=overpass_stats,
            leads=leads,
            results=results,
            output_path=out_path,
        )
        priority_counts = Counter(r.priority for r in results)
        status_counts = Counter(r.crawl.status for r in results)
        email_counts = Counter(r.crawl.email_type for r in results)
        return {
            "source": source,
            "city": city,
            "industry": industry,
            "business_type": business_type,
            "raw_osm_elements": overpass_stats.raw_elements if overpass_stats else 0,
            "osm_with_website": overpass_stats.with_website if overpass_stats else 0,
            "total_leads": len(results),
            "duplicates_skipped": duplicates_skipped,
            "priority_counts": {
                "High": priority_counts["High"],
                "Medium": priority_counts["Medium"],
                "Low": priority_counts["Low"],
            },
            "status_counts": dict(status_counts),
            "email_counts": {
                "personal": email_counts["personal"],
                "generic": email_counts["generic"],
                "none": email_counts["none"],
            },
            "mx_valid_count": sum(1 for r in results if r.crawl.mx_valid is True),
            "output_path": str(out_path),
            "results": results,
        }
    finally:
        store.close()


def run_pipeline(args: argparse.Namespace) -> int:
    execute_pipeline(
        source=args.source,
        city=args.city,
        industry=args.industry,
        business_type=args.business_type,
        limit=args.limit,
        input_csv=args.input_csv,
        output=args.output,
        config_path=args.config,
        db_path=args.db,
        resume=args.resume,
        check_mx=not args.no_mx,
        js_fallback=args.js_fallback,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        return run_pipeline(args)
    except Exception as exc:
        logger.error("Pipeline failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
