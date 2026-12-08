# Loominger Lead Gen

Zero-API-key, 100% open-source US SMB lead discovery and qualification pipeline.

## Features
- **Free Lead Discovery:** OpenStreetMap Overpass API (`--source overpass`) or manual CSV (`--source csv`). No Google Maps, Google Search, LinkedIn, or paid APIs.
- **Polite Crawler:** Honors `robots.txt`, custom `User-Agent`, `1–2s` per-domain delay, exponential backoff, and a hard cap of **7 pages/site** (`/`, `/contact`, `/contact-us`, `/about`, `/about-us`, `/team`, `/our-team`). Optional `--js-fallback` via Playwright (off by default).
- **Public Contact & Decision Maker Extraction:** `mailto:` + regex + `[at]`/`[dot]` de-obfuscation, image false-positive filtering, `personal` / `generic` / `none` classification, DNS `MX` verification (`dnspython`, no SMTP probing), US phone extraction, and `schema.org` JSON-LD + team/about leadership extraction.
- **HTML Qualification Signals (Boolean + Evidence):** Meta Pixel, Google Ads, LinkedIn Insight, Live Chat, CRM, Online Booking, HTML Form, Website Quality (HTTPS, viewport, copyright age, local timing/size), and ERP / Computer Vision industry hints.
- **Configurable Scoring (`config.yaml`):** Transparent weights, `High` priority when `score >= 50`, SQLite caching with `--resume`, and outreach-ready CSV export.

## Quickstart

```bash
uv sync
# Launch interactive targeting form in browser (niche, location, business type)
uv run leadgen-ui

# Or run directly via CLI
uv run leadgen --city "Dallas" --industry logistics --business-type "B2B / Industrial" --limit 50 --output output/dallas_logistics.csv
```

Manual CSV import:

```bash
uv run leadgen --source csv --input-csv examples/leads_sample.csv --output output/manual_leads.csv
```
