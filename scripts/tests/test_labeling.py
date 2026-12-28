"""채점 파이프라인 공통 모듈(scripts/eval/labeling.py) 테스트.

평가 계산은 사람 채점이 끝나야 실제로 쓰인다. 그 전에 가짜 채점 데이터로 계산이 맞는지 확인해 둔다.
"""
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))
import labeling as lb  # noqa: E402


def make_rows():
    # 층 A 10개, 층 B 3개
    return [{"id": i, "kind": "A"} for i in range(10)] + [{"id": 100 + i, "kind": "B"} for i in range(3)]


def sample(rows, allocation, seed=1, shuffle=True):
    return lb.stratified_sample(
        rows, stratum_of=lambda r: r["kind"], allocation=allocation,
        seed=seed, sort_key=lambda r: r["id"], shuffle=shuffle,
    )


# ============================================================
# 층화추출
# ============================================================

def test_allocation_counts_and_none_means_all():
    picked = sample(make_rows(), {"A": 4, "B": None})
    assert lb.stratum_counts(picked) == {"A": 4, "B": 3}


def test_stratum_metadata_is_attached():
    picked = sample(make_rows(), {"A": 4, "B": None})
    a = next(r for r in picked if r[lb.STRATUM] == "A")
    assert (a[lb.STRATUM_SIZE], a[lb.STRATUM_K]) == (10, 4)


def test_allocation_larger_than_stratum_takes_all():
    picked = sample(make_rows(), {"A": 4, "B": 50})
    assert lb.stratum_counts(picked)["B"] == 3


def test_same_seed_same_sample_regardless_of_input_order():
    rows = make_rows()
    first = sample(rows, {"A": 4, "B": 2}, seed=7)
    second = sample(list(reversed(rows)), {"A": 4, "B": 2}, seed=7)
    assert [r["id"] for r in first] == [r["id"] for r in second]


def test_different_seed_changes_sample():
    rows = make_rows()
    ids = {tuple(r["id"] for r in sample(rows, {"A": 4, "B": 2}, seed=s)) for s in range(5)}
    assert len(ids) > 1


def test_unknown_stratum_stops():
    with pytest.raises(SystemExit, match="배정표에 없는 층"):
        sample(make_rows(), {"A": 4})


def test_no_shuffle_keeps_strata_grouped():
    picked = sample(make_rows(), {"A": 4, "B": None}, shuffle=False)
    assert [r[lb.STRATUM] for r in picked] == ["A"] * 4 + ["B"] * 3


# ============================================================
# 저장
# ============================================================

def test_refuse_overwrite(tmp_path):
    path = tmp_path / "sheet.csv"
    lb.refuse_overwrite(path, force=False)  # 없으면 통과
    path.write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit, match="이미 있습니다"):
        lb.refuse_overwrite(path, force=False)
    lb.refuse_overwrite(path, force=True)


def test_write_then_read_roundtrip_with_korean(tmp_path):
    path = tmp_path / "sheet.csv"
    n = lb.write_sheet(path, ["id", "name"], [{"id": 1, "name": "경복궁"}, {"id": 2, "name": "남산, 서울"}])
    assert n == 2
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")  # 엑셀용 BOM
    assert lb.read_sheet(path) == [{"id": "1", "name": "경복궁"}, {"id": "2", "name": "남산, 서울"}]


# ============================================================
# 평가 계산
# ============================================================

@pytest.mark.parametrize("errors, n, low, high", [
    (0, 30, 0.0, 0.1135),   # 0건 틀려도 상한은 0이 아니다
    (3, 30, 0.0346, 0.2562),
    (30, 30, 0.8865, 1.0),
])
def test_wilson_interval_known_values(errors, n, low, high):
    lo, hi = lb.wilson_interval(errors, n)
    assert lo == pytest.approx(low, abs=1e-3)
    assert hi == pytest.approx(high, abs=1e-3)


def test_wilson_interval_empty():
    assert lb.wilson_interval(0, 0) == (0.0, 1.0)


def judge(row):
    v = row["verdict"]
    return None if v in ("", "UNSURE") else v == "WRONG"


def test_summarize_per_stratum_and_weighted():
    rows = (
        # 큰 층: 1,000개 중 10개 채점, 1개 틀림 → 10%
        [{"s": "BIG", "N": "1000", "verdict": "WRONG"}]
        + [{"s": "BIG", "N": "1000", "verdict": "CORRECT"}] * 9
        # 작은 층: 10개 전부 채점, 5개 틀림 → 50%, 하나는 판단 불가
        + [{"s": "SMALL", "N": "10", "verdict": "WRONG"}] * 5
        + [{"s": "SMALL", "N": "10", "verdict": "CORRECT"}] * 4
        + [{"s": "SMALL", "N": "10", "verdict": "UNSURE"}]
    )
    results, weighted = lb.summarize(rows, stratum_col="s", size_col="N", judge=judge)
    big, small = results
    assert (big.labeled, big.errors, big.rate) == (10, 1, 0.1)
    assert (small.labeled, small.errors, small.unsure) == (9, 5, 1)
    # 단순 평균(6/19 ≈ 31.6%)이 아니라 층 크기로 가중: (1000*0.1 + 10*5/9) / 1010
    assert weighted == pytest.approx((100 + 10 * 5 / 9) / 1010)


def test_summarize_unlabeled_sheet_gives_nan():
    rows = [{"s": "A", "N": "5", "verdict": ""}] * 3
    results, weighted = lb.summarize(rows, stratum_col="s", size_col="N", judge=judge)
    assert results[0].labeled == 0 and results[0].unsure == 3
    assert math.isnan(weighted)
