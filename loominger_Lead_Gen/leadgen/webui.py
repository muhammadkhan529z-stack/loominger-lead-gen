"""Local zero-dependency web targeting form for LeadGen (niche, location, business type)."""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
import threading
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from leadgen.cli import execute_pipeline
from leadgen.config import load_config

logger = logging.getLogger("leadgen.webui")

OUTPUT_DIR = Path("output")
UPLOAD_DIR = Path("data/uploads")

BUSINESS_TYPE_PRESETS: tuple[str, ...] = (
    "SMB / Local Service",
    "B2B / Industrial & Logistics",
    "Healthcare & Clinics",
    "Retail & Storefront",
    "Real Estate & Property",
    "Multi-Location / Enterprise",
)

CITY_PRESETS: tuple[str, ...] = (
    "Dallas, TX",
    "Austin, TX",
    "Houston, TX",
    "Chicago, IL",
    "Phoenix, AZ",
)


def _safe_filename(raw_name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw_name or "").strip()).strip("._")
    if not cleaned:
        return fallback
    if not cleaned.lower().endswith(".csv"):
        cleaned = f"{cleaned}.csv"
    return cleaned


def _classify_log_stage(levelno: int, message: str) -> str:
    msg_lower = message.lower()
    if levelno >= logging.ERROR or "failed" in msg_lower or "robots_blocked" in msg_lower or "403 forbidden" in msg_lower or "502 bad gateway" in msg_lower:
        return "FAILED"
    if levelno >= logging.WARNING:
        return "FAILED"
    if message.startswith("INPUT:") or "querying openstreetmap" in msg_lower or "loading manual csv" in msg_lower:
        return "INPUT"
    if message.startswith("OUTPUT:") or "scored " in msg_lower or "completed:" in msg_lower:
        return "OUTPUT"
    return "PROCESS"


class _JobLogHandler(logging.Handler):
    """Captures logs emitted by the active background worker thread."""

    def __init__(self, jobs: JobManager, thread_id: int) -> None:
        super().__init__(level=logging.INFO)
        self.jobs = jobs
        self.thread_id = thread_id

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self.thread_id:
            return
        msg = record.getMessage()
        stage = _classify_log_stage(record.levelno, msg)
        self.jobs.add_log(stage, msg)


class JobManager:
    """Tracks a single active or completed web-triggered leadgen run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._log_seq = 0
        self._logs: deque[dict[str, Any]] = deque(maxlen=600)
        self.state: dict[str, Any] = {
            "status": "idle",  # idle | running | completed | error
            "progress_current": 0,
            "progress_total": 0,
            "current_domain": "",
            "error": "",
            "summary": None,
            "preview_rows": [],
        }

    def add_log(self, stage: str, message: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        with self._lock:
            self._log_seq += 1
            self._logs.append(
                {
                    "id": self._log_seq,
                    "ts": ts,
                    "stage": stage,
                    "message": message,
                }
            )

    def snapshot(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            data = dict(self.state)
            data["logs"] = [entry for entry in self._logs if entry["id"] > since]
            data["next_log_id"] = self._log_seq
            return data

    def start_job(self, payload: dict[str, Any]) -> bool:
        with self._lock:
            if self.state["status"] == "running":
                return False
            self._logs.clear()
            self.state = {
                "status": "running",
                "progress_current": 0,
                "progress_total": 0,
                "current_domain": "Querying lead source...",
                "error": "",
                "summary": None,
                "preview_rows": [],
            }

        thread = threading.Thread(target=self._run, args=(payload,), daemon=True)
        thread.start()
        return True

    def _on_progress(self, idx: int, total: int, domain: str) -> None:
        with self._lock:
            self.state["progress_current"] = idx
            self.state["progress_total"] = total
            self.state["current_domain"] = domain

    def _run(self, payload: dict[str, Any]) -> None:
        handler = _JobLogHandler(self, threading.get_ident())
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        try:
            source = str(payload.get("source", "overpass")).strip().lower()
            if source not in {"overpass", "csv"}:
                source = "overpass"

            city = str(payload.get("city", "Dallas")).strip() or "Dallas"
            industry = str(payload.get("industry", "logistics")).strip().lower() or "logistics"
            business_type = str(payload.get("business_type", "")).strip()
            limit = max(1, min(int(payload.get("limit", 50)), 500))
            resume = bool(payload.get("resume", False))
            check_mx = bool(payload.get("check_mx", True))
            js_fallback = bool(payload.get("js_fallback", False))
            selected_services = [
                str(s).strip()
                for s in (payload.get("selected_services") or [])
                if str(s).strip()
            ]
            skip_duplicates = bool(payload.get("skip_duplicates", True))

            default_out = f"{re.sub(r'[^a-z0-9]+', '_', city.lower()).strip('_')}_{industry}.csv"
            out_name = _safe_filename(str(payload.get("output_file", "")), default_out)
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            output_path = OUTPUT_DIR / out_name

            self.add_log(
                "INPUT",
                f"INPUT: source={source} | city={city} | niche={industry} | "
                f"business_type={business_type or 'any'} | limit={limit} | "
                f"resume={resume} | mx={check_mx} | js_fallback={js_fallback}",
            )

            input_csv_path: Path = Path("examples/leads_sample.csv")
            if source == "csv":
                csv_text = str(payload.get("csv_text", "")).strip()
                if csv_text:
                    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                    input_csv_path = UPLOAD_DIR / "ui_uploaded_leads.csv"
                    input_csv_path.write_text(csv_text, encoding="utf-8")
                    self.add_log("INPUT", f"INPUT: saved uploaded CSV ({len(csv_text.splitlines())} lines)")
                elif payload.get("csv_path"):
                    input_csv_path = Path(str(payload["csv_path"]).strip())

            res = execute_pipeline(
                source=source,
                city=city,
                industry=industry,
                business_type=business_type,
                limit=limit,
                input_csv=input_csv_path,
                output=output_path,
                resume=resume,
                check_mx=check_mx,
                js_fallback=js_fallback,
                selected_services=selected_services or None,
                skip_duplicates=skip_duplicates,
                progress_callback=self._on_progress,
            )

            preview = []
            for item in sorted(res["results"], key=lambda x: x.score, reverse=True)[:25]:
                preview.append(
                    {
                        "score": item.score,
                        "priority": item.priority,
                        "company": item.lead.company,
                        "domain": item.lead.domain,
                        "business_type": item.lead.business_type,
                        "best_email": item.crawl.best_email,
                        "email_type": item.crawl.email_type,
                        "mx_valid": item.crawl.mx_valid,
                        "phone": item.crawl.phones[0] if item.crawl.phones else item.lead.phone,
                        "decision_maker": "; ".join(
                            f"{dm.name} ({dm.title})" for dm in item.crawl.decision_makers
                        ),
                        "recommended_services": item.recommended_services,
                        "crawl_status": item.crawl.status,
                    }
                )

            summary = {k: v for k, v in res.items() if k != "results"}
            summary["download_file"] = out_name
            self.add_log(
                "OUTPUT",
                f"OUTPUT: saved {summary['total_leads']} leads to {summary['output_path']} "
                f"(High={summary['priority_counts']['High']}, "
                f"Medium={summary['priority_counts']['Medium']}, "
                f"Low={summary['priority_counts']['Low']})",
            )
            with self._lock:
                self.state["status"] = "completed"
                self.state["current_domain"] = "Done"
                self.state["summary"] = summary
                self.state["preview_rows"] = preview
        except Exception as exc:
            logger.exception("Web UI job failed")
            self.add_log("FAILED", f"FAILED: {exc}")
            with self._lock:
                self.state["status"] = "error"
                self.state["error"] = str(exc)
        finally:
            root_logger.removeHandler(handler)


def render_form_html(industries: list[str]) -> str:
    """Render the self-contained targeting form HTML page."""
    industry_options = "\n".join(
        f'<option value="{html.escape(ind)}">{html.escape(ind.replace("_", " ").title())}</option>'
        for ind in industries
    )
    btype_options = "\n".join(
        f'<option value="{html.escape(bt)}">{html.escape(bt)}</option>'
        for bt in BUSINESS_TYPE_PRESETS
    )
    city_pills = "\n".join(
        f'<button type="button" class="pill" data-city="{html.escape(c)}">{html.escape(c)}</button>'
        for c in CITY_PRESETS
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>LeadGen Targeting Form</title>
  <style>
    :root {{
      --bg: #0f172a;
      --card: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-dark: #0284c7;
      --success: #22c55e;
      --warn: #f59e0b;
      --danger: #ef4444;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 24px;
    }}
    .container {{ max-width: 980px; margin: 0 auto; }}
    header {{ margin-bottom: 20px; }}
    h1 {{ margin: 0 0 6px; font-size: 1.75rem; }}
    .subtitle {{ color: var(--muted); margin: 0; font-size: 0.95rem; }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 20px;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 16px;
    }}
    label {{
      display: block;
      font-weight: 600;
      font-size: 0.88rem;
      margin-bottom: 6px;
    }}
    .hint {{ color: var(--muted); font-size: 0.78rem; margin-top: 4px; }}
    input[type="text"], input[type="number"], select, textarea {{
      width: 100%;
      background: #0f172a;
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
      font-size: 0.92rem;
    }}
    input:focus, select:focus, textarea:focus {{
      outline: none;
      border-color: var(--accent);
    }}
    .pills {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }}
    .pill {{
      background: #0f172a;
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 4px 10px;
      font-size: 0.76rem;
      cursor: pointer;
    }}
    .pill:hover {{ border-color: var(--accent); color: var(--text); }}
    .toggles {{ display: flex; flex-wrap: wrap; gap: 18px; margin-top: 14px; }}
    .check-label {{
      display: flex;
      align-items: center;
      gap: 8px;
      font-weight: 500;
      margin: 0;
      cursor: pointer;
    }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 12px; margin-top: 18px; align-items: center; }}
    button.primary {{
      background: var(--accent);
      color: #082f49;
      font-weight: 700;
      border: none;
      border-radius: 8px;
      padding: 11px 20px;
      cursor: pointer;
      font-size: 0.95rem;
    }}
    button.primary:hover {{ background: #7dd3fc; }}
    button.primary:disabled {{ opacity: 0.55; cursor: not-allowed; }}
    button.secondary {{
      background: transparent;
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 16px;
      cursor: pointer;
      font-size: 0.9rem;
    }}
    .cli-box {{
      background: #020617;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.82rem;
      color: #7dd3fc;
      overflow-x: auto;
      margin-top: 14px;
    }}
    .hidden {{ display: none; }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
      gap: 10px;
      margin: 14px 0;
    }}
    .stat {{
      background: #0f172a;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
    }}
    .stat .val {{ font-size: 1.25rem; font-weight: 700; }}
    .stat .lbl {{ color: var(--muted); font-size: 0.78rem; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.84rem; margin-top: 12px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }}
    th {{ color: var(--muted); font-weight: 600; }}
    .badge {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.75rem;
      font-weight: 700;
    }}
    .High {{ background: rgba(34,197,94,0.18); color: #4ade80; }}
    .Medium {{ background: rgba(245,158,11,0.18); color: #fbbf24; }}
    .Low {{ background: rgba(148,163,184,0.18); color: #cbd5e1; }}
    .download-btn {{
      display: inline-block;
      background: var(--success);
      color: #052e16;
      font-weight: 700;
      text-decoration: none;
      padding: 9px 16px;
      border-radius: 8px;
      font-size: 0.9rem;
    }}
    .error-box {{
      background: rgba(239,68,68,0.15);
      border: 1px solid var(--danger);
      color: #fecaca;
      padding: 10px 14px;
      border-radius: 8px;
      margin-top: 12px;
    }}
    .log-panel {{
      margin-top: 14px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: #020617;
      overflow: hidden;
    }}
    .log-toolbar {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 8px 12px;
      background: #0b1220;
      border-bottom: 1px solid var(--border);
      font-size: 0.8rem;
      color: var(--muted);
    }}
    .log-stream {{
      max-height: 280px;
      overflow-y: auto;
      padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.78rem;
      line-height: 1.45;
    }}
    .log-line {{ display: flex; gap: 8px; margin-bottom: 4px; align-items: baseline; }}
    .log-ts {{ color: #64748b; flex-shrink: 0; }}
    .log-stage {{
      flex-shrink: 0;
      font-size: 0.68rem;
      font-weight: 700;
      padding: 1px 6px;
      border-radius: 4px;
      min-width: 60px;
      text-align: center;
    }}
    .stage-INPUT {{ background: rgba(56,189,248,0.18); color: #38bdf8; }}
    .stage-PROCESS {{ background: rgba(148,163,184,0.16); color: #cbd5e1; }}
    .stage-FAILED {{ background: rgba(239,68,68,0.2); color: #f87171; }}
    .stage-OUTPUT {{ background: rgba(34,197,94,0.2); color: #4ade80; }}
    .log-msg {{ word-break: break-word; color: #e2e8f0; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>LeadGen Targeting Form</h1>
      <p class="subtitle">Zero-API-key US SMB lead discovery &amp; qualification — select your target niche, location, and business type.</p>
    </header>

    <form id="leadgen-form" class="card">
      <div class="grid">
        <div>
          <label for="industry">1. Targeted Niche / Industry</label>
          <select id="industry" name="industry">
            {industry_options}
            <option value="__custom__">Custom Niche (for CSV / custom label)</option>
          </select>
          <input id="custom-industry" type="text" class="hidden" style="margin-top:8px" placeholder="e.g. solar_installers" />
          <div class="hint">Mapped directly to OpenStreetMap tags in <code>config.yaml</code>.</div>
        </div>

        <div>
          <label for="city">2. Target Location (City / State)</label>
          <input id="city" name="city" type="text" value="Dallas, TX" required placeholder="e.g. Dallas, TX" />
          <div class="pills">{city_pills}</div>
        </div>

        <div>
          <label for="business-type">3. Business Type / Segment</label>
          <select id="business-type" name="business_type">
            {btype_options}
            <option value="__custom__">Custom Business Type...</option>
          </select>
          <input id="custom-business-type" type="text" class="hidden" style="margin-top:8px" placeholder="e.g. Multi-truck HVAC contractors" />
          <div class="hint">Saved with every lead and included in outreach CSV.</div>
        </div>
      </div>

      <hr style="border:none;border-top:1px solid var(--border);margin:18px 0" />

      <div class="grid">
        <div>
          <label for="source">Lead Source</label>
          <select id="source" name="source">
            <option value="overpass">OpenStreetMap Overpass API (Free)</option>
            <option value="csv">Manual CSV Import / Upload</option>
          </select>
        </div>

        <div>
          <label for="limit">Max Unique Domains (Limit)</label>
          <input id="limit" name="limit" type="number" min="1" max="500" value="50" />
        </div>

        <div>
          <label for="output-file">Output CSV Filename</label>
          <input id="output-file" name="output_file" type="text" placeholder="auto (e.g. dallas_tx_logistics.csv)" />
        </div>
      </div>

      <div id="csv-section" class="hidden" style="margin-top:14px">
        <label for="csv-file">Upload CSV or Paste Rows (<code>company,website,phone,city,industry,business_type</code>)</label>
        <input id="csv-file" type="file" accept=".csv,text/csv" style="margin-bottom:8px" />
        <textarea id="csv-text" rows="4" placeholder="company,website,phone,city,industry&#10;Acme Logistics,https://acme.com,(214) 555-0199,Dallas,logistics"></textarea>
      </div>

      <div style="margin-top:14px">
        <label style="display:block;margin-bottom:6px">Target Services (Filter — extract leads needing these services)</label>
        <div class="toggles" id="service-filters" style="margin-top:0">
          <label class="check-label"><input type="checkbox" name="service_filter" value="Mobile App Development" checked /> Mobile App Development</label>
          <label class="check-label"><input type="checkbox" name="service_filter" value="Web Design & Development" checked /> Web Design &amp; Development</label>
          <label class="check-label"><input type="checkbox" name="service_filter" value="AI Chatbot / Automation" checked /> AI Chatbot / Automation</label>
          <label class="check-label"><input type="checkbox" name="service_filter" value="CRM Setup" checked /> CRM Setup</label>
          <label class="check-label"><input type="checkbox" name="service_filter" value="AI Booking Bot" checked /> AI Booking Bot</label>
          <label class="check-label"><input type="checkbox" name="service_filter" value="ERP Integration" /> ERP Integration</label>
          <label class="check-label"><input type="checkbox" name="service_filter" value="Computer Vision" /> Computer Vision</label>
        </div>
      </div>

      <div class="toggles">
        <label class="check-label"><input type="checkbox" id="skip-duplicates" checked /> Skip duplicate / previously exported leads</label>
        <label class="check-label"><input type="checkbox" id="resume" checked /> Resume from SQLite cache</label>
        <label class="check-label"><input type="checkbox" id="check-mx" checked /> DNS MX email check (dnspython)</label>
        <label class="check-label"><input type="checkbox" id="js-fallback" /> Playwright JS fallback (optional)</label>
      </div>

      <div class="cli-box" id="cli-preview"></div>

      <div class="actions">
        <button type="submit" class="primary" id="run-btn">Run Lead Generation</button>
        <button type="button" class="secondary" id="copy-cli-btn">Copy CLI Command</button>
      </div>
    </form>

    <section id="status-card" class="card hidden">
      <h2 style="margin:0 0 8px;font-size:1.15rem">Run Status</h2>
      <div id="status-text" style="color:var(--muted)">Waiting...</div>
      <div id="error-box" class="error-box hidden"></div>
      <div class="log-panel">
        <div class="log-toolbar">
          <span>Live Logs (<span id="log-count">0</span>) — Input / Processing / Failed / Output</span>
          <div style="display:flex;gap:12px;align-items:center">
            <label class="check-label" style="font-size:0.78rem"><input type="checkbox" id="auto-scroll" checked /> Auto-scroll</label>
            <button type="button" class="pill" id="copy-logs-btn">Copy Logs</button>
          </div>
        </div>
        <div id="log-stream" class="log-stream"></div>
      </div>
      <div id="results-area" class="hidden">
        <div class="stats" id="stats-grid"></div>
        <div style="margin:10px 0"><a id="download-link" class="download-btn" href="#">Download Outreach CSV</a></div>
        <table>
          <thead>
            <tr>
              <th>Score</th>
              <th>Company</th>
              <th>Type</th>
              <th>Email / MX</th>
              <th>Phone</th>
              <th>Decision Maker</th>
              <th>Recommended Services</th>
            </tr>
          </thead>
          <tbody id="preview-body"></tbody>
        </table>
      </div>
    </section>
  </div>

  <script>
    const form = document.getElementById('leadgen-form');
    const industrySel = document.getElementById('industry');
    const customIndustry = document.getElementById('custom-industry');
    const btypeSel = document.getElementById('business-type');
    const customBtype = document.getElementById('custom-business-type');
    const sourceSel = document.getElementById('source');
    const csvSection = document.getElementById('csv-section');
    const csvFileInput = document.getElementById('csv-file');
    const csvTextArea = document.getElementById('csv-text');
    const cityInput = document.getElementById('city');
    const limitInput = document.getElementById('limit');
    const outInput = document.getElementById('output-file');
    const resumeChk = document.getElementById('resume');
    const mxChk = document.getElementById('check-mx');
    const jsChk = document.getElementById('js-fallback');
    const cliPreview = document.getElementById('cli-preview');
    const runBtn = document.getElementById('run-btn');

    function selectedIndustry() {{
      return industrySel.value === '__custom__' ? (customIndustry.value.trim() || 'custom') : industrySel.value;
    }}
    function selectedBusinessType() {{
      return btypeSel.value === '__custom__' ? customBtype.value.trim() : btypeSel.value;
    }}

    function updateUI() {{
      customIndustry.classList.toggle('hidden', industrySel.value !== '__custom__');
      customBtype.classList.toggle('hidden', btypeSel.value !== '__custom__');
      csvSection.classList.toggle('hidden', sourceSel.value !== 'csv');

      const ind = selectedIndustry();
      const city = cityInput.value.trim() || 'Dallas';
      const btype = selectedBusinessType();
      const lim = limitInput.value || '50';
      const slug = (city + '_' + ind).toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_|_$/g, '');
      const out = outInput.value.trim() || ('output/' + slug + '.csv');

      let cmd = `uv run leadgen --source ${{sourceSel.value}} --city "${{city}}" --industry "${{ind}}"`;
      if (btype) cmd += ` --business-type "${{btype}}"`;
      cmd += ` --limit ${{lim}} --output "${{out}}"`;
      if (sourceSel.value === 'csv') cmd += ` --input-csv leads.csv`;
      if (resumeChk.checked) cmd += ` --resume`;
      if (!mxChk.checked) cmd += ` --no-mx`;
      if (jsChk.checked) cmd += ` --js-fallback`;
      cliPreview.textContent = cmd;
    }}

    document.querySelectorAll('.pill[data-city]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        cityInput.value = btn.dataset.city;
        updateUI();
      }});
    }});

    csvFileInput.addEventListener('change', async (e) => {{
      const file = e.target.files[0];
      if (file) {{
        csvTextArea.value = await file.text();
      }}
    }});

    [industrySel, customIndustry, btypeSel, customBtype, sourceSel, cityInput, limitInput, outInput, resumeChk, mxChk, jsChk]
      .forEach(el => el.addEventListener('input', updateUI));
    updateUI();

    document.getElementById('copy-cli-btn').addEventListener('click', async () => {{
      await navigator.clipboard.writeText(cliPreview.textContent);
      alert('CLI command copied!');
    }});

    let pollTimer = null;
    let lastLogId = 0;
    const logStream = document.getElementById('log-stream');
    const logCountEl = document.getElementById('log-count');
    const autoScrollChk = document.getElementById('auto-scroll');

    function appendLogs(entries) {{
      if (!entries || !entries.length) return;
      for (const entry of entries) {{
        const row = document.createElement('div');
        row.className = 'log-line';

        const ts = document.createElement('span');
        ts.className = 'log-ts';
        ts.textContent = `[${{entry.ts}}]`;

        const badge = document.createElement('span');
        badge.className = 'log-stage stage-' + entry.stage;
        badge.textContent = entry.stage;

        const msg = document.createElement('span');
        msg.className = 'log-msg';
        msg.textContent = entry.message;

        row.appendChild(ts);
        row.appendChild(badge);
        row.appendChild(msg);
        logStream.appendChild(row);
      }}
      logCountEl.textContent = String(logStream.children.length);
      if (autoScrollChk.checked) {{
        logStream.scrollTop = logStream.scrollHeight;
      }}
    }}

    document.getElementById('copy-logs-btn').addEventListener('click', async () => {{
      const text = Array.from(logStream.children).map(el => el.textContent).join('\\n');
      await navigator.clipboard.writeText(text);
    }});

    async function pollStatus() {{
      const resp = await fetch('/api/status?since=' + lastLogId);
      const data = await resp.json();
      if (data.logs && data.logs.length) {{
        appendLogs(data.logs);
        lastLogId = data.next_log_id || lastLogId;
      }}
      const statusText = document.getElementById('status-text');
      const errorBox = document.getElementById('error-box');
      const resultsArea = document.getElementById('results-area');

      if (data.status === 'running') {{
        const prog = data.progress_total ? `${{data.progress_current}}/${{data.progress_total}} — ` : '';
        statusText.textContent = `Running: ${{prog}}${{data.current_domain}}`;
        return;
      }}

      clearInterval(pollTimer);
      pollTimer = null;
      runBtn.disabled = false;

      if (data.status === 'error') {{
        statusText.textContent = 'Run failed.';
        errorBox.textContent = data.error;
        errorBox.classList.remove('hidden');
        return;
      }}

      if (data.status === 'completed' && data.summary) {{
        const s = data.summary;
        statusText.textContent = `Completed: ${{s.city}} | ${{s.industry}} | ${{s.business_type || 'Any'}}`;
        resultsArea.classList.remove('hidden');
        document.getElementById('download-link').href = '/api/download?file=' + encodeURIComponent(s.download_file);

        document.getElementById('stats-grid').innerHTML = `
          <div class="stat"><div class="val">${{s.total_leads}}</div><div class="lbl">Unique Leads</div></div>
          <div class="stat"><div class="val">${{s.priority_counts.High}}</div><div class="lbl">High Priority</div></div>
          <div class="stat"><div class="val">${{s.email_counts.personal}} / ${{s.email_counts.generic}}</div><div class="lbl">Personal / Generic Email</div></div>
          <div class="stat"><div class="val">${{s.mx_valid_count}}</div><div class="lbl">Valid MX Domains</div></div>
        `;

        const tbody = document.getElementById('preview-body');
        tbody.innerHTML = '';
        function textCell(val, subVal) {{
          const td = document.createElement('td');
          const main = document.createElement('div');
          main.textContent = val || '-';
          td.appendChild(main);
          if (subVal) {{
            const sub = document.createElement('small');
            sub.style.color = 'var(--muted)';
            sub.textContent = subVal;
            td.appendChild(sub);
          }}
          return td;
        }}
        for (const r of data.preview_rows) {{
          const tr = document.createElement('tr');
          const scoreTd = document.createElement('td');
          const badge = document.createElement('span');
          badge.className = 'badge ' + r.priority;
          badge.textContent = `${{r.score}} (${{r.priority}})`;
          scoreTd.appendChild(badge);
          tr.appendChild(scoreTd);
          tr.appendChild(textCell(r.company, r.domain));
          tr.appendChild(textCell(r.business_type));
          tr.appendChild(textCell(r.best_email, `${{r.email_type}} | MX: ${{r.mx_valid ?? '-'}}`));
          tr.appendChild(textCell(r.phone));
          tr.appendChild(textCell(r.decision_maker));
          tr.appendChild(textCell(r.recommended_services));
          tbody.appendChild(tr);
        }}
      }}
    }}

    form.addEventListener('submit', async (e) => {{
      e.preventDefault();
      lastLogId = 0;
      logStream.innerHTML = '';
      logCountEl.textContent = '0';
      document.getElementById('status-card').classList.remove('hidden');
      document.getElementById('error-box').classList.add('hidden');
      document.getElementById('results-area').classList.add('hidden');
      document.getElementById('status-text').textContent = 'Starting pipeline...';
      runBtn.disabled = true;

      const payload = {{
        source: sourceSel.value,
        city: cityInput.value.trim(),
        industry: selectedIndustry(),
        business_type: selectedBusinessType(),
        limit: parseInt(limitInput.value || '50', 10),
        output_file: outInput.value.trim(),
        csv_text: csvTextArea.value,
        resume: resumeChk.checked,
        check_mx: mxChk.checked,
        js_fallback: jsChk.checked,
        skip_duplicates: document.getElementById('skip-duplicates').checked,
        selected_services: Array.from(document.querySelectorAll('input[name="service_filter"]:checked')).map(el => el.value),
      }};

      const resp = await fetch('/api/run', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(payload),
      }});
      if (!resp.ok) {{
        const err = await resp.json();
        document.getElementById('error-box').textContent = err.error || 'Failed to start job';
        document.getElementById('error-box').classList.remove('hidden');
        runBtn.disabled = false;
        return;
      }}
      pollTimer = setInterval(pollStatus, 1000);
    }});
  </script>
</body>
</html>"""


def route_get(
    raw_path: str, industries: list[str], jobs: JobManager
) -> tuple[int, str, bytes, dict[str, str]]:
    """Pure HTTP GET router returning (status, content_type, body, extra_headers)."""
    parsed = urlparse(raw_path)
    if parsed.path == "/":
        body = render_form_html(industries).encode("utf-8")
        return HTTPStatus.OK, "text/html; charset=utf-8", body, {}

    if parsed.path == "/api/config":
        body = json.dumps(
            {
                "industries": industries,
                "business_types": list(BUSINESS_TYPE_PRESETS),
                "cities": list(CITY_PRESETS),
            }
        ).encode("utf-8")
        return HTTPStatus.OK, "application/json; charset=utf-8", body, {}

    if parsed.path == "/api/status":
        qs = parse_qs(parsed.query)
        try:
            since = int((qs.get("since") or ["0"])[0])
        except ValueError:
            since = 0
        body = json.dumps(jobs.snapshot(since=since)).encode("utf-8")
        return HTTPStatus.OK, "application/json; charset=utf-8", body, {}

    if parsed.path == "/api/download":
        qs = parse_qs(parsed.query)
        raw_file = (qs.get("file") or [""])[0]
        safe_name = Path(raw_file).name
        target = (OUTPUT_DIR / safe_name).resolve()
        if not safe_name or not target.exists() or target.parent != OUTPUT_DIR.resolve():
            return (
                HTTPStatus.NOT_FOUND,
                "application/json; charset=utf-8",
                json.dumps({"error": "File not found"}).encode("utf-8"),
                {},
            )
        return (
            HTTPStatus.OK,
            "text/csv; charset=utf-8",
            target.read_bytes(),
            {"Content-Disposition": f'attachment; filename="{safe_name}"'},
        )

    return (
        HTTPStatus.NOT_FOUND,
        "application/json; charset=utf-8",
        json.dumps({"error": "Not found"}).encode("utf-8"),
        {},
    )


def route_post(
    raw_path: str, body_bytes: bytes, jobs: JobManager
) -> tuple[int, str, bytes]:
    """Pure HTTP POST router returning (status, content_type, body)."""
    parsed = urlparse(raw_path)
    if parsed.path != "/api/run":
        return (
            HTTPStatus.NOT_FOUND,
            "application/json; charset=utf-8",
            json.dumps({"error": "Not found"}).encode("utf-8"),
        )
    try:
        payload = json.loads((body_bytes or b"{}").decode("utf-8"))
    except json.JSONDecodeError:
        return (
            HTTPStatus.BAD_REQUEST,
            "application/json; charset=utf-8",
            json.dumps({"error": "Invalid JSON payload"}).encode("utf-8"),
        )
    if not jobs.start_job(payload):
        return (
            HTTPStatus.CONFLICT,
            "application/json; charset=utf-8",
            json.dumps({"error": "A lead generation job is already running"}).encode("utf-8"),
        )
    return (
        HTTPStatus.ACCEPTED,
        "application/json; charset=utf-8",
        json.dumps({"started": True}).encode("utf-8"),
    )


def make_handler(industries: list[str], jobs: JobManager) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to loaded industries and JobManager."""

    class LeadGenUIHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug(fmt, *args)

        def _write_response(
            self,
            status: int,
            content_type: str,
            body: bytes,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            status, ctype, body, extra = route_get(self.path, industries, jobs)
            self._write_response(status, ctype, body, extra)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            status, ctype, body = route_post(self.path, raw, jobs)
            self._write_response(status, ctype, body)

    return LeadGenUIHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="leadgen-ui",
        description="Launch local web targeting form for LeadGen.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    parser.add_argument("--config", default=None, help="Optional path to config.yaml.")
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Do not open a browser window automatically.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    cfg = load_config(args.config)
    industries = sorted(cfg.industries.keys())
    jobs = JobManager()
    handler_cls = make_handler(industries, jobs)
    server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    url = f"http://{args.host}:{args.port}"
    logger.info("LeadGen Targeting Form running at %s (Ctrl+C to stop)", url)

    if not args.no_open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down LeadGen UI.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
