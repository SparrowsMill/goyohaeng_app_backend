"""Gap SQL 추출기와 Python 참조 구현 (DB 없음)."""
from __future__ import annotations

from datetime import date
from fractions import Fraction

import pytest

from gap_sql.extract_sql import extract, load_main_query, month_range
from gap_sql.reference import compute, percent_rank
from gap_sql.scenarios import run1_top_place

EXPECTED_PARAMS = {"naverStartDate", "naverEndDate", "baseYm", "visitorStartDate", "visitorEndDate", "FORMULA_VERSION"}


def test_main_query_is_found_and_fully_parameterized():
    q = load_main_query()
    assert set(q.params) == EXPECTED_PARAMS
    assert "${" not in q.sql
    assert q.sql.lstrip().startswith("WITH")
    for cte in ("naver_monthly_relative", "visitor_ranked", "strength_ranked", "final_ranked"):
        assert f"{cte} AS" in q.sql


def test_constants_are_read_from_ts():
    assert load_main_query().constants["FORMULA_VERSION"] == "GAP_V1_PROXY"


def test_bind_fills_constants_and_rejects_mismatch():
    q = load_main_query()
    values = dict(naverStartDate=1, naverEndDate=2, baseYm="202607", visitorStartDate=3, visitorEndDate=4)
    assert q.bind(**values)["FORMULA_VERSION"] == "GAP_V1_PROXY"
    with pytest.raises(ValueError, match="missing"):
        q.bind(baseYm="202607")
    with pytest.raises(ValueError, match="extra"):
        q.bind(**values, typo=1)


TS = """
const FORMULA_VERSION =
  'V1';
const rows = await this.prisma.$queryRaw<
  RawGapScoreRow[]
>`
  SELECT ${a}, ${ b }, ${a} WHERE x LIKE '5%'
`;
"""


def test_extract_converts_placeholders_and_escapes_percent():
    q = extract(TS)
    assert q.params == ("a", "b")
    assert "%(a)s, %(b)s, %(a)s" in q.sql
    assert "'5%%'" in q.sql
    assert q.constants == {"FORMULA_VERSION": "V1"}


@pytest.mark.parametrize(
    "ts, msg",
    [
        ("no query here", "0개"),
        (TS + TS, "2개"),
        (TS.replace("${ b }", "${b.toString()}"), "단순 이름"),
    ],
)
def test_extract_fails_loudly(ts, msg):
    with pytest.raises(ValueError, match=msg):
        extract(ts)


@pytest.mark.parametrize(
    "ym, first, last",
    [("202607", date(2026, 7, 1), date(2026, 7, 31)), ("202602", date(2026, 2, 1), date(2026, 2, 28)),
     ("202412", date(2024, 12, 1), date(2024, 12, 31)), ("202402", date(2024, 2, 1), date(2024, 2, 29))],
)
def test_month_range_matches_ts(ym, first, last):
    assert month_range(ym) == (first, last)


@pytest.mark.parametrize("ym", ["2026-07", "202613", "202600", "2607"])
def test_month_range_rejects_bad_input(ym):
    with pytest.raises(ValueError):
        month_range(ym)


def test_percent_rank_matches_postgres_definition():
    assert percent_rank({"a": 1}) == {"a": 0}
    assert percent_rank({"a": 1, "b": 1, "c": 2, "d": 3}) == {"a": 0, "b": 0, "c": Fraction(2, 3), "d": 1}


def test_reference_reproduces_run1_top_place():
    s, target = run1_top_place()
    assert round(compute(s)[target].gap_score, 4) == 78.0307
