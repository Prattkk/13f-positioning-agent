# 13F Positioning Agent — Working Prototype

A runnable companion to the written specification. It ingests **real 13F filings
from SEC EDGAR** for 8 well-known managers, loads them into a local SQLite
warehouse, and answers natural-language positioning queries the way the spec
describes — with staleness, scope, and long-only caveats on every response, and
out-of-scope judgment queries refused rather than answered.

> The technical exercise asks for a written spec and notes that working code is a
> *subsequent* exercise. This prototype is an optional proof that the spec is
> buildable and that its design decisions hold up against real data.

## What is real
- **Live data from SEC EDGAR.** Filings, holdings, CUSIPs, share counts, and dollar
  values are pulled from actual 13F submissions via the EDGAR submissions API and
  the information-table XML.
- **CUSIP → ticker/FIGI** resolution via the free OpenFIGI API (validates the spec's
  FIGI strategy).
- **Value normalization.** Confirmed empirically that post-2023 filings report whole
  dollars (not thousands); the loader detects and sanity-checks scale per filing.
- **Amendment handling.** Distinguishes a full RESTATEMENT (supersede) from an
  additive NEW_HOLDINGS amendment (keep both) by holdings-count comparison.
- **Options exclusion.** ~29k of ~79k holding lines are put/call contracts; the agent
  filters `put_call IS NULL AND share_type='SH'` by default so they never corrupt sums.

## What is deliberately scoped (and honest about it)
- **8 managers, not the full universe.** Berkshire, Scion (Burry), Pershing Square,
  Bridgewater, Renaissance, Citadel, Tiger Global, Appaloosa. So "top holders of X"
  means *among these filers*. Every response says so.
- **~646 tickers resolved** (the most-held names by value). The long tail stays
  unresolved on purpose and surfaces as `status: partial` — demonstrating the spec's
  unresolved-CUSIP handling rather than hiding it.
- **Deterministic router.** Intent classification + entity extraction use keywords/
  regex so the demo is reproducible with no API key. In production this exact slot is
  filled by an LLM; the architecture (LLM understands the question, SQL produces every
  number) is unchanged. See `agent.query` and `agent._extract_*`.

## Files
- `ingest.py` — pulls filings from EDGAR, parses, resolves CUSIPs, loads SQLite.
- `agent.py` — the agent: intent routing, deterministic SQL, structured responses
  with provenance (accession numbers), confidence scoring, and a float-% query that
  pulls real shares-outstanding from the issuer's SEC filings.
- `cli.py` — interactive REPL for the live demo.
- `validate.py` — evaluation harness (**36 checks** across 11 disciplines: data-quality
  invariants, golden set, float math, scope discipline, determinism, routing parity,
  materialized-table integrity, SQL-safety guards, narrative grounding, extended golden
  set, and a byte-identical response snapshot). Run it to prove correctness.
- `positioning.db` — prebuilt SQLite warehouse (so it runs offline at the interview).
- `dashboard/` — optional FastAPI backend (`api.py`) + Vite/React frontend. The CLI is
  the primary demo; the dashboard is a visual layer over the same `PositioningAgent`.

## Run it
```bash
pip install -r requirements.txt        # lxml + optional LLM/dashboard deps
python3 cli.py            # interactive
python3 cli.py "top holders of AAPL"   # one-shot
python3 validate.py       # run the evaluation harness (expect 36/36)
```
Type `help` inside the REPL for example queries.
The deterministic router needs no API key. For LLM Text-to-SQL, set one of
`GROQ_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GOOGLE_API_KEY`.

Optional dashboard:
```bash
uvicorn api:app --port 8000          # from dashboard/
cd dashboard/frontend && npm install && npm run dev   # http://localhost:5173
```

## Example queries that work
| Query | What it shows |
|---|---|
| `top holders of $AAPL` | holder_list ranked by value, among demo filers |
| `Berkshire top positions` | manager_portfolio (returns Berkshire's real book: AAPL, AXP, KO, BAC...) |
| `what did Scion buy or sell recently` | position_change with NEW/added/trimmed/EXITED states |
| `$AAPL ownership trajectory` | ownership_trajectory across quarters |
| `is $NVDA crowded or dispersed` | crowding via Herfindahl index |
| `what % of AAPL float is held by 13F filers` | float_pct — joins 13F shares to real shares-outstanding from the issuer's SEC filing (cross-agent dependency) |
| `is now a good time to buy $AAPL` | **refused** — out of scope, returns a positioning snapshot for synthesis |
| `which hedge funds are buying chemicals` | **delegated** — needs_resolution → sector_peer_agent |
| `most owned names` | consensus — names held by the most demo managers this quarter (cross-filer view) |
| `compliance trace for AAPL` | shows how many raw 13F lines each filter (amendments → options → dedup) removes before a number is reported |

## Design decisions & tradeoffs

The decisions an interviewer is most likely to probe, and why each was made:

- **LLM never computes a number.** The LLM only classifies intent / writes SQL; SQLite
  does 100% of the arithmetic. A confident wrong number is the worst failure mode for a
  research tool, so math lives where it can be audited. Enforced by the
  `_ungrounded_numbers` grounding guard: any figure in the narrative that doesn't trace
  to a returned row demotes confidence and adds a warning caveat.
- **Deterministic-first, LLM-optional.** The keyword router is the default path so the
  demo is reproducible with no API key. The LLM Text-to-SQL path is layered on top and
  falls back to deterministic on any failure (quota/429, bad SQL) — surfaced honestly via
  `routing_note` so the UI never claims the LLM answered when it didn't.
- **Single compliance chokepoint (`position_quarter`).** Options exclusion, amendment
  supersession, and shared-discretion dedup are applied **once**, at build time, into a
  materialized per-(manager, security, quarter) table. Every intent reads from it, so the
  rules can't drift between intents and deltas are precomputed, not recomputed. Tradeoff:
  must be rebuilt after ingest (handled automatically).
- **Untrusted SQL is sandboxed, not trusted.** LLM-generated SQL runs on a **read-only**
  SQLite connection (physically cannot mutate) behind five layers: read-only conn,
  single-statement guard, write/DDL blocklist, wall-clock timeout, and a row cap. The row
  cap exists because an unbounded cross join over the holdings table once materialized
  ~6B rows / 50+GB; `fetchmany` + a hard cap bound memory regardless of what SQL is emitted.
- **`value_scale` is per-filing, not global.** Post-2023 filings report whole dollars,
  earlier ones thousands; the loader detects and sanity-checks scale per filing rather
  than assuming a constant.
- **Confidence is derived, never asserted.** Thresholds (135 / 225 days) are anchored to
  the 13F cadence (quarter ≈ 91d + 45d filing deadline), not arbitrary — see `_confidence`.
- **Honest scope.** 8 managers, ~646 resolved tickers; unresolved names surface as
  `partial`, never silently dropped. Every response carries the demo-scope caveat.

## To rebuild the database from scratch
```bash
python3 ingest.py load    # SEC fetch + parse + load (no API key)
python3 ingest.py figi    # resolve CUSIPs via OpenFIGI (resumable)
```

## Known real-world quirks visible in the data
- A few CUSIPs map to historical tickers (e.g. Chevron shows a legacy symbol) — a
  reference-data freshness issue, exactly the kind the spec flags as an open question.
- Scion's small book shows several `ticker: null` names (outside the resolved top set),
  correctly surfaced rather than dropped.
