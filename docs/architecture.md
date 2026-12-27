# Architecture

AlaDeen Capital Research is a small research firm made of AI agents, led by a Chief Investment Officer, with a
local browser dashboard. Its central design choice is the split between **code that produces numbers** and
**agents that produce judgement**.

```
aladeen TCS ──► CLI ──► dashboard (FastAPI, 127.0.0.1:8765) ──► RunManager ──► ResearchRun (thread)
                                 ▲                                                  │
                     browser SPA │◄── long-poll /api/runs/{id}/events ◄── EventLog ◄┘
```

## The research run (`aladeen/firm/orchestrator.py`)

| Phase | Who | What |
|---|---|---|
| Data collection | Data & Quant Desk (code) | Builds the `FactPack`; reconciliation, ratios, technicals, charts. |
| CIO mandate | CIO (senior model) | Key questions, one brief per enabled desk, watch items. |
| Desk research | six desks (analyst model), in parallel | Memos on the material each desk needs. |
| CIO review | CIO + Compliance | Number audit of the memos; CIO accepts or sends back with notes (`cio_revision_rounds`). |
| Valuation | Valuation Analyst + engine | Analyst proposes assumptions; `quant/valuation.py` computes. Failure falls back to defaults and is disclosed. |
| Bull vs bear | advocates + CIO | Openings and rebuttals; CIO rules, names the kill fact. |
| Risk office | Chief Risk Officer | Aggressive / neutral / conservative lenses, risk rating. |
| CIO decision | CIO | `FinalCall`. |
| Compliance | code | Rating forced to the bands; final number audit. |
| Independent council | five advisors + chair | Reviews the signed report (optional). |
| Publication | Publishing Editor (code) | Report, research file, JSON; call-log row. |

Each step emits events (`phase`, `agent`, `message`, `log`, `company`, `done`, `error`) to an `EventLog`. The
dashboard draws the office from them; finished runs replay from `events.json`.

## Layers

| Layer | Package | AI? | Responsibility |
|---|---|---|---|
| Data | `aladeen.dataflows` | no | Fetch and parse; build the `FactPack`. |
| Quant | `aladeen.quant` | no | Statements, reconciliation, indicators, charts, valuation engine, number audit. |
| Firm | `aladeen.firm` | yes | Roster, prompts with house rules, schemas, staff, orchestrator, events. |
| Dashboard | `aladeen.server`, `aladeen.web` | no | API, run manager, SQLite archive, single-page app. |
| Output | `aladeen.report`, `aladeen.calllog` | no | HTML report, research file, call log. |

## Guarantees

1. **Agents never compute.** The Valuation Analyst returns assumptions; the engine does the maths. The CIO's
   rating is replaced by the band rating when they disagree, and the override is recorded.
2. **Every number is audited.** `quant/audit.py` matches numbers in agent text against the material that agent
   was given. Unmatched numbers go to the CIO and to the report appendix.
3. **Reconciliation is visible.** Accounting identities and cross-source checks are reported, never silently
   corrected.
4. **Point-in-time prices.** Price history stops at the analysis date.
5. **A failed research can be continued.** `firm/journal.py` wraps the AI runner and stores every answer in
   `journal.jsonl` (keyed by agent, tier, prompts, schema and nth occurrence, not by model). The fact pack and prior
   calls are frozen on the first attempt, so a retry builds identical prompts, replays finished answers and asks the
   AI only for what is missing. Failed calls are never stored.
6. **No conflict is carried forward unsettled.** `ResearchRun._settle` runs before the valuation, after the council
   follow-up and before publication, on every unresolved annual fact and `unresolved_material_conflicts` entry.
   `conflict_policy` decides what happens:
   - `auto` (default): `firm/evidence.py` gathers ranked excerpts, one deep-tier judge proposes positions, and code
     checks every quote and figure against the excerpts. What is left takes the prudent reading
     (`prudent_figures` runs the engine on each vendor reading and keeps the lower value). Figures go into
     `FactPack.owner_facts` with `by: firm` (status `firm` in `fact_resolutions`). Positions are saved with their stage
     in `auto_positions.json`, so a resume applies them at the same point and replays the journal. `_resign` takes
     positions made after the valuation back through valuation, risk office, signature and compliance.
   - `draft`: the desk work is published without a call.
   - `ask`: raises `OwnerHold`. The run writes `owner_questions.json` and stops with the status `awaiting`.
   `record_rulings` checks the owner's answers into `owner_rulings.json`. The resume replays the journal, puts
   owner figures into `FactPack.owner_facts` (status `owner` in `fact_resolutions`) and passes `staff.rulings_md`
   to the valuation analyst, the debate material and the council summary. Without rulings or positions those prompts are
   unchanged, so earlier journals still replay.
   Before settling, `_drop_repeats` asks a quick-tier clerk (`staff.match_conflicts`) whether each new conflict
   repeats a ruling or an earlier conflict in the list. Rulings come from this run, the company register
   (`<home>/rulings/<symbol>.json`, written by `RunManager.resolve`) and earlier run folders
   (`carried_rulings`).

## Where the time goes

Work that does not depend on other work runs side by side. One input changed for this: the bear's opening no longer
sees the bull's.

- Data: prices, snapshot, news, web research and filings are fetched concurrently and read in a fixed order. The page
  text of each filing is cached (`documents.pdf_pages`), so a PDF is downloaded and parsed once.
- Desks run in parallel. The filings digest is read once per research (`_desk_cache`), not again for a revision.
- The bull and bear openings never see the valuation, so they are written while the Valuation Analyst works. Each side
  answers the other in the rebuttal. With no rebuttal round the bear still waits for the bull and answers it.
- After the CIO's valuation challenge, the debate ruling and risk review are repeated only if the valuation changed.
- After a late conflict is settled, the council chair looks again; the five advisors are not asked twice.

## Extending

- **New data source:** a module in `aladeen/dataflows/`, a `FactPack` field, a renderer in `firm/context.py`,
  and the material for the desk in `firm/staff.py`.
- **New desk:** add it to `DESKS` (`config.py`), `ROSTER` (`firm/roster.py`), a role in `firm/prompts.py`,
  material in `staff.desk_material`, and a block in the report template.
- **Different AI:** choose it in Settings, or pass any object with `text()` and `structured()` as `runner=`
  to `ResearchRun`.
