"""Gap Score의 Python 참조 구현과 테스트 시나리오 모델.

SQL 테스트는 `Scenario`를 로컬 Postgres에 넣고 운영 SQL을 돌린다. 같은 `Scenario`를
`compute()`에 넣으면 SQL을 쓰지 않고 같은 규칙으로 계산한다. 둘을 비교하는 것이 교차 검증이다.

여기 적은 규칙은 SQL을 읽고 옮긴 것이다. 규칙이 의도와 다르게 보여도 고치지 않고
SQL과 같게 둔다 (예: N 백분위 모집단에 매핑 없는 장소도 들어간다). 의도와 다른 점은
테스트 이름과 docstring에 드러나게 적는다.

순서 비교는 Fraction으로 정확하게 한다. 결과 값은 float로 돌려준다.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction
from typing import Hashable, Mapping

from gap_sql.extract_sql import month_range

VISITOR_TYPES = ("1", "2", "3")
EXPENDITURE_CODE = "2203"
NONLOCAL_CODE = "2101"

W_NAVER, W_SNS, W_NAV = Fraction(60, 100), Fraction(20, 100), Fraction(20, 100)
W_VISITOR, W_EXPENDITURE, W_NONLOCAL = Fraction(60, 100), Fraction(25, 100), Fraction(15, 100)


@dataclass
class NaverBatch:
    """raw_naver_datalab_api 한 행. REFERENCE 시계열을 가진다."""

    start: date
    end: date
    reference: dict[date, float]
    time_unit: str = "month"


@dataclass
class Place:
    district: str | None
    category: str | None = "CAT"
    """gap_metric_mappings가 있는 외부 카테고리 코드. None이면 카테고리 연결 없음."""
    naver: dict[date, float] = field(default_factory=dict)
    """월(1일) → 검색 ratio. 0개면 naver_search_interest 행이 없다."""
    batch: str = "main"
    term_active: bool = True
    status: str = "ACTIVE"


@dataclass
class Mapping:
    navigation_code: str
    sns_code: str | None = None


@dataclass
class Scenario:
    districts: list[str]
    places: list[Place]
    base_ym: str = "202607"
    naver_start: date = date(2026, 2, 1)
    naver_end: date = date(2026, 7, 31)
    batches: dict[str, NaverBatch] = field(default_factory=dict)
    """비어 있으면 'main' 배치 하나를 (naver_start, naver_end, REFERENCE=1.0)으로 만든다."""
    mappings: dict[str, Mapping] = field(default_factory=lambda: {"CAT": Mapping("NAV")})
    resource: dict[tuple[str, str], float] = field(default_factory=dict)
    """(구, metric_code) → 관광자원 수요 (base_ym 월). S/M 백분위의 입력."""
    visitors: dict[tuple[str, date, str], float] = field(default_factory=dict)
    """(구, 날짜, visitor_type_code) → 방문자 수."""
    strength: dict[tuple[str, str], float] = field(default_factory=dict)
    """(구, '2203' 또는 '2101') → 관광수요 강도 (base_ym 월)."""

    def __post_init__(self) -> None:
        if not self.batches:
            months = _months_between(self.naver_start, self.naver_end)
            self.batches = {"main": NaverBatch(self.naver_start, self.naver_end, {m: 1.0 for m in months})}


@dataclass(frozen=True)
class GapRow:
    place_index: int
    naver_percentile: float
    sns_percentile: float | None
    navigation_percentile: float | None
    visitor_percentile: float | None
    expenditure_percentile: float | None
    nonlocal_visitor_percentile: float | None
    online_score: float
    offline_score: float
    gap_score: float
    gap_percentile: float


def _months_between(start: date, end: date) -> list[date]:
    out, y, m = [], start.year, start.month
    while date(y, m, 1) <= end:
        out.append(date(y, m, 1))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def percent_rank(values: Mapping[Hashable, Fraction | float]) -> dict[Hashable, Fraction]:
    """Postgres PERCENT_RANK(): (자기보다 작은 값의 수) / (n - 1). n == 1이면 0."""
    n = len(values)
    if n <= 1:
        return {k: Fraction(0) for k in values}
    ordered = sorted(values.values())
    out = {}
    for k, v in values.items():
        below = sum(1 for x in ordered if x < v)
        out[k] = Fraction(below, n - 1)
    return out


def _f(x: float) -> Fraction:
    return Fraction(str(x))


def compute(s: Scenario) -> dict[int, GapRow]:
    """SQL과 같은 규칙으로 계산한다. 키는 s.places의 인덱스."""
    visitor_start, visitor_end = month_range(s.base_ym)

    # --- N: 월별 (장소 ratio / 같은 배치 REFERENCE ratio), 존재하는 월만 평균 -------------
    naver_avg: dict[int, Fraction] = {}
    for i, p in enumerate(s.places):
        if not p.term_active:
            continue
        b = s.batches[p.batch]
        if (b.start, b.end) != (s.naver_start, s.naver_end):
            continue  # raw 창이 계산 창과 다르면 JOIN에서 빠진다
        rel = []
        for month, ratio in p.naver.items():
            if not s.naver_start <= month <= s.naver_end:
                continue
            if month not in b.reference:
                continue  # REFERENCE 포인트가 없으면 LATERAL JOIN에서 빠진다
            ref = _f(b.reference[month])
            if ref == 0:
                continue  # NULLIF → NULL → 평균에서 제외
            rel.append(_f(ratio) / ref)
        if rel:
            naver_avg[i] = sum(rel, Fraction(0)) / len(rel)
    naver_pct = percent_rank(naver_avg)  # 매핑/구가 없는 장소도 모집단에 들어간다

    # --- 비교 대상 구: 어떤 장소든 하나라도 속한 구 --------------------------------------
    district_ids = {p.district for p in s.places if p.district is not None}

    def ranked_by_code(metrics: Mapping[tuple[str, str], float]) -> dict[tuple[str, str], Fraction]:
        by_code: dict[str, dict[str, Fraction]] = defaultdict(dict)
        for (d, code), v in metrics.items():
            if d in district_ids:
                by_code[code][d] = _f(v)
        out = {}
        for code, vals in by_code.items():
            for d, pct in percent_rank(vals).items():
                out[(d, code)] = pct
        return out

    resource_pct = ranked_by_code(s.resource)
    strength_pct = ranked_by_code({k: v for k, v in s.strength.items() if k[1] in (EXPENDITURE_CODE, NONLOCAL_CODE)})

    daily: dict[tuple[str, date], Fraction] = defaultdict(Fraction)
    for (d, day, vtype), v in s.visitors.items():
        if d in district_ids and vtype in VISITOR_TYPES and visitor_start <= day <= visitor_end:
            daily[(d, day)] += _f(v)
    per_district: dict[str, list[Fraction]] = defaultdict(list)
    for (d, _day), v in daily.items():
        per_district[d].append(v)
    visitor_pct = percent_rank({d: sum(vs, Fraction(0)) / len(vs) for d, vs in per_district.items()})

    # --- 장소별 점수 --------------------------------------------------------------------
    scored: dict[int, dict] = {}
    for i, n in naver_pct.items():
        p = s.places[i]
        if p.district is None or p.category is None or p.category not in s.mappings:
            continue
        m = s.mappings[p.category]
        sns = resource_pct.get((p.district, m.sns_code)) if m.sns_code is not None else None
        nav = resource_pct.get((p.district, m.navigation_code))
        vis = visitor_pct.get(p.district)
        exp = strength_pct.get((p.district, EXPENDITURE_CODE))
        nonlocal_ = strength_pct.get((p.district, NONLOCAL_CODE))

        online = _weighted([(W_NAVER, n), (W_SNS, sns), (W_NAV, nav)])
        offline = _weighted([(W_VISITOR, vis), (W_EXPENDITURE, exp), (W_NONLOCAL, nonlocal_)])
        if offline is None:
            continue
        gap = 50 + 50 * (Fraction(1, 2) + Fraction(1, 2) * online) * (online - offline)
        scored[i] = dict(n=n, sns=sns, nav=nav, vis=vis, exp=exp, nonlocal_=nonlocal_,
                         online=online, offline=offline, gap=gap)

    gap_pct = percent_rank({i: r["gap"] for i, r in scored.items()})

    def opt(x: Fraction | None) -> float | None:
        return None if x is None else float(x)

    return {
        i: GapRow(
            place_index=i,
            naver_percentile=float(r["n"]),
            sns_percentile=opt(r["sns"]),
            navigation_percentile=opt(r["nav"]),
            visitor_percentile=opt(r["vis"]),
            expenditure_percentile=opt(r["exp"]),
            nonlocal_visitor_percentile=opt(r["nonlocal_"]),
            online_score=float(r["online"]),
            offline_score=float(r["offline"]),
            gap_score=float(r["gap"]),
            gap_percentile=float(gap_pct[i]),
        )
        for i, r in scored.items()
    }


def _weighted(parts: list[tuple[Fraction, Fraction | None]]) -> Fraction | None:
    """값이 있는 항목의 가중치만으로 다시 나눈다. 전부 없으면 None (SQL의 NULLIF(...,0))."""
    present = [(w, v) for w, v in parts if v is not None]
    total = sum((w for w, _ in present), Fraction(0))
    if total == 0:
        return None
    return sum((w * v for w, v in present), Fraction(0)) / total
