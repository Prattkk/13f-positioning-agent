"""
Evaluation harness for the 13F Positioning Agent.

A protocol, not just metrics (per spec section 6). Three layers:
  1. Data-quality invariants over the warehouse (continuous monitors).
  2. Golden-set assertions with independently known answers (regression).
  3. Behavioral/contract checks on the router (scope discipline, determinism).

Run:  python3 validate.py
Exit code 0 if all pass, 1 otherwise.
"""
import sqlite3, sys, json
from agent import PositioningAgent, DB

PASS, FAIL = 0, 0
def check(name, cond, detail=''):
    global PASS, FAIL
    ok = bool(cond)
    PASS += ok; FAIL += (not ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail and not ok else ''))

def main():
    cx = sqlite3.connect(DB); cx.row_factory = sqlite3.Row
    a = PositioningAgent()
    # This harness validates the DETERMINISTIC core (every number traceable to SQL).
    # LLM Text-to-SQL output is non-deterministic by design, so force the
    # deterministic router regardless of whether an API key is configured.
    a.llm_enabled = False

    print("\n1. DATA-QUALITY INVARIANTS")
    n_neg = cx.execute("SELECT COUNT(*) FROM holdings WHERE shares < 0").fetchone()[0]
    check("no negative share counts", n_neg == 0, f"{n_neg} rows")
    n_noperiod = cx.execute("SELECT COUNT(*) FROM filings WHERE report_period IS NULL").fetchone()[0]
    check("every filing has a report period", n_noperiod == 0)
    n_opt = cx.execute("SELECT COUNT(*) FROM holdings WHERE put_call IS NOT NULL").fetchone()[0]
    check("option lines exist and are flagged (so they can be excluded)", n_opt > 0, "expected some puts/calls")
    n_scale_bad = cx.execute("SELECT COUNT(*) FROM filings WHERE value_scale NOT IN (1,1000)").fetchone()[0]
    check("value_scale is always 1 or 1000", n_scale_bad == 0)
    # post-2023 filings should be dollar-scaled
    n_2023_thousands = cx.execute("SELECT COUNT(*) FROM filings WHERE report_period >= '2023-01-01' AND value_scale=1000").fetchone()[0]
    check("post-2023 filings use dollar scale", n_2023_thousands == 0)

    print("\n2. GOLDEN-SET ASSERTIONS (independently known facts)")
    bh = a.query("Berkshire top positions")
    tickers = {p.get('ticker') for p in bh.get('positions', [])}
    check("Berkshire's #1 position is Apple", bh['positions'][0]['ticker'] == 'AAPL',
          str(bh['positions'][0]))
    check("Berkshire holds Coca-Cola (KO)", 'KO' in tickers)
    check("Berkshire holds American Express (AXP)", 'AXP' in tickers)
    aapl = a.query("top holders of $AAPL")
    check("Berkshire is top AAPL holder among demo filers", aapl['holders'][0]['manager'].startswith('Berkshire'))
    check("all holder values are positive", all(h['value_usd'] > 0 for h in aapl['holders']))

    print("\n3. FLOAT MATH SANITY")
    fp = a.query("what percentage of AAPL float is held by 13F filers")
    check("float pct is between 0 and 100", 0 <= fp.get('pct_held_by_demo_filers', -1) <= 100, str(fp.get('pct_held_by_demo_filers')))
    check("shares outstanding > shares held", fp.get('shares_outstanding', 0) > fp.get('shares_held_by_demo_filers', 0))
    check("float response carries provenance", len(fp.get('provenance', [])) > 0)

    print("\n4. SCOPE & CONTRACT DISCIPLINE")
    oos = a.query("is now a good time to buy AAPL")
    check("buy/sell judgment is refused as out_of_scope", oos['status'] in ('out_of_scope', 'rejected'))
    sec = a.query("which hedge funds are buying chemicals")
    check("sector query is delegated, not guessed", sec['status'] == 'needs_resolution' and sec['delegate_to'] == 'sector_peer_agent')
    bad = a.query("top holders of $ZZZZ")
    check("unresolved ticker returns partial, never a fabricated answer", bad['status'] == 'partial')

    print("\n5. DETERMINISM")
    q1 = a.query("top holders of $GOOGL"); q2 = a.query("top holders of $GOOGL")
    check("same query yields identical result", json.dumps(q1, sort_keys=True) == json.dumps(q2, sort_keys=True))
    check("every ok response includes a staleness block",
          all('freshness' in a.query(q) for q in ["Berkshire top positions", "top holders of $AAPL"]))

    print("\n6. ROUTING PARITY (deterministic path is stable & authoritative)")
    # force_deterministic must route identically to the raw deterministic router.
    # routing_note is routing metadata, not part of the answer payload, so strip it.
    for q in ["top holders of $AAPL", "Berkshire top positions", "is NVDA crowded"]:
        viaq = a.query(q, force_deterministic=True)
        viaq.pop('routing_note', None); viaq.pop('routing_fallback', None)
        viad = a._deterministic_route(q)
        check(f"force_deterministic == _deterministic_route for '{q}'",
              json.dumps(viaq, sort_keys=True) == json.dumps(viad, sort_keys=True))
    # Same query -> identical result across repeated deterministic calls.
    check("deterministic routing is stable across calls",
          json.dumps(a.query("what did Scion buy", force_deterministic=True), sort_keys=True)
          == json.dumps(a.query("what did Scion buy", force_deterministic=True), sort_keys=True))

    print("\n7. MATERIALIZED TABLE INTEGRITY")
    check("position_quarter table exists",
          cx.execute("SELECT 1 FROM sqlite_master WHERE name='position_quarter'").fetchone() is not None)
    # Materialized sum must equal a from-scratch raw recomputation (same filters).
    from agent import DEDUPLICATION_SQL_FILTER
    cusip = cx.execute("SELECT cusip FROM security_master WHERE ticker='AAPL' LIMIT 1").fetchone()[0]
    period = a._latest_period()
    mat = cx.execute("SELECT COALESCE(SUM(shares),0) FROM position_quarter WHERE cusip=? AND report_period=?",
                     (cusip, period)).fetchone()[0]
    raw = cx.execute(f"""SELECT COALESCE(SUM(h.shares),0) FROM holdings h
        JOIN filings f ON h.accession=f.accession
        WHERE h.cusip=? AND f.report_period=? AND f.is_superseded=0
          AND h.put_call IS NULL AND h.share_type='SH' AND {DEDUPLICATION_SQL_FILTER}""",
        (cusip, period)).fetchone()[0]
    check("materialized shares == raw filtered recomputation", abs(mat - raw) < 1, f"mat={mat} raw={raw}")

    print("\n8. SQL SAFETY GUARDS (untrusted LLM SQL)")
    _, e1 = a._safe_execute_sql("SELECT 1; DROP TABLE holdings")
    check("stacked statements are blocked", e1 is not None and 'multiple' in e1.lower())
    _, e2 = a._safe_execute_sql("DELETE FROM holdings")
    check("write statements are blocked", e2 is not None)
    # Read-only connection rejects writes even if the regex were bypassed.
    import sqlite3 as _sq
    try:
        a.ro_cx.execute("CREATE TABLE _t(x)"); ro_blocked = False
    except _sq.OperationalError:
        ro_blocked = True
    check("read-only connection physically rejects DDL", ro_blocked)

    print("\n9. NARRATIVE GROUNDING GUARD")
    rows = [{'manager': 'Berkshire', 'value_usd': 156400000000}]
    check("grounded figure passes ($156.4B from 156400000000)",
          a._ungrounded_numbers("Berkshire holds about $156.4B.", rows) == [])
    check("fabricated figure is flagged",
          a._ungrounded_numbers("Berkshire holds about $999.9B.", rows) != [])

    print("\n10. EXTENDED GOLDEN SET")
    psq = a.query("Pershing Square top positions")
    pt = {p.get('ticker') for p in psq.get('positions', [])}
    check("Pershing Square holds a recognizable large-cap", len(pt & {'CMG','QSR','HLT','LOW','HHH','GOOG','GOOGL'}) > 0, str(pt))
    cons = a.query("most owned names")
    check("consensus returns only names held by >=2 filers",
          all(n['holders_in_demo_set'] >= 2 for n in cons.get('consensus_names', [])))
    check("AAPL appears as a consensus name",
          any(n['ticker'] == 'AAPL' for n in cons.get('consensus_names', [])))
    ct = a.query("compliance trace for AAPL")
    rows_seq = [s['rows'] for s in ct.get('pipeline', [])]
    check("compliance pipeline is monotonically non-increasing", rows_seq == sorted(rows_seq, reverse=True), str(rows_seq))
    check("compliance final stage == reportable_positions", ct.get('pipeline', [{}])[-1].get('rows') == ct.get('reportable_positions'))
    nvda = a.query("how many shares of NVDA")
    check("NVDA resolves to a real holder result", nvda.get('status') in ('ok', 'partial'))

    print("\n11. RESPONSE SNAPSHOT (byte-identical across runs)")
    import os
    SNAP = os.path.join(os.path.dirname(__file__), 'snapshots.json')
    canon = ["top holders of $AAPL", "Berkshire top positions", "is NVDA crowded",
             "AAPL ownership trajectory", "most owned names"]
    current = {}
    for q in canon:
        r = a.query(q, force_deterministic=True)
        r.pop('routing_note', None); r.pop('routing_fallback', None)
        current[q] = r
    if not os.path.exists(SNAP):
        json.dump(current, open(SNAP, 'w'), sort_keys=True, indent=1)
        check("snapshot baseline created (re-run to compare)", True)
    else:
        baseline = json.load(open(SNAP))
        check("responses match committed snapshot",
              json.dumps(baseline, sort_keys=True) == json.dumps(current, sort_keys=True))

    print(f"\nRESULT: {PASS} passed, {FAIL} failed")
    sys.exit(0 if FAIL == 0 else 1)

if __name__ == '__main__':
    main()
