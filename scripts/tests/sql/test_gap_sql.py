"""운영 Gap Score SQL을 로컬 Postgres에서 돌려 검증한다.

SQL은 `gap_sql.extract_sql`이 TS 서비스에서 매번 새로 꺼낸다. 데이터는 전부 합성이다.
"""
from __future__ import annotations

import dataclasses
import math
from datetime import date

import pytest

from gap_sql.extract_sql import load_main_query
from gap_sql.fixture import load, load_and_run, run_sql
from gap_sql.reference import Mapping, NaverBatch, Place, compute, percent_rank
from gap_sql.scenarios import MONTHS, randomized, run1_top_place, simple

pytestmark = pytest.mark.sql

ABS = 1e-9
FIELDS = (
    "naver_percentile",
    "sns_percentile",
    "navigation_percentile",
    "visitor_percentile",
    "expenditure_percentile",
    "nonlocal_visitor_percentile",
    "online_score",
    "offline_score",
    "gap_score",
    "gap_percentile",
)


def close(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return math.isclose(a, b, abs_tol=ABS)


# --- 1. 운영 값 재현 ---------------------------------------------------------------------


def test_reproduces_run1_top_score_78_0307(db):
    s, target = run1_top_place()
    rows = load_and_run(db, s)
    r = rows[target]
    assert round(r["naver_percentile"], 6) == 0.935201
    assert r["sns_percentile"] is None
    assert (r["navigation_percentile"], r["visitor_percentile"]) == (12 / 24, 4 / 24)
    assert (r["expenditure_percentile"], r["nonlocal_visitor_percentile"]) == (9 / 24, 3 / 24)
    assert round(r["online_score"], 6) == 0.826401
    assert round(r["offline_score"], 6) == 0.2125
    assert round(r["gap_score"], 4) == 78.0307


# --- 2. 범위 ------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(15))
def test_scores_stay_in_range(db, seed):
    rows = load_and_run(db, randomized(seed))
    for r in rows.values():
        for f in FIELDS:
            if r[f] is not None and f != "gap_score":
                assert 0 <= r[f] <= 1, (f, r[f])
        # online, offline ∈ [0,1] 이면 50 + 50(0.5+0.5·on)(on−off) ∈ [25, 100]
        assert 25 <= r["gap_score"] <= 100


def test_extreme_corners_hit_25_and_100(db):
    # 장소 2곳, 구 2곳. 0번은 N=0인데 오프라인 최고, 1번은 N=1인데 오프라인 최저.
    s = simple(2, places=[Place("d1", naver={MONTHS[0]: 1.0}), Place("d0", naver={MONTHS[0]: 2.0})])
    s.resource.clear()  # S/M 없음 → online = N
    rows = load_and_run(db, s)
    assert rows[0]["gap_score"] == pytest.approx(25)
    assert rows[1]["gap_score"] == pytest.approx(100)


# --- 3. 단조성 ----------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(5))
def test_higher_search_interest_never_lowers_gap(db, seed):
    """한 장소의 네이버 ratio만 올리면 그 장소의 N과 Gap은 내려가지 않는다."""
    base = randomized(seed)
    base.places.append(Place(base.districts[0], "CAT", naver={MONTHS[0]: 1.0}, batch="a"))
    target = len(base.places) - 1
    prev = None
    for ratio in (1.0, 5.0, 50.0, 500.0, 5000.0):
        db.rollback()
        base.places[target].naver = {m: ratio for m in MONTHS}
        rows = load_and_run(db, base)
        if target not in rows:
            pytest.skip("이 시드에서는 대상 구에 오프라인 지표가 없다")
        cur = rows[target]
        if prev is not None:
            assert cur["naver_percentile"] >= prev["naver_percentile"]
            assert cur["gap_score"] >= prev["gap_score"] - ABS
        prev = cur


def test_more_offline_visitors_lowers_gap(db):
    s = simple(3)
    low = load_and_run(db, s)[0]["gap_score"]
    db.rollback()
    s.visitors[("d0", date(2026, 7, 1), "1")] = 10**9  # d0 방문자가 가장 많아짐
    high_offline = load_and_run(db, s)[0]["gap_score"]
    assert high_offline < low


# --- 4. S 결측: 가중치 재정규화 ------------------------------------------------------------


@pytest.mark.parametrize("how", ["mapping_has_no_sns_code", "district_has_no_sns_metric"])
def test_missing_sns_renormalizes_online_weights(db, how):
    s = simple(3)
    if how == "mapping_has_no_sns_code":
        for p in s.places:
            p.category = "NOSNS"
    else:
        for d in s.districts:
            del s.resource[(d, "SNS")]
    for r in load_and_run(db, s).values():
        assert r["sns_percentile"] is None
        expected = (0.6 * r["naver_percentile"] + 0.2 * r["navigation_percentile"]) / 0.8
        assert r["online_score"] == pytest.approx(expected, abs=ABS)


def test_all_offline_missing_drops_place(db):
    s = simple(3)
    for k in [k for k in s.visitors if k[0] == "d0"]:
        del s.visitors[k]
    del s.strength[("d0", "2203")], s.strength[("d0", "2101")]
    rows = load_and_run(db, s)
    assert 0 not in rows
    assert set(rows) == {1, 2}


def test_partial_offline_renormalizes(db):
    s = simple(3)
    for d in s.districts:
        del s.strength[(d, "2203")]
    for r in load_and_run(db, s).values():
        expected = (0.6 * r["visitor_percentile"] + 0.15 * r["nonlocal_visitor_percentile"]) / 0.75
        assert r["offline_score"] == pytest.approx(expected, abs=ABS)


# --- 5. 네이버 결측 ----------------------------------------------------------------------


def test_place_without_naver_rows_is_excluded(db):
    s = simple(3)
    s.places.append(Place("d0", naver={}))
    assert 3 not in load_and_run(db, s)


def test_missing_months_average_only_existing_months(db):
    """현재 규칙(존재하는 달만 평균): 1달만 있는 장소와 6달 모두 있는 장소가 같은 평균이면 동점."""
    s = simple(3, places=[
        Place("d0", naver={MONTHS[0]: 30.0}),
        Place("d1", naver={m: 30.0 for m in MONTHS}),
        Place("d2", naver={m: 10.0 for m in MONTHS}),
    ])
    rows = load_and_run(db, s)
    assert rows[0]["naver_percentile"] == rows[1]["naver_percentile"] == 0.5
    assert rows[2]["naver_percentile"] == 0


def test_missing_months_are_not_treated_as_zero(db):
    """주제 1 예시 (80, 90, -, -, 70, 60): 운영 SQL은 A(있는 달만 평균 = 75)다. B(0으로 채움 = 50)가 아니다.

    6개월 꽉 찬 74, 76 장소 사이에 끼면 75이고, 둘보다 아래면 50이다.
    """
    example = dict(zip(MONTHS, [80.0, 90.0, None, None, 70.0, 60.0]))
    s = simple(3, places=[
        Place("d0", naver={m: v for m, v in example.items() if v is not None}),
        Place("d1", naver={m: 74.0 for m in MONTHS}),
        Place("d2", naver={m: 76.0 for m in MONTHS}),
    ])
    rows = load_and_run(db, s)
    assert rows[0]["naver_percentile"] == 0.5  # 74 < 75 < 76
    assert compute(s)[0].naver_percentile == 0.5


@pytest.mark.parametrize(
    "case",
    ["reference_zero", "reference_point_missing", "outside_window", "inactive_term", "stale_raw_window"],
)
def test_ignored_naver_inputs(db, case):
    s = simple(2, places=[Place("d0", naver={MONTHS[0]: 15.0}), Place("d1", naver={MONTHS[0]: 20.0, MONTHS[1]: 1.0})])
    probe = s.places[1]
    if case == "reference_zero":
        s.batches["main"].reference[MONTHS[1]] = 0.0
    elif case == "reference_point_missing":
        del s.batches["main"].reference[MONTHS[1]]
    elif case == "outside_window":
        probe.naver = {MONTHS[0]: 20.0, date(2026, 8, 1): 1.0}
        s.batches["main"].reference[date(2026, 8, 1)] = 1.0
    elif case == "inactive_term":
        probe.term_active = False
    elif case == "stale_raw_window":
        s.batches["stale"] = NaverBatch(date(2026, 3, 1), date(2026, 8, 31), {m: 1.0 for m in MONTHS})
        probe.batch = "stale"
    rows = load_and_run(db, s)
    if case in ("inactive_term", "stale_raw_window"):
        assert 1 not in rows
    else:
        # 무시된 달이 빠지면 평균 20 > 15. 빠지지 않으면 (20+1)/2 = 10.5 < 15.
        assert rows[1]["naver_percentile"] == 1 and rows[0]["naver_percentile"] == 0


def test_naver_pool_includes_places_dropped_later(db):
    """N 백분위 모집단에는 카테고리 매핑·구가 없어 결과에서 빠지는 장소도 들어간다 (현재 동작 기록)."""
    s = simple(2, places=[
        Place("d0", naver={MONTHS[0]: 1.0}),
        Place("d1", naver={MONTHS[0]: 2.0}),
        Place("d1", category=None, naver={MONTHS[0]: 3.0}),
        Place(None, naver={MONTHS[0]: 4.0}),
    ])
    rows = load_and_run(db, s)
    assert set(rows) == {0, 1}
    assert rows[1]["naver_percentile"] == pytest.approx(1 / 3)  # 4곳 중 2번째 → 1/(4-1)


def test_closed_places_are_still_scored(db):
    """SQL은 places.status를 보지 않는다 (현재 동작 기록)."""
    s = simple(2)
    s.places[0].status = "CLOSED"
    assert 0 in load_and_run(db, s)


# --- 6. 동점 ------------------------------------------------------------------------------


def test_ties_share_lowest_rank(db):
    s = simple(3, places=[
        Place("d0", naver={MONTHS[0]: 5.0}),
        Place("d0", naver={MONTHS[0]: 5.0}),
        Place("d0", naver={MONTHS[0]: 9.0}),
    ])
    rows = load_and_run(db, s)
    assert rows[0]["naver_percentile"] == rows[1]["naver_percentile"] == 0
    assert rows[2]["naver_percentile"] == 1
    assert rows[0]["gap_score"] == rows[1]["gap_score"]
    assert rows[0]["gap_percentile"] == rows[1]["gap_percentile"] == 0


def test_numeric_rounding_can_split_exact_ties(db):
    """수학적으로 같은 N 평균이 numeric 반올림 때문에 다른 순위를 받는다 (현재 동작 기록).

    A: 3/r 한 달 + 0 두 달 → (3/r)/3 = 1/r
    B: 2/r 한 달 + 0 한 달 → (2/r)/2 = 1/r
    Postgres는 3/r, 2/r를 각각 유한 자릿수로 반올림한 뒤 나누므로 끝자리(1e-20)가 달라질 수 있다.
    영향은 순위 한 칸(≈ 1/1713)이다. 고치려면 avg_relative_interest를 비교 전에 반올림하면 된다.
    """
    r = 66.314827
    s = simple(2, places=[
        Place("d0", naver={MONTHS[2]: 3.0, MONTHS[3]: 0.0, MONTHS[4]: 0.0}),
        Place("d1", naver={MONTHS[2]: 2.0, MONTHS[3]: 0.0}),
    ])
    s.batches["main"].reference[MONTHS[2]] = r
    exact = compute(s)
    assert exact[0].naver_percentile == exact[1].naver_percentile == 0  # 수학적으로는 동점
    rows = load_and_run(db, s)
    assert rows[0]["naver_percentile"] != rows[1]["naver_percentile"]  # SQL에서는 갈린다


def test_tied_districts_share_percentile(db):
    s = simple(3)
    for d in s.districts:
        s.strength[(d, "2203")] = 7.0
    for r in load_and_run(db, s).values():
        assert r["expenditure_percentile"] == 0


# --- 7. 교차 검증: SQL == Python 참조 구현 --------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_sql_matches_python_reference(db, seed):
    """gap_percentile을 뺀 모든 값은 참조 구현과 1e-9 안에서 같다.

    gap_percentile은 SQL이 낸 gap_score 자체의 PERCENT_RANK와 비교한다. SQL은 gap_score를
    double로 계산하므로 수학적으로 같은 두 점수가 마지막 비트에서 갈릴 수 있고(seed 3에서 실제로
    발생), 그러면 순위가 한 칸 달라진다. 점수 계산과 순위 매기기를 따로 검증하려고 나눴다.
    """
    s = randomized(seed)
    got = load_and_run(db, s)
    want = compute(s)
    assert set(got) == set(want)
    for i, w in want.items():
        for f in FIELDS:
            if f != "gap_percentile":
                assert close(got[i][f], getattr(w, f)), (seed, i, f, got[i][f], getattr(w, f))
    ranks = percent_rank({i: r["gap_score"] for i, r in got.items()})
    for i, r in got.items():
        assert close(r["gap_percentile"], float(ranks[i])), (seed, i)



def test_mapping_codes_come_from_table(db):
    """S/M 코드는 gap_metric_mappings에서 읽는다. 다른 코드의 지표는 쓰지 않는다."""
    s = simple(3)
    s.mappings["CAT"] = Mapping("NAV2", "SNS")
    for d in s.districts:
        s.resource[(d, "NAV2")] = 0.0
    for r in load_and_run(db, s).values():
        assert r["navigation_percentile"] == 0


@pytest.mark.parametrize(
    "old, new",
    [
        ("0.25 *", "0.30 *"),  # E 가중치
        ("ORDER BY\n                  avg_relative_interest", "ORDER BY\n                  -avg_relative_interest"),  # N 순서 뒤집기
        ("IN ('1', '2', '3')", "IN ('1', '2', '3', '4')"),  # 방문자 유형
    ],
)
def test_cross_check_catches_mutated_sql(db, old, new):
    """교차 검증이 실제로 실패할 수 있는지: SQL 한 곳을 바꾸면 참조 구현과 어긋나야 한다."""
    q = load_main_query()
    assert q.sql.count(old) == 1, old
    mutated = dataclasses.replace(q, sql=q.sql.replace(old, new))

    def differs(seed: int) -> bool:
        db.rollback()
        s = randomized(seed)
        by_id = {pid: i for i, pid in load(db, s).items()}
        got = {by_id[r["place_id"]]: r for r in run_sql(db, s, mutated)}
        want = compute(s)
        if set(got) != set(want):
            return True
        return any(not close(got[i][f], getattr(w, f)) for i, w in want.items() for f in FIELDS if f != "gap_percentile")

    assert any(differs(seed) for seed in range(10))
