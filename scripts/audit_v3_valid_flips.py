import math
import os
import re
from pathlib import Path

import pandas as pd
import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]

REVIEW = ROOT / "coordinate_validation_v3_geocoding_review.csv"
HISTORY = ROOT / "invalid_coordinate_correction_review.csv"
BOUNDARY = ROOT / "coordinate_corrected_but_still_invalid.csv"

OUTPUT = ROOT / "v3_valid_flip_audit.csv"


def norm(value):
    if value is None or pd.isna(value):
        return None

    value = str(value).strip()

    value = value.replace("서울특별시", "서울")
    value = value.replace("서울시", "서울")

    value = re.sub(r"\s+", " ", value)

    return value.strip()


def norm_without_underground(value):
    value = norm(value)

    if not value:
        return None

    value = re.sub(
        r"\s+지하\s+",
        " ",
        value,
    )

    return value


def haversine_m(lat1, lon1, lat2, lon2):
    if any(
        x is None or pd.isna(x)
        for x in (lat1, lon1, lat2, lon2)
    ):
        return None

    R = 6371000.0

    p1 = math.radians(float(lat1))
    p2 = math.radians(float(lat2))

    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))

    a = (
        math.sin(dp / 2) ** 2
        + math.cos(p1)
        * math.cos(p2)
        * math.sin(dl / 2) ** 2
    )

    return 2 * R * math.atan2(
        math.sqrt(a),
        math.sqrt(1 - a),
    )


def same_coord(a, b, tol=1e-6):
    if a is None or b is None:
        return False

    if pd.isna(a) or pd.isna(b):
        return False

    return abs(float(a) - float(b)) <= tol


def classify_match(row):
    db_road = norm(row.get("road_address"))
    db_lot = norm(row.get("lot_address"))

    rev_road = norm(row.get("reverse_road_address"))
    rev_lot = norm(row.get("reverse_lot_address"))

    match_type = row.get("reverse_match_type")

    # 가장 강한 경우: reverse 결과와 DB 주소 문자열 자체가 동일
    if db_road and rev_road and db_road == rev_road:
        return "EXACT_ROAD"

    if db_lot and rev_lot and db_lot == rev_lot:
        return "EXACT_LOT"

    # '지하' 표기만 차이
    if (
        db_road
        and rev_road
        and norm_without_underground(db_road)
        == norm_without_underground(rev_road)
    ):
        return "UNDERGROUND_ROAD_VARIANT"

    if match_type == "ROAD_SIGNATURE":
        return "ROAD_SIGNATURE"

    if match_type == "LOT_SIGNATURE":
        return "LOT_SIGNATURE"

    return "OTHER"


def load_boundary_ids():
    if not BOUNDARY.exists():
        return set()

    df = pd.read_csv(BOUNDARY)

    for col in ("place_id", "id"):
        if col in df.columns:
            return set(
                int(x)
                for x in df[col].dropna()
            )

    return set()


def main():
    if not REVIEW.exists():
        raise RuntimeError(
            "coordinate_validation_v3_geocoding_review.csv not found. "
            "Run regression_test_pre_correction_v3.py first."
        )

    if not HISTORY.exists():
        raise RuntimeError(
            "invalid_coordinate_correction_review.csv not found."
        )

    review = pd.read_csv(REVIEW)
    history = pd.read_csv(HISTORY)

    # 회귀실험에서 old 좌표로 돌렸을 때
    # 현재 V3가 새롭게 VALID 처리한 대상
    valid = review[
        (review["status"] == "VALID")
        & (
            review["reason"]
            == "BOUNDARY_SOURCE_CONFLICT"
        )
    ].copy()

    history = history.rename(
        columns={
            "id": "place_id",
        }
    )

    history_cols = [
        "place_id",
        "old_latitude",
        "old_longitude",
        "new_latitude",
        "new_longitude",
    ]

    valid = valid.merge(
        history[history_cols],
        on="place_id",
        how="inner",
    )

    boundary_ids = load_boundary_ids()

    # --------------------------------------------------------
    # 현재 DB가 old/new 중 무엇을 사용 중인지 확인
    # READ ONLY
    # --------------------------------------------------------

    load_dotenv(ROOT / ".env")

    db_url = (
        os.getenv("DIRECT_URL")
        or os.getenv("DATABASE_URL")
    )

    current = {}

    if db_url:
        with psycopg.connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        id,
                        latitude,
                        longitude
                    FROM places
                    WHERE id = ANY(%s)
                    """,
                    (
                        [
                            int(x)
                            for x
                            in valid["place_id"].tolist()
                        ],
                    ),
                )

                for pid, lat, lon in cur.fetchall():
                    current[int(pid)] = (
                        lat,
                        lon,
                    )

    group = []
    current_state = []
    distances = []
    match_categories = []

    for _, row in valid.iterrows():
        pid = int(row["place_id"])

        if pid in boundary_ids:
            group.append(
                "HISTORICAL_BOUNDARY_70"
            )
        else:
            old_lat = row["old_latitude"]
            old_lon = row["old_longitude"]

            new_lat = row["new_latitude"]
            new_lon = row["new_longitude"]

            cur = current.get(pid)

            if (
                cur
                and same_coord(cur[0], new_lat)
                and same_coord(cur[1], new_lon)
            ):
                group.append(
                    "HISTORICAL_CORRECTION_STILL_NEW"
                )
            else:
                group.append(
                    "HISTORICAL_RESTORED_OTHER"
                )

        cur = current.get(pid)

        if not cur:
            current_state.append(
                "UNKNOWN"
            )

        elif (
            same_coord(
                cur[0],
                row["new_latitude"],
            )
            and
            same_coord(
                cur[1],
                row["new_longitude"],
            )
        ):
            current_state.append(
                "NEW"
            )

        elif (
            same_coord(
                cur[0],
                row["old_latitude"],
            )
            and
            same_coord(
                cur[1],
                row["old_longitude"],
            )
        ):
            current_state.append(
                "OLD"
            )

        else:
            current_state.append(
                "OTHER"
            )

        distances.append(
            haversine_m(
                row["old_latitude"],
                row["old_longitude"],
                row["new_latitude"],
                row["new_longitude"],
            )
        )

        match_categories.append(
            classify_match(row)
        )

    valid["historical_group"] = group
    valid["current_coordinate_state"] = (
        current_state
    )

    valid["old_to_new_distance_m"] = (
        distances
    )

    valid["v3_match_category"] = (
        match_categories
    )

    # --------------------------------------------------------
    # 검토용 flag
    #
    # '잘못됐다'는 판정이 아니라,
    # 자세히 볼 가치가 있는 유형만 표시.
    # --------------------------------------------------------

    valid["needs_review"] = (
        valid["v3_match_category"].isin(
            [
                "ROAD_SIGNATURE",
                "LOT_SIGNATURE",
                "OTHER",
            ]
        )
    )

    columns = [
        "place_id",
        "place_name",

        "historical_group",
        "current_coordinate_state",

        "old_latitude",
        "old_longitude",
        "new_latitude",
        "new_longitude",
        "old_to_new_distance_m",

        "expected_region_name",
        "matched_region_name",

        "road_address",
        "lot_address",

        "reverse_road_address",
        "reverse_lot_address",
        "reverse_match_type",

        "v3_match_category",
        "needs_review",
    ]

    valid = valid[columns].sort_values(
        [
            "needs_review",
            "historical_group",
            "old_to_new_distance_m",
        ],
        ascending=[
            False,
            True,
            False,
        ],
    )

    valid.to_csv(
        OUTPUT,
        index=False,
        encoding="utf-8-sig",
    )

    print(
        "======================================"
    )
    print(
        "V3 VALID-FLIP AUDIT"
    )
    print(
        "======================================"
    )

    print(
        "\nTOTAL CURRENT-V3 VALID:",
        len(valid),
    )

    print(
        "\n===== HISTORICAL GROUP ====="
    )

    print(
        valid[
            "historical_group"
        ]
        .value_counts()
        .to_string()
    )

    print(
        "\n===== WHY V3 ACCEPTED THEM ====="
    )

    print(
        valid[
            "v3_match_category"
        ]
        .value_counts()
        .to_string()
    )

    print(
        "\n===== REVERSE MATCH TYPE ====="
    )

    print(
        valid[
            "reverse_match_type"
        ]
        .fillna("NONE")
        .value_counts()
        .to_string()
    )

    print(
        "\n===== CURRENT COORDINATE STATE ====="
    )

    print(
        valid[
            "current_coordinate_state"
        ]
        .value_counts()
        .to_string()
    )

    print(
        "\n===== OLD -> NEW DISTANCE ====="
    )

    d = valid[
        "old_to_new_distance_m"
    ].dropna()

    if len(d):
        print(
            f"min    = {d.min():.3f} m"
        )
        print(
            f"median = {d.median():.3f} m"
        )
        print(
            f"mean   = {d.mean():.3f} m"
        )
        print(
            f"max    = {d.max():.3f} m"
        )

    suspicious = valid[
        valid["needs_review"]
    ]

    print(
        "\n===== NEEDS REVIEW ====="
    )

    print(
        "count =",
        len(suspicious),
    )

    if len(suspicious):
        print(
            suspicious[
                [
                    "place_id",
                    "place_name",
                    "historical_group",
                    "old_to_new_distance_m",
                    "road_address",
                    "reverse_road_address",
                    "lot_address",
                    "reverse_lot_address",
                    "reverse_match_type",
                    "v3_match_category",
                ]
            ].to_string(
                index=False
            )
        )

    print(
        "\n===== LARGEST OLD -> NEW MOVES ====="
    )

    print(
        valid.nlargest(
            20,
            "old_to_new_distance_m",
        )[
            [
                "place_id",
                "place_name",
                "historical_group",
                "old_to_new_distance_m",
                "road_address",
                "reverse_road_address",
                "v3_match_category",
            ]
        ].to_string(
            index=False
        )
    )

    print(
        "\n===== HISTORICAL NEW-10 THAT V3 NOW ACCEPTS OLD ====="
    )

    old_valid_new10 = valid[
        valid["historical_group"]
        == "HISTORICAL_CORRECTION_STILL_NEW"
    ]

    if old_valid_new10.empty:
        print("(none)")
    else:
        print(
            old_valid_new10[
                [
                    "place_id",
                    "place_name",
                    "old_to_new_distance_m",
                    "road_address",
                    "reverse_road_address",
                    "lot_address",
                    "reverse_lot_address",
                    "reverse_match_type",
                    "v3_match_category",
                ]
            ].to_string(
                index=False
            )
        )

    print(
        "\nCSV:",
        OUTPUT,
    )

    print(
        "\nREAD ONLY - DB unchanged."
    )


if __name__ == "__main__":
    main()
