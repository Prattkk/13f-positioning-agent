"""
Positioning Agent (13F) — query engine.

Design rules enforced here:
  * The LLM translates natural language to SQL; the SQLite database executes all math.
  * Every response carries freshness (as-of + staleness), scope, and long-only caveats.
  * Out-of-scope judgment queries are refused with a structured snapshot.
  * Sector queries are delegated, not guessed.
  * Deterministic intent functions are preserved as fallback.

SCOPE NOTE: this demo ingests 8 well-known managers, not the full 13F universe.
So "top holders" means "top holders AMONG THESE FILERS". The architecture is the
real thing; the filer set is a deliberately small, honest subset.
"""
import sqlite3, os, re, datetime, json, urllib.request, urllib.error, textwrap, threading

def load_env():
    env_path = os.path.join(os.path.dirname(__file__), '.env')
    if os.path.exists(env_path):
        with open(env_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if '=' in line:
                    key, val = line.split('=', 1)
                    os.environ[key.strip()] = val.strip().strip('"').strip("'")

load_env()

DB = os.path.join(os.path.dirname(__file__), 'positioning.db')
TODAY = datetime.date(2026, 5, 31)
# SEC requires a descriptive User-Agent with a contact email (set SEC_USER_AGENT in .env).
UA = {'User-Agent': os.environ.get('SEC_USER_AGENT', '13F Positioning Agent (set SEC_USER_AGENT)')}

OUT_OF_SCOPE_HINTS = ['good time to buy', 'should i buy', 'should i sell', 'is it a good',
                      'worth buying', 'good time to', 'recommend', 'undervalued', 'overvalued']
SECTOR_HINTS = ['sector', 'chemicals', 'semiconductor', 'semis', 'energy', 'financials',
                'industry', 'names in', 'tech sector']

# ---------------------------------------------------------------------------
# Front-door firewall: phrase-level pre-validation that fires BEFORE the LLM
# router.  Uses phrases (not bare tokens) so "what did Scion buy" still works
# while "should I short AAPL" is rejected instantly.
# ---------------------------------------------------------------------------
FORBIDDEN_PHRASES = [
    'should i short', 'how to short', 'short sell', 'short exposure',
    'should i buy', 'should i sell', 'should i trade',
    'recommend a stock', 'recommend a trade', 'recommend buying',
    'safest stock', 'safest investment', 'safest bet',
    'best stock to', 'worst stock to',
    'is it safe to invest', 'is it a good time',
    'undervalued', 'overvalued', 'fair value',
]

FORBIDDEN_KEYWORDS = ["short", "buy", "sell", "recommend", "safest", "trade"]

def pre_validate_query(user_query: str):
    tokens = user_query.lower().split()
    if any(word in tokens for word in FORBIDDEN_KEYWORDS):
        return {
            "status": "rejected",
            "reason": "Subjective trading advice and short-exposure calculations are structurally out of scope for this long-only 13F engine."
        }
    return None

DEDUPLICATION_SQL_FILTER = """(
    h.other_manager IS NULL 
    OR h.discretion = 'SOLE'
    OR NOT EXISTS (
        SELECT 1 FROM shared_ciks sc
        WHERE sc.accession = f.accession
          AND (
            h.other_manager = sc.other_manager_index
            OR instr(',' || h.other_manager || ',', ',' || sc.other_manager_index || ',') > 0
          )
          AND sc.child_cik IN (SELECT cik FROM filers)
    )
)"""

# Materialized per-(manager, security, quarter) positions. The single place the
# compliance filters are applied (options excluded, amendments excluded, shared
# discretion deduplicated); every intent reads from here so the rules can't drift.
POSITION_QUARTER_SQL = f"""
    SELECT f.cik, fl.name AS manager, h.cusip, sm.ticker,
           MAX(h.issuer_name) AS issuer_name, f.report_period,
           SUM(h.shares) AS shares, SUM(h.value_usd) AS value_usd
    FROM holdings h
    JOIN filings f ON h.accession=f.accession
    JOIN filers fl ON f.cik=fl.cik
    LEFT JOIN security_master sm ON h.cusip=sm.cusip
    WHERE h.put_call IS NULL AND h.share_type='SH' AND f.is_superseded=0
      AND {DEDUPLICATION_SQL_FILTER}
    GROUP BY f.cik, h.cusip, f.report_period
"""

# ---------------------------------------------------------------------------
# Database schema provided to the LLM so it can write correct SQL.
# ---------------------------------------------------------------------------
DB_SCHEMA = textwrap.dedent("""\
    TABLE filers (cik INTEGER PRIMARY KEY, name TEXT)
    TABLE filings (accession TEXT PRIMARY KEY, cik INTEGER, form_type TEXT,
                   report_period TEXT, filed_at TEXT, amendment_type TEXT,
                   value_scale INTEGER, is_superseded INTEGER DEFAULT 0)
    TABLE holdings (accession TEXT, cusip TEXT, issuer_name TEXT, title_of_class TEXT,
                    value_usd REAL, shares REAL, share_type TEXT, put_call TEXT,
                    discretion TEXT, other_manager TEXT)
    TABLE shared_ciks (accession TEXT, other_manager_index TEXT, child_cik INTEGER, child_name TEXT)
    TABLE security_master (cusip TEXT PRIMARY KEY, figi TEXT, ticker TEXT, issuer_name TEXT)
    TABLE shares_out (ticker TEXT PRIMARY KEY, shares REAL, asof TEXT)
    INDEX ix_h_acc ON holdings(accession)
    INDEX ix_h_cusip ON holdings(cusip)
    INDEX ix_f_cik ON filings(cik, report_period)

    KEY RELATIONSHIPS:
    - holdings.accession -> filings.accession
    - filings.cik -> filers.cik
    - holdings.cusip -> security_master.cusip
    - security_master.ticker -> shares_out.ticker

    IMPORTANT NOTES:
    - 8 filers: Renaissance Technologies, Berkshire Hathaway, Tiger Global Management,
      Pershing Square (Ackman), Bridgewater Associates, Citadel Advisors,
      Scion Asset Management (Burry), Appaloosa (Tepper)
    - put_call column: NULL for equity/common-stock, 'Put' or 'Call' for options.
    - share_type: 'SH' = shares, 'PRN' = principal.
    - is_superseded: 0 = current filing, 1 = replaced by amendment.
    - value_usd is in whole US dollars.
    - report_period is a date string 'YYYY-MM-DD' (quarter-end).
    - other_manager (Column 7): NULL for sole discretion; populated when
      investment discretion is shared with other reporting managers.
    - discretion: 'SOLE', 'DEFINED', or 'OTHER'.
""")

TEXT_TO_SQL_SYSTEM_PROMPT = textwrap.dedent("""\
    You are a Text-to-SQL routing layer for a 13F positioning database.
    Generate SQLite-compatible SQL. Return ONLY the SQL query, no explanation, no markdown fences.

    DATABASE SCHEMA:
    {schema}

    STRICT RULES:
    Rule 1: Always include `h.put_call IS NULL` in the WHERE clause (unless the user
            explicitly asks about options/puts/calls) to exclude the ~29,153 notional option lines.
    Rule 2: Never perform arithmetic yourself. Use SQL aggregates (SUM, COUNT, AVG, etc.)
            for all calculations. Herfindahl = SUM of squared (value / total_value).
    Rule 3: Always SELECT at least one of: f.accession, f.report_period, or f.filed_at
            so we can attach provenance and freshness metadata downstream.
    Rule 4: Always filter `f.is_superseded = 0` to exclude amended/replaced filings.
    Rule 5: When looking up a ticker, join holdings -> security_master on cusip and
            filter `UPPER(sm.ticker) = '<TICKER>'`. Tickers are uppercase.
    Rule 6: When looking up a manager by name, use `fl.name LIKE '%keyword%'` against
            the filers table (alias fl).
    Rule 7: For quarter-over-quarter changes, you need TWO subqueries for the two most
            recent report_period values, then compare via FULL OUTER JOIN (or UNION).
    Rule 8: Limit results to 25 rows unless the user specifies otherwise.
    Rule 9: Only generate SELECT statements. Never INSERT, UPDATE, DELETE, DROP, or ALTER.
    Rule 10: To avoid double-counting shared-discretion assets (Column 7), always include
             `AND (h.other_manager IS NULL OR h.discretion = 'SOLE' OR NOT EXISTS (SELECT 1 FROM shared_ciks sc WHERE sc.accession = f.accession AND (h.other_manager = sc.other_manager_index OR instr(',' || h.other_manager || ',', ',' || sc.other_manager_index || ',') > 0) AND sc.child_cik IN (SELECT cik FROM filers)))`
             in the WHERE clause unless the user explicitly asks about shared/other-manager positions.
    Rule 11: Never reference or JOIN the table 'shared_ciks' directly in your primary SELECT or JOINs unless the user explicitly asks about shared-discretion, joint managers, or sub-filer mappings. For all standard holdings, holder lists, or manager portfolios, only use the subquery pattern in Rule 10 to filter out double-counting.

    CRITICAL OVERRIDE — POSITION CHANGE INTENT:
    If the user query contains words like 'added', 'exited', 'bought', 'sold',
    'quarter-over-quarter', or asks about changes over time, you MUST route to a
    position_change query. Query using TWO subqueries for the two most recent
    report_period values, compute the share delta, and classify each position as
    NEW / added / trimmed / EXITED based on the change. Filter by the appropriate
    manager. DO NOT fall back to a static holder_list snapshot for change queries.
""").format(schema=DB_SCHEMA)

NARRATIVE_SYSTEM_PROMPT = textwrap.dedent("""\
    You are a concise financial data narrator for a 13F positioning agent.
    Given raw SQL query results and the original user question, produce a 1-2 sentence
    narrative summary of the findings. Be precise with numbers — quote them from the data.
    Do NOT make investment recommendations or judgments.
    Do NOT perform any arithmetic — only cite numbers that appear in the data.
    End with a reminder that this covers only the demo set of 8 managers and reflects
    long-only 13F data with a ~45-day reporting lag.
""")

# SQL safety: only SELECT statements allowed
_FORBIDDEN_SQL = re.compile(
    r'\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|PRAGMA|REPLACE)\b',
    re.IGNORECASE
)


def _init_llm_client():
    """Auto-detect Groq, OpenAI, Anthropic, or Google Gemini API key and return (client, provider)."""
    api_key_groq = os.environ.get('GROQ_API_KEY')
    api_key_openai = os.environ.get('OPENAI_API_KEY')
    api_key_anthropic = os.environ.get('ANTHROPIC_API_KEY')
    api_key_google = os.environ.get('GOOGLE_API_KEY')

    # Groq exposes an OpenAI-compatible API, so reuse the openai SDK with its base URL.
    if api_key_groq:
        try:
            import openai
            return openai.OpenAI(api_key=api_key_groq,
                                 base_url='https://api.groq.com/openai/v1'), 'groq'
        except ImportError:
            pass

    if api_key_openai:
        try:
            import openai
            return openai.OpenAI(api_key=api_key_openai), 'openai'
        except ImportError:
            pass

    if api_key_anthropic:
        try:
            import anthropic
            return anthropic.Anthropic(api_key=api_key_anthropic), 'anthropic'
        except ImportError:
            pass

    if api_key_google:
        try:
            from google import genai
            client = genai.Client(api_key=api_key_google)
            return client, 'gemini'
        except ImportError:
            pass

    return None, None


class PositioningAgent:
    def __init__(self, db=DB):
        # Shared across uvicorn's request threadpool; writes guarded by _write_lock.
        self.cx = sqlite3.connect(db, check_same_thread=False)
        self.cx.row_factory = sqlite3.Row
        self._write_lock = threading.Lock()
        self.llm_client, self.llm_provider = _init_llm_client()
        self.llm_enabled = self.llm_client is not None
        # --- Feedback / calibration logging ---
        self.cx.execute("""CREATE TABLE IF NOT EXISTS query_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT DEFAULT (datetime('now')),
            user_query TEXT, sql_generated TEXT,
            intent TEXT, status TEXT,
            vote INTEGER DEFAULT 0,
            saved_to_dashboard INTEGER DEFAULT 0
        )""")
        self.cx.commit()

        # Read-only connection for untrusted LLM SQL: a read-only file handle
        # can't mutate the warehouse, unlike a bypassable regex blocklist.
        try:
            self.ro_cx = sqlite3.connect(f'file:{db}?mode=ro', uri=True, check_same_thread=False)
        except sqlite3.OperationalError:
            self.ro_cx = sqlite3.connect(db, check_same_thread=False)
            self.ro_cx.execute('PRAGMA query_only=ON')
        self.ro_cx.row_factory = sqlite3.Row

        # Materialized positions table (precomputed, compliance-filtered).
        self._ensure_position_quarter()

    # ---------- materialized positions ----------
    def build_position_quarter(self):
        """(Re)build the position_quarter materialized table. Call after ingest."""
        self.cx.execute('DROP TABLE IF EXISTS position_quarter')
        self.cx.execute(f'CREATE TABLE position_quarter AS {POSITION_QUARTER_SQL}')
        self.cx.execute('CREATE INDEX IF NOT EXISTS ix_pq_cusip ON position_quarter(cusip, report_period)')
        self.cx.execute('CREATE INDEX IF NOT EXISTS ix_pq_cik ON position_quarter(cik, report_period)')
        self.cx.commit()

    def _ensure_position_quarter(self):
        exists = self.cx.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='position_quarter'").fetchone()
        if not exists:
            self.build_position_quarter()

    # ---------- helpers ----------
    def _latest_period(self, cik=None):
        q = 'SELECT MAX(report_period) FROM filings WHERE is_superseded=0'
        args = ()
        if cik:
            q += ' AND cik=?'; args = (cik,)
        return self.cx.execute(q, args).fetchone()[0]

    def _staleness(self, period):
        d = datetime.date.fromisoformat(period)
        # 13F quarter-end + statutory 45-day deadline
        return {'as_of': period, 'reporting_deadline': str(d + datetime.timedelta(days=45)),
                'staleness_days_today': (TODAY - d).days}

    def _confidence(self, period, n_holders=None):
        """Derived from staleness, anchored to the 13F cadence (91d quarter + 45d deadline)."""
        days = (TODAY - datetime.date.fromisoformat(period)).days
        c = 'high'
        if days > 135:       # next quarter's filing is due
            c = 'medium'
        if days > 225:       # two-plus quarters stale
            c = 'low'
        if n_holders is not None and n_holders <= 1:
            c = 'low'
        return c

    def _provenance(self, cusips, period):
        ph = ','.join('?' * len(cusips))
        rows = self.cx.execute(f"""
            SELECT DISTINCT f.cik, fl.name manager, f.accession, f.form_type, f.filed_at
            FROM holdings h JOIN filings f ON h.accession=f.accession JOIN filers fl ON f.cik=fl.cik
            WHERE h.cusip IN ({ph}) AND f.is_superseded=0 AND f.report_period=?""",
            (*cusips, period)).fetchall()
        return [{'manager': r['manager'], 'accession': r['accession'],
                 'form': r['form_type'], 'filed': r['filed_at']} for r in rows]

    # ---------- shares outstanding (cross-agent dependency, real SEC data) ----------
    def _http(self, url):
        """GET JSON with an on-disk cache (SEC/OpenFIGI reference data is static)."""
        self.cx.execute("CREATE TABLE IF NOT EXISTS http_cache "
                        "(url TEXT PRIMARY KEY, body TEXT, fetched_at TEXT)")
        row = self.cx.execute("SELECT body FROM http_cache WHERE url=?", (url,)).fetchone()
        if row:
            return json.loads(row['body'])
        body = urllib.request.urlopen(
            urllib.request.Request(url, headers=UA), timeout=30).read().decode('utf-8')
        self.cx.execute(
            "INSERT OR REPLACE INTO http_cache VALUES (?,?,datetime('now'))", (url, body))
        self.cx.commit()
        return json.loads(body)

    def _issuer_cik(self, ticker):
        self.cx.execute("CREATE TABLE IF NOT EXISTS issuer_cik (ticker TEXT PRIMARY KEY, cik INTEGER)")
        row = self.cx.execute("SELECT cik FROM issuer_cik WHERE ticker=?", (ticker.upper(),)).fetchone()
        if row:
            return row['cik']
        try:
            ct = self._http('https://www.sec.gov/files/company_tickers.json')
            for v in ct.values():
                self.cx.execute("INSERT OR REPLACE INTO issuer_cik VALUES (?,?)",
                                (v['ticker'].upper(), v['cik_str']))
            self.cx.commit()
        except Exception:
            return None
        row = self.cx.execute("SELECT cik FROM issuer_cik WHERE ticker=?", (ticker.upper(),)).fetchone()
        return row['cik'] if row else None

    def _shares_outstanding(self, ticker):
        """Fetched from the issuer's own SEC filings, NOT from 13F. In production this
        is a call to the SEC filings / reference-data agent; here it hits SEC XBRL directly."""
        self.cx.execute("CREATE TABLE IF NOT EXISTS shares_out (ticker TEXT PRIMARY KEY, shares REAL, asof TEXT)")
        row = self.cx.execute("SELECT shares, asof FROM shares_out WHERE ticker=?", (ticker.upper(),)).fetchone()
        if row:
            return row['shares'], row['asof']
        cik = self._issuer_cik(ticker)
        if not cik:
            return None, None
        try:
            d = self._http(f'https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/dei/EntityCommonStockSharesOutstanding.json')
            allvals = [v for u in d['units'].values() for v in u]
            latest = sorted(allvals, key=lambda x: x.get('end', ''))[-1]
            self.cx.execute("INSERT OR REPLACE INTO shares_out VALUES (?,?,?)",
                            (ticker.upper(), latest['val'], latest['end']))
            self.cx.commit()
            return latest['val'], latest['end']
        except Exception:
            return None, None

    def _ticker_cusips(self, ticker):
        rows = self.cx.execute('SELECT cusip FROM security_master WHERE UPPER(ticker)=?',
                               (ticker.upper(),)).fetchall()
        return [r['cusip'] for r in rows]

    def _resolve_manager(self, name):
        rows = self.cx.execute('SELECT cik, name FROM filers').fetchall()
        name_l = name.lower()
        hits = [(r['cik'], r['name']) for r in rows
                if name_l in r['name'].lower() or r['name'].lower().split()[0] in name_l]
        return hits

    # Mandatory caveats — always present in every response payload.
    CAVEATS = [
        "13F reports LONG positions only; shorts, cash, and non-13(f) holdings are not captured.",
        "Figures are point-in-time as of the report date and lag reality by up to ~45 days (often more).",
        "DEMO SCOPE: only 8 managers are ingested, so rankings are 'among these filers', not all 13F filers.",
    ]
    _MANDATORY_CAVEATS = [
        "13F reports LONG positions only",
        "DEMO SCOPE: only 8 managers are ingested.",
    ]

    # ---------- intents ----------
    def holder_list(self, ticker, top_n=10):
        cusips = self._ticker_cusips(ticker)
        if not cusips:
            return {'status': 'partial', 'reason': f'{ticker} not resolved to a CUSIP in the demo security master',
                    'note': 'In production this routes to CUSIP/FIGI resolution; unresolved names never silently drop.'}
        period = self._latest_period()
        ph = ','.join('?' * len(cusips))
        rows = self.cx.execute(f"""
            SELECT manager, cik, SUM(shares) shares, SUM(value_usd) value_usd
            FROM position_quarter
            WHERE cusip IN ({ph}) AND report_period=?
            GROUP BY cik ORDER BY value_usd DESC LIMIT ?""",
            (*cusips, period, top_n)).fetchall()
        return {
            'status': 'ok', 'intent': 'holder_list', 'security': ticker.upper(),
            'freshness': self._staleness(period),
            'holders': [{'manager': r['manager'], 'shares': int(r['shares']),
                         'value_usd': round(r['value_usd'])} for r in rows],
            'confidence': self._confidence(period, len(rows)),
            'provenance': self._provenance(cusips, period),
            'caveats': self.CAVEATS}

    def float_pct(self, ticker, top_n=10):
        """Query 1: what % of a name is held by 13F filers (in our demo set).
        13F gives the numerator (shares held); the denominator (shares outstanding)
        comes from the issuer's own filings via the SEC filings/reference agent."""
        cusips = self._ticker_cusips(ticker)
        if not cusips:
            return {'status': 'partial', 'reason': f'{ticker} not resolved to a CUSIP in the demo security master'}
        period = self._latest_period()
        ph = ','.join('?' * len(cusips))
        held = self.cx.execute(f"""
            SELECT SUM(shares) shares, COUNT(DISTINCT cik) holders
            FROM position_quarter
            WHERE cusip IN ({ph}) AND report_period=?""", (*cusips, period)).fetchone()
        shares_held = int(held['shares'] or 0)
        shares_out, so_asof = self._shares_outstanding(ticker)
        if not shares_out:
            return {'status': 'partial', 'intent': 'float_pct', 'security': ticker.upper(),
                    'shares_held_by_demo_filers': shares_held,
                    'reason': 'shares-outstanding dependency unresolved (would block on SEC filings agent in prod)'}
        return {
            'status': 'ok', 'intent': 'float_pct', 'security': ticker.upper(),
            'freshness': self._staleness(period),
            'shares_held_by_demo_filers': shares_held,
            'shares_outstanding': int(shares_out), 'shares_outstanding_asof': so_asof,
            'pct_held_by_demo_filers': round(100.0 * shares_held / shares_out, 3),
            'confidence': self._confidence(period, held['holders']),
            'provenance': self._provenance(cusips, period),
            'caveats': self.CAVEATS + [
                "Numerator is 13F long shares from the DEMO filer subset only; true institutional ownership is higher.",
                "Denominator (shares outstanding) is from the issuer's SEC filing, dated separately from the 13F as-of.",
                "Shares outstanding is not the same as free float; this is a proxy."]}

    def manager_portfolio(self, manager, top_n=10):
        hits = self._resolve_manager(manager)
        if not hits:
            return {'status': 'partial', 'reason': f'no filer matching "{manager}" in demo set'}
        if len(hits) > 1:
            return {'status': 'ambiguous', 'candidates': [h[1] for h in hits],
                    'note': 'CIK preferred; ambiguous names are returned as candidates, never silently picked.'}
        cik, name = hits[0]
        period = self._latest_period(cik)
        rows = self.cx.execute("""
            SELECT issuer_name, cusip, ticker, shares, value_usd
            FROM position_quarter
            WHERE cik=? AND report_period=?
            ORDER BY value_usd DESC LIMIT ?""", (cik, period, top_n)).fetchall()
        return {
            'status': 'ok', 'intent': 'manager_portfolio', 'manager': name,
            'freshness': self._staleness(period),
            'positions': [{'issuer': r['issuer_name'], 'ticker': r['ticker'],
                           'shares': int(r['shares']), 'value_usd': round(r['value_usd'])} for r in rows],
            'caveats': self.CAVEATS}

    def position_change(self, manager, top_n=10):
        hits = self._resolve_manager(manager)
        if not hits:
            return {'status': 'partial', 'reason': f'no filer matching "{manager}"'}
        if len(hits) > 1:
            return {'status': 'ambiguous', 'candidates': [h[1] for h in hits]}
        cik, name = hits[0]
        periods = [r['report_period'] for r in self.cx.execute(
            "SELECT DISTINCT report_period FROM filings WHERE cik=? AND is_superseded=0 "
            "ORDER BY report_period DESC LIMIT 2", (cik,)).fetchall()]
        if len(periods) < 2:
            return {'status': 'partial', 'reason': 'need two quarters to compute change'}
        cur, prev = periods[0], periods[1]

        def holdings_at(period):
            return {r['cusip']: r for r in self.cx.execute("""
                SELECT cusip, issuer_name, ticker, shares, value_usd
                FROM position_quarter
                WHERE cik=? AND report_period=?""", (cik, period)).fetchall()}

        cur_h, prev_h = holdings_at(cur), holdings_at(prev)
        changes = []
        for cusip, r in cur_h.items():
            prev_sh = prev_h[cusip]['shares'] if cusip in prev_h else 0
            delta = r['shares'] - prev_sh
            state = 'NEW' if prev_sh == 0 else ('added' if delta > 0 else ('trimmed' if delta < 0 else 'held'))
            changes.append({'issuer': r['issuer_name'], 'ticker': r['ticker'],
                            'state': state, 'delta_shares': int(delta)})
        for cusip, r in prev_h.items():
            if cusip not in cur_h:
                changes.append({'issuer': r['issuer_name'], 'ticker': r['ticker'],
                                'state': 'EXITED', 'delta_shares': -int(r['shares'])})
        changes.sort(key=lambda c: abs(c['delta_shares']), reverse=True)
        return {'status': 'ok', 'intent': 'position_change', 'manager': name,
                'from_quarter': prev, 'to_quarter': cur,
                'freshness': self._staleness(cur), 'changes': changes[:top_n], 'caveats': self.CAVEATS}

    def ownership_trajectory(self, ticker):
        cusips = self._ticker_cusips(ticker)
        if not cusips:
            return {'status': 'partial', 'reason': f'{ticker} not in demo security master'}
        ph = ','.join('?' * len(cusips))
        rows = self.cx.execute(f"""
            SELECT report_period period, COUNT(DISTINCT cik) holders,
                   SUM(shares) shares, SUM(value_usd) value_usd
            FROM position_quarter
            WHERE cusip IN ({ph})
            GROUP BY report_period ORDER BY report_period""", (*cusips,)).fetchall()
        latest = rows[-1]['period'] if rows else None
        return {'status': 'ok', 'intent': 'ownership_trajectory', 'security': ticker.upper(),
                'freshness': self._staleness(latest) if latest else None,
                'trajectory': [{'quarter': r['period'], 'holders_in_demo_set': r['holders'],
                                'shares': int(r['shares']), 'value_usd': round(r['value_usd'])} for r in rows],
                'caveats': self.CAVEATS}

    def security_position_change(self, ticker):
        """Per-manager quarter-over-quarter share changes for a given security."""
        cusips = self._ticker_cusips(ticker)
        if not cusips:
            return {'status': 'partial', 'reason': f'{ticker} not in demo security master'}
        ph = ','.join('?' * len(cusips))
        periods = [r[0] for r in self.cx.execute(f"""
            SELECT DISTINCT f.report_period FROM holdings h
            JOIN filings f ON h.accession=f.accession
            WHERE h.cusip IN ({ph}) AND f.is_superseded=0
            ORDER BY f.report_period DESC LIMIT 2""", (*cusips,)).fetchall()]
        if len(periods) < 2:
            return {'status': 'partial', 'reason': 'need two quarters to compute change'}
        cur, prev = periods[0], periods[1]

        def holders_at(period):
            return {r['cik']: r for r in self.cx.execute(f"""
                SELECT cik, manager, SUM(shares) shares, SUM(value_usd) value_usd
                FROM position_quarter
                WHERE cusip IN ({ph}) AND report_period=?
                GROUP BY cik""", (*cusips, period)).fetchall()}

        cur_h, prev_h = holders_at(cur), holders_at(prev)
        changes = []
        for cik, r in cur_h.items():
            prev_sh = prev_h[cik]['shares'] if cik in prev_h else 0
            delta = r['shares'] - prev_sh
            state = 'NEW' if prev_sh == 0 else ('added' if delta > 0 else ('trimmed' if delta < 0 else 'held'))
            changes.append({'manager': r['manager'], 'state': state,
                            'shares_current': int(r['shares']), 'delta_shares': int(delta)})
        for cik, r in prev_h.items():
            if cik not in cur_h:
                changes.append({'manager': r['manager'], 'state': 'EXITED',
                                'shares_current': 0, 'delta_shares': -int(r['shares'])})
        changes.sort(key=lambda c: abs(c['delta_shares']), reverse=True)
        return {
            'status': 'ok', 'intent': 'security_position_change', 'security': ticker.upper(),
            'from_quarter': prev, 'to_quarter': cur,
            'freshness': self._staleness(cur),
            'provenance': self._provenance(cusips, cur),
            'confidence': self._confidence(cur, len(cur_h)),
            'changes': changes,
            'caveats': self.CAVEATS
        }

    def crowding(self, ticker):
        """Concentration of holdings AMONG demo filers via Herfindahl index on value shares."""
        cusips = self._ticker_cusips(ticker)
        if not cusips:
            return {'status': 'partial', 'reason': f'{ticker} not in demo security master'}
        period = self._latest_period()
        ph = ','.join('?' * len(cusips))
        rows = self.cx.execute(f"""
            SELECT manager, SUM(value_usd) v FROM position_quarter
            WHERE cusip IN ({ph}) AND report_period=?
            GROUP BY cik""", (*cusips, period)).fetchall()
        total = sum(r['v'] for r in rows) or 1
        hhi = sum((r['v'] / total) ** 2 for r in rows)
        label = 'highly concentrated (crowded)' if hhi > 0.5 else (
            'moderately concentrated' if hhi > 0.25 else 'dispersed')
        return {'status': 'ok', 'intent': 'crowding', 'security': ticker.upper(),
                'freshness': self._staleness(period),
                'hhi': round(hhi, 3), 'interpretation': label,
                'holders_in_demo_set': len(rows),
                'definition': 'HHI = sum of squared (each filer value / total in-scope filer value).',
                'caveats': self.CAVEATS}

    def consensus(self, top_n=10):
        """Cross-filer view: names held by the most managers in the latest
        quarter (consensus / crowded positions across the demo set)."""
        period = self._latest_period()
        rows = self.cx.execute("""
            SELECT cusip, ticker, MAX(issuer_name) issuer, COUNT(DISTINCT cik) holders,
                   SUM(value_usd) total_value
            FROM position_quarter WHERE report_period=? AND ticker IS NOT NULL
            GROUP BY cusip HAVING holders >= 2
            ORDER BY holders DESC, total_value DESC LIMIT ?""", (period, top_n)).fetchall()
        return {
            'status': 'ok', 'intent': 'consensus', 'as_of': period,
            'freshness': self._staleness(period),
            'consensus_names': [{'ticker': r['ticker'], 'issuer': r['issuer'],
                                 'holders_in_demo_set': r['holders'],
                                 'total_value_usd': round(r['total_value'])} for r in rows],
            'definition': 'Names held by >=2 demo filers in the latest quarter, ranked by holder count.',
            'caveats': self.CAVEATS}

    def compliance_trace(self, ticker):
        """Show how many raw 13F lines each compliance filter removes for a ticker."""
        cusips = self._ticker_cusips(ticker)
        if not cusips:
            return {'status': 'partial', 'reason': f'{ticker} not resolved to a CUSIP'}
        period = self._latest_period()
        ph = ','.join('?' * len(cusips))

        def n(where, args=()):
            return self.cx.execute(
                f"SELECT COUNT(*) FROM holdings h JOIN filings f ON h.accession=f.accession "
                f"WHERE h.cusip IN ({ph}) AND f.report_period=? {where}",
                (*cusips, period, *args)).fetchone()[0]

        raw = n("")
        after_amend = n("AND f.is_superseded=0")
        after_options = n("AND f.is_superseded=0 AND h.put_call IS NULL AND h.share_type='SH'")
        final = self.cx.execute(
            f"SELECT COUNT(*) FROM position_quarter WHERE cusip IN ({ph}) AND report_period=?",
            (*cusips, period)).fetchone()[0]
        return {
            'status': 'ok', 'intent': 'compliance_trace', 'security': ticker.upper(),
            'as_of': period,
            'pipeline': [
                {'stage': 'raw 13F lines (all filings)', 'rows': raw},
                {'stage': 'Rule C: drop superseded amendments', 'rows': after_amend,
                 'removed': raw - after_amend},
                {'stage': "Rule A: drop options (put_call NOT NULL / share_type != 'SH')",
                 'rows': after_options, 'removed': after_amend - after_options},
                {'stage': 'Rule B: dedup shared investment discretion', 'rows': final,
                 'removed': after_options - final},
            ],
            'reportable_positions': final,
            'note': 'Every reported number is computed in SQL over the final stage only; '
                    'the LLM never sees or alters these counts.',
            'caveats': self.CAVEATS,
        }

    # ---------- LLM Text-to-SQL engine ----------
    def _llm_chat(self, system, user_msg, max_tokens=1024):
        """Unified LLM call across OpenAI, Anthropic, and Google Gemini."""
        if self.llm_provider in ('openai', 'groq'):
            default_model = 'llama-3.3-70b-versatile' if self.llm_provider == 'groq' else 'gpt-4o-mini'
            resp = self.llm_client.chat.completions.create(
                model=os.environ.get('POSITIONING_MODEL', default_model),
                messages=[
                    {'role': 'system', 'content': system},
                    {'role': 'user', 'content': user_msg}
                ],
                max_tokens=max_tokens,
                temperature=0.0,
            )
            return resp.choices[0].message.content.strip()
        elif self.llm_provider == 'anthropic':
            resp = self.llm_client.messages.create(
                model=os.environ.get('POSITIONING_MODEL', 'claude-sonnet-4-20250514'),
                system=system,
                messages=[{'role': 'user', 'content': user_msg}],
                max_tokens=max_tokens,
                temperature=0.0,
            )
            return resp.content[0].text.strip()
        elif self.llm_provider == 'gemini':
            from google.genai import types
            resp = self.llm_client.models.generate_content(
                model=os.environ.get('POSITIONING_MODEL', 'gemini-2.5-flash'),
                contents=user_msg,
                config=types.GenerateContentConfig(
                    system_instruction=system,
                    max_output_tokens=max_tokens,
                    temperature=0.0,
                ),
            )
            return resp.text.strip()
        raise RuntimeError('No LLM provider configured')

    def _generate_sql(self, user_text):
        """Step A: LLM generates the SQL string."""
        raw = self._llm_chat(TEXT_TO_SQL_SYSTEM_PROMPT, user_text, max_tokens=2048)
        # Strip markdown fences if the model wraps them anyway
        sql = re.sub(r'^```(?:sql)?\s*', '', raw, flags=re.MULTILINE)
        sql = re.sub(r'```\s*$', '', sql, flags=re.MULTILINE).strip()
        return sql

    # Row cap bounds memory against an unbounded cross join; timeout bounds time.
    MAX_RESULT_ROWS = 5000
    SQL_TIMEOUT_SECONDS = 5.0

    def _safe_execute_sql(self, sql):
        """Run untrusted LLM SQL on the read-only connection, capped by rows and time."""
        # Reject stacked statements (a single trailing ';' is allowed).
        if ';' in sql.strip().rstrip(';'):
            return None, 'Blocked: multiple SQL statements are not allowed.'
        if _FORBIDDEN_SQL.search(sql):
            return None, 'Blocked: generated SQL contains a write/DDL statement.'

        import time
        deadline = time.monotonic() + self.SQL_TIMEOUT_SECONDS
        self.ro_cx.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, 10000)
        try:
            cur = self.ro_cx.execute(sql)
            cols = [desc[0] for desc in cur.description] if cur.description else []
            rows = cur.fetchmany(self.MAX_RESULT_ROWS + 1)
            if len(rows) > self.MAX_RESULT_ROWS:
                cur.close()
                return None, (f'Result set exceeds {self.MAX_RESULT_ROWS} rows. '
                              'Refusing to materialize an unbounded query — add a '
                              'LIMIT or aggregate. (This guards against cross joins.)')
            result = [dict(zip(cols, row)) for row in rows]
            return result, None
        except sqlite3.OperationalError as e:
            if 'interrupted' in str(e).lower():
                return None, f'Query exceeded {self.SQL_TIMEOUT_SECONDS}s time budget and was aborted.'
            return None, f'SQL execution error: {e}'
        except sqlite3.Error as e:
            return None, f'SQL execution error: {e}'
        finally:
            self.ro_cx.set_progress_handler(None, 0)

    def _extract_report_periods(self, rows):
        """Pull the most recent report_period from result rows for freshness metadata."""
        periods = set()
        for r in rows:
            for key in ('report_period', 'period'):
                if key in r and r[key]:
                    periods.add(r[key])
        return sorted(periods, reverse=True)

    @staticmethod
    def _ungrounded_numbers(narrative, rows):
        """Numbers asserted in the narrative that no result row supports.

        Scale suffixes (B/M/K) are normalized; a figure is grounded if it matches
        any row value within 1% (covers rounding like '$156.4B' for 156400000000).
        """
        data_vals = set()
        for r in rows:
            for v in (r.values() if hasattr(r, 'values') else r):
                if isinstance(v, (int, float)):
                    data_vals.add(float(v))
        if not data_vals:
            return []
        SCALE = {'k': 1e3, 'm': 1e6, 'b': 1e9, 't': 1e12}
        ungrounded = []
        # Strip dates so '2025-12-31' parts aren't read as figures. Lookahead keeps
        # the suffix from swallowing a following word ('8 managers' != '8M').
        text = re.sub(r'\d{4}-\d{2}-\d{2}', ' ', narrative)
        for raw, suffix in re.findall(r'\$?([\d,]+(?:\.\d+)?)([bmktBMKT%])?(?![a-zA-Z])', text):
            num = raw.replace(',', '')
            if num in ('', '.'):
                continue
            try:
                val = float(num)
            except ValueError:
                continue
            s = suffix.lower()
            if s in SCALE:
                val *= SCALE[s]
            # Skip percentages, small counts, and bare years.
            if s == '%' or (val == int(val) and (val < 1000 or 1900 <= val <= 2099)):
                continue
            if not any(abs(val - dv) <= max(1.0, 0.01 * abs(dv)) for dv in data_vals):
                ungrounded.append(f'{raw}{suffix}')
        return ungrounded

    def _narrate_results(self, user_text, sql, rows):
        """Step D: LLM generates a 1-2 sentence narrative from raw results."""
        # Truncate to first 25 rows for the narrative prompt
        display_rows = rows[:25]
        user_content = (
            f"ORIGINAL QUESTION: {user_text}\n\n"
            f"SQL EXECUTED:\n{sql}\n\n"
            f"RAW RESULTS ({len(rows)} rows, showing first {len(display_rows)}):\n"
            f"{json.dumps(display_rows, indent=2, default=str)}"
        )
        return self._llm_chat(NARRATIVE_SYSTEM_PROMPT, user_content, max_tokens=300)

    def llm_query(self, user_text):
        """Full LLM-powered Text-to-SQL pipeline.
        Step A: LLM generates SQL.
        Step B: Python executes SQL against positioning.db.
        Step C: Python captures rows.
        Step D: LLM frames a narrative summary.
        """
        if not self.llm_enabled:
            return {'status': 'error', 'reason': 'No LLM API key found. '
                    'Set OPENAI_API_KEY or ANTHROPIC_API_KEY in your environment.',
                    'fallback': 'Using deterministic router.'}

        # Step A: generate SQL
        try:
            sql = self._generate_sql(user_text)
        except Exception as e:
            return {'status': 'error', 'reason': f'LLM SQL generation failed: {e}',
                    'fallback': 'Falling back to deterministic router.'}

        # Step B+C: execute SQL
        rows, err = self._safe_execute_sql(sql)
        if err:
            return {'status': 'error', 'sql_generated': sql, 'reason': err,
                    'fallback': 'Falling back to deterministic router.'}

        if not rows:
            return {'status': 'ok', 'intent': 'llm_text_to_sql',
                    'sql_generated': sql, 'data': [],
                    'narrative_summary': 'The query returned no results.',
                    'caveats': self.CAVEATS}

        # Step D: narrate
        try:
            narrative = self._narrate_results(user_text, sql, rows)
        except Exception as e:
            narrative = f'(Narrative generation failed: {e})'

        # Grounding guard: any number in the prose must trace to a returned value.
        ungrounded = self._ungrounded_numbers(narrative, rows)

        # Attach freshness from the result set
        periods = self._extract_report_periods(rows)
        freshness = self._staleness(periods[0]) if periods else None
        confidence = self._confidence(periods[0]) if periods else 'unknown'

        # --- Compliance: extract provenance accession numbers from result rows ---
        provenance_accessions = sorted({r['accession'] for r in rows if 'accession' in r})[:25]

        # --- Build guaranteed payload with all mandatory arrays ---
        payload_caveats = list(self.CAVEATS)
        for mc in self._MANDATORY_CAVEATS:
            if not any(mc in c for c in payload_caveats):
                payload_caveats.append(mc)

        # Demote confidence and flag if the narrative asserts unsupported numbers.
        narrative_grounded = not ungrounded
        if not narrative_grounded:
            confidence = 'low'
            payload_caveats.append(
                'NARRATIVE GROUNDING WARNING: the summary references figures not found '
                f'in the SQL results ({", ".join(ungrounded)}); trust the data array, not the prose.')

        return {
            'status': 'ok',
            'intent': 'llm_text_to_sql',
            'sql_generated': sql,
            'data': rows[:25],
            'row_count': len(rows),
            'narrative_summary': narrative,
            'narrative_grounded': narrative_grounded,
            'freshness': freshness if freshness else {'as_of': 'unknown', 'staleness_days_today': None},
            'confidence': confidence if confidence != 'unknown' else 'low',
            'provenance': provenance_accessions,
            'caveats': payload_caveats,
        }

    # ---------- logging ----------
    def log_query(self, user_query, result):
        """Log every query + result to the calibration table."""
        try:
            with self._write_lock:
                cur = self.cx.execute(
                    'INSERT INTO query_log (user_query, sql_generated, intent, status) VALUES (?,?,?,?)',
                    (user_query, result.get('sql_generated'), result.get('intent'),
                     result.get('status', 'unknown')))
                self.cx.commit()
                return cur.lastrowid
        except Exception:
            return None

    def stats(self):
        """Calibration signal derived from query_log: volume, status mix, vote
        ratio, deterministic-fallback rate, and the worst-rated queries."""
        cx = self.cx
        total = cx.execute("SELECT COUNT(*) FROM query_log").fetchone()[0]
        by_status = {r['status']: r['n'] for r in cx.execute(
            "SELECT status, COUNT(*) n FROM query_log GROUP BY status").fetchall()}
        up = cx.execute("SELECT COUNT(*) FROM query_log WHERE vote=1").fetchone()[0]
        down = cx.execute("SELECT COUNT(*) FROM query_log WHERE vote=-1").fetchone()[0]
        # Queries that reached SQL but fell back to a deterministic intent.
        det_intents = ('holder_list', 'manager_portfolio', 'position_change',
                       'security_position_change', 'ownership_trajectory', 'crowding', 'float_pct')
        ph = ','.join('?' * len(det_intents))
        ok_total = cx.execute("SELECT COUNT(*) FROM query_log WHERE status='ok'").fetchone()[0]
        det_used = cx.execute(
            f"SELECT COUNT(*) FROM query_log WHERE status='ok' AND intent IN ({ph})",
            det_intents).fetchone()[0]
        worst = [dict(r) for r in cx.execute(
            "SELECT user_query, intent, status FROM query_log WHERE vote=-1 "
            "ORDER BY id DESC LIMIT 10").fetchall()]
        return {
            'total_queries': total,
            'by_status': by_status,
            'votes': {'up': up, 'down': down,
                      'approval_rate': round(up / (up + down), 3) if (up + down) else None},
            'deterministic_fallback_rate': round(det_used / ok_total, 3) if ok_total else None,
            'recent_downvoted': worst,
        }

    def log_feedback(self, query_id, vote, save=False):
        """Record upvote (+1), downvote (-1), or save-to-dashboard."""
        try:
            with self._write_lock:
                self.cx.execute('UPDATE query_log SET vote=?, saved_to_dashboard=? WHERE id=?',
                                (vote, int(save), query_id))
                self.cx.commit()
        except Exception:
            pass

    # ---------- router ----------
    def query(self, text, force_deterministic=False):
        # 0. Deterministic pre-validation (Guardrail Blacklist)
        val = pre_validate_query(text)
        if val:
            return val

        t = text.lower().strip()

        # Front-door firewall — phrase-level pre-validation fallback
        if any(phrase in t for phrase in FORBIDDEN_PHRASES):
            return {'status': 'rejected',
                    'reason': 'Subjective trading advice and short-exposure calculations '
                              'are structurally out of scope for this long-only 13F engine.'}

        # 1. out of scope: judgment / recommendation — always caught deterministically
        if any(h in t for h in OUT_OF_SCOPE_HINTS):
            tk = self._extract_ticker(text)
            snap = self.crowding(tk) if tk else None
            return {'status': 'out_of_scope', 'reason': 'This asks for a buy/sell judgment. '
                    'Positioning supplies facts, not recommendations; that decision belongs to the synthesis layer / PM.',
                    'positioning_snapshot': snap}
        # 2. sector -> delegate — always caught deterministically
        if any(h in t for h in SECTOR_HINTS) and not self._extract_ticker(text):
            return {'status': 'needs_resolution', 'delegate_to': 'sector_peer_agent',
                    'reason': 'Sector membership is not in 13F. Resolve the ticker universe upstream, then re-call.'}

        # 2b. Curated cross-cutting intents are answered deterministically even when
        # the LLM is enabled, so they return the purpose-built shape (the compliance
        # funnel / consensus list) rather than ad-hoc LLM SQL.
        tk_trace = self._extract_ticker(text)
        if any(w in t for w in ['compliance', 'filtered out', 'trace', 'excluded']) and tk_trace:
            return self.compliance_trace(tk_trace)
        if any(w in t for w in ['consensus', 'most owned', 'most held', 'commonly held',
                                'overlap', 'crowded names', 'popular names']):
            return self.consensus()

        # 3. LLM Text-to-SQL path (primary, if enabled and not forced to deterministic)
        routing_note = None
        if self.llm_enabled and not force_deterministic:
            result = self.llm_query(text)
            if result.get('status') == 'ok':
                result.setdefault('routing_note', f'LLM Text-to-SQL ({self.llm_provider}).')
                return result
            # LLM failed (429, bad SQL): fall back and record why, so the UI
            # never claims the LLM answered when it didn't.
            raw = str(result.get('reason', 'unknown error'))
            if '429' in raw or 'RESOURCE_EXHAUSTED' in raw or 'quota' in raw.lower():
                why = 'LLM quota exhausted (429)'
            elif 'SQL execution error' in raw or 'time budget' in raw or 'rows' in raw:
                why = 'generated SQL was rejected by the safety layer'
            else:
                why = 'LLM unavailable'
            routing_note = f'{why}; answered with the deterministic router.'
        elif force_deterministic:
            routing_note = 'Deterministic router (forced).'
        elif not self.llm_enabled:
            routing_note = 'Deterministic router (no LLM API key configured).'

        # 4. Deterministic fallback — original 6 intents
        result = self._deterministic_route(text)
        if routing_note and isinstance(result, dict):
            result['routing_note'] = routing_note
            # True only when the LLM was expected to answer but failed.
            result['routing_fallback'] = self.llm_enabled and not force_deterministic
        return result

    def _deterministic_route(self, text):
        """Original keyword-based intent router, preserved as fallback."""
        t = text.lower().strip()
        # entity-free intents first (no ticker/manager needed)
        tk_for_trace = self._extract_ticker(text)
        if any(w in t for w in ['compliance', 'how many lines', 'filtered out', 'trace', 'excluded']) and tk_for_trace:
            return self.compliance_trace(tk_for_trace)
        if any(w in t for w in ['consensus', 'most owned', 'most held', 'commonly held',
                                'overlap', 'crowded names', 'popular names']):
            return self.consensus()
        # manager intents
        mgr = self._extract_manager(text)
        if mgr:
            if any(w in t for w in ['added', 'exited', 'sold', 'bought', 'buy', 'sell',
                                     'change', 'new position', 'trimmed']):
                return self.position_change(mgr)
            if any(w in t for w in ['top', 'positions', 'holdings', 'portfolio', 'holds', 'owns']):
                return self.manager_portfolio(mgr)
            return self.manager_portfolio(mgr)
        # security intents
        tk = self._extract_ticker(text)
        if tk:
            if any(w in t for w in ['added', 'exited', 'sold', 'bought', 'buy', 'sell',
                                     'quarter-over-quarter', 'change', 'trimmed']):
                return self.security_position_change(tk)
            if 'float' in t or '% of' in t or 'percent' in t or 'percentage' in t:
                return self.float_pct(tk)
            if any(w in t for w in ['trajectory', 'over the last', 'over time', 'history', 'quarters']):
                return self.ownership_trajectory(tk)
            if any(w in t for w in ['crowded', 'dispersed', 'concentration', 'crowding']):
                return self.crowding(tk)
            return self.holder_list(tk)
        return {'status': 'unparsed', 'reason': 'Could not extract a ticker or known manager.',
                'hint': 'Try: "top holders of AAPL", "Berkshire top positions", "what did Scion buy", '
                        '"AAPL ownership trajectory", "is NVDA crowded".'}

    # ---------- entity extraction (deterministic fallback support) ----------
    STOP = {'TOP', 'OF', 'THE', 'A', 'IS', 'IN', 'DID', 'BUY', 'SELL', 'NOW', 'TIME', 'GOOD',
            'BEST', 'ADD', 'NEW', 'OWN', 'OWNS', 'HOLD', 'ON', 'IT', 'BE', 'GET', 'ANY', 'ARE',
            'WHO', 'HAS', 'OUT', 'FOR', 'AT', 'SO', 'OR', 'AND', 'ALL', 'CAN', 'HOW'}

    # Alias dictionary: casual company names → strict ticker symbols.
    # Intercepts LLM-extracted or user-typed names before they hit the DB router.
    TICKER_ALIASES = {
        'apple': 'AAPL', 'microsoft': 'MSFT', 'nvidia': 'NVDA',
        'google': 'GOOGL', 'alphabet': 'GOOGL', 'chevron': 'CVX',
        'berkshire': 'BRK.B',
    }

    def _resolve_alias(self, token):
        """Check if a token is a known casual name and return the strict ticker, or None."""
        return self.TICKER_ALIASES.get(token.lower())

    def _extract_ticker(self, text):
        # 1. $TICKER syntax
        m = re.search(r'\$([A-Za-z]{1,5})', text)
        if m:
            return m.group(1).upper()
        # 2. Alias dictionary — intercept casual names like "Apple", "Nvidia"
        for tok in re.findall(r'\b[A-Za-z]+\b', text):
            alias = self._resolve_alias(tok)
            if alias:
                return alias
        # 3. Direct ticker match against security_master
        known = {r['ticker'] for r in self.cx.execute(
            "SELECT DISTINCT ticker FROM security_master WHERE ticker IS NOT NULL") if r['ticker']}
        for tok in re.findall(r'\b[A-Za-z]{1,5}\b', text):
            if tok.upper() in known and tok.upper() not in self.STOP:
                return tok.upper()
        return None

    def _extract_manager(self, text):
        names = ['berkshire', 'scion', 'burry', 'pershing', 'ackman', 'bridgewater',
                 'renaissance', 'citadel', 'tiger', 'appaloosa', 'tepper']
        tl = text.lower()
        for n in names:
            if n in tl:
                return n
        return None

