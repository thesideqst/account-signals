"""Which earnings call the transcript ingest asks for.

The walk only goes backwards, so a start that falls behind an account's newest
call can never reach it. A pinned FY2027 Q2 start kept NVIDIA's briefing on the
Q2 call after Q3 was reported. Loaded with ast, like test_grounding.py, because
transcripts.py imports the Databricks runtime inside main().
"""
import ast
import pathlib
from datetime import date

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "ingest" / "transcripts.py"


def _load(*names):
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = {"date": date}
    exec(compile(ast.Module(body=fns, type_ignores=[]), str(SRC), "exec"), ns)
    return [ns[n] for n in names]


start_period, candidates = _load("start_period", "candidates")


def walk(today):
    return candidates(*start_period(today))


def test_reaches_nvidia_q3_after_it_reports():
    """NVDA FY2027 Q3 ended late October 2026 and reports in November."""
    assert (2027, 3) in walk(date(2026, 11, 20))


def test_reaches_nvidia_fiscal_q4_in_february():
    """NVDA's fiscal year ends in January; Q4 is reported in late February."""
    assert (2027, 4) in walk(date(2027, 2, 26))


def test_reaches_alphabet_latest_calendar_quarter():
    """Alphabet's fiscal year is the calendar year: the furthest-behind account."""
    assert (2026, 3) in walk(date(2026, 11, 20))
    assert (2026, 4) in walk(date(2027, 2, 5))


def test_reaches_micron_latest_quarter():
    """Micron's FY2026 ended August 2026; FY2027 Q1 ends late November."""
    assert (2026, 4) in walk(date(2026, 11, 20))
    assert (2027, 1) in walk(date(2026, 12, 20))


def test_newest_first_so_the_first_hit_is_the_latest_call():
    w = walk(date(2026, 11, 20))
    assert w == sorted(w, reverse=True)
    assert w[0] == (2027, 4)


def test_year_rollover():
    assert candidates(2027, 1, 3) == [(2027, 1), (2026, 4), (2026, 3)]
