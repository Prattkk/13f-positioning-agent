"""
Interactive CLI for the 13F Positioning Agent.

Run:  python3 cli.py
Then type natural-language questions. Type 'help' for examples, 'quit' to exit.

Supports two routing modes:
  - LLM mode (default when an API key is set): natural language → Text-to-SQL → narrative
  - Deterministic mode (fallback, or when no API key): keyword router → structured JSON

Toggle with 'mode' command. Force deterministic for one query with '/d <query>'.
"""
import json, sys, os
from agent import PositioningAgent

EXAMPLES = [
    "Who are the top holders of AAPL?",
    "What is Berkshire Hathaway's largest position?",
    "How many shares of NVDA does Citadel hold?",
    "What did Scion buy or sell recently?",
    "Show me AAPL ownership trajectory over the last quarters",
    "Is NVDA crowded or dispersed among these filers?",
    "What percentage of AAPL float is held by these filers?",
    "Which manager has the most positions?",
    "Compare AAPL and MSFT holders",
    "is now a good time to buy $AAPL          (refused: out of scope)",
    "which hedge funds are buying chemicals    (delegated: sector agent)",
]

# ANSI colors for terminal output
class C:
    HEADER  = '\033[95m'
    BLUE    = '\033[94m'
    CYAN    = '\033[96m'
    GREEN   = '\033[92m'
    YELLOW  = '\033[93m'
    RED     = '\033[91m'
    DIM     = '\033[2m'
    BOLD    = '\033[1m'
    RESET   = '\033[0m'

def _supports_color():
    return hasattr(sys.stdout, 'isatty') and sys.stdout.isatty()

USE_COLOR = _supports_color()

def c(color, text):
    return f'{color}{text}{C.RESET}' if USE_COLOR else text

def fmt_json(r):
    return json.dumps(r, indent=2, default=str)

def print_llm_response(result):
    """Pretty-print an LLM Text-to-SQL response with sections."""
    print()

    # --- SQL ---
    sql = result.get('sql_generated', '')
    if sql:
        print(c(C.BOLD + C.CYAN, '┌─ GENERATED SQL ─────────────────────────────────────'))
        for line in sql.strip().split('\n'):
            print(c(C.CYAN, '│ ') + line)
        print(c(C.CYAN, '└─────────────────────────────────────────────────────'))
        print()

    # --- Data ---
    data = result.get('data', [])
    row_count = result.get('row_count', len(data))
    print(c(C.BOLD + C.BLUE, f'┌─ DATA ({row_count} row{"s" if row_count != 1 else ""}) '))
    if data:
        # Print as aligned table if rows are dicts with same keys
        keys = list(data[0].keys())
        # Calculate column widths
        widths = {k: max(len(str(k)), max(len(str(r.get(k, ''))) for r in data[:15])) for k in keys}
        header = '  '.join(str(k).ljust(widths[k]) for k in keys)
        print(c(C.BLUE, '│ ') + c(C.DIM, header))
        print(c(C.BLUE, '│ ') + c(C.DIM, '─' * len(header)))
        for row in data[:15]:
            line = '  '.join(str(row.get(k, '')).ljust(widths[k]) for k in keys)
            print(c(C.BLUE, '│ ') + line)
        if row_count > 15:
            print(c(C.BLUE, '│ ') + c(C.DIM, f'... and {row_count - 15} more rows'))
    else:
        print(c(C.BLUE, '│ ') + c(C.DIM, '(no rows returned)'))
    print(c(C.BLUE, '└─────────────────────────────────────────────────────'))
    print()

    # --- Narrative ---
    narrative = result.get('narrative_summary', '')
    if narrative:
        print(c(C.BOLD + C.GREEN, '┌─ NARRATIVE ──────────────────────────────────────────'))
        # Word-wrap narrative at ~72 chars
        words = narrative.split()
        line = ''
        for w in words:
            if len(line) + len(w) + 1 > 72:
                print(c(C.GREEN, '│ ') + line)
                line = w
            else:
                line = f'{line} {w}'.strip()
        if line:
            print(c(C.GREEN, '│ ') + line)
        print(c(C.GREEN, '└─────────────────────────────────────────────────────'))
        print()

    # --- Freshness ---
    freshness = result.get('freshness')
    if freshness:
        print(c(C.DIM, f"  ⏱  As-of: {freshness.get('as_of', '?')}  |  "
              f"Staleness: {freshness.get('staleness_days_today', '?')} days  |  "
              f"Confidence: {result.get('confidence', '?')}"))

    # --- Caveats ---
    caveats = result.get('caveats', [])
    if caveats:
        print(c(C.YELLOW, '  ⚠  Caveats:'))
        for cv in caveats:
            print(c(C.YELLOW, f'     • {cv}'))
    print()

def print_deterministic_response(result):
    """Pretty-print a deterministic intent response."""
    print()
    status = result.get('status', 'unknown')
    intent = result.get('intent', '')

    if status == 'rejected':
        print(c(C.RED, '  ✗ REJECTED (Firewall)'))
        print(c(C.RED, f'    {result.get("reason", "")}'))
    elif status == 'out_of_scope':
        print(c(C.RED, '  ✗ OUT OF SCOPE'))
        print(c(C.RED, f'    {result.get("reason", "")}'))
    elif status == 'needs_resolution':
        print(c(C.YELLOW, '  → DELEGATION REQUIRED'))
        print(c(C.YELLOW, f'    {result.get("reason", "")}'))
    elif status in ('partial', 'ambiguous', 'unparsed'):
        print(c(C.YELLOW, f'  ⚠ {status.upper()}'))
        print(c(C.YELLOW, f'    {result.get("reason", result.get("hint", ""))}'))
    else:
        print(c(C.DIM, f'  [intent: {intent}]'))

    print(fmt_json(result))
    print()


def main():
    a = PositioningAgent()
    force_det = False  # user toggle

    # Header
    print(c(C.BOLD, '═' * 64))
    print(c(C.BOLD, ' Acephale 13F Positioning Agent'))
    print(c(C.DIM,  ' 8 real managers · live SEC EDGAR data · Text-to-SQL engine'))
    if a.llm_enabled:
        print(c(C.GREEN, f' ✓ LLM enabled ({a.llm_provider})'))
    else:
        print(c(C.YELLOW, ' ⚠ No LLM API key — using deterministic router only'))
        print(c(C.DIM, '   Set OPENAI_API_KEY or ANTHROPIC_API_KEY to enable Text-to-SQL'))
    print(c(C.BOLD, '═' * 64))
    print(c(C.DIM, " Commands: 'help' | 'mode' (toggle LLM/deterministic) | 'quit'"))
    print(c(C.DIM, " Prefix '/d ' to force deterministic for one query"))
    print()

    # One-shot mode: python3 cli.py "top holders of AAPL"
    if len(sys.argv) > 1:
        q = ' '.join(sys.argv[1:])
        result = a.query(q)
        if result.get('intent') == 'llm_text_to_sql':
            print_llm_response(result)
        else:
            print_deterministic_response(result)
        return

    while True:
        try:
            mode_label = 'llm' if (a.llm_enabled and not force_det) else 'det'
            q = input(c(C.BOLD, f'[{mode_label}] query> ')).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not q:
            continue
        if q.lower() in ('quit', 'exit', 'q'):
            break
        if q.lower() == 'help':
            print(c(C.BOLD, '\nExample queries:'))
            for e in EXAMPLES:
                print(c(C.DIM, '  • ') + e)
            print()
            continue
        if q.lower() == 'mode':
            if not a.llm_enabled:
                print(c(C.YELLOW, '  No LLM API key set — deterministic mode only.'))
                continue
            force_det = not force_det
            label = 'DETERMINISTIC (fallback)' if force_det else 'LLM Text-to-SQL'
            print(c(C.CYAN, f'  → Switched to {label} mode'))
            continue

        # /d prefix forces deterministic for one query
        one_shot_det = False
        if q.startswith('/d '):
            q = q[3:].strip()
            one_shot_det = True

        use_det = force_det or one_shot_det
        result = a.query(q, force_deterministic=use_det)

        # Log every query for the calibration loop
        query_id = a.log_query(q, result)

        if result.get('intent') == 'llm_text_to_sql':
            print_llm_response(result)
        else:
            print_deterministic_response(result)

        # --- Feedback prompt ---
        if query_id and result.get('status') in ('ok',):
            try:
                fb = input(c(C.DIM, '  [👍 u=upvote / 👎 d=downvote / ↵ skip] ')).strip().lower()
                if fb in ('u', 'up', '1', '+'):
                    a.log_feedback(query_id, 1)
                    print(c(C.GREEN, '  ✓ upvoted'))
                elif fb in ('d', 'down', '-1', '-'):
                    a.log_feedback(query_id, -1)
                    print(c(C.YELLOW, '  ✗ downvoted'))
            except (EOFError, KeyboardInterrupt):
                pass


if __name__ == '__main__':
    main()
