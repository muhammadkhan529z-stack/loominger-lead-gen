"""Offline unit tests for extraction, signals, scoring, Overpass/CSV, and SQLite."""

from __future__ import annotations

from pathlib import Path

from leadgen.config import load_config, normalize_website_and_domain
from leadgen.crawler.extractor import (
    build_crawl_outcome,
    classify_email,
    extract_decision_makers,
    extract_emails_from_html,
    extract_us_phones,
)
from leadgen.exporter import export_leads_csv
from leadgen.models import LeadRecord, PageSnapshot
from leadgen.scoring import score_lead
from leadgen.signals.detector import detect_signals
from leadgen.sources.csv_import import load_csv_leads
from leadgen.sources.overpass import build_overpass_query
from leadgen.storage import LeadStore


def test_domain_normalization_and_dedup(tmp_path: Path) -> None:
    url1, dom1 = normalize_website_and_domain("https://www.AcmeFreight.com/home")
    url2, dom2 = normalize_website_and_domain("acmefreight.com/")
    assert dom1 == "acmefreight.com"
    assert dom2 == "acmefreight.com"
    assert url1 == "https://www.acmefreight.com/home"
    assert url2 == "https://acmefreight.com"

    csv_path = tmp_path / "leads.csv"
    csv_path.write_text(
        "company,website,phone,city,industry\n"
        "Acme One,https://www.acmefreight.com,,Dallas,logistics\n"
        "Acme Dup,http://acmefreight.com/contact,214-555-0100,Dallas,logistics\n"
        "No Site,,,Dallas,logistics\n",
        encoding="utf-8",
    )
    leads = load_csv_leads(csv_path)
    assert len(leads) == 1
    assert leads[0].domain == "acmefreight.com"
    assert leads[0].company == "Acme One"


def test_email_extraction_obfuscation_and_classification() -> None:
    html = """
    <html><body>
      <a href="mailto:john.doe@acmefreight.com">Email John</a>
      <p>General: info [at] acmefreight [dot] com</p>
      <p>Peace of mind at ease. Creative services at Dallas. Hannah knows.</p>
      <img src="/logo@2x.png" alt="bad@image.png" />
      <script>var s = "err@ingest.sentry.io";</script>
    </body></html>
    """
    emails = extract_emails_from_html(html)
    assert "john.doe@acmefreight.com" in emails
    assert "info@acmefreight.com" in emails
    assert "mind@ease.creative" not in emails
    assert "services@dallas.hannah" not in emails
    assert not any(e.endswith(".png") for e in emails)
    assert not any("sentry.io" in e for e in emails)

    assert classify_email("john.doe@acmefreight.com") == "personal"
    assert classify_email("info@acmefreight.com") == "generic"
    assert classify_email("") == "none"


def test_phone_and_decision_maker_extraction() -> None:
    html = """
    <html>
      <head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "Organization",
          "founder": {
            "@type": "Person",
            "name": "Sarah Jenkins",
            "jobTitle": "Founder & CEO"
          }
        }
        </script>
      </head>
      <body>
        <a href="tel:+12145550123">Call Us</a>
        <div class="team-card">
          <h3>Marcus Vance</h3>
          <p>Chief Operating Officer</p>
        </div>
      </body>
    </html>
    """
    phones = extract_us_phones(html)
    assert "(214) 555-0123" in phones

    dms = extract_decision_makers(html, "https://acmefreight.com/team")
    names = {dm.name: dm.title for dm in dms}
    assert "Sarah Jenkins" in names
    assert "Marcus Vance" in names


def test_signals_scoring_and_export(tmp_path: Path) -> None:
    cfg = load_config()
    lead = LeadRecord(
        domain="acmefreight.com",
        company="Acme Freight LLC",
        website="https://acmefreight.com",
        source="overpass",
        city="Dallas",
        industry="logistics",
    )
    html = """
    <html>
      <head>
        <script>fbq('init', '123456');</script>
        <script async src="https://www.googletagmanager.com/gtag/js?id=AW-123456789"></script>
      </head>
      <body>
        <h1>Acme Freight</h1>
        <p>Jane Miller - Founder</p>
        <a href="mailto:jane@acmefreight.com">Email Jane</a>
        <form action="/quote" method="post">
          <input type="text" name="email" />
        </form>
        <footer>Copyright © 2021 Acme Freight</footer>
      </body>
    </html>
    """
    snap = PageSnapshot(
        url="https://acmefreight.com",
        final_url="http://acmefreight.com",  # tests no_https
        status_code=200,
        html=html,
        load_time_ms=420.0,
        size_kb=42.0,
    )
    crawl = build_crawl_outcome(
        "acmefreight.com", "ok", "", [snap], check_mx=False
    )
    signals = detect_signals(lead, crawl, cfg, current_year=2026)

    assert signals.ads.detected is True
    assert signals.meta_pixel.detected is True
    assert signals.google_ads.detected is True
    assert signals.live_chat.detected is False
    assert signals.crm.detected is False
    assert signals.online_booking.detected is False
    assert signals.has_form.detected is True
    assert signals.weak_website.detected is True
    assert signals.no_https.detected is True
    assert signals.no_mobile_viewport.detected is True
    assert signals.outdated_copyright.detected is True
    assert signals.erp_candidate.detected is True
    assert "fbq" in signals.ads.evidence

    scored = score_lead(lead, crawl, signals, cfg)
    # 25 (ads) + 20 (no_chat) + 15 (no_crm) + 15 (weak) + 5 (form no booking) + 20 (DM) + 20 (personal) = 120
    assert scored.score == 120
    assert scored.priority == "High"
    assert "ERP Integration" in scored.recommended_services

    out_csv = export_leads_csv([scored], tmp_path / "out.csv")
    csv_text = out_csv.read_text(encoding="utf-8-sig")
    assert "ads_evidence" in csv_text
    assert "jane@acmefreight.com" in csv_text

    # Verify SQLite persistence and hydration
    db_path = tmp_path / "test.db"
    store = LeadStore(db_path)
    store.upsert_lead(lead)
    store.save_crawl(crawl)
    store.save_scored(scored)
    hydrated = store.get_cached_scored("acmefreight.com")
    store.close()
    assert hydrated is not None
    assert hydrated.score == 120
    assert hydrated.signals.ads.detected is True


def test_overpass_query_builder() -> None:
    cfg = load_config()
    q = build_overpass_query(cfg.industries["hvac"], 3_600_123_456, None, timeout_seconds=45)
    assert "area(3600123456)->.searchArea;" in q
    assert 'nwr["craft"="hvac"](area.searchArea);' in q


def test_business_type_and_webui_endpoints(tmp_path: Path) -> None:
    import json
    from leadgen.webui import JobManager, route_get, route_post

    csv_path = tmp_path / "btype.csv"
    csv_path.write_text(
        "company,website,phone,city,industry,business_type\n"
        "Dallas Cold Co,https://dallascold.example,(214) 555-0101,Dallas,logistics,B2B / Cold Storage\n",
        encoding="utf-8",
    )
    leads = load_csv_leads(csv_path)
    assert leads[0].business_type == "B2B / Cold Storage"

    cfg = load_config()
    industries = sorted(cfg.industries.keys())
    jobs = JobManager()

    status, ctype, html_bytes, _ = route_get("/", industries, jobs)
    assert status == 200
    assert "text/html" in ctype
    html_text = html_bytes.decode("utf-8")
    assert "Targeted Niche" in html_text
    assert "Target Location" in html_text
    assert "Business Type" in html_text
    assert "Live Logs" in html_text

    jobs.add_log("INPUT", "INPUT: city=Dallas")
    jobs.add_log("PROCESS", "Crawling acmefreight.com")
    jobs.add_log("FAILED", "Failed badsite.com -> status=failed")
    jobs.add_log("OUTPUT", "OUTPUT: saved 1 leads")

    status_logs, _, logs_bytes, _ = route_get("/api/status?since=1", industries, jobs)
    assert status_logs == 200
    logs_payload = json.loads(logs_bytes.decode("utf-8"))
    assert [e["stage"] for e in logs_payload["logs"]] == ["PROCESS", "FAILED", "OUTPUT"]
    assert logs_payload["next_log_id"] == 4

    status_cfg, _, cfg_bytes, _ = route_get("/api/config", industries, jobs)
    assert status_cfg == 200
    data = json.loads(cfg_bytes.decode("utf-8"))
    assert "logistics" in data["industries"]
    assert "SMB / Local Service" in data["business_types"]

    status_bad, _, _ = route_post("/api/run", b"{bad json", jobs)
    assert status_bad == 400
