"""Annual reports and concall transcripts: download, extract text, select what to read.

``focused`` mode keeps the sections of an annual report that matter most to an
equity analyst (MD&A, auditor's report, related parties, contingent liabilities,
segments, borrowings, shareholding/pledge, remuneration) plus the full text of
each concall transcript, within a character budget. ``full`` mode keeps every page;
the filings analyst then reads the document in chunks.
"""

from __future__ import annotations

import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from aladeen.dataflows.authority import filed_rows
from aladeen.dataflows.http import DataUnavailable, Http

ANNUAL_REPORT_KEYWORDS = {
    "management discussion": 5, "md&a": 5, "key audit matter": 5, "independent auditor": 4,
    "emphasis of matter": 6, "qualified opinion": 6, "related party": 5, "contingent liabilit": 5,
    "segment": 3, "borrowings": 3, "pledge": 5, "remuneration": 3, "outlook": 3, "capex": 3,
    "capital expenditure": 3, "order book": 4, "exceptional item": 5, "going concern": 6,
    "guarantee": 3, "subsidiar": 2, "risk management": 3, "dividend distribution": 2,
    "business responsibility": 2, "brsr": 2, "scope 1": 2, "greenhouse": 2,
}


@dataclass
class Document:
    kind: str  # annual_report | concall
    title: str
    url: str
    period: str | None = None
    pages: int = 0
    text: str = ""
    error: str | None = None
    selected_pages: list[int] = field(default_factory=list)

    filed_rows: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "kind": self.kind, "title": self.title, "url": self.url, "period": self.period,
            "pages": self.pages, "chars": len(self.text), "error": self.error,
            "selected_pages": self.selected_pages[:60], "filed_rows": self.filed_rows,
        }


def extract_pages(pdf_bytes: bytes) -> list[str]:
    from pypdf import PdfReader

    if not pdf_bytes.startswith(b"%PDF"):
        raise DataUnavailable("Response is not a PDF (the host may block automated downloads)")
    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages = []
    for p in reader.pages:
        try:
            pages.append(re.sub(r"[ \t]+", " ", p.extract_text() or ""))
        except Exception:  # damaged page
            pages.append("")
    return pages


PAGES_TTL = 180 * 86400  # a filing does not change once it is on the exchange
WORKERS = 4  # downloads at once: quick, and still polite to the exchange


def pdf_pages(http: Http, url: str) -> list[str]:
    """The text of every page of a filing. Kept on disk after the first read, so the next research, a retry or the
    evidence desk does not download and parse the same PDF again."""
    cached = getattr(http, "_cache_path", lambda *_: None)(url, ".pages.json")
    if cached and cached.exists() and time.time() - cached.stat().st_mtime < PAGES_TTL:
        try:
            return json.loads(cached.read_text(encoding="utf-8"))
        except ValueError:
            pass  # half-written: read the filing again
    pages = extract_pages(http.get(url, binary=True))
    if cached and any(p.strip() for p in pages):
        cached.write_text(json.dumps(pages), encoding="utf-8")
    return pages


def score_page(text: str) -> int:
    low = text.lower()
    return sum(w for k, w in ANNUAL_REPORT_KEYWORDS.items() if k in low)


def select_pages(pages: list[str], budget: int) -> tuple[str, list[int]]:
    ranked = sorted(range(len(pages)), key=lambda i: score_page(pages[i]), reverse=True)
    chosen: list[int] = []
    used = 0
    for i in ranked:
        if score_page(pages[i]) == 0:
            break
        if used + len(pages[i]) > budget:
            continue
        chosen.append(i)
        used += len(pages[i])
    chosen.sort()
    text = "\n".join(f"[page {i + 1}]\n{pages[i]}" for i in chosen)
    return text, [i + 1 for i in chosen]


def load_document(http: Http, kind: str, title: str, url: str, period: str | None,
                  mode: str, budget: int, fallback=None) -> Document:
    """``fallback(url) -> (text, source)`` is tried when the direct download fails (e.g. BSE blocks it)."""
    doc = Document(kind=kind, title=title, url=url, period=period)
    try:
        pages = pdf_pages(http, url)
    except Exception as e:
        if fallback is None:
            doc.error = str(e)
            return doc
        try:
            text, source = fallback(url)
        except Exception as e2:  # noqa: BLE001
            doc.error = f"{e}; backup: {e2}"
            return doc
        # shortcut: backup text has no page breaks, so 4,000-character chunks stand in for pages
        pages = [text[i:i + 4000] for i in range(0, len(text), 4000)]
        doc.title = f"{title} (read via {source})"
    else:
        if kind == "annual_report":
            doc.filed_rows = filed_rows(pages)
    doc.pages = len(pages)
    if kind == "annual_report" and mode == "focused":
        doc.text, doc.selected_pages = select_pages(pages, budget)
    else:
        full = "\n".join(f"[page {i + 1}]\n{p}" for i, p in enumerate(pages))
        doc.text = full if mode == "full" else full[:budget]
        doc.selected_pages = list(range(1, len(pages) + 1))
    return doc


_QTR = re.compile(r"(Q[1-4])\s*[-_ ]?\s*FY\s*[-_ ]?(\d{2,4})", re.I)


def quarter_label(*texts: str | None) -> str | None:
    """'.../FY-2027/q1/transcript/Q1FY27-Transcript.pdf' -> 'Q1 FY27'. Screener dates a call by when it was
    posted, so the fiscal quarter is read from the file name where it is there."""
    for t in texts:
        m = _QTR.search(t or "")
        if m:
            return f"{m.group(1).upper()} FY{m.group(2)[-2:]}"
    return None


def _call_title(kind: str, c: dict, url: str) -> str:
    q = quarter_label(url, c.get("transcript"), c.get("ppt"))
    return f"{kind} {c.get('period')}" + (f" ({q})" if q else "")


def collect(http: Http, documents: dict, max_annual: int, max_concalls: int, mode: str,
            budget: int, fallback=None, max_presentations: int = 2) -> list[Document]:
    jobs: list[tuple] = []
    ars = sorted(documents.get("annual_reports", []), key=lambda d: d.get("year") or 0, reverse=True)
    for ar in ars[:max_annual]:
        jobs.append(("annual_report", ar["title"], ar["url"], str(ar.get("year")), mode))
    concalls = documents.get("concalls", [])
    calls = [c for c in concalls if c.get("transcript")]
    for c in calls[:max_concalls]:
        jobs.append(("concall", _call_title("Concall transcript", c, c["transcript"]), c["transcript"],
                     c.get("period"), mode))
    # Investor presentations of the latest quarters: often the only document for the newest results.
    decks = [c for c in concalls if c.get("ppt")][:max_presentations]
    for c in decks:
        jobs.append(("presentation", _call_title("Investor presentation", c, c["ppt"]), c["ppt"], c.get("period"),
                     "full"))
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:  # map keeps the order of the list
        return list(ex.map(lambda j: load_document(http, *j, budget, fallback), jobs))


def latest_call_gap(documents: dict) -> str | None:
    """A caveat when the newest results call on the list has no transcript."""
    concalls = documents.get("concalls", [])
    if concalls and not concalls[0].get("transcript"):
        c = concalls[0]
        q = quarter_label(c.get("ppt"), c.get("recording"))
        return (f"The latest results call ({c.get('period')}{', ' + q if q else ''}) has no transcript in the "
                "sources; its investor presentation is used where it could be read.")
    return None


def read_announcements(http: Http, announcements: list[dict], limit: int, chars: int, fallback=None) -> int:
    """Adds ``text`` (up to ``chars``) to the newest ``limit`` exchange announcements. Returns how many were read."""
    n = 0
    todo = [a for a in announcements[:limit] if a.get("url") and not a.get("text")]
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        docs = list(ex.map(lambda a: load_document(http, "announcement", a.get("title", ""), a["url"], a.get("date"),
                                                   "full", chars, fallback), todo))
    for a, d in zip(todo, docs, strict=True):
        if not d.error and d.text.strip():
            a["text"] = re.sub(r"\[page \d+\]\n", "", d.text)[:chars]
            n += 1
    return n
