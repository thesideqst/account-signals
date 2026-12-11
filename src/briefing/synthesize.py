"""Silver -> gold_briefing. Picks a mode, then writes the script.

The whole project points here. Two inputs arrive in deliberately different
shapes and the contrast between them is the product:

  measured   silver_financial_deltas, already computed. The model is told
             these numbers and narrates them. It does not calculate.
  framed     silver_doc_chunks, what management said on the call, attributed
             to a named speaker and tagged prepared_remarks or qa.

The mode comes from silver_daily_signals, not from the model. Code decides
which mode; the prompt in prompts.py carries the narrative architecture for
that mode. A wrong mode is then a SQL bug and a bad script is a prompt bug,
which keeps the two diagnosable separately.

Retrieval is a plain SQL read for now. With one account and 40 chunks the
whole call fits in the prompt, so Vector Search would add a moving part
without changing the output. It earns its place when the account list and
source count grow.
"""
import json
import re
import sys



# Standing subjects for a deep dive when no rep has asked for anything.
#
# Mode C fires on a quiet day and, with an empty queue, previously produced an
# episode with no subject at all - which is the one situation where the model
# would have had to choose from its own knowledge, the exact hole the grounding
# rule exists to close.
#
# Each subject carries its own MATCH TERMS rather than relying on splitting the
# phrase into words. "big bets" has no word longer than four characters, so the
# generic splitter would produce an empty filter and pull back whatever was
# most recent - which is how a McKinsey piece on Moderna once became an NVIDIA
# source. Terms are lowercase and matched against chunk text.
FALLBACK_SUBJECTS = [
    ("how the business actually makes money",
     ["business model", "revenue model", "monetiz", "monetis", "pricing",
      "segment", "gross margin", "take rate"]),
    ("the company's history and how it got here",
     ["founded", "history", "origins", "decade", "milestone", "early days"]),
    ("who the executives are and what each one owns",
     ["chief executive", "chief financial", "ceo", "cfo", "board",
      "leadership", "executive team"]),
    ("how the executives are paid, and what that rewards",
     ["compensation", "incentive", "equity award", "bonus", "stock award",
      "pay package"]),
    ("the supply chain this company depends on",
     ["supply", "supplier", "foundry", "fab", "capacity", "logistics",
      "inventory", "lead time"]),
    ("the big bets, and what has to be true for them to pay off",
     ["investment", "roadmap", "next generation", "initiative", "strategic",
      "long term", "bet on"]),
    ("who they actually compete with",
     ["competitor", "rival", "market share", "competition", "versus",
      "alternative"]),
    ("strengths, weaknesses, opportunities and threats",
     ["strength", "weakness", "opportunity", "threat", "risk", "advantage",
      "headwind", "tailwind"]),
    ("the technology partnerships that matter right now",
     ["partner", "partnership", "collaboration", "alliance", "joint",
      "ecosystem"]),
]

# Below this, a subject is not worth an episode - there is nothing to teach
# from, and the model would be pushed toward filling the gap from memory.
MIN_SUBJECT_CHUNKS = 4


def _record_topic_usage(spark, catalog, schema, request_id, account, topic,
                        briefing_id):
    """Append one topic-usage row without interpolating text into SQL.

    The text is a rep's own words or a subject phrase, either of which can
    contain a quote. Escaping it into a SQL literal lost the apostrophe in
    "the company's history" - stored as "the companys history" - and since the
    rotation matches the stored topic against the list, that subject would
    never match and would be chosen again on every quiet day.
    """
    from datetime import datetime, timezone

    spark.sql(f"""
        CREATE TABLE IF NOT EXISTS {catalog}.{schema}.gold_topic_usage (
            request_id BIGINT, account_id STRING, topic STRING,
            briefing_id STRING, used_at TIMESTAMP
        )
    """)
    spark.createDataFrame(
        [(request_id, account, topic, briefing_id,
          datetime.now(timezone.utc))],
        "request_id bigint, account_id string, topic string, "
        "briefing_id string, used_at timestamp",
    ).write.mode("append").saveAsTable(
        f"{catalog}.{schema}.gold_topic_usage")


def pick_fallback_subject(spark, catalog, schema, account):
    """Choose a standing subject deterministically, preferring one with material.

    Deterministic on purpose. Letting the model choose would put the subject
    AND the script in the same hands, which is the same objection that keeps
    mode selection in SQL: a wrong subject should be a query to inspect, not a
    generation to re-run.

    Order is: subjects not yet covered for this account, in list order, and
    among those the first that actually has enough retrieved material to teach
    from. A subject with nothing behind it is skipped rather than attempted.
    """
    used = set()
    try:
        rows = spark.sql(f"""
            SELECT DISTINCT topic FROM {catalog}.{schema}.gold_topic_usage
            WHERE account_id = '{account}' AND request_id IS NULL
        """).collect()
        used = {r["topic"] for r in rows}
    except Exception:
        pass  # table appears on first use; absence just means nothing is used

    unused = [(t, terms) for t, terms in FALLBACK_SUBJECTS if t not in used]
    if not unused:
        # Every subject has been covered - start the rotation again rather
        # than producing no episode.
        print("all standing subjects covered for this account; rotating again")
        unused = FALLBACK_SUBJECTS

    thin = None
    for subject, terms in unused:
        likes = " OR ".join(
            f"lower(chunk_text) LIKE '%{t}%'" for t in terms)
        n = spark.sql(f"""
            SELECT count(*) AS n FROM {catalog}.{schema}.silver_doc_chunks
            WHERE account_id = '{account}' AND ({likes})
        """).collect()[0]["n"]
        if n >= MIN_SUBJECT_CHUNKS:
            print(f"standing subject: {subject} ({n} matching chunks)")
            return subject, terms
        if thin is None:
            thin = (subject, terms, n)

    # Nothing cleared the bar. Take the first unused anyway and say so - the
    # prompt already instructs the model to admit thin coverage rather than
    # invent, and an honest thin episode beats no episode.
    subject, terms, n = thin
    print(f"standing subject: {subject} - only {n} matching chunk(s), "
          f"below the {MIN_SUBJECT_CHUNKS} wanted; the script is told to say "
          f"so rather than fill the gap")
    return subject, terms
# FRED returns bare numbers; the SERIES is what makes them mean something.
# Without a unit the prompt carried "Private nonresidential fixed investment:
# 4623.36" and the script said "climbing to 4 623" - a listener hears "four,
# six twenty three", and the grounding guard flagged 623.36 because the space
# split the number in two. A figure with no unit is not a fact, it is a digit
# string, and the model will invent a unit or mangle the number rather than
# leave a gap.
#
# `change` differs from `unit` on purpose: a rate that moves from 4.5 to 4.7
# has risen by 0.2 PERCENTAGE POINTS, not 0.2 percent. That distinction is
# exactly the kind a briefing gets wrong and sounds confident about.
MACRO_UNITS = {
    "DGS10":    {"unit": "percent", "change": "percentage points"},
    "FEDFUNDS": {"unit": "percent", "change": "percentage points"},
    "T10Y2Y":   {"unit": "percentage points", "change": "percentage points"},
    "CPIAUCSL": {"unit": "index points, where 1982 to 1984 equals 100",
                 "change": "index points"},
    # Reported in billions at a seasonally adjusted annual rate. Said aloud,
    # "4,623 billion" is worse than "$4.6 trillion", so large values scale.
    "PNFI":     {"dollars_billions": True},
}


# Spoken label for each gold_cross_account_themes metric key. Keys match
# DIRECTED_METRICS in src/pipelines/cross_account_themes.py exactly; a label
# missing here just falls back to the raw key rather than failing the run.
CROSS_THEME_LABELS = {
    "gross_margin_qoq": "gross margin move versus last quarter",
    "gross_margin_yoy": "gross margin move versus a year ago",
    "operating_margin_qoq": "operating margin move versus last quarter",
    "cost_vs_revenue_gap": "costs-versus-revenue growth gap",
    "revenue_growth": "revenue growth trend",
    "net_vs_operating_gap": "net-income-versus-operating-income growth gap",
}


def macro_value(series_id: str, value) -> str:
    """A FRED observation with its unit attached."""
    if value is None:
        return "unavailable"
    spec = MACRO_UNITS.get(series_id)
    if not spec:
        return f"{value:.2f}"
    if spec.get("dollars_billions"):
        return (f"${value / 1000:.2f} trillion at an annual rate"
                if abs(value) >= 1000 else f"${value:.1f} billion at an annual rate")
    return f"{value:.2f} {spec['unit']}"


def macro_change(series_id: str, value) -> str:
    """How far a series moved, in the unit a MOVE is measured in."""
    if value is None:
        return "unavailable"
    spec = MACRO_UNITS.get(series_id)
    if not spec:
        return f"{value:.2f}"
    if spec.get("dollars_billions"):
        return f"${abs(value):.1f} billion"
    return f"{abs(value):.2f} {spec['change']}"


def figures(text: str) -> set:
    """Every numeric value mentioned in a piece of text, as floats.

    Used by the grounding guard to compare what the script says against what
    the model was handed. Commas are stripped so "96,221" and "96221" compare
    equal; anything that will not parse is skipped rather than raising, because
    a guard that crashes the run is worse than one that misses a token.
    """
    vals = set()
    for tok in re.findall(r"\d[\d,]*(?:\.\d+)?", text or ""):
        try:
            vals.add(float(tok.replace(",", "")))
        except ValueError:
            pass
    return vals


def unsupported_figures(script: str, source: str) -> list:
    """Figures in the script that appear nowhere in the source, within rounding.

    The grounding guard's rule. Rounding to one decimal is tolerated - 1%, or
    0.05 for small values - because the prompt asks for it.
    """
    given = figures(source)
    return sorted(v for v in figures(script)
                  if not any(abs(v - t) <= max(0.05, abs(v) * 0.01)
                             for t in given))


def accept_expansion(draft: str, expanded: str, source: str) -> bool:
    """Whether a length expansion may replace the draft it was asked to extend.

    Only if it is longer AND introduces no ungrounded figure the draft did not
    already have. More room is more room to derive: the first expansion ever
    run turned "gross margin expanded by 219 basis points" into "each sales
    dollar left $2.19 more" - model arithmetic, and wrong by a factor of 100.
    A shorter episode is a quality problem; an invented figure is the one
    failure this project exists to prevent, so length never buys one.
    """
    if len(expanded.split()) <= len(draft.split()):
        return False
    had = set(unsupported_figures(draft, source))
    return all(v in had for v in unsupported_figures(expanded, source))


def extract_text(content) -> str:
    """Pull the spoken text out of a chat response.

    gpt-oss returns content as a list of parts (reasoning, then text) rather
    than a plain string, so a naive read gets a list. Reasoning parts are
    skipped; only text is kept.
    """
    if isinstance(content, str):
        return content
    parts = []
    for part in content or []:
        t = getattr(part, "text", None)
        if t is None and isinstance(part, dict):
            t = part.get("text") or part.get("content")
        if t:
            parts.append(t)
    return "\n".join(parts)


def parse_turns(text: str):
    """Parse the model's two-host dialogue response into a list of turns.

    Mirrors the EPISODE_META_PROMPT/QUESTIONS_PROMPT pattern in `main()`: an
    optional fenced block is stripped, then the JSON is sliced between the
    first `[` and the last `]` rather than trusted to be bare. A turn only
    survives if its speaker is 'host_a' or 'host_b' and its text is
    non-empty - a hallucinated third speaker, a missing field, or a non-dict
    item is dropped rather than trusted.

    Returns (turns, error). `error` is None whenever parsing itself
    succeeded, even if every turn inside failed validation and `turns` comes
    back empty - that is "nothing usable", not "could not parse", and
    `main()` treats the two differently for what it prints. On a JSON
    failure `error` is a short string describing what broke, the same detail
    the two other prompts' `except Exception as e` clauses already surface.
    """
    if not text:
        return [], None
    t = text.strip()
    if "```" in t:
        t = t.split("```")[1].removeprefix("json").strip()
    try:
        parsed = json.loads(t[t.index("["):t.rindex("]") + 1])
    except Exception as e:
        return [], f"{type(e).__name__}: {e}"
    turns = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        speaker = str(item.get("speaker", "")).strip().lower()
        turn_text = str(item.get("text", "")).strip()
        if speaker in ("host_a", "host_b") and turn_text:
            turns.append({"speaker": speaker, "text": turn_text})
    return turns, None


def concat_turns(turns) -> str:
    """The flat, narration-ready string every existing consumer expects.

    Turns are joined with a blank line so the density guard's per-paragraph
    scan (which splits the script on a bare newline) still sees roughly one
    host's turn per paragraph - the same granularity a monologue's own
    paragraph breaks gave it - and so TTS's paragraph-boundary split
    (`split_for_speech` in tts.py, untouched by this change) still lands
    between turns rather than mid-sentence.
    """
    return "\n\n".join(t["text"] for t in turns if t.get("text"))


def first_point(text: str, limit: int = 240) -> str:
    """Reduce a recorded gap to the one point the cold open can carry.

    The two sources write `missed` in different shapes. Comprehension grading
    got more verbose as the prompt grew: early answers stored a single short
    sentence (about 110 characters), later ones store the gap, a blank line,
    and then a paragraph explaining it - up to 760 characters. Handed the whole
    thing, the cold open recites an essay before it reaches the news, which is
    the same failure that made the recap path pass ONE ranked gap rather than
    the whole JSON list.

    So: take the text before the first blank line, flatten any remaining line
    breaks, and cut at a sentence boundary if it is still long. Verified
    against every recorded gap - both shapes survive it intact.
    """
    if not text:
        return ""
    head = text.strip().split("\n\n", 1)[0]
    head = " ".join(head.split())
    if len(head) <= limit:
        return head
    # Prefer the last sentence end inside the limit over a mid-word chop.
    cut = max(head.rfind(". ", 0, limit), head.rfind("; ", 0, limit))
    return head[:cut + 1].strip() if cut > 60 else head[:limit].rstrip() + "..."


def main() -> None:
    import prompts
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.service.serving import ChatMessage, ChatMessageRole
    from pyspark.sql import SparkSession

    catalog, schema, endpoint = sys.argv[1], sys.argv[2], sys.argv[3]
    # Optional overrides so a queued topic can be turned into an episode on
    # demand instead of waiting for a day with no earnings and no news.
    force_mode = sys.argv[4] if len(sys.argv) > 4 else ""
    force_topic = sys.argv[5] if len(sys.argv) > 5 else ""
    spark = SparkSession.builder.getOrCreate()
    w = WorkspaceClient()

    # Which account this run is for. The job fans out over the list.
    account = sys.argv[6] if len(sys.argv) > 6 else "NVDA"

    # Latest quarter with an earnings call attached.
    period = spark.sql(f"""
        SELECT max(period_end) AS p
        FROM {catalog}.{schema}.silver_financial_deltas WHERE symbol = '{account}'
    """).collect()[0]["p"]
    if period is None:
        # No Silver for this account yet, usually because the pipeline has not
        # rebuilt since its Bronze landed. Say so plainly rather than letting a
        # NULL period reach SQL as the string 'None' and surface as a
        # DateTimeException that says nothing about the real cause.
        raise SystemExit(
            f"no financial deltas for {account}. Run the signals pipeline "
            f"after ingesting, then retry.")

    deltas = spark.sql(f"""
        SELECT metric, value, qoq_pct, yoy_pct, is_derived, prev_q_end, prev_y_end
        FROM {catalog}.{schema}.silver_financial_deltas
        WHERE symbol = '{account}' AND period_end = '{period}'
        ORDER BY metric
    """).collect()

    # Hand over three metrics, not five. Told to "select two or three", the model
    # narrated all five and produced a paragraph carrying twelve figures - it was
    # reading the input back. Selecting here is the same fix as the callback:
    # give it the choice already made.
    #
    # Revenue always goes in; it is the spine. The other two are whichever
    # diverge most from revenue's own growth rate, because divergence is where
    # the story is - a cost line growing faster than sales, or profit growing
    # slower than operating income.
    # Spark Row has no .get(), so convert before treating these as dicts.
    by_metric = {r["metric"]: r.asDict() for r in deltas}
    deltas = [r.asDict() for r in deltas]
    rev_yoy = by_metric.get("revenue", {}).get("yoy_pct")
    def divergence(r):
        if r["metric"] == "revenue" or r.get("yoy_pct") is None or rev_yoy is None:
            return -1.0
        return abs(r["yoy_pct"] - rev_yoy)
    ranked = sorted((r for r in deltas if r["metric"] != "revenue"),
                    key=divergence, reverse=True)[:2]
    deltas = ([by_metric["revenue"]] if "revenue" in by_metric else []) + ranked
    print("metrics selected: " + ", ".join(r["metric"] for r in deltas))

    # WHEN this quarter was actually reported. Every episode opened "X just
    # posted a quarter", which was true for NVIDIA at six days old and plainly
    # false for Alphabet at forty and Micron at sixty-eight. The filing date is
    # on the facts, so the claim can be checked rather than assumed.
    reported_on, reported_days_ago = "", None
    try:
        r = spark.sql(f"""
            SELECT max(filed) AS filed,
                   datediff(current_date(), max(filed)) AS days_ago
            FROM {catalog}.{schema}.silver_quarterly_metrics
            WHERE symbol = '{account}' AND period_end = '{period}'
        """).collect()
        if r and r[0]["filed"]:
            reported_on = str(r[0]["filed"])
            reported_days_ago = int(r[0]["days_ago"])
            print(f"quarter reported {reported_on} "
                  f"({reported_days_ago} day(s) ago)")
    except Exception as e:
        print(f"  filing date unavailable: {type(e).__name__}")

    # Mode is needed before retrieval, because what gets retrieved depends on it.
    #
    # Taken from the STRONGEST signal in a short recent window, not from the
    # latest signal_date. Those differ in exactly the case that matters most.
    # A company reports four times a year and files after the close, so the
    # earnings row lands on, say, 2026-08-26 - and news arrives every single
    # day, creating a newer row on the 27th. The briefing runs 05:45 the next
    # morning, so `max(signal_date)` found the news row and chose Mode B,
    # skipping the quarter. Measured: NVDA's 2026-08-26 row is correctly
    # classified A (1 filing, 1 call, 32 news) and no Mode A episode has ever
    # been produced.
    #
    # A beats B beats C, and the window is the horizon over which an earnings
    # day is still the most important thing that happened - two days, so a
    # Friday-evening filing is still the subject on Monday morning.
    MODE_WINDOW_DAYS = 2
    _sig = spark.sql(f"""
        SELECT mode, mode_reason, signal_date
        FROM {catalog}.{schema}.silver_daily_signals
        WHERE symbol = '{account}'
          AND signal_date >= date_sub(current_date(), {MODE_WINDOW_DAYS})
        -- A first, then the most recent day within the window. Ranked
        -- explicitly rather than relying on 'A' < 'B' < 'C' sorting, which
        -- is true today and silently wrong the moment a mode is renamed.
        ORDER BY CASE mode WHEN 'A' THEN 0 WHEN 'B' THEN 1 ELSE 2 END,
                 signal_date DESC
        LIMIT 1
    """).collect()
    mode = _sig[0]["mode"] if _sig else "C"
    if _sig:
        print(f"mode {mode} from signal_date {_sig[0]['signal_date']} "
              f"(strongest signal in the last {MODE_WINDOW_DAYS} day(s))")
    if force_mode:
        mode = force_mode
        print(f"mode forced to {mode} by request")

    # On a quiet day the rep's queue picks the subject. Without this Mode C has
    # nothing to deep-dive on and the model chooses from its own knowledge,
    # which is the one thing the grounding rule exists to prevent.
    requested_topic = force_topic
    topic_request_id = None
    subject_terms = None
    # Whether a human asked for this subject or the system chose it.
    # The prompt must not tell the listener a rep asked when none did.
    topic_source = "rep" if force_topic else "rep"
    if mode == "C" and not requested_topic:
        try:
            q = spark.sql(f"""
                SELECT request_id, topic
                FROM {catalog}.{schema}.topic_queue_current
                WHERE account_id = '{account}'
                ORDER BY requested_at ASC LIMIT 1
            """).collect()
            if q:
                requested_topic = q[0]["topic"]
                # Kept so the topic can be marked used once the episode
                # actually publishes. Without it the queue never advanced:
                # this query returned request_id 1 on every scheduled run,
                # forever, however many episodes had already covered it.
                topic_request_id = q[0]["request_id"]
                print(f"mode C subject from the queue: {requested_topic[:80]}")
            else:
                print("mode C with an empty queue - choosing a standing subject")
        except Exception as e:
            print(f"  topic queue unavailable: {type(e).__name__}")

    # Still nothing to talk about: no rep request, and none queued. Rather
    # than an episode with no subject - the one case where the model would
    # have to reach into its own knowledge - take a standing subject.
    if mode == "C" and not requested_topic:
        requested_topic, subject_terms = pick_fallback_subject(
            spark, catalog, schema, account)
        topic_source = "standing"

    # A deep dive is about how something works, not about the quarter. Handing
    # it five metrics and a page of margin arithmetic is why it kept turning
    # into an earnings recap: the model uses what it is given.
    if mode == "C":
        deltas = [r for r in deltas if r["metric"] == "revenue"]
        print("mode C: financials trimmed to revenue only, for scale")

    delta_lines = []
    for r in deltas:
        f = lambda x: "not available" if x is None else f"{x * 100:+.1f}%"
        note = (" (DERIVED: the company did not file this figure; it was computed "
                "as the annual total minus the three reported quarters)"
                if r["is_derived"] else " (as filed)")
        # Revenue carries both rates because it anchors the episode. The two
        # supporting metrics get year-over-year only: handing over six growth
        # figures invites six growth figures back.
        if r["metric"] == "revenue":
            delta_lines.append(
                f"- {r['metric']}: ${r['value'] / 1e9:,.1f} billion{note}. "
                f"Quarter over quarter {f(r['qoq_pct'])}. "
                f"Year over year {f(r['yoy_pct'])}."
            )
        else:
            delta_lines.append(
                f"- {r['metric']}: ${r['value'] / 1e9:,.1f} billion{note}, "
                f"year over year {f(r['yoy_pct'])}."
            )

    # The computed "so what": margins, basis-point moves, growth relationships.
    # Handed to the model already calculated so it explains rather than derives.
    ctx = spark.sql(f"""
        SELECT * FROM {catalog}.{schema}.silver_metric_context
        WHERE symbol = '{account}' AND period_end = '{period}'
    """).collect()
    # Signed numbers with a legend are dangerous: an earlier run was handed
    # "+20.6 percentage points (negative means growth is slowing)" and reported
    # that growth SLOWED by 20.6 points, when it had accelerated by that much.
    # It read the magnitude and guessed the direction. So the direction is
    # stated in words here and the model is never asked to apply a sign rule.
    context_lines = []
    if ctx and mode != "C":
        c = ctx[0].asDict()

        def line(key, template_pos, template_neg, fmt=".1f"):
            v = c.get(key)
            if v is None:
                return
            t = template_pos if v >= 0 else template_neg
            context_lines.append("- " + t.format(v=format(abs(v), fmt)))

        if c.get("gross_margin_pct") is not None:
            context_lines.append(
                f"- Gross margin is {c['gross_margin_pct']:.1f} percent of revenue.")
        line("gross_margin_bps_qoq",
             "Gross margin EXPANDED by {v} basis points versus last quarter.",
             "Gross margin COMPRESSED by {v} basis points versus last quarter.", ".0f")
        line("gross_margin_bps_yoy",
             "Gross margin EXPANDED by {v} basis points versus a year ago.",
             "Gross margin COMPRESSED by {v} basis points versus a year ago.", ".0f")
        if c.get("operating_margin_pct") is not None:
            context_lines.append(
                f"- Operating margin is {c['operating_margin_pct']:.1f} percent of revenue.")
        line("operating_margin_bps_qoq",
             "Operating margin EXPANDED by {v} basis points versus last quarter.",
             "Operating margin COMPRESSED by {v} basis points versus last quarter.", ".0f")
        if c.get("net_margin_pct") is not None:
            context_lines.append(
                f"- Net margin is {c['net_margin_pct']:.1f} percent of revenue.")
        line("cost_vs_revenue_growth_gap_pp",
             "Costs grew FASTER than revenue by {v} percentage points year-over-year, "
             "which squeezes margin.",
             "Costs grew SLOWER than revenue by {v} percentage points year-over-year, "
             "which widens margin.")
        line("revenue_growth_accel_pp",
             "Revenue growth is ACCELERATING: the year-over-year growth rate is {v} "
             "percentage points HIGHER than it was last quarter.",
             "Revenue growth is SLOWING: the year-over-year growth rate is {v} "
             "percentage points LOWER than it was last quarter.")
        line("net_vs_operating_growth_gap_pp",
             "Net income grew FASTER than operating income by {v} percentage points "
             "year-over-year, which points to something below the operating line helping.",
             "Net income grew SLOWER than operating income by {v} percentage points "
             "year-over-year, which points to something below the operating line - tax, "
             "interest or a one-off - taking a bite.")

    # Cross-account theme: is the SAME direction, on the SAME metric and
    # basis, also true right now at another live account? Computed once daily
    # across every account by gold_cross_account_themes (see
    # src/pipelines/cross_account_themes.py for why this is metric
    # correlation only, not retrieved-source overlap, and the tautology risk
    # that ruled the second signal out for this first pass).
    #
    # Same guard as context_lines: skip on Mode C, which trims financials to
    # revenue only and is not about the quarter at all. Queried on the exact
    # (account, period) pair this episode already uses for context_lines, so
    # a flagged theme can never be about a different quarter than the one
    # this script is narrating.
    #
    # try/except, absence normal, never fails the run - table may not exist
    # yet on a fresh deploy, or (the common case) no theme matched today.
    cross_theme_line = ""
    if mode != "C":
        try:
            rows = spark.sql(f"""
                SELECT metric, direction, magnitude, other_accounts
                FROM {catalog}.{schema}.gold_cross_account_themes
                WHERE account_id = '{account}' AND period_end = '{period}'
                ORDER BY size(other_accounts) DESC
                LIMIT 1
            """).collect()
            if rows:
                r = rows[0].asDict()
                label = CROSS_THEME_LABELS.get(r["metric"], r["metric"])
                other_names = ", ".join(
                    prompts.COMPANY_NAMES.get(o["account_id"], o["account_id"])
                    for o in r["other_accounts"]
                )
                cross_theme_line = (
                    f"- This account's {label} is {r['direction']} in its most "
                    f"recent quarter. The same direction, on the same metric and "
                    f"basis, is also currently true at {other_names}. This is "
                    f"about THIS account's own number only - you were not given "
                    f"the other account's figures, so do not state or estimate "
                    f"them.")
                print(f"cross-account theme: {r['metric']} {r['direction']} "
                      f"shared with {other_names}")
        except Exception as e:
            print(f"  cross-account theme unavailable: {type(e).__name__}")

    # Management only. Analyst questions set up the answers but are not framing.
    # Newest call only: Silver keeps every call ever ingested, and without this
    # filter a second call's chunks interleave with the first by turn_index.
    chunks = spark.sql(f"""
        SELECT speaker, role, section, chunk_text
        FROM {catalog}.{schema}.silver_doc_chunks
        WHERE account_id = '{account}' AND source_type = 'transcript'
          AND role = 'management'
          AND published_at = (
              SELECT max(published_at) FROM {catalog}.{schema}.silver_doc_chunks
              WHERE account_id = '{account}' AND source_type = 'transcript')
        ORDER BY turn_index, part_index
    """).collect()

    # The bracketed labels are metadata for you, not text to speak. An earlier
    # run read "[Toshiya Hari, prepared_remarks]" aloud verbatim.
    # On a news day the earnings call is not the subject. Passing all 32 chunks
    # of it buried 18 headlines by sheer volume and produced an earnings recap
    # labelled "Today's news", so Mode B gets a short excerpt for context only.
    if mode == "B":
        chunks = [c for c in chunks if c["section"] == "prepared_remarks"][:4]
        print(f"mode B: transcript trimmed to {len(chunks)} chunks for context")

    framing = "\n\n".join(
        f"SPEAKER: {c['speaker']} | SECTION: {c['section']}\nSAID: {c['chunk_text']}"
        for c in chunks
    )

    # Only raise derivation when something actually is derived. Mentioning it
    # unconditionally made the model announce that every figure was derived
    # when all five were filed as reported.
    any_derived = any(r["is_derived"] for r in deltas)
    derived_note = (
        "One or more figures above is marked DERIVED. For those, say in passing "
        "that the company did not file the number and it was computed. Do not "
        "say this about any figure marked 'as filed'.\n"
        if any_derived
        else "Every figure above is as filed by the company. Do not describe any "
             "of them as derived, computed, estimated, or inferred.\n"
    )

    # Why this mode, from the SAME row that chose it. This used to re-read the
    # newest signal row on its own, so a Mode C episode chosen because nothing
    # landed inside the window still reported that stale row's "6 news
    # item(s)" - the provenance contradicted the mode it was explaining.
    if _sig:
        mode_reason = (f"{_sig[0]['mode_reason'] or 'signals present'} "
                       f"on {_sig[0]['signal_date']}")
    else:
        mode_reason = (f"no signals in the last {MODE_WINDOW_DAYS} day(s); "
                       f"{topic_source} subject: {requested_topic[:100]}")
    if force_mode and not force_topic:
        mode_reason = f"mode forced to {mode}; {mode_reason}"
    if force_topic:
        mode_reason = f"requested: {force_topic[:120]}"
    print(f"mode {mode} - {mode_reason}")

    # The most recent thing this rep got wrong becomes the cold-open callback.
    #
    # TWO sources feed it, because the rep can be measured two ways and only
    # one of them is currently reachable in the app. Comprehension questions
    # (bronze_recap_answers) are what people actually answer; a free-form
    # spoken recap (gold_recall_grades) measures UNAIDED recall, which is the
    # harder and more realistic test, but has no UI yet. Reading only the recap
    # table meant every gap a real person produced was ignored - the loop
    # closed on the path nobody used.
    #
    # The rule is plain recency: whichever gap is newer wins. No source
    # precedence to reason about, and it keeps working unchanged if the recap
    # ever gets a UI. Neither table exists until its loop runs, so absence of
    # either is normal and must not fail the briefing.
    candidates = []

    try:
        # Comprehension questions. `missed` is only written when something was
        # actually missed, so a non-empty value IS the gap - no parsing needed.
        # Ties on the timestamp are broken by answer_id so a re-run of the same
        # briefing picks the same gap rather than an arbitrary one.
        a = spark.sql(f"""
            SELECT missed, answered_at
            FROM {catalog}.{schema}.bronze_recap_answers
            WHERE account_id = '{account}'
              AND missed IS NOT NULL AND trim(missed) <> ''
            ORDER BY answered_at DESC, answer_id DESC
            LIMIT 1
        """).collect()
        if a:
            point = first_point(a[0]["missed"])
            if point:
                candidates.append((a[0]["answered_at"], point))
    except Exception:
        pass

    try:
        g = spark.sql(f"""
            SELECT gaps, graded_at FROM {catalog}.{schema}.gold_recall_grades
            WHERE account_id = '{account}'
            ORDER BY graded_at DESC, recap_id DESC LIMIT 1
        """).collect()
        if g:
            # Pass the single most important gap, phrased as a sentence. Handing
            # over the whole JSON list produced a cold open that recited eight
            # items and scolded three times.
            parsed = json.loads(g[0]["gaps"] or "[]")
            rank = {"high": 0, "medium": 1, "low": 2}
            parsed.sort(key=lambda x: rank.get(str(x.get("importance")).lower(), 3))
            if parsed:
                point = first_point(parsed[0].get("point", ""))
                if point:
                    candidates.append((g[0]["graded_at"], point))
    except Exception:
        pass

    # max() on the timestamp, and only non-empty text ever made it into the list.
    callback = ""
    if candidates:
        gap_at, gap = max(candidates)
        # A gap is replayed ONCE: in the first episode after it was recorded.
        # Without this the newest gap is reused until the rep answers again,
        # and since no one answered after 2026-09-02 every NVDA episode for
        # seven weeks opened on the same Treasury-yields line. An episode
        # generated after the gap means it has already been said.
        last_episode_at = None
        try:
            last_episode_at = spark.sql(f"""
                SELECT max(generated_at) AS t
                FROM {catalog}.{schema}.gold_briefing
                WHERE account_id = '{account}'
            """).collect()[0]["t"]
        except Exception:
            pass  # no gold_briefing yet: nothing has replayed it
        if last_episode_at is not None and last_episode_at > gap_at:
            print(f"callback skipped: gap from {gap_at} already replayed by "
                  f"the episode generated {last_episode_at}")
        else:
            callback = gap
    if callback:
        print(f"callback: {callback[:90]}")

    # Phase 3 material. Macro first: rates and capex, with direction in words
    # for the same reason the metric context states its own direction.
    # Two series, not five. Phase 3 is meant to connect one macro condition to
    # this account, and five series invites a paragraph of unexplained readings.
    # Rank by how much each actually moved, relative to its own level.
    macro_rows = [m.asDict() for m in spark.sql(f"""
        SELECT series_id, series_name, latest_value, latest_date, change_90d, direction_90d
        FROM {catalog}.{schema}.silver_macro_context
    """).collect()]
    def moved(m):
        if not m.get("change_90d") or not m.get("latest_value"):
            return 0.0
        return abs(m["change_90d"] / m["latest_value"])
    macro_rows = sorted(macro_rows, key=moved, reverse=True)[:2]

    macro_lines = []
    for m in macro_rows:
        d = m["direction_90d"]
        sid = m["series_id"]
        move = ("has not moved" if d == "FLAT" else
                f"is {d.lower()} - {macro_change(sid, m['change_90d'])} "
                f"{'higher' if d == 'RISING' else 'lower'} than three months ago")
        macro_lines.append(
            f"- {m['series_name']}: {macro_value(sid, m['latest_value'])} "
            f"as of {m['latest_date']}, and {move}."
        )

    # Then industry context. These are not account-specific, so they are capped
    # at recent items rather than everything the feeds have ever published.
    # A retrieved item is either an ARTICLE or a HEADLINE. 410 of 430 news
    # chunks are 300 characters or fewer - a headline plus a truncated teaser -
    # because the RSS feeds carry summaries, not article bodies. A stub cannot
    # support a claim beyond the words it contains, and every fabricated figure
    # found in the audit sat on one: a 325-character Yahoo teaser became "a
    # $1,000 stake at the 1999 IPO would be worth over $200,000", with both
    # numbers invented and both credited to the article.
    #
    # So the model is told which is which. Labelled with a KIND: field rather
    # than a bracket, because the model reads brackets aloud - the same reason
    # transcript chunks use SPEAKER:/SECTION:/SAID: instead of [Speaker, section].
    STUB_CHARS = 300

    def source_line(row, limit):
        text = (row["chunk_text"] or "").strip()
        kind = "HEADLINE ONLY" if len(text) <= STUB_CHARS else "ARTICLE"
        return (f"- KIND: {kind} | PUBLICATION: {row['publisher'] or 'unattributed'}"
                f" | HEADLINE: {row['headline']} | DATE: {row['published_at']}"
                f" | TEXT: {text[:limit]}")

    # For a requested deep dive, pull what is ABOUT the subject rather than
    # whatever happens to be recent. Keyword matching is crude - this is the
    # job Vector Search exists for, and the endpoint is already provisioned -
    # but "most recent 10" gave a CoWoS episode whatever McKinsey published
    # last week, which is worse than crude.
    topic_filter = ""
    if subject_terms:
        # A standing subject carries its own terms. Splitting the phrase would
        # be worse: "big bets" has no word over four characters, so the filter
        # would be empty and the query would pull whatever was most recent.
        likes = " OR ".join(
            f"lower(chunk_text) LIKE '%{t}%'" for t in subject_terms)
        topic_filter = f"AND ({likes})"
    elif requested_topic:
        words = [w.lower().strip(".,()") for w in requested_topic.split()
                 if len(w) > 4][:8]
        if words:
            likes = " OR ".join(
                f"lower(chunk_text) LIKE '%{w}%'" for w in words)
            topic_filter = f"AND ({likes})"

    # Only pull industry material when it is actually about something. Without a
    # subject to match against, "most recent industry items" put a McKinsey piece
    # on Moderna into an NVIDIA episode - and because it was passed to the prompt,
    # it then counted as a source the episode used.
    if requested_topic:
        trend_rows = spark.sql(f"""
            SELECT publisher, headline, url, chunk_text, published_at
            FROM {catalog}.{schema}.silver_doc_chunks
            WHERE source_type IN ('industry_trend', 'news')
              -- SCOPED TO THIS ACCOUNT. Industry chunks carry the sentinel
              -- account_id '_industry' because they describe a sector rather
              -- than a company; news carries a real ticker. Without this
              -- clause the 'news' half of the IN swept up every OTHER
              -- account's articles: one Micron episode recorded 28 sources of
              -- which 10 belonged to NVDA or GOOG - Venezuelan oil, a
              -- congressman selling Alphabet stock - and /api/sources showed
              -- them to the rep as the sources Micron's episode used.
              AND account_id IN ('_industry', '{account}')
              AND published_at >= date_sub(current_date(), 120)
              {topic_filter}
            ORDER BY published_at DESC LIMIT 14
        """).collect()
        if not trend_rows:
            print("mode C: nothing in the sources matches the requested subject")
    else:
        trend_rows = []
        print("no requested subject: industry trends left out rather than "
              "padding the episode with unrelated coverage")
    if requested_topic and not trend_rows:
        print("mode C: nothing in the sources matches the requested subject")
    # Publication and headline travel with every item so the script can say
    # where a claim came from instead of "a recent report".
    trend_lines = [source_line(t, 340) for t in trend_rows]

    # News is account-specific and is the SUBJECT of a Mode B episode, not
    # background. It was never passed before, so Mode B fired on news signals
    # and then produced an earnings recap labelled "Today's news".
    news_rows = spark.sql(f"""
        SELECT publisher, headline, url, chunk_text, published_at
        FROM {catalog}.{schema}.silver_doc_chunks
        WHERE source_type = 'news' AND account_id = '{account}'
          AND published_at >= date_sub(current_date(), 10)
        ORDER BY published_at DESC LIMIT 18
    """).collect()
    # SEC filings for this account: 8-K press releases and CFO commentary.
    # These are the substantive half of "news" - 202 of 209 filing chunks carry
    # more than 300 characters, against 30 of 610 news chunks - so they are
    # retrieved separately and placed FIRST, ahead of the headlines. A headline
    # says what is being talked about; a filing says what actually happened,
    # in the company's own words.
    #
    # Two limits keep one filing from becoming every episode's subject. The
    # window was 120 days and nothing capped chunks per document, so NVIDIA's
    # 2026-09-02 Hugging Face 8-K filled 6 of 8 slots - placed first, at 900
    # characters each - in every episode for seven weeks, half of them cover
    # page, safe-harbor and signature text. Now: 21 days, at most two chunks
    # per document, and boilerplate never takes a slot. Matched on phrases
    # every 8-K carries; a chunk that matches is dropped rather than ranked,
    # because the substantive chunks of the same filing are what is kept.
    FILING_WINDOW_DAYS = 21
    FILING_CHUNKS_PER_DOC = 2
    boilerplate = ("(?i)form 8-k current report|emerging growth company"
                   "|forward-looking statements|could cause actual results to differ"
                   "|pursuant to the requirements of the securities exchange act"
                   "|all rights reserved|for further information, contact")
    filing_rows = spark.sql(f"""
        SELECT publisher, headline, url, chunk_text, published_at, section
        FROM (
            SELECT *, row_number() OVER (
                       PARTITION BY url ORDER BY char_count DESC) AS doc_rank
            FROM {catalog}.{schema}.silver_doc_chunks
            WHERE source_type = 'filing' AND account_id = '{account}'
              AND published_at >= date_sub(current_date(), {FILING_WINDOW_DAYS})
              AND NOT chunk_text RLIKE '{boilerplate}'
        )
        WHERE doc_rank <= {FILING_CHUNKS_PER_DOC}
        ORDER BY published_at DESC, char_count DESC
        LIMIT 8
    """).collect()
    # A filing carries WHY it was filed, in words, from the 8-K item code.
    filing_lines = [
        f"- KIND: ARTICLE | PUBLICATION: SEC filing"
        f" | HEADLINE: {f['headline']} | DATE: {f['published_at']}"
        f" | FILED BECAUSE: {f['section'] or 'not stated'}"
        f" | TEXT: {(f['chunk_text'] or '')[:900]}"
        for f in filing_rows
    ]
    print(f"filings: {len(filing_lines)} passage(s) from SEC 8-K documents")

    news_lines = filing_lines + [source_line(n, 260) for n in news_rows]
    stubs = sum(1 for n in news_rows
                if len((n["chunk_text"] or "").strip()) <= STUB_CHARS)
    print(f"news: {len(news_lines)} items, {stubs} of them headline-only")

    macro_block = ""
    if macro_lines or trend_lines:
        macro_block = (
            "Interest rates, capital spending and inflation:\n"
            + "\n".join(macro_lines)
            + ("\n\nRecent industry coverage. These are about the industry, not "
               "this account specifically, so use them only where they genuinely "
               "bear on it:\n" + "\n".join(trend_lines) if trend_lines else "")
        )
    print(f"macro: {len(macro_lines)} series, {len(trend_lines)} trend items")

    prompt = prompts.build(
        mode=mode,
        requested_topic=requested_topic,
        reported_on=reported_on,
        reported_days_ago=reported_days_ago,
        topic_source=topic_source,
        news="\n".join(news_lines),
        account=account,
        deltas="\n".join(delta_lines),
        context="\n".join(context_lines),
        macro=macro_block,
        framing=framing,
        callback=callback,
        derived_note=derived_note,
        cross_theme=cross_theme_line,
    )
    print(f"prompt: {len(prompt):,} chars | {len(deltas)} metrics | {len(chunks)} chunks")

    resp = w.serving_endpoints.query(
        name=endpoint,
        # The SDK wants typed ChatMessage objects; plain dicts fail with
        # "'dict' object has no attribute 'as_dict'".
        messages=[ChatMessage(role=ChatMessageRole.USER, content=prompt)],
        # Raised from 4000 for the JSON turn structure, then from 5000: gpt-oss
        # spends reasoning tokens out of the same budget, so 5000 left about
        # as much room as a 1,800-word conversation needs and no slack.
        max_tokens=8000,
        temperature=0.4,
    )
    # gpt-oss models return content as a list of parts (reasoning plus text)
    # rather than a plain string, so pull the text out either way.
    raw = resp.choices[0].message.content
    raw_text = extract_text(raw)
    if not raw_text.strip():
        raise RuntimeError(f"empty script; raw content type {type(raw)}: {str(raw)[:300]}")
    # Logged so a short episode can be told apart from a truncated one: a
    # finish_reason of "length" means the budget ran out, "stop" means the
    # model chose to end there.
    usage = getattr(resp, "usage", None)
    print(f"generation: finish_reason={resp.choices[0].finish_reason} "
          f"completion_tokens={getattr(usage, 'completion_tokens', None)}")

    # The model now writes a two-host conversation instead of a monologue
    # (prompts.DIALOGUE_RULES), so the primary generation call returns a JSON
    # array of turns rather than prose. `turns` is what gets stored as
    # script_turns, for a future per-turn TTS pipeline; `script` stays the
    # flat concatenated string every guard below, and every downstream
    # consumer (TTS, grading, the meta/questions calls two below), already
    # expects, so nothing past this point has to know a conversation happened.
    turns, turns_err = parse_turns(raw_text)
    if turns_err:
        print(f"  WARNING could not parse turns ({turns_err})")
    if not turns:
        # Degrades the way EPISODE_META_PROMPT and QUESTIONS_PROMPT already
        # do: a malformed or empty response does not fail the run. Falling
        # back to the raw text as one HOST_A turn means script_text and every
        # guard below still get something to work with, and the episode
        # narrates as a monologue rather than not publishing at all.
        if turns_err is None:
            print("  WARNING could not parse turns (no valid host_a/host_b "
                  "turns in the response)")
        turns = [{"speaker": "host_a", "text": raw_text.strip()}]

    # LENGTH GUARD. Every episode from 2026-10-06 to 2026-10-26 came back at
    # 366-809 words against a 1,400-1,800 target, ending cleanly - the model
    # chose to stop, it was not cut off. Same reasoning as the format and
    # grounding guards: check rather than trust. Below the floor, ONE
    # follow-up asks for the whole conversation at length from the same
    # material; it replaces the draft only if it parses, is longer, and adds
    # no ungrounded figure (accept_expansion), so a bad expansion can never
    # make the episode worse than it was.
    spec = prompts.MODES[mode]
    got = len(concat_turns(turns).split())
    floor = int(spec["min_words"] * 0.75)
    if got < floor:
        print(f"LENGTH WARNING - {got} words, below the {floor}-word floor; "
              f"asking for one expansion")
        try:
            more = w.serving_endpoints.query(
                name=endpoint,
                messages=[
                    ChatMessage(role=ChatMessageRole.USER, content=prompt),
                    ChatMessage(role=ChatMessageRole.ASSISTANT, content=raw_text),
                    ChatMessage(role=ChatMessageRole.USER,
                                content=prompts.EXPAND_PROMPT.format(
                                    got=got, words=spec["words"],
                                    turns=spec["turns"])),
                ],
                max_tokens=8000,
                temperature=0.4,
            )
            more_turns, more_err = parse_turns(
                extract_text(more.choices[0].message.content))
            more_got = len(concat_turns(more_turns).split())
            print(f"  expansion: {more_got} words, finish_reason="
                  f"{more.choices[0].finish_reason}"
                  + (f", parse error {more_err}" if more_err else ""))
            if more_turns and accept_expansion(
                    concat_turns(turns), concat_turns(more_turns), prompt):
                turns = more_turns
            else:
                new = sorted(set(unsupported_figures(concat_turns(more_turns), prompt))
                             - set(unsupported_figures(concat_turns(turns), prompt)))
                print("  expansion not used; keeping the original draft"
                      + (f" - it added ungrounded figure(s): "
                         + ", ".join(f"{v:g}" for v in new[:8]) if new else ""))
        except Exception as e:
            print(f"  expansion failed ({type(e).__name__}); keeping the "
                  f"original draft")
    host_a_n = sum(1 for t in turns if t["speaker"] == "host_a")
    host_b_n = sum(1 for t in turns if t["speaker"] == "host_b")
    print(f"turns: {len(turns)} ({host_a_n} host_a, {host_b_n} host_b)")

    script = concat_turns(turns)
    # The prompt forbids anything silent when spoken. Check rather than trust:
    # the model dropped eight bullet points into the previous version.
    import re as _re
    offenders = {
        "markdown bullet": _re.compile(r"^\s*[-*\u2022]\s+", _re.M),
        "numbered list": _re.compile(r"^\s*\d+[.)]\s+", _re.M),
        "heading": _re.compile(r"^\s*#{1,6}\s+", _re.M),
        "bold or italic": _re.compile(r"\*\*|__"),
        "leaked speaker tag": _re.compile(r"\[[^\]]{0,40}(prepared_remarks|qa)\]"),
        "leaked metadata label": _re.compile(r"^\s*(SPEAKER|SECTION|SAID):", _re.M),
        # Any bracketed aside is a stage direction, and the voice engine reads
        # it out. Adding named phases to the prompt made the model start
        # labelling its own sections: "[Core analysis - first metric]".
        "bracketed stage direction": _re.compile(r"\[[^\]]{2,80}\]"),
    }
    found = {k: len(rx.findall(script)) for k, rx in offenders.items() if rx.search(script)}
    if found:
        print(f"FORMAT WARNING - script contains print-only formatting: {found}")

    # Reciting numbers is the failure this briefing keeps regressing into, so
    # count them rather than trusting the instruction. A sentence carrying four
    # or more figures is a table being read aloud.
    num = _re.compile(r"\$?\d[\d,.]*\s?(?:percent|billion|million|basis points)?")
    dense = [sent.strip() for sent in _re.split(r"(?<=[.!?])\s+", script)
             if len(num.findall(sent)) >= 4]
    if dense:
        print(f"DENSITY WARNING - {len(dense)} sentence(s) carry 4+ figures:")
        for sent in dense[:3]:
            print(f"    {sent[:110]}")

    # The dump shows up per paragraph, not per sentence: a run of short
    # sentences with two figures each slips a per-sentence check entirely.
    for i, para in enumerate([p for p in script.split("\n") if p.strip()], 1):
        n = len(num.findall(para))
        if n >= 8:
            print(f"DENSITY WARNING - paragraph {i} carries {n} figures: {para[:110]}")

    # GROUNDING GUARD. The rule "never state a fact you were not given" is the
    # one the whole project rests on, so it is checked rather than trusted -
    # same reasoning as the format guard above. Every figure spoken must appear
    # somewhere in the material the model was handed; anything else was
    # invented, however plausible it sounds. Real cases this catches: "$200,000"
    # and "1999" attributed to a 325-character teaser containing neither, and
    # "81 cents on the dollar" derived from a growth-rate gap when the actual
    # cost ratio was 25 cents.
    # Rounding is expected: the prompt asks for one decimal place, so 74.98 may
    # legitimately be spoken as 75. Outside 1% - or 0.05 for small values - the
    # number was not handed over.
    unsupported = unsupported_figures(script, prompt)
    if unsupported:
        print(f"GROUNDING WARNING - {len(unsupported)} figure(s) appear in no "
              f"supplied source: "
              + ", ".join(f"{v:g}" for v in unsupported[:12]))

    # Spelled-out figures escape the digit scan entirely - the original
    # "ninety-nine gigawatts" fabrication survived every numeric check because
    # it contains no digits. Reported for a human to read rather than judged,
    # since most are legitimate prose.
    spelled = [m.group(0) for m in _re.finditer(
        r"\b(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|one|two|"
        r"three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
        r"(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?"
        r"[ -](?:hundred|thousand|million|billion|trillion|percent|gigawatt)\w*",
        script, _re.I)]
    if spelled:
        print(f"SPELLED-OUT FIGURES for review ({len(spelled)}): "
              + ", ".join(sorted({x.lower() for x in spelled})[:10]))

    words = len(script.split())
    print(f"script: {words:,} words, ~{words / 150:.1f} minutes read aloud")

    # Append, never overwrite. Prompt iteration is the one workflow that most
    # needs old versions side by side, and an early build of this table used
    # overwrite - four earlier scripts survived only in Delta time travel.
    # Keeping every generation makes comparing prompt changes a plain query.
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    briefing_id = f"{account}-{period}-{now:%Y%m%dT%H%M%S}"

    # Provenance for this specific episode: what each layer contributed, and how
    # stale it was. Captured here because the job is the only thing that knows
    # what it actually read - reconstructing it later would be guesswork.
    def scalar(sql, default=None):
        try:
            return spark.sql(sql).collect()[0][0]
        except Exception:
            return default

    # Counts are SCOPED TO THIS ACCOUNT wherever the source has an account.
    # They were table-wide, so a GOOG episode's provenance panel reported
    # "6,828 analyst rows, last ingested today" when zero of them were GOOG -
    # FMP's free tier is exhausted by NVDA's backfill before GOOG is reached,
    # so that account has no ratings at all. The one panel whose entire job is
    # to be honest about sources was quoting another company's numbers.
    #
    # Industry trends and macro have no account: they describe a sector and a
    # world. That is stated rather than left to look like an omission.
    def bronze_row(label, table, scoped=True):
        where = f" WHERE symbol = '{account}'" if scoped else ""
        # NULL stays null in the JSON. `str(None)` produced the literal string
        # "None", which is truthy and sorts above every digit, so the UI picked
        # it as the freshest timestamp and displayed "data unknown". That only
        # started once these counts became account-scoped: a source with no
        # rows for THIS account - GOOG and MU have no analyst ratings at all -
        # returns NULL where a table-wide count never did.
        last = scalar(
            f"SELECT max(_ingested_at) FROM {catalog}.{schema}.{table}{where}")
        return {
            "source": label,
            "table": table,
            "scope": account if scoped else "all accounts (not account-specific)",
            "rows": scalar(
                f"SELECT count(*) FROM {catalog}.{schema}.{table}{where}", 0),
            "last_ingested": str(last) if last is not None else None,
        }

    lineage = {
        "bronze": [
            bronze_row("SEC EDGAR XBRL", "bronze_xbrl_facts"),
            bronze_row("Earnings call (Roic AI)", "bronze_transcript_turns"),
            bronze_row("News (Google, Yahoo)", "bronze_news"),
            bronze_row("SEC filings (8-K)", "bronze_filing_documents"),
            bronze_row("Analyst grades (FMP)", "bronze_analyst_ratings"),
            bronze_row("Industry trends (RSS)", "bronze_industry_trends",
                       scoped=False),
            bronze_row("Macro (FRED)", "bronze_macro", scoped=False),
        ],
        # The actual items, not just counts. This is the same JSON already
        # travelling with the episode, so showing the detail costs nothing
        # architecturally - no extra query path, no new table, and it stays
        # correct because it is written by the run that used it.
        "silver": [
            {"table": "silver_financial_deltas", "used": len(delta_lines),
             "note": "metrics selected for this episode",
             "items": [d.lstrip("- ") for d in delta_lines]},
            {"table": "silver_metric_context", "used": len(context_lines),
             "note": "relationships computed in SQL",
             "items": [c.lstrip("- ") for c in context_lines]},
            {"table": "gold_cross_account_themes",
             "used": 1 if cross_theme_line else 0,
             "note": "metric correlation shared with another live account",
             "items": [cross_theme_line.lstrip("- ")] if cross_theme_line else []},
            {"table": "silver_doc_chunks (transcript)", "used": len(chunks),
             "note": "management framing",
             "items": [f"{c['speaker']} ({c['section']}): "
                       f"{(c['chunk_text'] or '')[:150]}" for c in chunks[:12]]},
            {"table": "silver_doc_chunks (news)", "used": len(news_rows),
             "note": "headlines",
             "items": [f"{n['publisher']}: {n['headline']}" for n in news_rows[:14]]},
            {"table": "silver_doc_chunks (filing)", "used": len(filing_rows),
             "note": "SEC 8-K press releases and CFO commentary",
             "items": [f"{f['publisher']}: {f['headline']}" for f in filing_rows[:14]]},
            {"table": "silver_doc_chunks (trends)", "used": len(trend_lines),
             "note": "industry context",
             "items": [f"{t['publisher']}: {t['headline']}" for t in trend_rows[:14]]},
            {"table": "silver_macro_context", "used": len(macro_lines),
             "note": "macro series",
             "items": [m.lstrip("- ") for m in macro_lines]},
        ],
        # The exact items that went into this prompt. Querying for "recent
        # sources" afterwards surfaced whatever the feeds happened to carry -
        # a McKinsey piece about Moderna alongside an NVIDIA episode - because
        # nothing tied the list to what was actually used.
        "sources": [
            {"publisher": n["publisher"], "headline": n["headline"],
             "url": n["url"], "kind": "news",
             "published_at": str(n["published_at"])}
            for n in news_rows if n["url"]
        ] + [
            {"publisher": t["publisher"], "headline": t["headline"],
             "url": t["url"], "kind": "industry",
             "published_at": str(t["published_at"])}
            for t in trend_rows if t["url"]
        ] + [
            {"publisher": f["publisher"], "headline": f["headline"],
             "url": f["url"], "kind": "filing",
             "published_at": str(f["published_at"])}
            for f in filing_rows if f["url"]
        ],
        "gold": {"mode": mode, "mode_reason": mode_reason,
                 "prompt_chars": len(prompt), "model": endpoint,
                 "callback": callback},
    }

    # Title and takeaways in one call, kept separate from the script. Folded
    # into the script prompt, the model wrote the title as the opening line and
    # the narrator read it aloud.
    meta_resp = w.serving_endpoints.query(
        name=endpoint,
        messages=[ChatMessage(role=ChatMessageRole.USER,
                              content=prompts.EPISODE_META_PROMPT.format(
                                  account=account, script=script))],
        # Reasoning model: the budget covers thinking plus the JSON. At 60 the
        # whole budget went to reasoning and the answer came back empty.
        max_tokens=1200, temperature=0.6,
    )
    meta_text = extract_text(meta_resp.choices[0].message.content).strip()
    if "```" in meta_text:
        meta_text = meta_text.split("```")[1].removeprefix("json").strip()
    episode_title, takeaways = "", []
    try:
        meta = json.loads(meta_text[meta_text.index("{"):meta_text.rindex("}") + 1])
        episode_title = str(meta.get("title") or "").strip().strip('"')[:120]
        takeaways = [str(t).strip() for t in (meta.get("takeaways") or []) if str(t).strip()]
    except Exception as e:
        print(f"  WARNING could not parse episode metadata ({e})")
    if not episode_title:
        episode_title = f"{account} briefing"     # never leave the card blank
    mode_label = prompts.MODE_LABELS.get(mode, mode)

    # Three comprehension questions, generated with the episode and stored on it.
    # Grading three targeted answers is fairer than grading a free recap, and it
    # is fast enough to run the moment the rep finishes speaking.
    q_resp = w.serving_endpoints.query(
        name=endpoint,
        messages=[ChatMessage(role=ChatMessageRole.USER,
                              content=prompts.QUESTIONS_PROMPT.format(
                                  account=account, script=script))],
        max_tokens=1600, temperature=0.4,
    )
    q_text = extract_text(q_resp.choices[0].message.content).strip()
    if "```" in q_text:
        q_text = q_text.split("```")[1].removeprefix("json").strip()
    questions = []
    try:
        questions = json.loads(
            q_text[q_text.index("{"):q_text.rindex("}") + 1]).get("questions", [])[:3]
    except Exception as e:
        print(f"  WARNING could not parse questions ({e})")
    for i, q in enumerate(questions, 1):
        print(f"  Q{i}: {str(q.get('question',''))[:88]}")
    print(f"title: {episode_title!r}")
    for t in takeaways:
        print(f"  takeaway: {t[:95]}")

    # script_turns is new (2026-09-09, Two-host conversation, phase 1): the
    # JSON turn array {speaker, text} backing a future per-turn audio
    # pipeline, stored alongside script_text - which keeps being the
    # concatenated-for-narration string it always was, unchanged in shape, so
    # tts.py, grading and the meta/questions calls above need no changes.
    # Adding a column to a table this table already wrote rows into needs
    # either an explicit ALTER TABLE or mergeSchema on the write; both are
    # used here rather than either alone. ALTER TABLE ADD COLUMNS is the
    # documented, idempotent way to widen an existing Delta table and is what
    # makes existing rows come back with script_turns = NULL rather than a
    # backfilled guess at a conversation that was never generated - there is
    # no source to reconstruct it from. It is wrapped in try/except because it
    # fails (harmlessly) on the very first run in a fresh workspace, before
    # gold_briefing exists at all; mergeSchema on the write is the second,
    # cheaper safety net for that case and for any other schema drift.
    try:
        spark.sql(f"""
            ALTER TABLE {catalog}.{schema}.gold_briefing
            ADD COLUMNS (script_turns STRING)
        """)
    except Exception as e:
        print(f"  ALTER TABLE ADD COLUMNS script_turns skipped: {type(e).__name__}")

    spark.createDataFrame(
        [(briefing_id, account, str(period), now, mode, mode_reason,
          episode_title, mode_label, json.dumps(takeaways),
          json.dumps(questions), json.dumps(lineage), script,
          json.dumps(turns), words,
          endpoint, json.dumps([r["metric"] for r in deltas]), len(chunks), len(prompt))],
        "briefing_id string, account_id string, period_end string, "
        "generated_at timestamp, mode string, mode_reason string, "
        "episode_title string, mode_label string, takeaways string, questions string, "
        "lineage string, "
        "script_text string, script_turns string, word_count int, "
        "model string, metrics string, chunk_count int, prompt_chars int",
    ).write.mode("append").option("mergeSchema", "true").saveAsTable(
        f"{catalog}.{schema}.gold_briefing")

    # Readers want the newest script per account and should not have to know
    # that older generations sit underneath it.
    spark.sql(f"""
        CREATE OR REPLACE VIEW {catalog}.{schema}.gold_briefing_current AS
        SELECT * FROM (
            SELECT *, row_number() OVER (
                PARTITION BY account_id ORDER BY generated_at DESC) AS _r
            FROM {catalog}.{schema}.gold_briefing
        ) WHERE _r = 1
    """)
    print(f"appended {briefing_id} to {catalog}.{schema}.gold_briefing")

    # Mark the queued topic used - after the episode is published, not before,
    # so a run that dies mid-way leaves the topic outstanding rather than
    # silently consumed. Only for a topic taken from the QUEUE: a forced topic
    # came from the app, which marks its own.
    # A standing subject is recorded the same way, with a NULL request_id
    # because no rep asked for it. That is what stops the rotation repeating
    # the same subject on the next quiet day.
    if topic_request_id is None and topic_source == "standing" and requested_topic:
        # Written as a DataFrame, not interpolated into SQL. Doubling the
        # quote in `the company's history` did not survive: the row came back
        # as "the companys history", 40 characters against 41. The rotation
        # compares the stored topic to the list, so a lost apostrophe means
        # that subject never matches and gets chosen again every quiet day -
        # the exact repetition this whole item exists to stop.
        _record_topic_usage(spark, catalog, schema, None, account,
                            requested_topic, briefing_id)
        print(f"standing subject recorded: {requested_topic[:60]}")

    if topic_request_id is not None:
        # Same DataFrame write, same reason - a rep's own words are far more
        # likely to contain an apostrophe than these standing subjects are.
        _record_topic_usage(spark, catalog, schema, topic_request_id, account,
                            requested_topic, briefing_id)
        print(f"topic request {topic_request_id} marked used")


if __name__ == "__main__":
    main()
