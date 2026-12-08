import argparse
import os
import re
import time
from pathlib import Path

import pandas as pd
import psycopg
import requests
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]

REVIEW = ROOT / "coordinate_validation_v3_geocoding_review.csv"

KAKAO_REVERSE_URL = (
    "https://dapi.kakao.com/v2/local/geo/coord2address.json"
)

TOL = 1e-6


# ============================================================
# address normalization
# ============================================================

def clean(value):
    if value is None or pd.isna(value):
        return None

    value = str(value).strip()

    if not value:
        return None

    value = value.replace("서울특별시", "서울")
    value = value.replace("서울시", "서울")

    value = re.sub(r"\([^)]*\)", " ", value)
    value = re.sub(r"\s+", " ", value)

    return value.strip()


def road_signature(value):
    value = clean(value)

    if not value:
        return None

    # 지하 표기는 주소 identity 비교에서 무시
    value = re.sub(r"\s지하\s", " ", value)

    # 도로명 + 건물번호
    m = re.search(
        r"([가-힣0-9·.\-]+(?:로|길))\s+"
        r"(?:지하\s*)?"
        r"(\d+(?:-\d+)?)",
        value,
    )

    if not m:
        return None

    return (
        m.group(1),
        m.group(2),
    )


def lot_signature(value):
    value = clean(value)

    if not value:
        return None

    # 법정동 + 산 여부 + 번지
    m = re.search(
        r"([가-힣0-9]+(?:동|가|읍|면|리))\s+"
        r"(산\s*)?"
        r"(\d+(?:-\d+)?)",
        value,
    )

    if not m:
        return None

    return (
        m.group(1),
        bool(m.group(2)),
        m.group(3),
    )


def addresses_match(
    db_road,
    db_lot,
    reverse_road,
    reverse_lot,
):
    dr = road_signature(db_road)
    rr = road_signature(reverse_road)

    if dr and rr and dr == rr:
        return True, "ROAD_SIGNATURE"

    dl = lot_signature(db_lot)
    rl = lot_signature(reverse_lot)

    if dl and rl and dl == rl:
        return True, "LOT_SIGNATURE"

    return False, None


# ============================================================
# Kakao reverse
# ============================================================

def reverse_geocode(
    session,
    kakao_key,
    latitude,
    longitude,
):
    response = session.get(
        KAKAO_REVERSE_URL,
        headers={
            "Authorization": f"KakaoAK {kakao_key}",
        },
        params={
            "x": longitude,
            "y": latitude,
        },
        timeout=10,
    )

    response.raise_for_status()

    docs = response.json().get(
        "documents",
        []
    )

    if not docs:
        return None, None

    doc = docs[0]

    road = doc.get(
        "road_address"
    )

    address = doc.get(
        "address"
    )

    reverse_road = (
        road.get("address_name")
        if road
        else None
    )

    reverse_lot = (
        address.get("address_name")
        if address
        else None
    )

    return (
        reverse_road,
        reverse_lot,
    )


# ============================================================
# helpers
# ============================================================

def same(a, b):
    if a is None or b is None:
        return False

    return (
        abs(float(a) - float(b))
        <= TOL
    )


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually update verified coordinates",
    )

    parser.add_argument("--review-csv", type=Path, default=REVIEW)
    parser.add_argument("--strict-api-errors", action="store_true")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")

    db_url = (
        os.getenv("DIRECT_URL")
        or os.getenv("DATABASE_URL")
    )

    kakao_key = (
        os.getenv("KAKAO_REST_API_KEY")
        or os.getenv("KAKAO_API_KEY")
    )

    if not db_url:
        raise RuntimeError(
            "DIRECT_URL or DATABASE_URL not found"
        )

    if not kakao_key:
        raise RuntimeError(
            "KAKAO_REST_API_KEY or KAKAO_API_KEY not found"
        )

    if not args.review_csv.exists():
        raise RuntimeError(
            "Run validate_place_coordinates.py first."
        )

    review = pd.read_csv(args.review_csv)

    candidates = review[
        (review["status"] == "INVALID")
        & (
            review["reason"]
            == "COORDINATE_ADDRESS_MISMATCH"
        )
    ].copy()

    print(
        "===== VERIFIED V3 COORDINATE REPAIR ====="
    )

    print(
        "INVALID candidates:",
        len(candidates),
    )

    if candidates.empty:
        print("Nothing to repair.")
        return

    session = requests.Session()

    safe = []
    unresolved = []

    # --------------------------------------------------------
    # candidate coordinate 재검증
    # --------------------------------------------------------

    for _, row in candidates.iterrows():
        pid = int(row["place_id"])

        lat = row.get(
            "forward_latitude"
        )

        lon = row.get(
            "forward_longitude"
        )

        if pd.isna(lat) or pd.isna(lon):
            unresolved.append(
                (
                    pid,
                    "NO_FORWARD_COORDINATE",
                )
            )
            continue

        try:
            reverse_road, reverse_lot = (
                reverse_geocode(
                    session,
                    kakao_key,
                    float(lat),
                    float(lon),
                )
            )

        except Exception as e:
            if args.strict_api_errors:
                raise RuntimeError(f"Repair geocoding failed: place_id={pid}") from e
            unresolved.append(
                (
                    pid,
                    f"REVERSE_API_ERROR: {e}",
                )
            )
            continue

        matched, match_type = (
            addresses_match(
                row.get("road_address"),
                row.get("lot_address"),
                reverse_road,
                reverse_lot,
            )
        )

        if not matched:
            unresolved.append(
                (
                    pid,
                    "CANDIDATE_REVERSE_MISMATCH",
                )
            )

            continue

        safe.append(
            {
                "place_id": pid,
                "place_name": row.get(
                    "place_name"
                ),
                "old_latitude": float(row["latitude"]),
                "old_longitude": float(row["longitude"]),
                "road_address": row["road_address"] if pd.notna(row["road_address"]) else None,
                "lot_address": row["lot_address"] if pd.notna(row["lot_address"]) else None,
                "expected_region_id": int(row["expected_region_id"])
                if pd.notna(row["expected_region_id"]) else None,
                "new_latitude": float(lat),
                "new_longitude": float(lon),
                "reverse_road": reverse_road,
                "reverse_lot": reverse_lot,
                "match_type": match_type,
            }
        )

        time.sleep(0.05)

    with psycopg.connect(db_url) as conn:
        if safe:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM places WHERE id = ANY(%s::bigint[])"
                    " AND owner_locked_fields && ARRAY['latitude', 'longitude', 'roadAddress',"
                    " 'lotAddress', 'districtRegionId', 'road_address', 'lot_address',"
                    " 'district_region_id']::text[]",
                    ([item["place_id"] for item in safe],),
                )
                locked_ids = {row[0] for row in cur.fetchall()}
            unresolved.extend((pid, "OWNER_LOCKED_LOCATION") for pid in sorted(locked_ids))
            safe = [item for item in safe if item["place_id"] not in locked_ids]

        print(
            "\n===== SAFE TO APPLY ====="
        )

        for item in safe:
            print(
                item["place_id"],
                "|",
                item["place_name"],
                "|",
                (
                    item["old_latitude"],
                    item["old_longitude"],
                ),
                "->",
                (
                    item["new_latitude"],
                    item["new_longitude"],
                ),
                "|",
                item["match_type"],
            )

        print(
            "\nSAFE:",
            len(safe),
        )

        print(
            "UNRESOLVED:",
            len(unresolved),
        )

        if unresolved:
            print(
                "\n===== UNRESOLVED ====="
            )

            for row in unresolved:
                print(row)

        if not args.apply:
            print(
                "\nDRY RUN ONLY - DB unchanged."
            )
            conn.rollback()
            return

        # ----------------------------------------------------
        # apply
        # ----------------------------------------------------

        changed = 0

        with conn.cursor() as cur:

            for item in safe:
                pid = item["place_id"]

                old_lat = item[
                    "old_latitude"
                ]

                old_lon = item[
                    "old_longitude"
                ]

                new_lat = item[
                    "new_latitude"
                ]

                new_lon = item[
                    "new_longitude"
                ]

                # optimistic concurrency:
                # 우리가 검증했던 현재 좌표가
                # 그 사이 바뀌지 않았을 때만 update
                cur.execute(
                    """
                    UPDATE places
                    SET
                        latitude = %s,
                        longitude = %s
                    WHERE id = %s
                      AND ABS(latitude - %s) <= %s
                      AND ABS(longitude - %s) <= %s
                      AND road_address IS NOT DISTINCT FROM %s
                      AND lot_address IS NOT DISTINCT FROM %s
                      AND district_region_id IS NOT DISTINCT FROM %s
                      AND NOT (owner_locked_fields && ARRAY[
                        'latitude', 'longitude', 'roadAddress', 'lotAddress',
                        'districtRegionId', 'road_address', 'lot_address', 'district_region_id'
                      ]::text[])
                    """,
                    (
                        new_lat,
                        new_lon,
                        pid,
                        old_lat,
                        TOL,
                        old_lon,
                        TOL,
                        item["road_address"],
                        item["lot_address"],
                        item["expected_region_id"],
                    ),
                )

                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"Unexpected/concurrent change "
                        f"for place_id={pid}. "
                        "Rolling back."
                    )

                changed += 1

        conn.commit()

        print(
            "\nAPPLIED:",
            changed,
        )


if __name__ == "__main__":
    main()
