"""Roic AI earnings call transcripts -> bronze_transcript_turns.

This is the counterweight to the XBRL path. The measured numbers say what
happened; the call says how management chose to describe it. The briefing's
whole value is the gap between those two, so this source is load-bearing.

WHY ROIC
Verified 2026-08-30 against the live API with the project's own key. FMP's
transcript endpoints return HTTP 402 (paywalled) despite docs implying free
tier. Seeking Alpha prohibits automated access. Roic's free tier includes
transcripts, capped at 5 req/min and 2 years of history — and 2 years is
double the trailing-4-quarter window SCOPE.md already settled on.

ENDPOINT
    GET https://api.roic.ai/v3.0.0/earnings-calls/{identifier}
        ?fiscal_year={yyyy}&fiscal_quarter={n}
    Authorization: Bearer <key>

Identifier must be exchange-qualified. Bare "NVDA" is rejected with
invalid_parameter; "NASDAQ:NVDA" works.

RESPONSE
    {"symbol": "NASDAQ:NVDA", "fiscal_year": 2027, "fiscal_quarter": 2,
     "date": "2026-08-26",
     "transcript": [{"speaker": "Operator", "text": "..."}, ...]}

A real NVDA call is ~31 turns and ~46,000 characters.

WHAT IS NOT IN THE PAYLOAD
Turns carry only `speaker` and `text`. There is no role field and no section
marker, so "is this the CFO or an analyst" and "are we in prepared remarks or
Q&A" must both be derived. That derivation is a Silver concern; Bronze lands
the turns exactly as returned, with their order preserved.

Order is the one thing Bronze must not lose: a transcript is a sequence, and
turn_index is the only way to reconstruct it after a shuffle.
"""
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date

BASE = "https://api.roic.ai/v3.0.0"

# Exchange-qualified, per the identifier rule above.
ACCOUNTS = {
    "NVDA": "NASDAQ:NVDA",
    "GOOG": "NASDAQ:GOOG",
    "MU":   "NASDAQ:MU",
}

def roic_key() -> str:
    """Read the key from the secret scope at run time.

    Not passed as a task parameter: Databricks does not substitute
    {{secrets/...}} into spark_python_task parameters (it arrives as the
    literal string, which fails with 401), and argv is echoed into run logs
    even when substitution works.
    """
    from databricks.sdk.runtime import dbutils

    return dbutils.secrets.get(scope="account_signals", key="roic_api_key")


def get(path: str, key: str, tries: int = 4, **params):
    """GET with backoff. On the free tier 429 is normal traffic, not failure."""
    q = "&".join(f"{k}={v}" for k, v in params.items())
    req = urllib.request.Request(
        f"{BASE}{path}?{q}", headers={"Authorization": f"Bearer {key}"}
    )
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < tries - 1:
                time.sleep(65)   # limit is per-minute, so wait one out
                continue
            raise


def flatten(symbol: str, payload: dict):
    """Transcript turns -> flat rows, order preserved in turn_index."""
    d = payload.get("data", payload)
    for i, turn in enumerate(d.get("transcript") or []):
        yield {
            "symbol": symbol,
            "identifier": d.get("symbol"),
            "call_id": d.get("id"),
            "fiscal_year": d.get("fiscal_year"),
            "fiscal_quarter": d.get("fiscal_quarter"),
            "call_date": d.get("date"),
            "turn_index": i,
            "speaker": turn.get("speaker"),
            "text": turn.get("text"),
        }


SCHEMA = """
    symbol string, identifier string, call_id string,
    fiscal_year int, fiscal_quarter int, call_date string,
    turn_index int, speaker string, text string
"""


def start_period(today: date) -> tuple:
    """The newest fiscal coordinates any account could plausibly have.

    The walk in `candidates` only goes backwards, so the start has to sit at or
    past every account's newest call. It used to be a fixed job parameter
    (FY2027 Q2), and once NVIDIA reported Q3 the ingest kept re-landing the Q2
    call forever — the briefing narrated a stale earnings call while every job
    ran green. Deriving it from the run date keeps it moving.

    (calendar year + 1, current calendar quarter) is ahead of all three
    calendars: NVIDIA's fiscal year runs ~11 months ahead of the calendar,
    Micron's ~4, Alphabet's not at all. Coordinates that do not exist yet just
    404 and the walk steps back past them.
    """
    return today.year + 1, (today.month - 1) // 3 + 1


def candidates(fy: int, fq: int, n: int = 8) -> list:
    """`n` fiscal quarters walking backwards from (fy, fq), inclusive.

    Eight covers the furthest-behind calendar (Alphabet, six steps back from
    `start_period`) with room to spare for a call Roic has not posted yet.
    """
    out = []
    for _ in range(n):
        out.append((fy, fq))
        fq -= 1
        if fq < 1:
            fq, fy = 4, fy - 1
    return out


def main() -> None:
    from _common import bronze_write, spark

    catalog, schema = sys.argv[1], sys.argv[2]
    # Optional override for backfilling a specific quarter; blank means "now".
    override = [a for a in sys.argv[3:5] if a.strip()]
    if len(override) == 2:
        fy, fq = int(override[0]), int(override[1])
    else:
        fy, fq = start_period(date.today())
    print(f"walking back from FY{fy}Q{fq}")
    key = roic_key()

    # Fiscal calendars differ. NVIDIA's FY2027 Q2 is Alphabet's calendar Q2 2026
    # and means nothing at all for Micron, whose year ends in August. Asking every
    # company for the same fiscal coordinates 404s for most of them, so try a few
    # recent periods per account and take the first that exists.

    rows = []
    for symbol, identifier in ACCOUNTS.items():
        got = False
        for cy, cq in candidates(fy, fq):
            try:
                payload = get(f"/earnings-calls/{identifier}", key,
                              fiscal_year=cy, fiscal_quarter=cq)
            except Exception as e:
                # 404 just means that company has no call for those coordinates.
                if getattr(e, "code", None) not in (400, 404):
                    print(f"{symbol} FY{cy}Q{cq}: {type(e).__name__} "
                          f"{getattr(e, 'code', '')} - trying an earlier period")
                continue
            turns = list(flatten(symbol, payload))
            if not turns:
                continue
            rows.extend(turns)
            print(f"{symbol} FY{cy}Q{cq}: {len(turns)} turns, "
                  f"{sum(len(t['text'] or '') for t in turns):,} chars")
            got = True
            break
        if not got:
            # One account without a transcript is not a reason to lose the others.
            print(f"{symbol}: no transcript found in the last eight periods")

    df = spark().createDataFrame(rows, schema=SCHEMA)
    bronze_write(df, catalog, schema, "transcript_turns")
    print(f"wrote {len(rows)} turns to {catalog}.{schema}.bronze_transcript_turns")


if __name__ == "__main__":
    main()
