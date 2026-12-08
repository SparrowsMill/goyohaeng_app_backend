import argparse
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pandas as pd
import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]

REVIEW_CSV = (
    ROOT
    / "coordinate_validation_v3_geocoding_review.csv"
)

OUTPUT_CSV = (
    ROOT
    / "coordinate_repair_v3_candidates.csv"
)

KAKAO_ADDRESS_URL = (
    "https://dapi.kakao.com/v2/local/search/address.json"
)

KAKAO_REVERSE_URL = (
    "https://dapi.kakao.com/v2/local/geo/coord2address.json"
)

KAKAO_KEYWORD_URL = (
    "https://dapi.kakao.com/v2/local/search/keyword.json"
)

SLEEP_SECONDS = 0.05


# ============================================================
# ENV / HTTP
# ============================================================

def load_env():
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

    return db_url, kakao_key


def kakao_get(
    url,
    params,
    kakao_key,
):
    query = urllib.parse.urlencode(params)

    req = urllib.request.Request(
        f"{url}?{query}",
        headers={
            "Authorization":
                f"KakaoAK {kakao_key}",
        },
    )

    with urllib.request.urlopen(
        req,
        timeout=15,
    ) as response:
        payload = json.loads(
            response.read().decode("utf-8")
        )

    time.sleep(SLEEP_SECONDS)

    return payload


# ============================================================
# ADDRESS NORMALIZATION
# ============================================================

def normalize_text(value):
    if value is None:
        return None

    if isinstance(value, float) and pd.isna(value):
        return None

    value = str(value).strip()

    if not value:
        return None

    value = value.replace(
        "서울특별시",
        "서울",
    )

    value = value.replace(
        "서울시",
        "서울",
    )

    value = re.sub(
        r"\s+",
        " ",
        value,
    ).strip()

    return value


def search_address_text(value):
    """
    Kakao address API 검색용.

    괄호의 건물명/법정동 설명 및
    도로명 번호 이후의 상세 건물명을 제거한다.
    """

    value = normalize_text(value)

    if not value:
        return None

    value = re.sub(
        r"\s*\([^)]*\)",
        "",
        value,
    )

    value = re.sub(
        r"\s+",
        " ",
        value,
    ).strip()

    # 도로명 주소라면 건물번호까지만 사용.
    road = re.search(
        r"^(.*?"
        r"(?:대로|로|길)"
        r"\s+"
        r"(?:지하\s+)?"
        r"\d+(?:-\d+)?)"
        r"(?:\s|$)",
        value,
    )

    if road:
        return road.group(1).strip()

    return value


def road_signature(address):
    value = normalize_text(address)

    if not value:
        return None

    match = re.search(
        r"([가-힣A-Za-z0-9·.\-]+"
        r"(?:대로|로|길))"
        r"\s+"
        r"(?:지하\s+)?"
        r"(\d+(?:-\d+)?)"
        r"(?:\s|$)",
        value,
    )

    if not match:
        return None

    return (
        match.group(1),
        match.group(2),
    )


def lot_signature(address):
    value = normalize_text(address)

    if not value:
        return None

    match = re.search(
        r"([가-힣0-9]+(?:동|가|읍|면|리))"
        r"\s+"
        r"(산\s*)?"
        r"(\d+(?:-\d+)?)"
        r"(?:\s|$)",
        value,
    )

    if not match:
        return None

    return (
        match.group(1),
        bool(match.group(2)),
        match.group(3),
    )


def addresses_match(
    db_road,
    db_lot,
    actual_road,
    actual_lot,
):
    """
    후보 좌표의 reverse 주소가
    DB 주소와 같은 위치인지 확인한다.
    """

    db_road_sig = road_signature(db_road)
    actual_road_sig = road_signature(
        actual_road
    )

    if (
        db_road_sig
        and actual_road_sig
        and db_road_sig == actual_road_sig
    ):
        return True, "ROAD_SIGNATURE"

    db_lot_sig = lot_signature(db_lot)
    actual_lot_sig = lot_signature(
        actual_lot
    )

    if (
        db_lot_sig
        and actual_lot_sig
        and db_lot_sig == actual_lot_sig
    ):
        return True, "LOT_SIGNATURE"

    # 정확한 번호가 없는 동/가 단위 주소 대응.
    # 예: "서울 중구 충무로4가"
    for db_address in (
        db_road,
        db_lot,
    ):
        db_norm = normalize_text(
            db_address
        )

        if not db_norm:
            continue

        has_number = bool(
            re.search(
                r"\d",
                db_norm,
            )
        )

        if has_number:
            continue

        for actual in (
            actual_road,
            actual_lot,
        ):
            actual_norm = normalize_text(
                actual
            )

            if (
                actual_norm
                and actual_norm.startswith(
                    db_norm
                )
            ):
                return (
                    True,
                    "COARSE_ADDRESS_PREFIX",
                )

    return False, None


def normalize_name(value):
    if not value:
        return ""

    return re.sub(
        r"[^0-9A-Za-z가-힣]",
        "",
        str(value).lower(),
    )


def names_compatible(
    expected,
    actual,
):
    a = normalize_name(expected)
    b = normalize_name(actual)

    if not a or not b:
        return False

    return (
        a == b
        or a in b
        or b in a
    )


# ============================================================
# REVERSE
# ============================================================

def reverse_address(
    latitude,
    longitude,
    kakao_key,
):
    try:
        payload = kakao_get(
            KAKAO_REVERSE_URL,
            {
                "x": longitude,
                "y": latitude,
            },
            kakao_key,
        )

    except Exception as exc:
        return {
            "ok": False,
            "road": None,
            "lot": None,
            "error":
                f"{type(exc).__name__}: {exc}",
        }

    docs = payload.get(
        "documents",
        []
    )

    if not docs:
        return {
            "ok": True,
            "road": None,
            "lot": None,
            "error": None,
        }

    doc = docs[0]

    road = (
        doc.get("road_address")
        or {}
    )

    lot = (
        doc.get("address")
        or {}
    )

    return {
        "ok": True,
        "road":
            road.get("address_name"),
        "lot":
            lot.get("address_name"),
        "error": None,
    }


# ============================================================
# 후보 검증
# ============================================================

def verify_candidate(
    candidate,
    place,
    kakao_key,
):
    latitude = candidate.get(
        "latitude"
    )

    longitude = candidate.get(
        "longitude"
    )

    reverse = reverse_address(
        latitude,
        longitude,
        kakao_key,
    )

    if not reverse["ok"]:
        return {
            "verified": False,
            "reason":
                "CANDIDATE_REVERSE_API_ERROR",
            "reverse_road": None,
            "reverse_lot": None,
            "match_type": None,
        }

    matched, match_type = (
        addresses_match(
            place["road_address"],
            place["lot_address"],
            reverse["road"],
            reverse["lot"],
        )
    )

    if not matched:
        return {
            "verified": False,
            "reason":
                "CANDIDATE_ADDRESS_MISMATCH",
            "reverse_road":
                reverse["road"],
            "reverse_lot":
                reverse["lot"],
            "match_type": None,
        }

    return {
        "verified": True,
        "reason": "VERIFIED",
        "reverse_road":
            reverse["road"],
        "reverse_lot":
            reverse["lot"],
        "match_type":
            match_type,
    }


# ============================================================
# ADDRESS GEOCODING
# ============================================================

def address_candidates(
    place,
    kakao_key,
):
    attempts = []

    for method, raw in (
        (
            "ROAD",
            place["road_address"],
        ),
        (
            "LOT",
            place["lot_address"],
        ),
    ):
        query = search_address_text(
            raw
        )

        if (
            query
            and query not in
            [x[1] for x in attempts]
        ):
            attempts.append(
                (
                    f"ADDRESS_{method}",
                    query,
                )
            )

    for method, query in attempts:
        try:
            payload = kakao_get(
                KAKAO_ADDRESS_URL,
                {
                    "query": query,
                },
                kakao_key,
            )

        except Exception:
            continue

        for doc in payload.get(
            "documents",
            []
        ):
            x = doc.get("x")
            y = doc.get("y")

            if x is None or y is None:
                continue

            yield {
                "source": method,
                "query": query,
                "latitude":
                    float(y),
                "longitude":
                    float(x),
            }


# ============================================================
# KEYWORD FALLBACK
# ============================================================

def keyword_candidates(
    place,
    kakao_key,
):
    name = str(
        place["place_name"]
    ).strip()

    road = search_address_text(
        place["road_address"]
    )

    lot = search_address_text(
        place["lot_address"]
    )

    queries = []

    for query in (
        f"{name} {road}"
        if road else None,

        f"{name} {lot}"
        if lot else None,

        f"{name} 서울",

        name,
    ):
        if (
            query
            and query not in queries
        ):
            queries.append(query)

    for query in queries:
        try:
            payload = kakao_get(
                KAKAO_KEYWORD_URL,
                {
                    "query": query,
                    "size": 15,
                },
                kakao_key,
            )

        except Exception:
            continue

        for doc in payload.get(
            "documents",
            []
        ):
            result_name = doc.get(
                "place_name"
            )

            # keyword fallback은 장소명도 맞아야 한다.
            if not names_compatible(
                name,
                result_name,
            ):
                continue

            x = doc.get("x")
            y = doc.get("y")

            if x is None or y is None:
                continue

            yield {
                "source":
                    "KEYWORD_PLACE",
                "query":
                    query,
                "result_place_name":
                    result_name,
                "latitude":
                    float(y),
                "longitude":
                    float(x),
            }


# ============================================================
# REPAIR
# ============================================================

def find_verified_repair(
    place,
    kakao_key,
):
    # 1순위: 주소 → 좌표
    for candidate in address_candidates(
        place,
        kakao_key,
    ):
        check = verify_candidate(
            candidate,
            place,
            kakao_key,
        )

        if check["verified"]:
            return (
                candidate,
                check,
            )

    # 2순위: 장소명 keyword fallback
    for candidate in keyword_candidates(
        place,
        kakao_key,
    ):
        check = verify_candidate(
            candidate,
            place,
            kakao_key,
        )

        if check["verified"]:
            return (
                candidate,
                check,
            )

    return None, None


def load_invalid_rows():
    if not REVIEW_CSV.exists():
        raise RuntimeError(
            "Run validate_place_coordinates.py "
            "dry-run first."
        )

    df = pd.read_csv(
        REVIEW_CSV
    )

    invalid = df[
        df["status"] == "INVALID"
    ].copy()

    return invalid


def load_live_places(
    conn,
    place_ids,
):
    if not place_ids:
        return {}

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                id,
                name,
                road_address,
                lot_address,
                latitude,
                longitude
            FROM places
            WHERE id = ANY(%s)
            ORDER BY id
            """,
            (
                list(place_ids),
            ),
        )

        rows = cur.fetchall()

    result = {}

    for (
        place_id,
        name,
        road_address,
        lot_address,
        latitude,
        longitude,
    ) in rows:

        result[int(place_id)] = {
            "place_id":
                int(place_id),

            "place_name":
                name,

            "road_address":
                road_address,

            "lot_address":
                lot_address,

            "old_latitude":
                float(latitude)
                if latitude is not None
                else None,

            "old_longitude":
                float(longitude)
                if longitude is not None
                else None,
        }

    return result


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Update places coordinates "
            "for verified repairs only"
        ),
    )

    args = parser.parse_args()

    db_url, kakao_key = load_env()

    invalid = load_invalid_rows()

    print(
        "INVALID rows:",
        len(invalid),
    )

    if invalid.empty:
        print(
            "Nothing to repair."
        )
        return

    place_ids = [
        int(x)
        for x in invalid[
            "place_id"
        ].tolist()
    ]

    reports = []

    with psycopg.connect(
        db_url
    ) as conn:

        places = load_live_places(
            conn,
            place_ids,
        )

        for place_id in place_ids:
            place = places.get(
                place_id
            )

            if not place:
                continue

            original_reason = (
                invalid.loc[
                    invalid[
                        "place_id"
                    ] == place_id,
                    "reason",
                ]
                .iloc[0]
            )

            candidate, check = (
                find_verified_repair(
                    place,
                    kakao_key,
                )
            )

            if (
                candidate is not None
                and check is not None
            ):
                repair_status = (
                    "SAFE_TO_APPLY"
                )

                new_latitude = (
                    candidate[
                        "latitude"
                    ]
                )

                new_longitude = (
                    candidate[
                        "longitude"
                    ]
                )

                source = (
                    candidate[
                        "source"
                    ]
                )

                query = (
                    candidate[
                        "query"
                    ]
                )

                reverse_road = (
                    check[
                        "reverse_road"
                    ]
                )

                reverse_lot = (
                    check[
                        "reverse_lot"
                    ]
                )

                match_type = (
                    check[
                        "match_type"
                    ]
                )

            else:
                repair_status = (
                    "UNRESOLVED"
                )

                new_latitude = None
                new_longitude = None
                source = None
                query = None
                reverse_road = None
                reverse_lot = None
                match_type = None

            reports.append({
                "place_id":
                    place_id,

                "place_name":
                    place[
                        "place_name"
                    ],

                "original_reason":
                    original_reason,

                "old_latitude":
                    place[
                        "old_latitude"
                    ],

                "old_longitude":
                    place[
                        "old_longitude"
                    ],

                "road_address":
                    place[
                        "road_address"
                    ],

                "lot_address":
                    place[
                        "lot_address"
                    ],

                "repair_status":
                    repair_status,

                "candidate_source":
                    source,

                "candidate_query":
                    query,

                "new_latitude":
                    new_latitude,

                "new_longitude":
                    new_longitude,

                "verified_reverse_road":
                    reverse_road,

                "verified_reverse_lot":
                    reverse_lot,

                "verified_match_type":
                    match_type,
            })

        report_df = pd.DataFrame(
            reports
        )

        report_df.to_csv(
            OUTPUT_CSV,
            index=False,
            encoding="utf-8-sig",
        )

        print(
            "\n===== REPAIR SUMMARY ====="
        )

        print(
            report_df[
                "repair_status"
            ]
            .value_counts()
            .to_string()
        )

        cols = [
            "place_id",
            "place_name",
            "original_reason",
            "old_latitude",
            "old_longitude",
            "repair_status",
            "candidate_source",
            "new_latitude",
            "new_longitude",
            "verified_reverse_road",
            "verified_reverse_lot",
            "verified_match_type",
        ]

        print(
            "\n===== REPAIR CANDIDATES ====="
        )

        print(
            report_df[
                cols
            ].to_string(
                index=False
            )
        )

        safe = report_df[
            report_df[
                "repair_status"
            ] == "SAFE_TO_APPLY"
        ]

        print(
            "\nSAFE_TO_APPLY:",
            len(safe),
        )

        print(
            "UNRESOLVED:",
            len(report_df)
            - len(safe),
        )

        print(
            "\nReport:",
            OUTPUT_CSV,
        )

        if not args.apply:
            print(
                "\nDRY RUN ONLY - "
                "DB unchanged."
            )

            conn.rollback()
            return

        # ====================================================
        # APPLY
        # ====================================================

        print(
            "\n*** APPLY MODE ***"
        )

        with conn.cursor() as cur:
            for _, row in safe.iterrows():
                place_id = int(
                    row["place_id"]
                )

                new_lat = float(
                    row["new_latitude"]
                )

                new_lon = float(
                    row["new_longitude"]
                )

                old_lat = (
                    float(
                        row[
                            "old_latitude"
                        ]
                    )
                    if pd.notna(
                        row[
                            "old_latitude"
                        ]
                    )
                    else None
                )

                old_lon = (
                    float(
                        row[
                            "old_longitude"
                        ]
                    )
                    if pd.notna(
                        row[
                            "old_longitude"
                        ]
                    )
                    else None
                )

                # optimistic concurrency:
                # dry-run에서 본 기존 좌표가 그대로일 때만 수정
                cur.execute(
                    """
                    UPDATE places
                    SET
                        latitude = %s,
                        longitude = %s
                    WHERE id = %s
                      AND latitude IS NOT DISTINCT FROM %s
                      AND longitude IS NOT DISTINCT FROM %s
                    """,
                    (
                        new_lat,
                        new_lon,
                        place_id,
                        old_lat,
                        old_lon,
                    ),
                )

                if cur.rowcount != 1:
                    raise RuntimeError(
                        "Coordinate changed during repair "
                        f"for place_id={place_id}. "
                        "Rolling back."
                    )

        conn.commit()

        print(
            "Applied:",
            len(safe),
        )

        print(
            "UNRESOLVED left unchanged:",
            len(report_df)
            - len(safe),
        )

        print(
            "Done."
        )


if __name__ == "__main__":
    main()
