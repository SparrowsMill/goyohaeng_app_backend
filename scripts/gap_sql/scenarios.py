"""Gap SQL 테스트용 시나리오 생성기 (합성 데이터만)."""
from __future__ import annotations

import random
from datetime import date, timedelta

from gap_sql.reference import Mapping, NaverBatch, Place, Scenario

MONTHS = [date(2026, m, 1) for m in range(2, 8)]  # 기본 Naver 창 2026-02 ~ 07


def simple(n_districts: int = 3, places: list[Place] | None = None, **kw) -> Scenario:
    """모든 구에 S/M/V/E/T가 있고 값이 구 순서대로 커지는 작은 시나리오."""
    districts = [f"d{i}" for i in range(n_districts)]
    s = Scenario(
        districts=districts,
        places=places if places is not None else [Place(d, naver={MONTHS[0]: 10.0 * (i + 1)}) for i, d in enumerate(districts)],
        mappings={"CAT": Mapping("NAV", "SNS"), "NOSNS": Mapping("NAV")},
        **kw,
    )
    for i, d in enumerate(districts):
        s.resource[(d, "SNS")] = 100.0 + i
        s.resource[(d, "NAV")] = 200.0 + i
        s.visitors[(d, date(2026, 7, 1), "1")] = 1000.0 + i
        s.strength[(d, "2203")] = 10.0 + i
        s.strength[(d, "2101")] = 20.0 + i
    return s


def run1_top_place() -> tuple[Scenario, int]:
    """run 1 최고점 place 5990 (78.0307)과 같은 순위를 만드는 시나리오.

    run 1 gap_score_history의 그 장소 값:
      N = 0.935201 = 1602/1713  (장소 1,714곳 중 1,602곳보다 높음)
      S = 없음 (매핑에 sns 코드 없음)
      M = 0.5 = 12/24,  V = 4/24,  E = 9/24,  T = 3/24  (서울 25개 구)
    """
    n_places, n_districts, target = 1714, 25, 1602
    districts = [f"gu{i:02d}" for i in range(n_districts)]
    target_d = districts[0]

    def rank_values(target_rank: int) -> dict[str, float]:
        # 대상 구가 정확히 target_rank개의 구보다 크도록 0..24를 나눠준다.
        others = [v for v in range(n_districts) if v != target_rank]
        return {target_d: float(target_rank), **{d: float(v) for d, v in zip(districts[1:], others)}}

    places = [Place(districts[i % n_districts], naver={MONTHS[0]: float(i + 1)}) for i in range(n_places)]
    places[target] = Place(target_d, naver={MONTHS[0]: float(target + 1)})
    # target이 아닌 장소가 gu00에 들어가도 된다: 구 백분위는 장소 수와 무관하다.

    s = Scenario(districts=districts, places=places, mappings={"CAT": Mapping("NAV", sns_code=None)})
    for d, v in rank_values(12).items():
        s.resource[(d, "NAV")] = v
    for d, v in rank_values(4).items():
        s.visitors[(d, date(2026, 7, 15), "1")] = v
    for d, v in rank_values(9).items():
        s.strength[(d, "2203")] = v
    for d, v in rank_values(3).items():
        s.strength[(d, "2101")] = v
    return s, target


def randomized(seed: int) -> Scenario:
    """결측, 동점, 무시해야 할 행을 골고루 섞은 시나리오. 교차 검증용."""
    rng = random.Random(seed)
    n_d = rng.randint(2, 8)
    districts = [f"d{i}" for i in range(n_d)]
    # 값 범위를 좁게 잡는 시드는 동점이 자주 생긴다.
    spread = rng.choice([3, 1000])

    def val() -> float:
        return float(rng.randint(0, spread)) if spread < 10 else round(rng.uniform(0, spread), 6)

    def ref() -> dict[date, float]:
        out = {m: round(rng.uniform(10, 100), 6) for m in MONTHS}
        if rng.random() < 0.3:
            out[rng.choice(MONTHS)] = 0.0  # REFERENCE 0 → 그 달은 평균에서 제외
        if rng.random() < 0.3:
            del out[rng.choice(MONTHS)]  # REFERENCE 포인트 자체가 없는 달
        out[date(2026, 8, 1)] = 50.0  # 창 밖 달
        return out

    start, end = MONTHS[0], date(2026, 7, 31)
    batches = {
        "a": NaverBatch(start, end, ref()),
        "b": NaverBatch(start, end, ref()),
        "stale": NaverBatch(date(2026, 3, 1), date(2026, 8, 31), ref()),  # 다른 창
    }

    places = []
    for _ in range(rng.randint(5, 60)):
        months = [m for m in MONTHS + [date(2026, 1, 1), date(2026, 8, 1)] if rng.random() < 0.7]
        # 네이버 ratio는 늘 소수 6자리 난수다. 정수(spread=3)로 두면 달 수가 다른 두 장소의 평균이
        # 수학적으로 같아지는 일이 생기고, 그때 SQL numeric 반올림이 동점을 깬다.
        # 그 동작은 test_numeric_rounding_can_split_exact_ties가 따로 기록한다.
        naver = {m: (0.0 if rng.random() < 0.05 else round(rng.uniform(0, 100), 6)) for m in months}
        places.append(
            Place(
                district=rng.choice(districts) if rng.random() > 0.05 else None,
                category=rng.choice(["CAT", "NOSNS", "CAT", None if rng.random() < 0.2 else "CAT"]),
                naver=naver,
                batch=rng.choices(["a", "b", "stale"], weights=[45, 45, 10])[0],
                term_active=rng.random() > 0.05,
                status=rng.choice(["ACTIVE", "ACTIVE", "ACTIVE", "CLOSED"]),
            )
        )

    s = Scenario(
        districts=districts,
        places=places,
        batches=batches,
        mappings={"CAT": Mapping("NAV", "SNS"), "NOSNS": Mapping("NAV")},
    )
    for d in districts:
        for code in ("SNS", "NAV", "OTHER"):
            if rng.random() < 0.85:
                s.resource[(d, code)] = val()
        if rng.random() < 0.85:
            for day in range(rng.randint(1, 5)):
                for t in ("1", "2", "3", "4"):  # 4는 SQL이 무시한다
                    if rng.random() < 0.8:
                        s.visitors[(d, date(2026, 7, 1) + timedelta(days=day * 6), t)] = val()
            s.visitors[(d, date(2026, 6, 30), "1")] = 1e6  # 기준월 밖
        for code in ("2203", "2101", "9999"):
            if rng.random() < 0.8:
                s.strength[(d, code)] = val()
    return s
