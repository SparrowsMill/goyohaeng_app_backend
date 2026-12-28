"""좌표 검사 결과를 층별로 뽑아 채점용 CSV를 만든다.

모집단: DB place_coordinate_validations 전체 175,487곳 (12/07 검사 결과, 검사기 SEOUL_GU_3WAY_V2)
층 (검사기가 내린 판정 기준):
    AUTO_CORRECT     INVALID 중 자동 수정 조건 5개를 통과한 곳   100곳 전부
    MANUAL_REVIEW    INVALID 중 조건을 하나라도 못 넘은 곳        11곳 전부
    UNKNOWN          검사기가 판단을 보류한 곳                    10곳 전부
    VALID_ACTIVE     정상 판정 + 앱에 노출되는 장소 (2,054곳)      50곳 무작위
    VALID_INACTIVE   정상 판정 + 노출 안 되는 장소 (173,312곳)     30곳 무작위

층마다 확인하는 것이 다르다.
    AUTO_CORRECT     자동 수정이 맞았나 (정확도)
    VALID_*          틀린 좌표를 정상으로 놓치지 않았나 (놓친 비율)
    MANUAL_REVIEW, UNKNOWN   남은 문제가 실제로 어떤 것인가 (현황 파악)

입력:
    레포 루트의 coordinate_correction_classified.csv (INVALID 111곳의 자동 수정 분류)
    분석 레포에 export한 DB 스냅샷 (place_coordinate_validations, places, regions)

실행 (레포 루트에서):
    python scripts/eval/build_coordinate_label_sheet.py [--raw-dir 경로]
이미 채점 중인 CSV가 있으면 덮어쓰지 않는다. 다시 만들려면 --force.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from labeling import (  # noqa: E402  같은 폴더의 공통 모듈
    STRATUM, STRATUM_K, STRATUM_SIZE, refuse_overwrite, stratified_sample, stratum_counts, write_sheet,
)

ROOT = Path(__file__).resolve().parents[2]
CLASSIFIED = ROOT / "coordinate_correction_classified.csv"
DEFAULT_RAW_DIR = ROOT.parent / "goyohaeng-gap-analysis" / "data" / "raw"
OUT = Path(__file__).resolve().parent / "coordinate_label_sheet.csv"

SEED = 20261225
POPULATION_SIZE = 175_487

ALLOCATION: dict[str, int | None] = {
    "AUTO_CORRECT": None,
    "MANUAL_REVIEW": None,
    "UNKNOWN": None,
    "VALID_ACTIVE": 50,
    "VALID_INACTIVE": 30,
}
# 전수 검토하는 층은 크기가 바뀌면 원본이 바뀐 것이므로 멈춘다
EXPECTED_FULL_STRATA = {"AUTO_CORRECT": 100, "MANUAL_REVIEW": 11, "UNKNOWN": 10}

# 시트에 나오는 순서와 번호 앞글자
STRATUM_ORDER = ["AUTO_CORRECT", "MANUAL_REVIEW", "UNKNOWN", "VALID_ACTIVE", "VALID_INACTIVE"]
ID_PREFIX = {"AUTO_CORRECT": "C", "MANUAL_REVIEW": "M", "UNKNOWN": "U",
             "VALID_ACTIVE": "VA", "VALID_INACTIVE": "VI"}

FIELDS = [
    "label_id", "stratum", "place_id", "place_name", "place_status", "reason", "distance_m",
    "stored_district", "road_address", "lot_address",
    "old_latitude", "old_longitude", "old_address_by_kakao", "old_map",
    "new_latitude", "new_longitude", "new_address_by_kakao", "new_map",
    "label_old_coord", "label_new_coord", "label_note",
    "stratum_size", "stratum_sample_size",
]


def read_csv(path: Path) -> list[dict[str, str]]:  # .csv와 .csv.gz를 같은 방식으로 읽는다
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def kakao_map_link(name: str, lat: str, lng: str) -> str:  # 카카오맵에서 해당 좌표에 핀을 꽂아 여는 링크
    if not lat or not lng:
        return ""
    return f"https://map.kakao.com/link/map/{quote(name)},{lat},{lng}"


def load_population(raw_dir: Path) -> list[dict[str, str]]:  # 검사 결과 전체에 장소 정보와 층 이름을 붙인다
    validations = read_csv(raw_dir / "place_coordinate_validations.csv.gz")
    if len(validations) != POPULATION_SIZE:
        raise SystemExit(f"검사 결과가 {POPULATION_SIZE:,}곳이 아니라 {len(validations):,}곳입니다")

    places = {r["id"]: r for r in read_csv(raw_dir / "places.csv.gz")}
    districts = {r["id"]: r["name"] for r in read_csv(raw_dir / "regions.csv.gz")}
    classified = {r["id"]: r for r in read_csv(CLASSIFIED)}

    invalid_ids = {v["place_id"] for v in validations if v["status"] == "INVALID"}
    if invalid_ids != set(classified):
        raise SystemExit("DB의 INVALID 장소와 coordinate_correction_classified.csv의 장소가 다릅니다")

    rows = []
    for v in validations:
        p = places[v["place_id"]]
        c = classified.get(v["place_id"])
        if v["status"] == "INVALID":
            stratum = c["correction_decision"]
        elif v["status"] == "VALID":
            stratum = f"VALID_{p['status']}"
        else:
            stratum = v["status"]
        rows.append({
            "place_id": v["place_id"],
            "stratum": stratum,
            "place": p,
            # pandas export라 빈칸이 섞인 정수 칸이 "12.0"처럼 저장돼 있다
            "district": districts.get(p["district_region_id"].removesuffix(".0"), ""),
            "validation": v,
            "classified": c,
        })
    return rows


def to_label_row(label_id: str, r: dict) -> dict[str, object]:  # 한 장소를 채점용 한 줄로 바꾼다 (label_ 칸은 빈칸)
    p, v, c = r["place"], r["validation"], r["classified"]
    name = p["name"]
    out = {
        "label_id": label_id,
        "stratum": r[STRATUM],
        "place_id": r["place_id"],
        "place_name": name,
        "place_status": p["status"],
        "stored_district": r["district"],
        "road_address": p["road_address"],
        "lot_address": p["lot_address"],
        "label_old_coord": "",
        "label_new_coord": "",
        "label_note": "",
        "stratum_size": r[STRATUM_SIZE],
        "stratum_sample_size": r[STRATUM_K],
    }
    if c:  # INVALID: 자동 수정 분류 파일에 카카오 조회 결과와 수정 좌표가 있다
        old_addr = c["reverse_road_address"] or c["reverse_lot_address"]
        new_addr = c["forward_road_address"] or c["forward_address"]
        out.update({
            "reason": c["reason"],
            "distance_m": f"{float(c['distance_m']):.1f}" if c["distance_m"] else "",
            "old_latitude": c["old_latitude"],
            "old_longitude": c["old_longitude"],
            "old_address_by_kakao": old_addr or "(카카오 결과 없음)",
            "new_latitude": c["new_latitude"],
            "new_longitude": c["new_longitude"],
            "new_address_by_kakao": new_addr or ("" if c["new_latitude"] else "(수정 좌표 없음)"),
        })
    else:  # VALID, UNKNOWN: 검사 당시 좌표 하나뿐이다
        out.update({
            "reason": v["reason"],
            "distance_m": "",
            "old_latitude": v["latitude"],
            "old_longitude": v["longitude"],
            "old_address_by_kakao": "(조회 안 함)",
            "new_latitude": "",
            "new_longitude": "",
            "new_address_by_kakao": "(수정 대상 아님)",
        })
    out["old_map"] = kakao_map_link(name + " (원래)", out["old_latitude"], out["old_longitude"])
    out["new_map"] = kakao_map_link(name + " (수정)", out["new_latitude"], out["new_longitude"])
    return out


def sheet_order(sample: list[dict]) -> list[tuple[str, dict]]:  # 층 순서대로 놓고 번호를 붙인다. 수정된 층은 많이 움직인 것부터
    def by_distance(r: dict) -> tuple[float, int]:  # 많이 움직인 순, 같으면 place_id 순
        c = r["classified"]
        d = float(c["distance_m"]) if c and c["distance_m"] else -1.0
        return (-d, int(r["place_id"]))

    ordered = []
    for name in STRATUM_ORDER:
        members = [r for r in sample if r[STRATUM] == name]
        if name in ("AUTO_CORRECT", "MANUAL_REVIEW"):
            members.sort(key=by_distance)
        width = 3 if len(ID_PREFIX[name]) == 1 else 2
        ordered += [(f"{ID_PREFIX[name]}{i:0{width}d}", r) for i, r in enumerate(members, start=1)]
    return ordered


def main() -> None:  # 읽기 → 층별 추출 → 정렬 → CSV 저장 (기존 파일은 --force 없이 덮어쓰지 않음)
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR, help="DB 스냅샷 폴더")
    ap.add_argument("--force", action="store_true", help="채점 중인 CSV를 덮어쓴다")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--out", type=Path, default=OUT, help="저장 위치 (재현 확인용)")
    args = ap.parse_args()

    refuse_overwrite(args.out, args.force)
    sample = stratified_sample(
        load_population(args.raw_dir),
        stratum_of=lambda r: r["stratum"],
        allocation=ALLOCATION,
        seed=args.seed,
        sort_key=lambda r: int(r["place_id"]),
        shuffle=False,  # 층별로 모아서 보여준다. VALID 층 안의 순서는 이미 무작위다
    )
    for name, size in EXPECTED_FULL_STRATA.items():
        actual = next(r[STRATUM_SIZE] for r in sample if r[STRATUM] == name)
        if actual != size:
            raise SystemExit(f"{name} 층이 {size}곳이 아니라 {actual}곳입니다")

    n = write_sheet(args.out, FIELDS, (to_label_row(i, r) for i, r in sheet_order(sample)))
    print(f"{n}건 -> {args.out}")
    for name, count in stratum_counts(sample).items():
        size = next(r[STRATUM_SIZE] for r in sample if r[STRATUM] == name)
        print(f"  {name:16s} {count:>3d} / {size:,}")


if __name__ == "__main__":
    main()
