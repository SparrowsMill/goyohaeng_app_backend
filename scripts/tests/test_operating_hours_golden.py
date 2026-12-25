"""영업시간 파서 회귀 테스트.

fixtures/operating_hours_golden_20260916.csv는 2026-09-16 audit 리포트
(reports/operating_hours/operating_hours_audit_20260916_171237.csv) 중
상세정보가 있고 장소에 매핑된 1,952건이다. 당시 파서의 분류와 요일별 결과를
정답으로 고정한다. 파서를 의도적으로 바꿨다면 fixture를 다시 만들 것.
"""
import csv
from collections import Counter
from pathlib import Path

import pytest

import tour_operating_hours_normalize as t

FIXTURE = Path(__file__).parent / "fixtures" / "operating_hours_golden_20260916.csv"
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]

with FIXTURE.open(encoding="utf-8") as f:
    GOLDEN = list(csv.DictReader(f))


def test_fixture_size():
    assert len(GOLDEN) == 1952


@pytest.mark.parametrize("row", GOLDEN, ids=lambda r: r["content_id"])
def test_matches_golden(row):
    result = t.parse_weekly_schedule(
        row["content_type_id"], row["operating_raw"] or None, row["rest_raw"] or None
    )
    week = t.normalized_week_display(result.rows)
    assert result.classification == row["classification"]
    assert [week[d] for d in DAYS] == [row[d] for d in DAYS]


def test_normalization_rate_snapshot():
    """정규화 비율 기록용. 9/16 기준 1,952건 중 976건(50.0%)."""
    classes = Counter(r["classification"] for r in GOLDEN)
    normalized = sum(n for c, n in classes.items() if c.startswith("PARSE_"))
    assert normalized == 976
