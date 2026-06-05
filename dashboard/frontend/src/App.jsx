import { useState, useEffect } from 'react'
import './App.css'

const API_BASE = 'http://localhost:8000';

function App() {
  const [query, setQuery] = useState('');
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [health, setHealth] = useState({ status: 'offline', llm_enabled: false, llm_provider: null });
  const [examples, setExamples] = useState([]);
  const [sqlCopied, setSqlCopied] = useState(false);

  // Fetch health and examples on load
  useEffect(() => {
    fetchHealth();
    fetchExamples();
  }, []);

  const fetchHealth = async () => {
    try {
      const resp = await fetch(`${API_BASE}/api/health`);
      if (resp.ok) {
        const data = await resp.json();
        setHealth(data);
      }
    } catch (e) {
      setHealth({ status: 'offline', llm_enabled: false, llm_provider: null });
    }
  };

  const fetchExamples = async () => {
    try {
      const resp = await fetch(`${API_BASE}/api/examples`);
      if (resp.ok) {
        const data = await resp.json();
        setExamples(data.examples || []);
      }
    } catch (e) {
      setExamples([
        "Who are the top holders of AAPL?",
        "What is Berkshire Hathaway's largest position?",
        "How many shares of NVDA does Citadel hold?",
        "What did Scion buy or sell recently?",
        "Show me AAPL ownership trajectory",
        "Is NVDA crowded or dispersed?",
        "What % of AAPL float is held by these filers?"
      ]);
    }
  };

  const handleQuerySubmit = async (e, text = null) => {
    if (e) e.preventDefault();
    const queryText = text || query;
    if (!queryText.trim()) return;

    setLoading(true);
    setError(null);
    setResult(null);

    try {
      const resp = await fetch(`${API_BASE}/api/query`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query: queryText })
      });
      if (!resp.ok) {
        throw new Error(`Server returned error status: ${resp.status}`);
      }
      const data = await resp.json();
      setResult(data);
    } catch (err) {
      setError(err.message || 'Failed to connect to the agent API backend.');
    } finally {
      setLoading(false);
    }
  };

  const copySqlToClipboard = () => {
    if (!result || !result.sql_generated) return;
    navigator.clipboard.writeText(result.sql_generated);
    setSqlCopied(true);
    setTimeout(() => setSqlCopied(false), 2000);
  };

  const formatCurrency = (val) => {
    if (val === undefined || val === null) return '-';
    return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(val);
  };

  const formatShares = (val) => {
    if (val === undefined || val === null) return '-';
    return new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 }).format(val);
  };

  const getHhiColor = (hhi) => {
    if (hhi > 0.5) return '#f43f5e'; // red
    if (hhi > 0.25) return '#fbbf24'; // yellow
    return '#10b981'; // green
  };

  return (
    <div className="dashboard-container">
      {/* Top Header Navigation */}
      <header className="main-header">
        <div className="logo-section">
          <svg className="logo-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <path d="M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5" />
          </svg>
          <div className="title-group">
            <h1>13F Positioning Agent</h1>
            <span className="subtitle">Real-time SEC EDGAR Query & Analysis Engine</span>
          </div>
        </div>

        <div className="system-health">
          <div className={`status-dot ${health.status === 'ok' ? 'online' : 'offline'}`} />
          <span className="health-text">
            {health.status === 'ok' ? (
              <>
                AGENT LIVE
                <span className="health-details">
                  ({health.llm_enabled ? `${health.llm_provider}` : 'Deterministic Only'})
                </span>
              </>
            ) : 'BACKEND DISCONNECTED'}
          </span>
        </div>
      </header>

      {/* Main Workspace Layout */}
      <main className="workspace">
        {/* Left Side: Inputs and Suggestion Bank */}
        <section className="control-panel">
          <div className="panel-card glass">
            <h2>Query Terminal</h2>
            <p className="card-desc">Ask natural language questions about fund positioning, trajectories, or concentration.</p>
            
            <form onSubmit={(e) => handleQuerySubmit(e)} className="search-form">
              <div className="input-wrapper">
                <span className="prompt-symbol">&gt;</span>
                <input
                  type="text"
                  placeholder="e.g. Who are the top holders of AAPL?"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  disabled={loading}
                />
                {query && (
                  <button type="button" className="clear-btn" onClick={() => setQuery('')}>
                    &times;
                  </button>
                )}
              </div>
              <button type="submit" className="submit-btn" disabled={loading || !query.trim()}>
                {loading ? 'Analyzing...' : 'Execute'}
              </button>
            </form>
          </div>

          <div className="panel-card glass">
            <h2>Prescribed Scenarios</h2>
            <div className="example-grid">
              {examples.map((ex, idx) => (
                <button
                  key={idx}
                  type="button"
                  className="example-chip"
                  onClick={() => {
                    setQuery(ex);
                    handleQuerySubmit(null, ex);
                  }}
                  disabled={loading}
                >
                  {ex}
                </button>
              ))}
            </div>
          </div>

        </section>

        {/* Right Side: Visual Response Center */}
        <section className="response-center">
          {loading && (
            <div className="loading-card glass flex-center">
              <div className="loader-orb" />
              <h3>Ingesting Invariants & Synthesizing Data...</h3>
              <p>Executing SQLite transaction, matching schemas, and formulating LLM narrative.</p>
            </div>
          )}

          {error && (
            <div className="error-card glass">
              <div className="error-icon">⚠️</div>
              <h3>Operation Failed</h3>
              <p>{error}</p>
              <div className="error-actions">
                <button type="button" className="retry-btn" onClick={() => handleQuerySubmit(null)}>
                  Retry Request
                </button>
              </div>
            </div>
          )}

          {!loading && !error && !result && (
            <div className="welcome-card glass flex-center">
              <div className="shield-icon">🛡️</div>
              <h2>Ready for Positioning Queries</h2>
              <p>
                Enter a query in the terminal or click a scenario on the left to pull live, long-only 13F filing
                data for 8 major hedge funds. This engine enforces data guardrails, staleness rules, and strict regulatory scope.
              </p>
              <div className="manager-list-preview">
                <strong>In-Scope Managers:</strong> Appaloosa (Tepper) • Berkshire Hathaway (Buffett) • Bridgewater (Dalio) • Citadel (Griffin) • Pershing Square (Ackman) • Renaissance Tech (Simons) • Scion Asset Mgmt (Burry) • Tiger Global (Coleman)
              </div>
            </div>
          )}

          {!loading && !error && result && (
            <div className="result-container animate-fade-in">
              
              {/* Intent Header & Badges */}
              <div className="result-header glass">
                <div className="result-title-row">
                  <div className="intent-type">
                    <span className="label">INTENT ROUTE</span>
                    <span className="value">{result.intent || 'unparsed'}</span>
                  </div>
                  <div className="metadata-badges">
                    {result.freshness?.as_of && (
                      <span className="badge freshness-badge">
                        As of: {result.freshness.as_of} 
                        {result.freshness.staleness_days_today && ` (${result.freshness.staleness_days_today}d stale)`}
                      </span>
                    )}
                    {result.confidence && (
                      <span className={`badge confidence-badge ${result.confidence}`}>
                        {result.confidence.toUpperCase()} CONFIDENCE
                      </span>
                    )}
                  </div>
                </div>
                {result.routing_note && (
                  <div className={`routing-note ${result.routing_fallback ? 'fallback' : ''}`}>
                    {result.routing_fallback ? '⚠ ' : 'ℹ '}
                    {result.routing_note}
                  </div>
                )}
              </div>

              {/* Scope Rejection / Out of Scope Warning */}
              {(result.status === 'rejected' || result.status === 'out_of_scope' || result.status === 'needs_resolution') && (
                <div className={`status-block glass ${result.status}`}>
                  <div className="status-block-header">
                    <span className="icon">🛡️</span>
                    <h3>Structured Scope Refusal</h3>
                  </div>
                  <p className="reason-text">{result.reason}</p>
                  
                  {result.positioning_snapshot && (
                    <div className="snapshot-preview">
                      <h4>Positioning Fact-Sheet Fallback:</h4>
                      <div className="snapshot-grid">
                        <div className="snap-metric">
                          <span className="label">HHI Index</span>
                          <span className="val">{result.positioning_snapshot.hhi}</span>
                        </div>
                        <div className="snap-metric">
                          <span className="label">Interpretation</span>
                          <span className="val">{result.positioning_snapshot.interpretation}</span>
                        </div>
                        <div className="snap-metric">
                          <span className="label">Demo Filer Holders</span>
                          <span className="val">{result.positioning_snapshot.holders_in_demo_set}</span>
                        </div>
                      </div>
                    </div>
                  )}
                  {result.delegate_to && (
                    <div className="delegate-info">
                      <strong>Delegated Path:</strong> Out of 13F scope. Request has been routed upstream to the <code>{result.delegate_to}</code>.
                    </div>
                  )}
                </div>
              )}

              {/* Standard OK Responses */}
              {result.status === 'ok' && (
                <>
                  {/* AI Analyst Narrative */}
                  {result.narrative_summary && (
                    <div className="narrative-block glass">
                      <div className="narrative-header">
                        <svg className="sparkle-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                          <path d="M12 2v4M12 18v4M4.93 4.93l2.83 2.83M16.24 16.24l2.83 2.83M2 12h4M18 12h4M4.93 19.07l2.83-2.83M16.24 7.76l2.83-2.83" />
                        </svg>
                        <h3>AI Analyst Summary</h3>
                      </div>
                      <p className="narrative-text">{result.narrative_summary}</p>
                    </div>
                  )}

                  {/* Intent-Specific Visualizations */}
                  <div className="data-visualization glass">
                    
                    {/* Visual: HOLDER LIST */}
                    {result.intent === 'holder_list' && result.holders && (
                      <div className="viz-holder-list">
                        <h3>Holders Ranking for {result.security}</h3>
                        <div className="bar-list">
                          {result.holders.map((h, i) => {
                            const maxVal = Math.max(...result.holders.map(x => x.value_usd));
                            const pct = maxVal ? (h.value_usd / maxVal) * 100 : 0;
                            return (
                              <div key={i} className="bar-row">
                                <div className="bar-info">
                                  <span className="bar-name">{i + 1}. {h.manager}</span>
                                  <span className="bar-value">{formatCurrency(h.value_usd)} <small>({formatShares(h.shares)} shares)</small></span>
                                </div>
                                <div className="bar-container">
                                  <div className="bar-fill" style={{ width: `${pct}%` }} />
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    )}

                    {/* Visual: PORTFOLIO LIST */}
                    {result.intent === 'manager_portfolio' && result.positions && (
                      <div className="viz-portfolio">
                        <h3>{result.manager} Portfolio Positions</h3>
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>Security / Issuer</th>
                              <th className="num">Shares Held</th>
                              <th className="num">Position Value</th>
                            </tr>
                          </thead>
                          <tbody>
                            {result.positions.map((p, i) => (
                              <tr key={i}>
                                <td>
                                  <div className="ticker-group">
                                    <span className="ticker-circle">{p.ticker ? p.ticker.substring(0, 2) : '??'}</span>
                                    <div>
                                      <span className="ticker-symbol">{p.ticker || 'Unresolved CUSIP'}</span>
                                      <span className="issuer-name">{p.issuer}</span>
                                    </div>
                                  </div>
                                </td>
                                <td className="num">{formatShares(p.shares)}</td>
                                <td className="num highlighted">{formatCurrency(p.value_usd)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}

                    {/* Visual: POSITION CHANGE / SECURITY POSITION CHANGE */}
                    {(result.intent === 'position_change' || result.intent === 'security_position_change') && result.changes && (
                      <div className="viz-changes">
                        <h3>Position Changes ({result.manager || result.security})</h3>
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>{result.manager ? 'Asset' : 'Manager'}</th>
                              <th>Action Status</th>
                              <th className="num">Delta Shares</th>
                            </tr>
                          </thead>
                          <tbody>
                            {result.changes.map((c, i) => (
                              <tr key={i}>
                                <td>
                                  <strong>{c.ticker || c.manager || 'Unresolved'}</strong>
                                  {c.issuer && <span className="issuer-sub">{c.issuer}</span>}
                                </td>
                                <td>
                                  <span className={`status-pill ${c.state}`}>
                                    {c.state}
                                  </span>
                                </td>
                                <td className={`num delta-num ${c.delta_shares > 0 ? 'pos' : c.delta_shares < 0 ? 'neg' : ''}`}>
                                  {c.delta_shares > 0 ? '+' : ''}{formatShares(c.delta_shares)}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}

                    {/* Visual: FLOAT PERCENTAGE */}
                    {result.intent === 'float_pct' && (
                      <div className="viz-float">
                        <h3>Demo Institutional Float for {result.security}</h3>
                        <div className="float-layout">
                          <div className="radial-progress-wrapper">
                            <svg className="radial-svg" viewBox="0 0 100 100">
                              <circle className="radial-bg" cx="50" cy="50" r="40" />
                              <circle
                                className="radial-fill"
                                cx="50"
                                cy="50"
                                r="40"
                                style={{
                                  strokeDasharray: '251.2',
                                  strokeDashoffset: `${251.2 - (251.2 * (result.pct_held_by_demo_filers || 0)) / 100}`
                                }}
                              />
                            </svg>
                            <div className="radial-label">
                              <span className="pct-num">{result.pct_held_by_demo_filers || '0'}%</span>
                              <span className="pct-sub">Held in Subset</span>
                            </div>
                          </div>

                          <div className="float-stats">
                            <div className="stat-box">
                              <span className="stat-title">Filer Position Sum</span>
                              <span className="stat-val">{formatShares(result.shares_held_by_demo_filers)} shares</span>
                            </div>
                            <div className="stat-box">
                              <span className="stat-title">Total Shares Outstanding</span>
                              <span className="stat-val">{formatShares(result.shares_outstanding)} shares</span>
                              {result.shares_outstanding_asof && (
                                <span className="stat-date">Source: Issuer SEC as of {result.shares_outstanding_asof}</span>
                              )}
                            </div>
                          </div>
                        </div>
                      </div>
                    )}

                    {/* Visual: CROWDING */}
                    {result.intent === 'crowding' && (
                      <div className="viz-crowding">
                        <h3>Filer Concentration Index ({result.security})</h3>
                        <div className="crowding-meter">
                          <div
                            className="gauge-pointer"
                            style={{
                              left: `${Math.min(100, (result.hhi || 0) * 100)}%`,
                              backgroundColor: getHhiColor(result.hhi)
                            }}
                          />
                          <div className="gauge-track" />
                          <div className="gauge-labels">
                            <span>Dispersed</span>
                            <span>Moderate</span>
                            <span>Highly Concentrated</span>
                          </div>
                        </div>

                        <div className="crowding-details">
                          <div className="hhi-box" style={{ borderColor: getHhiColor(result.hhi) }}>
                            <span className="hhi-lbl">HHI Score</span>
                            <span className="hhi-val" style={{ color: getHhiColor(result.hhi) }}>{result.hhi}</span>
                          </div>
                          <div className="hhi-interpretation">
                            <h4>{result.interpretation?.toUpperCase()}</h4>
                            <p>{result.definition}</p>
                            <p className="subtext">Measured across {result.holders_in_demo_set} in-scope manager positions.</p>
                          </div>
                        </div>
                      </div>
                    )}

                    {/* Visual: OWNERSHIP TRAJECTORY */}
                    {result.intent === 'ownership_trajectory' && result.trajectory && (
                      <div className="viz-trajectory">
                        <h3>Ownership Trajectory of {result.security}</h3>
                        <div className="timeline">
                          {result.trajectory.map((t, i) => (
                            <div key={i} className="timeline-node">
                              <div className="node-dot" />
                              <div className="node-content">
                                <div className="node-period">{t.quarter}</div>
                                <div className="node-stats">
                                  <span><strong>{t.holders_in_demo_set}</strong> Funds</span>
                                  <span><strong>{formatShares(t.shares)}</strong> Shares</span>
                                  <span><strong>{formatCurrency(t.value_usd)}</strong> Total Value</span>
                                </div>
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {/* General Text-to-SQL results fallback (Render dynamic SQL tabular list) */}
                    {result.intent === 'llm_text_to_sql' && result.data && (
                      <div className="viz-sql-fallback">
                        <h3>Query Database Results ({result.row_count} rows)</h3>
                        <div className="table-scroll-wrapper">
                          <table className="data-table">
                            <thead>
                              <tr>
                                {result.data.length > 0 && Object.keys(result.data[0]).map((col, idx) => (
                                  <th key={idx}>{col}</th>
                                ))}
                              </tr>
                            </thead>
                            <tbody>
                              {result.data.map((row, rIdx) => (
                                <tr key={rIdx}>
                                  {Object.values(row).map((val, cIdx) => (
                                    <td key={cIdx}>
                                      {typeof val === 'number'
                                        ? (val > 100000 ? formatCurrency(val) : val)
                                        : String(val ?? '-')}
                                    </td>
                                  ))}
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </div>
                    )}

                  </div>

                  {/* SQL Details & Provenance Block */}
                  {result.sql_generated && (
                    <div className="sql-block glass">
                      <div className="sql-header">
                        <span>🔍 SQLite Statement Executed</span>
                        <button type="button" className="copy-sql-btn" onClick={copySqlToClipboard}>
                          {sqlCopied ? 'Copied!' : 'Copy SQL'}
                        </button>
                      </div>
                      <pre className="sql-code">
                        <code>{result.sql_generated}</code>
                      </pre>
                    </div>
                  )}

                  {/* Provenance Accessions */}
                  {result.provenance && result.provenance.length > 0 && (
                    <div className="provenance-block glass">
                      <span><strong>Traceability (SEC Accessions):</strong> </span>
                      <span className="accession-list">
                        {Array.isArray(result.provenance) ? (
                          result.provenance.map((acc, i) => (
                            <span key={i} className="accession-code">
                              {typeof acc === 'object' ? `${acc.manager} (${acc.form} filed ${acc.filed})` : acc}
                              {i < result.provenance.length - 1 ? ', ' : ''}
                            </span>
                          ))
                        ) : 'SEC Raw Ingest Filings'}
                      </span>
                    </div>
                  )}

                  {/* Compliance Caveats */}
                  {result.caveats && result.caveats.length > 0 && (
                    <div className="caveats-block glass">
                      <h4>Regulatory Caveats & Disclaimers</h4>
                      <ul>
                        {result.caveats.map((c, i) => (
                          <li key={i}>{c}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                </>
              )}

            </div>
          )}
        </section>
      </main>

      <footer className="main-footer">
        <p>13F Positioning Agent prototype is fully offline-compliant. Utilizes local SQLite indexes and structured LLM queries.</p>
        <span className="footer-copyright">© 2026 Acephale Exercise</span>
      </footer>
    </div>
  )
}

export default App
