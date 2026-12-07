"""
Ingestion for the 13F Positioning Agent demo.

Pulls REAL 13F filings from SEC EDGAR for a set of well-known managers,
parses the information table XML, resolves CUSIP -> ticker/FIGI via OpenFIGI,
normalizes values (post-2023 filings report whole dollars, pre-2023 thousands),
and loads everything into a local SQLite warehouse.

Memory-efficient: uses generator-based XML streaming with lxml DOM cleanup
to avoid accumulating tens of thousands of rows in RAM.

This is a scoped demo, not the full institutional universe. See README.
"""
import urllib.request, urllib.error, json, time, sqlite3, os, sys
from lxml import etree

# SEC requires a descriptive User-Agent with a contact email.
# Set it before ingesting: export SEC_USER_AGENT="Your Name your.email@example.com"
UA = {'User-Agent': os.environ.get('SEC_USER_AGENT', '13F Positioning Agent (set SEC_USER_AGENT)')}
DB = os.path.join(os.path.dirname(__file__), 'positioning.db')

# Verified CIKs (confirmed live against EDGAR submissions API).
FILERS = {
    1067983: 'Berkshire Hathaway',
    1649339: 'Scion Asset Management (Burry)',
    1336528: 'Pershing Square (Ackman)',
    1350694: 'Bridgewater Associates',
    1037389: 'Renaissance Technologies',
    1423053: 'Citadel Advisors',
    1167483: 'Tiger Global Management',
    1656456: 'Appaloosa (Tepper)',
}
QUARTERS_PER_FILER = 4   # most recent N 13F-HR / amendments
BATCH_SIZE = 10_000       # holdings rows per executemany + commit cycle


def _get(url, raw=False):
    for attempt in range(4):
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=40)
            data = r.read()
            time.sleep(0.25)  # SEC fair-access throttle
            return data if raw else json.loads(data)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 + attempt); continue
            raise
        except Exception:
            time.sleep(1 + attempt)
    raise RuntimeError(f'failed: {url}')


def schema(cx):
    cx.executescript("""
    DROP TABLE IF EXISTS filers; DROP TABLE IF EXISTS filings;
    DROP TABLE IF EXISTS holdings; DROP TABLE IF EXISTS security_master;
    DROP TABLE IF EXISTS shared_ciks;
    CREATE TABLE filers (cik INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE security_master (
        cusip TEXT PRIMARY KEY, figi TEXT, ticker TEXT, issuer_name TEXT,
        resolved_at TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS ticker_overrides (
        cusip TEXT PRIMARY KEY, ticker TEXT, note TEXT
    );
    CREATE TABLE filings (
        accession TEXT PRIMARY KEY, cik INTEGER, form_type TEXT,
        report_period TEXT, filed_at TEXT, amendment_type TEXT,
        value_scale INTEGER, is_superseded INTEGER DEFAULT 0);
    CREATE TABLE holdings (
        accession TEXT, cusip TEXT, issuer_name TEXT, title_of_class TEXT,
        value_usd REAL, shares REAL, share_type TEXT, put_call TEXT,
        discretion TEXT, other_manager TEXT);
    CREATE TABLE shared_ciks (
        accession TEXT, other_manager_index TEXT, child_cik INTEGER, child_name TEXT,
        PRIMARY KEY (accession, other_manager_index)
    );
    CREATE INDEX ix_h_acc ON holdings(accession);
    CREATE INDEX ix_h_cusip ON holdings(cusip);
    CREATE INDEX ix_f_cik ON filings(cik, report_period);
    """)
    # Pre-seed known ticker overrides for historical drift and common corrections
    _KNOWN_OVERRIDES = [
        ('166764100', 'CVX', 'Chevron — historical CUSIP, ticker confirmed'),
        ('594918104', 'MSFT', 'Microsoft Corp'),
        ('037833100', 'AAPL', 'Apple Inc'),
        ('67066G104', 'NVDA', 'NVIDIA Corp'),
        ('02079K107', 'GOOGL', 'Alphabet Inc Class A'),
    ]
    for cusip, ticker, note in _KNOWN_OVERRIDES:
        cx.execute('INSERT OR IGNORE INTO ticker_overrides VALUES (?,?,?)',
                   (cusip, ticker, note))
    cx.commit()


def find_13f(cik):
    d = _get(f'https://data.sec.gov/submissions/CIK{cik:010d}.json')
    r = d['filings']['recent']
    out = []
    for i in range(len(r['form'])):
        if r['form'][i].startswith('13F-HR'):
            out.append({'form': r['form'][i], 'accession': r['accessionNumber'][i],
                        'report_period': r['reportDate'][i], 'filed_at': r['filingDate'][i]})
    return d['name'], out


def info_table_url(cik, accession):
    acc = accession.replace('-', '')
    try:
        idx = _get(f'https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/index.json')
    except Exception:
        return None, None
    # Find both information table and primary doc
    it_url = None
    pd_url = None
    for it in idx['directory']['item']:
        n = it['name'].lower()
        if n.endswith('.xml') and 'primary_doc' not in n:
            it_url = f'https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{it["name"]}'
        elif n == 'primary_doc.xml':
            pd_url = f'https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{it["name"]}'
    return it_url, pd_url


def resolve_other_manager_cik(cx, name):
    """Find if name matches any of our filers in database."""
    name_l = name.lower()
    for cik, filer_name in cx.execute("SELECT cik, name FROM filers").fetchall():
        if filer_name.lower() in name_l or name_l in filer_name.lower():
            return cik
    return None


def parse_primary_doc(xml_bytes):
    """Parses primary_doc.xml to extract other included managers."""
    try:
        root = etree.fromstring(xml_bytes)
        for el in root.iter():
            if isinstance(el.tag, str) and '}' in el.tag:
                el.tag = el.tag.split('}', 1)[1]
        out = []
        for mgr in root.findall('.//otherManager2'):
            seq = (mgr.findtext('sequenceNumber') or '').strip()
            om = mgr.find('otherManager')
            if om is not None:
                name = (om.findtext('name') or '').strip()
                cik = (om.findtext('cik') or '').strip()
                out.append({
                    'sequence_number': seq,
                    'name': name,
                    'cik': int(cik) if cik.isdigit() else None
                })
        return out
    except Exception:
        return []


def parse_info_table(xml_bytes):
    """Generator that yields one holding dict per <infoTable> element.

    Uses lxml etree.iterparse to stream the XML row-by-row, keeping
    memory flat even for 100MB+ filings.
    """
    import io
    f = io.BytesIO(xml_bytes)
    
    # Use tag='{*}infoTable' to automatically match namespaced and non-namespaced infoTable tags
    context = etree.iterparse(f, events=('end',), tag='{*}infoTable')
    
    for event, elem in context:
        # Helper to find child elements ignoring namespace
        def find_local(el, name):
            res = el.find(name)
            if res is not None:
                return res
            for child in el:
                tag = child.tag
                if isinstance(tag, str) and '}' in tag:
                    tag = tag.split('}', 1)[1]
                if tag == name:
                    return child
            return None

        def find_text_local(el, xpath_expr):
            curr = el
            for part in xpath_expr.split('/'):
                curr = find_local(curr, part)
                if curr is None:
                    return None
            return curr.text

        yield {
            'cusip': (find_text_local(elem, 'cusip') or '').strip().upper(),
            'issuer_name': (find_text_local(elem, 'nameOfIssuer') or '').strip(),
            'title_of_class': (find_text_local(elem, 'titleOfClass') or '').strip(),
            'value': float(find_text_local(elem, 'value') or 0),
            'shares': float(find_text_local(elem, 'shrsOrPrnAmt/sshPrnamt') or 0),
            'share_type': (find_text_local(elem, 'shrsOrPrnAmt/sshPrnamtType') or '').strip(),
            'put_call': (find_text_local(elem, 'putCall') or '').strip() or None,
            'discretion': (find_text_local(elem, 'investmentDiscretion') or '').strip(),
            'other_manager': (find_text_local(elem, 'otherManager') or '').strip() or None,
        }
        
        # Free memory immediately
        elem.clear()
        while elem.getprevious() is not None:
            del elem.getparent()[0]


def detect_scale(report_period, max_value):
    """Post-2023 filings report whole dollars; older ones thousands.
    Verified empirically against live filings. Sanity-checked per filing.

    Accepts max_value (the largest raw value from the filing) instead of
    the full list, so the caller can compute it during the generator pass.
    """
    year = int(report_period[:4])
    scale = 1 if year >= 2023 else 1000
    # sanity: largest position value should be plausible (> $1M after scaling for a >$100M filer)
    if max_value is not None and max_value * scale < 1_000_000:
        scale *= 1000
    return scale


def _insert_holdings_batched(cx, accession, gen, scale):
    """Consume the generator in batches and write to SQLite with periodic commits.

    Returns the total number of rows inserted and the max raw value seen
    (needed for detect_scale when scale must be retroactively corrected).
    """
    total = 0
    batch = []
    for r in gen:
        batch.append((
            accession, r['cusip'], r['issuer_name'], r['title_of_class'],
            r['value'] * scale, r['shares'], r['share_type'],
            r['put_call'], r['discretion'], r['other_manager'],
        ))
        total += 1
        if len(batch) >= BATCH_SIZE:
            cx.executemany('INSERT INTO holdings VALUES (?,?,?,?,?,?,?,?,?,?)', batch)
            cx.commit()
            batch.clear()
    # flush remaining
    if batch:
        cx.executemany('INSERT INTO holdings VALUES (?,?,?,?,?,?,?,?,?,?)', batch)
        cx.commit()
    return total


def _scan_max_value(xml_bytes):
    """Quick single-pass scan of the XML to find the largest <value> for scale detection.
    Uses iterparse to avoid building the full DOM.
    """
    max_val = 0.0
    for event, elem in etree.iterparse(__import__('io').BytesIO(xml_bytes), events=('end',)):
        tag = elem.tag
        if isinstance(tag, str) and '}' in tag:
            tag = tag.split('}', 1)[1]
        if tag == 'value':
            try:
                v = float(elem.text or 0)
                if v > max_val:
                    max_val = v
            except (ValueError, TypeError):
                pass
            elem.clear()
    return max_val


def resolve_cusips(cx, cusips):
    """Cache-first CUSIP -> ticker resolution.
    Priority: 1. ticker_overrides  2. existing security_master  3. OpenFIGI API
    """
    cx.execute('CREATE TABLE IF NOT EXISTS ticker_overrides (cusip TEXT PRIMARY KEY, ticker TEXT, note TEXT)')
    have = {row[0] for row in cx.execute('SELECT cusip FROM security_master')}
    todo = sorted(set(cusips) - have)

    # Phase 1: apply overrides to already-resolved entries with stale/NULL tickers
    overrides = {r[0]: r[1] for r in cx.execute('SELECT cusip, ticker FROM ticker_overrides')}
    for cusip, ticker in overrides.items():
        cx.execute('UPDATE security_master SET ticker=? WHERE cusip=? AND (ticker IS NULL OR ticker != ?)',
                   (ticker, cusip, ticker))
    cx.commit()

    print(f'  resolving {len(todo)} new CUSIPs via OpenFIGI (cache-first)...')
    for i in range(0, len(todo), 10):
        batch = todo[i:i+10]
        payload = json.dumps([{'idType': 'ID_CUSIP', 'idValue': c} for c in batch]).encode()
        try:
            req = urllib.request.Request('https://api.openfigi.com/v3/mapping', data=payload,
                                         headers={'Content-Type': 'application/json'})
            res = json.load(urllib.request.urlopen(req, timeout=40))
        except Exception:
            res = [{} for _ in batch]
        for c, r in zip(batch, res):
            d = (r.get('data') or [{}])[0] if isinstance(r, dict) else {}
            # Override ticker if we have a known correction
            ticker = overrides.get(c, d.get('ticker'))
            cx.execute('INSERT OR REPLACE INTO security_master (cusip, figi, ticker, issuer_name, resolved_at) '
                       'VALUES (?,?,?,?, datetime("now"))',
                       (c, d.get('figi'), ticker, d.get('name')))
        cx.commit()
        time.sleep(2.6)  # OpenFIGI keyless rate limit (~25 req/min)


def run(phase='all'):
    cx = sqlite3.connect(DB)
    if phase in ('all', 'load'):
        schema(cx)
        for cik, label in FILERS.items():
            name, filings = find_13f(cik)
            cx.execute('INSERT OR REPLACE INTO filers VALUES (?,?)', (cik, label))
            print(f'{label} (CIK {cik}) -> {name}: {len(filings)} 13F filings, taking {QUARTERS_PER_FILER}')
            for f in filings[:QUARTERS_PER_FILER]:
                try:
                    it_url, pd_url = info_table_url(cik, f['accession'])
                    if not it_url:
                        print(f"    SKIP {f['form']} {f['report_period']} (no info table)")
                        continue
                    xml_bytes = _get(it_url, raw=True)
                except Exception as e:
                    print(f"    SKIP {f['form']} {f['report_period']} ({e})")
                    continue

                # Determine value scale with a fast iterparse scan (doesn't keep DOM)
                max_val = _scan_max_value(xml_bytes)
                scale = detect_scale(f['report_period'], max_val)

                amend = 'RESTATEMENT' if f['form'].endswith('/A') else None
                cx.execute('INSERT OR REPLACE INTO filings VALUES (?,?,?,?,?,?,?,0)',
                           (f['accession'], cik, f['form'], f['report_period'], f['filed_at'], amend, scale))
                cx.commit()

                # Parse other included managers if primary doc is available
                if pd_url:
                    try:
                        pd_bytes = _get(pd_url, raw=True)
                        other_mgrs = parse_primary_doc(pd_bytes)
                        for om in other_mgrs:
                            child_cik = om['cik']
                            if not child_cik:
                                child_cik = resolve_other_manager_cik(cx, om['name'])
                            cx.execute('INSERT OR REPLACE INTO shared_ciks VALUES (?,?,?,?)',
                                       (f['accession'], om['sequence_number'], child_cik, om['name']))
                        cx.commit()
                    except Exception as e:
                        print(f"    WARNING: failed to parse primary doc for other managers: {e}")

                # Stream-parse and batch-insert holdings from the generator
                gen = parse_info_table(xml_bytes)
                n_rows = _insert_holdings_batched(cx, f['accession'], gen, scale)
                print(f"    {f['form']:9} {f['report_period']} scale={scale:>4} rows={n_rows}")

            cx.commit()
        # Amendment handling (RESTATEMENT vs NEW_HOLDINGS).
        for (cik, period) in cx.execute(
                "SELECT DISTINCT cik, report_period FROM filings WHERE form_type='13F-HR/A'").fetchall():
            orig = cx.execute("""SELECT accession FROM filings WHERE cik=? AND report_period=?
                                 AND form_type='13F-HR' ORDER BY filed_at DESC LIMIT 1""",
                               (cik, period)).fetchone()
            amend = cx.execute("""SELECT accession FROM filings WHERE cik=? AND report_period=?
                                  AND form_type='13F-HR/A' ORDER BY filed_at DESC LIMIT 1""",
                               (cik, period)).fetchone()
            if not orig:
                continue
            norig = cx.execute('SELECT COUNT(*) FROM holdings WHERE accession=?', (orig[0],)).fetchone()[0]
            namd = cx.execute('SELECT COUNT(*) FROM holdings WHERE accession=?', (amend[0],)).fetchone()[0]
            if norig and namd >= 0.5 * norig:
                cx.execute('UPDATE filings SET is_superseded=1, amendment_type=? WHERE accession=?',
                           ('RESTATEMENT', orig[0]))
            else:
                cx.execute("UPDATE filings SET amendment_type='NEW_HOLDINGS' WHERE accession=?", (amend[0],))
        cx.commit()
        print('LOAD DONE. holdings =', cx.execute('SELECT COUNT(*) FROM holdings').fetchone()[0])

    if phase in ('all', 'figi'):
        cusips = [r[0] for r in cx.execute('SELECT DISTINCT cusip FROM holdings')]
        resolve_cusips(cx, cusips)
        t = cx.execute("SELECT COUNT(*) FROM security_master WHERE ticker IS NOT NULL").fetchone()[0]
        print(f'FIGI DONE. tickers resolved = {t}')

    # Rebuild the materialized positions table so deltas/aggregations are
    # precomputed with current superseded flags and resolved tickers.
    if cx.execute("SELECT COUNT(*) FROM holdings").fetchone()[0]:
        from agent import POSITION_QUARTER_SQL
        cx.execute('DROP TABLE IF EXISTS position_quarter')
        cx.execute(f'CREATE TABLE position_quarter AS {POSITION_QUARTER_SQL}')
        cx.execute('CREATE INDEX IF NOT EXISTS ix_pq_cusip ON position_quarter(cusip, report_period)')
        cx.execute('CREATE INDEX IF NOT EXISTS ix_pq_cik ON position_quarter(cik, report_period)')
        cx.commit()
        print('POSITION_QUARTER built. rows =',
              cx.execute('SELECT COUNT(*) FROM position_quarter').fetchone()[0])
    cx.close()


if __name__ == '__main__':
    run(sys.argv[1] if len(sys.argv) > 1 else 'all')
