"""SQLite persistence layer for caching leads, crawl results, and signals."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from leadgen.models import (
    CrawlOutcome,
    DecisionMaker,
    LeadRecord,
    QualificationSignals,
    ScoredLead,
    SignalFlag,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class LeadStore:
    """Thread-safe / single-process SQLite store supporting incremental --resume."""

    def __init__(self, db_path: Path | str = Path("data/leadgen.db")) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS leads (
                    domain TEXT PRIMARY KEY,
                    company TEXT NOT NULL,
                    website TEXT NOT NULL,
                    source TEXT NOT NULL,
                    city TEXT NOT NULL,
                    industry TEXT NOT NULL,
                    business_type TEXT NOT NULL DEFAULT '',
                    phone TEXT,
                    address TEXT,
                    lat REAL,
                    lon REAL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS crawl_results (
                    domain TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    error TEXT,
                    pages_fetched INTEGER NOT NULL,
                    final_url TEXT,
                    https_ok INTEGER NOT NULL,
                    avg_load_time_ms REAL NOT NULL,
                    max_page_size_kb REAL NOT NULL,
                    emails_json TEXT NOT NULL,
                    best_email TEXT,
                    email_type TEXT NOT NULL,
                    mx_valid INTEGER,
                    mx_hosts_json TEXT NOT NULL,
                    phones_json TEXT NOT NULL,
                    decision_makers_json TEXT NOT NULL,
                    crawled_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS signal_results (
                    domain TEXT PRIMARY KEY,
                    signals_json TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    priority TEXT NOT NULL,
                    score_breakdown TEXT NOT NULL,
                    recommended_services TEXT NOT NULL,
                    pain_points TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_leads (
                    domain TEXT PRIMARY KEY,
                    phone_norm TEXT NOT NULL DEFAULT '',
                    company_key TEXT NOT NULL DEFAULT '',
                    seen_at TEXT NOT NULL
                );
                """
            )
            # Migrate pre-existing SQLite databases that lack business_type
            cols = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(leads)").fetchall()
            }
            if "business_type" not in cols:
                self._conn.execute(
                    "ALTER TABLE leads ADD COLUMN business_type TEXT NOT NULL DEFAULT ''"
                )

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def normalize_phone(phone: str | None) -> str:
        if not phone:
            return ""
        digits = "".join(ch for ch in phone if ch.isdigit())
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        return digits

    @staticmethod
    def normalize_company(company: str | None) -> str:
        if not company:
            return ""
        return "".join(ch.lower() for ch in company if ch.isalnum())

    def is_duplicate(
        self,
        domain: str,
        phone: str | None = None,
        company: str | None = None,
    ) -> bool:
        """Return True if domain, normalized phone, or normalized company was already seen."""
        dom = (domain or "").strip().lower()
        if dom.startswith("www."):
            dom = dom[4:]
        if dom:
            row = self._conn.execute(
                "SELECT 1 FROM seen_leads WHERE domain = ? LIMIT 1", (dom,)
            ).fetchone()
            if row is not None:
                return True
        p_norm = self.normalize_phone(phone)
        if len(p_norm) >= 7:
            row = self._conn.execute(
                "SELECT 1 FROM seen_leads WHERE phone_norm = ? LIMIT 1", (p_norm,)
            ).fetchone()
            if row is not None:
                return True
        c_key = self.normalize_company(company)
        if len(c_key) >= 4:
            row = self._conn.execute(
                "SELECT 1 FROM seen_leads WHERE company_key = ? LIMIT 1", (c_key,)
            ).fetchone()
            if row is not None:
                return True
        return False

    def mark_seen(self, leads: list[LeadRecord]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._conn:
            for lead in leads:
                dom = (lead.domain or "").strip().lower()
                if dom.startswith("www."):
                    dom = dom[4:]
                if not dom:
                    continue
                self._conn.execute(
                    """
                    INSERT INTO seen_leads (domain, phone_norm, company_key, seen_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(domain) DO UPDATE SET
                        phone_norm=excluded.phone_norm,
                        company_key=excluded.company_key,
                        seen_at=excluded.seen_at
                    """,
                    (
                        dom,
                        self.normalize_phone(lead.phone),
                        self.normalize_company(lead.company),
                        now,
                    ),
                )

    def upsert_lead(self, lead: LeadRecord) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO leads (
                    domain, company, website, source, city, industry, business_type,
                    phone, address, lat, lon, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    company=excluded.company,
                    website=excluded.website,
                    source=excluded.source,
                    city=excluded.city,
                    industry=excluded.industry,
                    business_type=COALESCE(NULLIF(excluded.business_type, ''), leads.business_type),
                    phone=COALESCE(NULLIF(excluded.phone, ''), leads.phone),
                    address=COALESCE(NULLIF(excluded.address, ''), leads.address),
                    lat=COALESCE(excluded.lat, leads.lat),
                    lon=COALESCE(excluded.lon, leads.lon)
                """,
                (
                    lead.domain,
                    lead.company,
                    lead.website,
                    lead.source,
                    lead.city,
                    lead.industry,
                    lead.business_type,
                    lead.phone,
                    lead.address,
                    lead.lat,
                    lead.lon,
                    _utc_now(),
                ),
            )

    def save_crawl(self, crawl: CrawlOutcome) -> None:
        dm_payload = [
            {"name": dm.name, "title": dm.title, "source_url": dm.source_url}
            for dm in crawl.decision_makers
        ]
        mx_int = None if crawl.mx_valid is None else (1 if crawl.mx_valid else 0)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO crawl_results (
                    domain, status, error, pages_fetched, final_url, https_ok,
                    avg_load_time_ms, max_page_size_kb, emails_json, best_email,
                    email_type, mx_valid, mx_hosts_json, phones_json,
                    decision_makers_json, crawled_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    status=excluded.status,
                    error=excluded.error,
                    pages_fetched=excluded.pages_fetched,
                    final_url=excluded.final_url,
                    https_ok=excluded.https_ok,
                    avg_load_time_ms=excluded.avg_load_time_ms,
                    max_page_size_kb=excluded.max_page_size_kb,
                    emails_json=excluded.emails_json,
                    best_email=excluded.best_email,
                    email_type=excluded.email_type,
                    mx_valid=excluded.mx_valid,
                    mx_hosts_json=excluded.mx_hosts_json,
                    phones_json=excluded.phones_json,
                    decision_makers_json=excluded.decision_makers_json,
                    crawled_at=excluded.crawled_at
                """,
                (
                    crawl.domain,
                    crawl.status,
                    crawl.error,
                    crawl.pages_fetched,
                    crawl.final_url,
                    1 if crawl.https_ok else 0,
                    crawl.avg_load_time_ms,
                    crawl.max_page_size_kb,
                    json.dumps(crawl.emails),
                    crawl.best_email,
                    crawl.email_type,
                    mx_int,
                    json.dumps(crawl.mx_hosts),
                    json.dumps(crawl.phones),
                    json.dumps(dm_payload),
                    _utc_now(),
                ),
            )

    def save_scored(self, scored: ScoredLead) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO signal_results (
                    domain, signals_json, score, priority,
                    score_breakdown, recommended_services, pain_points, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    signals_json=excluded.signals_json,
                    score=excluded.score,
                    priority=excluded.priority,
                    score_breakdown=excluded.score_breakdown,
                    recommended_services=excluded.recommended_services,
                    pain_points=excluded.pain_points,
                    updated_at=excluded.updated_at
                """,
                (
                    scored.lead.domain,
                    json.dumps(scored.signals.as_dict()),
                    scored.score,
                    scored.priority,
                    scored.score_breakdown,
                    scored.recommended_services,
                    scored.pain_points,
                    _utc_now(),
                ),
            )

    def get_cached_scored(self, domain: str) -> ScoredLead | None:
        """Return a fully hydrated ScoredLead if already processed in SQLite."""
        row = self._conn.execute(
            """
            SELECT l.*, c.*, s.signals_json, s.score, s.priority,
                   s.score_breakdown, s.recommended_services, s.pain_points
            FROM leads l
            JOIN crawl_results c ON l.domain = c.domain
            JOIN signal_results s ON l.domain = s.domain
            WHERE l.domain = ?
            """,
            (domain,),
        ).fetchone()
        if row is None:
            return None

        lead = LeadRecord(
            domain=row["domain"],
            company=row["company"],
            website=row["website"],
            source=row["source"],
            city=row["city"],
            industry=row["industry"],
            business_type=row["business_type"] or "",
            phone=row["phone"] or "",
            address=row["address"] or "",
            lat=row["lat"],
            lon=row["lon"],
        )
        dms = [
            DecisionMaker(
                name=d["name"],
                title=d["title"],
                source_url=d.get("source_url", ""),
            )
            for d in json.loads(row["decision_makers_json"])
        ]
        mx_raw = row["mx_valid"]
        crawl = CrawlOutcome(
            domain=row["domain"],
            status=row["status"],
            error=row["error"] or "",
            pages_fetched=row["pages_fetched"],
            final_url=row["final_url"] or "",
            https_ok=bool(row["https_ok"]),
            avg_load_time_ms=row["avg_load_time_ms"],
            max_page_size_kb=row["max_page_size_kb"],
            emails=json.loads(row["emails_json"]),
            best_email=row["best_email"] or "",
            email_type=row["email_type"],
            mx_valid=None if mx_raw is None else bool(mx_raw),
            mx_hosts=json.loads(row["mx_hosts_json"]),
            phones=json.loads(row["phones_json"]),
            decision_makers=dms,
        )
        sig_data = json.loads(row["signals_json"])
        signals = QualificationSignals(
            **{
                k: SignalFlag(detected=bool(v["detected"]), evidence=v.get("evidence", ""))
                for k, v in sig_data.items()
            }
        )
        return ScoredLead(
            lead=lead,
            crawl=crawl,
            signals=signals,
            score=row["score"],
            priority=row["priority"],
            score_breakdown=row["score_breakdown"],
            recommended_services=row["recommended_services"],
            pain_points=row["pain_points"],
        )
