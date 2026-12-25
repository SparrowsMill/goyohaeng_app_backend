"""영업시간 파서 검증용 표본 200건을 뽑아 채점용 CSV를 만든다.

방식: 층화 무작위 추출
- 모집단: 9/16 audit 중 상세정보가 있고 장소에 매핑된 1,952건 (골든 테스트와 같은 데이터)
- 층: 파서가 낸 분류(classification) 13개
- 층마다 정해진 건수를 무작위로 뽑는다. 작은 층은 전부 뽑는다.
- 시드를 고정해서 누가 다시 돌려도 같은 표본이 나온다.
- 채점자가 유형별로 몰아서 보지 않도록 행 순서를 섞는다.

실행 (레포 루트에서):
    python scripts/eval/sample_operating_hours.py
이미 채점 중인 CSV가 있으면 덮어쓰지 않는다. 다시 만들려면 --force.
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from labeling import (  # noqa: E402  같은 폴더의 공통 모듈
    STRATUM_K, STRATUM_SIZE, refuse_overwrite, stratified_sample, stratum_counts, write_sheet,
)

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "reports" / "operating_hours" / "operating_hours_audit_20260916_171237.csv"
OUT = Path(__file__).resolve().parent / "operating_hours_label_sample.csv"

SEED = 20261224
POPULATION_SIZE = 1952
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]

# 층별 표본 크기. 합계 200. None이면 그 층 전체를 뽑는다.
ALLOCATION: dict[str, int | None] = {
    # 파서가 처리한 것: 틀리면 앱에 틀린 영업시간이 보이므로 가장 많이 배정
    "PARSE_SIMPLE_WEEKLY": 30,
    "PARSE_24_HOURS": 25,
    "PARSE_WEEKDAY_WEEKEND": 20,
    "PARSE_MULTI_DAY_SCOPE": 20,
    # 작은 층: 전부
    "PARSE_SINGLE_DAY_SCOPE": None,
    "PARSE_CLOSED_DAYS_ONLY": None,
    "SKIP_MULTI_FACILITY_OR_PREFIX": None,
    # 파서가 건너뛴 것: 놓친 형식 찾기
    "SKIP_REST_AMBIGUOUS": 20,
    "SKIP_TIME_AMBIGUOUS": 20,
    "SKIP_DAY_SCOPE_AMBIGUOUS": 14,
    # 원문만 보관 / 텍스트 없음: 규칙이 단순해서 적게
    "RAW_ONLY_LODGING": 10,
    "RAW_ONLY_EVENT": 10,
    "NO_TIME_TEXT": 10,
}

#코드 숫자를 이름으로 바꾸는 표. 39 → 음식점처럼 채점할 때 알아보기 쉽게
CONTENT_TYPE_NAMES = {
    "12": "관광지", "14": "문화시설", "15": "축제/공연/행사", "25": "여행코스",
    "28": "레포츠", "32": "숙박", "38": "쇼핑", "39": "음식점",
}

FIELDS = (
    ["sample_id", "content_id", "place_name", "content_type", "operating_raw", "rest_raw",
     "parser_classification"]
    + [f"parser_{d}" for d in DAYS]
    + ["label_verdict"]
    + [f"label_{d}" for d in DAYS]
    + ["label_missed_pattern", "label_note"]
    + ["stratum_size", "stratum_sample_size"]
)


def load_population() -> list[dict[str, str]]:  # 원본 audit CSV에서 검사 대상 1,952건만 읽어온다
    with SOURCE.open(encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r["has_item"] == "True" and r["place_id"]]
    if len(rows) != POPULATION_SIZE:
        raise SystemExit(f"모집단 크기가 {POPULATION_SIZE}이 아니라 {len(rows)}입니다") #원본 파일 수정했는지 체크용
    return rows


def to_label_row(i: int, r: dict) -> dict[str, str]:  # 뽑힌 한 행을 채점용 CSV 한 줄로 바꾼다 (label_ 칸은 빈칸)
    ctype = r["content_type_id"]
    out = {
        "sample_id": f"S{i:03d}",
        "content_id": r["content_id"],
        "place_name": r["place_name"],
        "content_type": f"{ctype} {CONTENT_TYPE_NAMES.get(ctype, '')}".strip(),
        "operating_raw": r["operating_raw"],
        "rest_raw": r["rest_raw"],
        "parser_classification": r["classification"],
        "label_verdict": "",
        "label_missed_pattern": "",
        "label_note": "",
        "stratum_size": r[STRATUM_SIZE],
        "stratum_sample_size": r[STRATUM_K],
    }
    for d in DAYS:
        out[f"parser_{d}"] = r[d]
        out[f"label_{d}"] = ""
    return out


def main() -> None:  # 읽기 → 뽑기 → 변환 → CSV 저장 전체 실행 (기존 파일은 --force 없이 덮어쓰지 않음)
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="채점 중인 CSV를 덮어쓴다")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--out", type=Path, default=OUT, help="저장 위치 (재현 확인용)")
    args = ap.parse_args()

    refuse_overwrite(args.out, args.force)
    sample = stratified_sample(
        load_population(),
        stratum_of=lambda r: r["classification"],
        allocation=ALLOCATION,
        seed=args.seed,
        sort_key=lambda r: int(r["content_id"]),
    )
    n = write_sheet(args.out, FIELDS, (to_label_row(i, r) for i, r in enumerate(sample, start=1)))

    print(f"{n}건 -> {args.out}")
    for name, count in stratum_counts(sample).items():
        print(f"  {name:32s} {count:>3d}")


if __name__ == "__main__":
    main()
