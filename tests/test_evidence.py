"""Conflicting evidence is settled by the firm itself: from a filing where one decides, else on prudence."""
import json
import threading
from datetime import date

import pytest

from aladeen.dataflows import documents, factpack
from aladeen.dataflows.http import DataUnavailable, Http
from aladeen.demo import DEMO_DATE, demo_responder, synthetic_factpack
from aladeen.firm import evidence
from aladeen.firm.events import EventLog
from aladeen.firm.orchestrator import POSITIONS_FILE, ResearchRun, data_question, open_questions, record_rulings
from aladeen.firm.schemas import CouncilVerdict, DeskReviewSet, EvidencePositions
from aladeen.llm import OfflineRunner
from aladeen.quant.engine import compute_quant
from tests.test_authority import disputed

CONFLICT = "Fuel-cell order book: the revised presentation says 450 crore; the concall transcript says 600 crore."
DECK = "Order book for the fuel-cell business stood at 450 crore as on 30 June 2026, revised from 600 crore."
QUOTE = "Order book for the fuel-cell business stood at 450 crore as on 30 June 2026"
AR_PAGE = ("Consolidated Statement of Profit and Loss for the year ended March 31, 2026. Amounts in lakhs. "
           "Revenue from operations 2,15,000 1,80,000")


def deck(text=DECK, kind="presentation"):
    return {"kind": kind, "title": "Investor presentation Aug 2026", "url": "https://x.example/deck.pdf",
            "period": "Aug 2026", "pages": 20, "text": f"[page 14]\n{text}\n"}


class Agents(OfflineRunner):
    """The demo agents, with a CIO (or council) that raises a conflict and a scripted evidence judge."""

    def __init__(self, review=(), council=(), judge=None, council_complete=True):
        self.prompts = []
        self.lock = threading.Lock()

        def responder(name, schema, system, user):
            with self.lock:
                self.prompts.append((name, user))
            if schema is EvidencePositions and judge:
                if isinstance(judge, Exception):
                    raise judge
                return EvidencePositions(positions=[judge])
            out = demo_responder(name, schema, system, user)
            if schema is DeskReviewSet:
                out.unresolved_material_conflicts = list(review)
            if schema is CouncilVerdict:
                out.report_complete, out.gaps_in_report = True, []
                if name != "council_chair_closing" and council:
                    out.unresolved_material_conflicts = list(council)
                    out.report_complete = council_complete
            return out

        super().__init__(responder)

    def named(self, name):
        return [u for n, u in self.prompts if n == name]


def run(cfg, out, runner, fp=None, **kw):
    r = ResearchRun(cfg, "DEMO", DEMO_DATE, runner=runner, factpack_loader=lambda *_: fp or synthetic_factpack(),
                    out_dir=out, **kw)
    return r.run()


def position(**kw):
    return {"index": 0, "basis": "primary_filing", "position": "The order book is 450 crore, per the revised deck.",
            "quote": QUOTE, **kw}


# ------------------------------------------------------------------ the research never waits
def test_a_conflict_no_longer_stops_the_research(cfg, tmp_path):
    cfg.update(run_council=False)
    fp = synthetic_factpack()
    fp.documents = [deck()]
    agents, ev = Agents(review=[CONFLICT], judge=position()), EventLog()
    state = run(cfg, tmp_path, agents, fp, events=ev)
    assert "held" not in state and open_questions(tmp_path) is None
    assert state["report_status"] == "final" and state["final"]["rating"] in ("BUY", "HOLD", "SELL")
    [p] = state["firm_positions"]
    assert p["basis"] == "primary_filing" and p["source"] == "Investor presentation Aug 2026 p.14"
    assert not state["owner_rulings"]  # never presented as the owner's word
    for agent in ("valuation", "bull_r0", "bear_r0", "cio_decision"):
        assert "The order book is 450 crore, per the revised deck." in agents.named(agent)[0], agent
    html = (tmp_path / "report.html").read_text()
    assert "settled by a filing" in html and "Investor presentation Aug 2026 p.14" in html
    assert "The order book is 450 crore" in (tmp_path / "transcript.md").read_text()
    assert json.loads((tmp_path / "research.json").read_text())["firm_positions"][0]["question"] == CONFLICT
    assert any("Conflict settled" in e.get("text", "") for e in ev.all())


@pytest.mark.parametrize("bad", [
    position(quote="Order book for the fuel-cell business stood at 600 crore as on 30 June 2026"),  # invented
    position(quote=None), position(quote="450 crore")])  # nothing, or too little, to check
def test_a_claim_of_proof_that_is_not_in_the_evidence_is_thrown_away(cfg, tmp_path, bad):
    cfg.update(run_council=False)
    fp = synthetic_factpack()
    fp.documents = [deck()]
    state = run(cfg, tmp_path, Agents(review=[CONFLICT], judge=bad), fp)
    [p] = state["firm_positions"]
    assert p["basis"] == "prudent_assumption" and p["ruling"] == evidence.STANDARD and "source" not in p
    assert state["report_status"] == "final"


def test_a_web_page_cannot_settle_a_fact():
    ex = [{"source": "blog", "url": "u", "rank": 4, "text": DECK}]
    assert evidence._quoted_from(QUOTE, ex) is None
    assert evidence._quoted_from(QUOTE, [{**ex[0], "rank": 3}])


def test_the_research_goes_on_when_the_judge_fails(cfg, tmp_path):
    cfg.update(run_council=False)
    state = run(cfg, tmp_path, Agents(review=[CONFLICT], judge=RuntimeError("model unavailable")), disputed())
    assert state["report_status"] == "final" and state["valuation"]["target_price"]
    assert {p["basis"] for p in state["firm_positions"]} == {"prudent_assumption"}
    assert any("Evidence judge failed" in e for e in state["errors"])


# ------------------------------------------------------------------ disputed annual figures
def test_an_unsettled_figure_takes_the_prudent_reading(cfg, tmp_path):
    cfg.update(run_council=False)
    state = run(cfg, tmp_path, Agents(), disputed())
    [p] = state["firm_positions"]
    assert p["kind"] == "data" and p["basis"] == "prudent_assumption"
    # the choice is the reading that values the company lower, checked against the engine itself
    from aladeen.quant.engine import value_company
    targets = {}
    for reading in (2302, 2117.71):
        fp = disputed()
        fp.owner_facts = {data_question(b)["key"]: {"value": reading} for b in
                          compute_quant(fp, cfg, with_charts=False)["valuation_blockers"]}
        targets[reading] = value_company(compute_quant(fp, cfg, with_charts=False), cfg).target_price
    assert p["value"] == min(targets, key=targets.get)
    fact = next(f for f in state["fp"].fact_resolutions if f["status"] == "firm")
    assert fact["value"] == p["value"] and fact["feeds"] == {"Screener": 2302, "Yahoo": 2117.71}
    html = (tmp_path / "report.html").read_text()
    assert "set by the firm owner" not in html and "prudent assumption, not verified" in html


def filed(**kw):
    return position(position="The annual report gives 2,15,000 lakh.", quoted_value=215000, quoted_unit="lakh",
                    quote="Revenue from operations 2,15,000 1,80,000", **kw)


def annual_report(text=AR_PAGE):
    return {"kind": "annual_report", "title": "FY26 annual report", "url": "https://x.example/ar.pdf",
            "period": "2026", "pages": 180, "text": f"[page 112]\n{text}\n"}


def test_a_figure_found_in_the_annual_report_beats_the_vendors(cfg, tmp_path):
    cfg.update(run_council=False)
    fp = disputed()
    fp.documents = [annual_report()]
    state = run(cfg, tmp_path, Agents(judge=filed()), fp)
    [p] = state["firm_positions"]
    assert p["value"] == 2150 and p["basis"] == "primary_filing" and p["source"] == "FY26 annual report p.112"
    assert state["quant"]["default_dcf_inputs"].base_revenue == 2150


@pytest.mark.parametrize("wrong", [{"quoted_unit": "crore"}, {"quoted_unit": None}, {"quoted_unit": "%"},
                                   {"quoted_value": 225000}])
def test_a_wrong_unit_or_a_figure_outside_the_quote_is_refused(cfg, tmp_path, wrong):
    cfg.update(run_council=False)
    fp = disputed()
    fp.documents = [annual_report()]
    state = run(cfg, tmp_path, Agents(judge={**filed(), **wrong}), fp)
    [p] = state["firm_positions"]
    assert p["value"] in (2302, 2117.71) and p["basis"] == "prudent_assumption"


# ------------------------------------------------------------------ late conflicts, resume, the owner's choices
def test_a_council_conflict_goes_back_through_the_valuation_and_the_signature(cfg, tmp_path):
    cfg.update(run_council=True, council_followup=False)
    agents = Agents(council=[CONFLICT], council_complete=False)
    state = run(cfg, tmp_path, agents)
    assert state["report_status"] == "final" and state["final"]["rating"]
    assert [p["stage"] for p in state["firm_positions"]] == ["council"]
    assert len(agents.named("cio_decision")) == 2 and CONFLICT in agents.named("cio_decision")[1]
    assert CONFLICT not in agents.named("cio_decision")[0]
    assert len(agents.named("council_chair_closing")) == 1  # one look by the chair, not a second full council
    assert state["council"]["first_verdict"]["report_complete"] is False


def test_an_incomplete_report_stays_a_draft_if_the_chair_still_says_so(cfg, tmp_path):
    cfg.update(run_council=True, council_followup=False)
    agents = Agents(council=[CONFLICT], council_complete=False)
    inner = agents.responder

    def strict(name, schema, system, user):
        out = inner(name, schema, system, user)
        if name == "council_chair_closing":
            out.report_complete, out.gaps_in_report = False, ["No segment margins."]
        return out

    state = run(cfg, tmp_path, OfflineRunner(strict))
    assert state["report_status"] == "draft" and "No segment margins." in state["draft_reason"]


def test_a_resumed_research_replays_its_positions(cfg, tmp_path):
    cfg.update(run_council=True, council_followup=False)
    first = run(cfg, tmp_path, Agents(review=[CONFLICT], council=["Net debt differs between the deck and the AR."]))
    assert [p["stage"] for p in first["firm_positions"]] == ["review", "council"]
    assert len(json.loads((tmp_path / POSITIONS_FILE).read_text())) == 2
    again = Agents(review=[CONFLICT], council=["Net debt differs between the deck and the AR."])
    second = run(cfg, tmp_path, again, resume=True)
    assert again.calls == []  # every answer is reused: the same questions were asked in the same order
    assert second["firm_positions"] == first["firm_positions"] and second["final"] == first["final"]


def test_a_fresh_research_does_not_inherit_old_positions(cfg, tmp_path):
    cfg.update(run_council=False)
    run(cfg, tmp_path, Agents(review=[CONFLICT]))
    state = run(cfg, tmp_path, Agents())
    assert state["firm_positions"] == [] and not (tmp_path / POSITIONS_FILE).exists()


def test_a_paused_research_can_be_handed_to_the_firm(cfg, tmp_path):
    cfg.update(run_council=False, conflict_policy="ask")
    assert run(cfg, tmp_path, Agents(review=[CONFLICT]), disputed())["held"]
    data, conflict = open_questions(tmp_path)["questions"]
    record_rulings(tmp_path, {data["id"]: {"value": 2200}}, auto=True)  # rules on one, leaves the other
    state = run(cfg, tmp_path, Agents(review=[CONFLICT]), disputed(), resume=True)
    assert "held" not in state and state["report_status"] == "final"
    assert [r["value"] for r in state["owner_rulings"]] == [2200]
    assert [p["id"] for p in state["firm_positions"]] == [conflict["id"]]


def test_dashboard_lets_the_firm_decide(tmp_path, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    import aladeen.demo as demo_mod
    from aladeen.config import DEFAULT_CONFIG
    from aladeen.server.app import create_app

    monkeypatch.setitem(DEFAULT_CONFIG, "conflict_policy", "ask")
    monkeypatch.setattr(demo_mod, "demo_runner", lambda delay=0.0: Agents(review=[CONFLICT]))
    client = TestClient(create_app(str(tmp_path / "home")))

    def settled(run_id):
        for _ in range(200):
            rec = client.get(f"/api/runs/{run_id}").json()
            if rec["status"] != "running":
                return rec
            time.sleep(0.1)
        raise AssertionError("still running")

    run_id = client.post("/api/research", json={"demo": True}).json()["id"]
    assert settled(run_id)["status"] == "awaiting"
    assert client.post(f"/api/runs/{run_id}/resolve", json={"rulings": {}, "auto": True}).status_code == 200
    rec = settled(run_id)
    assert rec["status"] == "done" and rec["rating"] and len(rec["research"]["firm_positions"]) == 1
    assert client.put("/api/settings", json={"values": {"conflict_policy": "sometimes"}}).status_code == 400


# ------------------------------------------------------------------ efficiency
def test_the_openings_are_written_while_the_valuation_runs(cfg, tmp_path):
    """Each of the three waits until the others have started. One queued behind another would time out."""
    cfg.update(run_council=False)
    started = threading.Barrier(3, timeout=20)

    def responder(name, schema, system, user):
        if name in ("bull_r0", "bear_r0", "valuation"):
            started.wait()
        return demo_responder(name, schema, system, user)

    state = run(cfg, tmp_path, OfflineRunner(responder))
    assert [(t["side"], t["round"]) for t in state["debate"][:2]] == [("bull", 0), ("bear", 0)]


def test_pages_of_a_filing_are_parsed_once(tmp_path, monkeypatch):
    fetched = []
    monkeypatch.setattr(Http, "get", lambda self, url, **k: fetched.append(url) or b"%PDF")
    monkeypatch.setattr(documents, "extract_pages", lambda b: ["one", "two"])
    http = Http(cache_dir=str(tmp_path), timeout=5)
    assert documents.pdf_pages(http, "https://x.example/a.pdf") == ["one", "two"]
    assert documents.pdf_pages(http, "https://x.example/a.pdf") == ["one", "two"]
    assert len(fetched) == 1
    monkeypatch.setattr(documents, "extract_pages", lambda b: ["", ""])  # a scan: may be readable later
    documents.pdf_pages(http, "https://x.example/scan.pdf")
    documents.pdf_pages(http, "https://x.example/scan.pdf")
    assert len(fetched) == 3


def test_a_server_error_is_tried_again(tmp_path, monkeypatch):
    from aladeen.dataflows import http as http_mod

    class Reply:
        def __init__(self, code):
            self.status_code, self.text, self.content, self.headers = code, "ok", b"ok", {}

    replies = [Reply(503), Reply(200)]
    monkeypatch.setattr(http_mod.time, "sleep", lambda s: None)
    h = Http(cache_dir=str(tmp_path), timeout=5)
    monkeypatch.setattr(h.session, "get", lambda *a, **k: replies.pop(0))
    assert h.get("https://x.example/page") == "ok"
    monkeypatch.setattr(h.session, "get", lambda *a, **k: Reply(503))
    with pytest.raises(DataUnavailable, match="503"):
        h.get("https://x.example/other")


def test_archived_statements_keep_their_real_age(tmp_path):
    fp = synthetic_factpack()
    fp.save(tmp_path / "2026-06-01.json")
    old, day = factpack._archived_statements(tmp_path, date(2026, 7, 1))
    assert day == "2026-06-01" and old.screener["tables"]
    fp.screener["archived_on"] = "2026-06-01"  # a snapshot taken during the outage, from the June copy
    fp.save(tmp_path / "2026-09-01.json")
    assert factpack._archived_statements(tmp_path, date(2026, 9, 5))[1] == "2026-06-01"
    assert factpack._archived_statements(tmp_path, date(2026, 10, 1)) is None  # too old, whatever the file is called


def test_a_large_figure_reaches_the_agents_in_full():
    from aladeen.dataflows.authority import summary
    from aladeen.firm.staff import positions_md, rulings_md

    p = {"question": "FY26 revenue", "ruling": "Per the annual report.", "value": 1071174.5, "unit": "INR crore",
         "basis": "prudent_assumption"}
    assert "1071174.5" in positions_md([p]) and "1071174.5" in rulings_md([{**p, "id": "q-1"}])
    fact = {"period": "Mar 2026", "scope": "consolidated", "metric": "Revenue", "value": 1071174.5, "unit": "INR crore",
            "evidence": [], "status": "firm"}
    assert "1071174.5" in summary(fact)
