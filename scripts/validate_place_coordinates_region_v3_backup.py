import argparse
import json
import os
import re
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

import geopandas as gpd
import pandas as pd
import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]

SHAPEFILE = (
    ROOT
    / "scripts"
    / "data"
    / "seoul_district_boundary"
    / "DRL_DST_AS.shp"
)

VALIDATOR_VERSION = "SEOUL_GU_GEOCODE_V3"

REVIEW_CSV = (
    ROOT
    / "coordinate_validation_v3_geocoding_review.csv"
)

KAKAO_COORD2REGION_URL = (
    "https://dapi.kakao.com/v2/local/geo/"
    "coord2regioncode.json"
)

KAKAO_ADDRESS_URL = (
    "https://dapi.kakao.com/v2/local/search/"
    "address.json"
)

REQUEST_SLEEP_SECONDS = 0.05


# ============================================================
# ENV
# ============================================================

def load_env():
    load_dotenv(ROOT / ".env")

    db_url = (
        os.getenv("DIRECT_URL")
        or os.getenv("DATABASE_URL")
    )

    if not db_url:
        raise RuntimeError(
            "DIRECT_URL or DATABASE_URL not found"
        )

    kakao_key = (
        os.getenv("KAKAO_REST_API_KEY")
        or os.getenv("KAKAO_API_KEY")
    )

    if not kakao_key:
        raise RuntimeError(
            "KAKAO_REST_API_KEY or "
            "KAKAO_API_KEY not found"
        )

    return db_url, kakao_key


# ============================================================
# SHAPEFILE / DB
# ============================================================

def load_polygons():
    gdf = gpd.read_file(
        SHAPEFILE,
        encoding="cp949",
    )

    if len(gdf) != 25:
        raise RuntimeError(
            f"Expected 25 districts, "
            f"got {len(gdf)}"
        )

    if gdf.crs is None:
        raise RuntimeError(
            "Shapefile CRS is missing"
        )

    gdf = gdf.to_crs(
        epsg=4326
    )

    gdf["district_name"] = (
        gdf["HAD_NAM"]
        .astype(str)
        .str.strip()
    )

    return gdf[
        [
            "district_name",
            "geometry",
        ]
    ]


def load_regions(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                id,
                name
            FROM regions
            WHERE region_type = 'DISTRICT'
              AND parent_id = 1
            ORDER BY id
        """)

        rows = cur.fetchall()

    result = {
        str(name).strip(): int(region_id)
        for region_id, name in rows
    }

    if len(result) != 25:
        raise RuntimeError(
            f"Expected 25 DB districts, "
            f"got {len(result)}"
        )

    return result


def verify_region_mapping(
    polygons,
    region_by_name,
):
    polygon_names = set(
        polygons["district_name"]
    )

    db_names = set(
        region_by_name.keys()
    )

    only_polygon = sorted(
        polygon_names - db_names
    )

    only_db = sorted(
        db_names - polygon_names
    )

    if only_polygon or only_db:
        raise RuntimeError(
            "District mismatch\n"
            f"Only polygon: {only_polygon}\n"
            f"Only DB: {only_db}"
        )


def load_places(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                p.id,
                p.name,
                p.district_region_id,
                r.name AS district_name,
                p.latitude,
                p.longitude,
                p.road_address,
                p.lot_address
            FROM places p
            LEFT JOIN regions r
              ON r.id = p.district_region_id
            ORDER BY p.id
        """)

        rows = cur.fetchall()

        cols = [
            d.name
            for d in cur.description
        ]

    return pd.DataFrame(
        rows,
        columns=cols,
    )


# ============================================================
# ADDRESS PARSING
# ============================================================

def extract_address_district(
    road_address,
    lot_address,
):
    """
    주소에서 서울 자치구 추출.

    우선순위:
    1. road_address
    2. lot_address
    """

    pattern = re.compile(
        r"(?:서울특별시|서울시|서울)"
        r"\s*"
        r"([가-힣]+구)"
        r"(?:\s|$)"
    )

    for source_name, address in [
        ("ROAD", road_address),
        ("LOT", lot_address),
    ]:
        if (
            address is None
            or pd.isna(address)
        ):
            continue

        address = str(
            address
        ).strip()

        if not address:
            continue

        match = pattern.search(
            address
        )

        if match:
            return (
                match.group(1),
                source_name,
            )

    return None, None


def remove_parenthetical(
    address,
):
    if address is None:
        return None

    value = str(
        address
    ).strip()

    value = re.sub(
        r"\s*\([^)]*\)\s*",
        " ",
        value,
    )

    return re.sub(
        r"\s+",
        " ",
        value,
    ).strip()


def road_signature(
    address,
):
    """
    도로명주소의 핵심 구조만 비교.

    return:
    (district, road_name, building_no)

    예:
    서울특별시 강남구 강남대로 396
    -> ("강남구", "강남대로", "396")
    """

    if not address:
        return None

    district_match = re.search(
        r"(?:서울특별시|서울시|서울)"
        r"\s*"
        r"([가-힣]+구)"
        r"(?:\s|$)",
        str(address),
    )

    if not district_match:
        return None

    road_match = re.search(
        r"([가-힣A-Za-z0-9·.\-]+"
        r"(?:대로|로|길))"
        r"\s+"
        r"(?:지하\s+)?"
        r"(\d+(?:-\d+)?)"
        r"(?:\s|$)",
        str(address),
    )

    if not road_match:
        return None

    return (
        district_match.group(1),
        road_match.group(1),
        road_match.group(2),
    )


def normalize_address_text(
    address,
):
    if not address:
        return None

    value = remove_parenthetical(
        address
    )

    value = value.replace(
        "서울특별시",
        "서울",
    )

    value = value.replace(
        "서울시",
        "서울",
    )

    return re.sub(
        r"\s+",
        " ",
        value,
    ).strip()


# ============================================================
# KAKAO API
# ============================================================

def kakao_get(
    url,
    params,
    kakao_key,
):
    query = urllib.parse.urlencode(
        params
    )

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
            response
            .read()
            .decode("utf-8")
        )

    time.sleep(
        REQUEST_SLEEP_SECONDS
    )

    return payload


def reverse_geocode(
    longitude,
    latitude,
    kakao_key,
):
    """
    현재 좌표가 Kakao 기준 어느 자치구인지 조회.

    법정동(B)을 우선하고,
    없으면 행정동(H)을 사용.
    """

    try:
        payload = kakao_get(
            KAKAO_COORD2REGION_URL,
            {
                "x": longitude,
                "y": latitude,
            },
            kakao_key,
        )

    except Exception as exc:
        return {
            "ok": False,
            "district": None,
            "region_type": None,
            "error":
                f"{type(exc).__name__}: {exc}",
        }

    docs = payload.get(
        "documents",
        []
    )

    legal = next(
        (
            d
            for d in docs
            if d.get(
                "region_type"
            ) == "B"
        ),
        None,
    )

    admin = next(
        (
            d
            for d in docs
            if d.get(
                "region_type"
            ) == "H"
        ),
        None,
    )

    selected = (
        legal
        or admin
    )

    if selected is None:
        return {
            "ok": True,
            "district": None,
            "region_type": None,
            "error": None,
        }

    return {
        "ok": True,
        "district":
            selected.get(
                "region_2depth_name"
            ),
        "region_type":
            selected.get(
                "region_type"
            ),
        "error": None,
    }


def forward_geocode(
    road_address,
    lot_address,
    expected_district,
    kakao_key,
):
    """
    주소를 Kakao address API로 검색.

    매우 보수적으로 판정:
    - road address가 구조적으로 일치하거나
    - lot address가 정규화 후 정확히 일치해야
      confirmed=True
    """

    attempts = []

    def add_attempt(
        method,
        query,
        source,
    ):
        if not query:
            return

        query = str(
            query
        ).strip()

        if not query:
            return

        key = (
            method,
            query,
        )

        if any(
            (
                x["method"],
                x["query"],
            ) == key
            for x in attempts
        ):
            return

        attempts.append({
            "method": method,
            "query": query,
            "source": source,
        })

    add_attempt(
        "ROAD_ORIGINAL",
        road_address,
        "ROAD",
    )

    add_attempt(
        "ROAD_CLEANED",
        remove_parenthetical(
            road_address
        ),
        "ROAD",
    )

    add_attempt(
        "LOT_ORIGINAL",
        lot_address,
        "LOT",
    )

    add_attempt(
        "LOT_CLEANED",
        remove_parenthetical(
            lot_address
        ),
        "LOT",
    )

    road_sig_db = road_signature(
        road_address
    )

    lot_norm_db = (
        normalize_address_text(
            lot_address
        )
    )

    successful_unconfirmed = []

    for attempt in attempts:
        try:
            payload = kakao_get(
                KAKAO_ADDRESS_URL,
                {
                    "query":
                        attempt["query"],
                },
                kakao_key,
            )

        except Exception as exc:
            successful_unconfirmed.append({
                "method":
                    attempt["method"],
                "query":
                    attempt["query"],
                "api_error":
                    f"{type(exc).__name__}: {exc}",
            })

            continue

        documents = payload.get(
            "documents",
            []
        )

        if not documents:
            continue

        for doc in documents:
            road = (
                doc.get(
                    "road_address"
                )
                or {}
            )

            lot = (
                doc.get(
                    "address"
                )
                or {}
            )

            matched_road = (
                road.get(
                    "address_name"
                )
            )

            matched_lot = (
                lot.get(
                    "address_name"
                )
            )

            district = (
                road.get(
                    "region_2depth_name"
                )
                or lot.get(
                    "region_2depth_name"
                )
            )

            x = doc.get("x")
            y = doc.get("y")

            if (
                x is None
                or y is None
            ):
                continue

            confirmed = False
            match_type = None

            # --------------------------------------------
            # 도로명주소가 있으면 구조 비교를 우선
            # --------------------------------------------

            if (
                road_sig_db is not None
                and matched_road
            ):
                road_sig_kakao = (
                    road_signature(
                        matched_road
                    )
                )

                if (
                    road_sig_kakao
                    == road_sig_db
                ):
                    confirmed = True
                    match_type = (
                        "ROAD_SIGNATURE"
                    )

            # --------------------------------------------
            # 도로명 구조 비교가 불가능한 경우에만
            # lot address exact-normalized fallback
            # --------------------------------------------

            if (
                not confirmed
                and road_sig_db is None
                and lot_norm_db
                and matched_lot
            ):
                lot_norm_kakao = (
                    normalize_address_text(
                        matched_lot
                    )
                )

                if (
                    lot_norm_kakao
                    == lot_norm_db
                ):
                    confirmed = True
                    match_type = (
                        "LOT_NORMALIZED"
                    )

            result = {
                "ok": True,
                "confirmed":
                    confirmed,
                "method":
                    attempt["method"],
                "match_type":
                    match_type,
                "district":
                    district,
                "latitude":
                    float(y),
                "longitude":
                    float(x),
                "matched_road_address":
                    matched_road,
                "matched_lot_address":
                    matched_lot,
                "api_error":
                    None,
            }

            if (
                confirmed
                and district
                == expected_district
            ):
                return result

            successful_unconfirmed.append(
                result
            )

    # API 응답 자체가 있었지만
    # 충분히 확정할 수 없었던 경우
    if successful_unconfirmed:
        first = (
            successful_unconfirmed[0]
        )

        return {
            "ok": True,
            "confirmed": False,
            "method":
                first.get(
                    "method"
                ),
            "match_type": None,
            "district":
                first.get(
                    "district"
                ),
            "latitude":
                first.get(
                    "latitude"
                ),
            "longitude":
                first.get(
                    "longitude"
                ),
            "matched_road_address":
                first.get(
                    "matched_road_address"
                ),
            "matched_lot_address":
                first.get(
                    "matched_lot_address"
                ),
            "api_error":
                first.get(
                    "api_error"
                ),
        }

    return {
        "ok": True,
        "confirmed": False,
        "method": None,
        "match_type": None,
        "district": None,
        "latitude": None,
        "longitude": None,
        "matched_road_address": None,
        "matched_lot_address": None,
        "api_error": None,
    }


# ============================================================
# VALIDATION
# ============================================================

def build_results(
    places,
    polygons,
    region_by_name,
    kakao_key,
):
    results = []

    # --------------------------------------------------------
    # 좌표 있는 Place만 GeoDataFrame
    # --------------------------------------------------------

    usable = places[
        places["latitude"].notna()
        & places["longitude"].notna()
    ].copy()

    usable["latitude"] = (
        usable["latitude"]
        .astype(float)
    )

    usable["longitude"] = (
        usable["longitude"]
        .astype(float)
    )

    points = gpd.GeoDataFrame(
        usable,
        geometry=gpd.points_from_xy(
            usable["longitude"],
            usable["latitude"],
        ),
        crs="EPSG:4326",
    )

    joined = gpd.sjoin(
        points,
        polygons,
        how="left",
        predicate="intersects",
    )

    # place_id -> [(region_id, name), ...]
    matched_by_place = defaultdict(
        list
    )

    for _, row in joined.iterrows():
        matched_name = row.get(
            "district_name_right"
        )

        if pd.notna(
            matched_name
        ):
            matched_name = str(
                matched_name
            ).strip()

            matched_region_id = (
                region_by_name.get(
                    matched_name
                )
            )

            if (
                matched_region_id
                is not None
            ):
                matched_by_place[
                    int(row["id"])
                ].append(
                    (
                        matched_region_id,
                        matched_name,
                    )
                )

    geocode_candidate_count = 0

    # --------------------------------------------------------
    # A = address district
    # D = stored district
    # P = polygon district
    # R = reverse-geocoded district
    # F = forward-geocoded address/coord
    # --------------------------------------------------------

    for _, p in places.iterrows():
        place_id = int(
            p["id"]
        )

        stored_region_id = (
            int(
                p["district_region_id"]
            )
            if pd.notna(
                p["district_region_id"]
            )
            else None
        )

        stored_region_name = (
            str(
                p["district_name"]
            ).strip()
            if pd.notna(
                p["district_name"]
            )
            else None
        )

        latitude = (
            float(
                p["latitude"]
            )
            if pd.notna(
                p["latitude"]
            )
            else None
        )

        longitude = (
            float(
                p["longitude"]
            )
            if pd.notna(
                p["longitude"]
            )
            else None
        )

        (
            address_region_name,
            address_source,
        ) = extract_address_district(
            p["road_address"],
            p["lot_address"],
        )

        address_region_id = (
            region_by_name.get(
                address_region_name
            )
            if address_region_name
            is not None
            else None
        )

        matches = list(
            dict.fromkeys(
                matched_by_place.get(
                    place_id,
                    [],
                )
            )
        )

        matched_region_id = None
        matched_region_name = None

        if len(matches) == 1:
            (
                matched_region_id,
                matched_region_name,
            ) = matches[0]

        status = None
        reason = None

        verification_method = (
            "LOCAL_ONLY"
        )

        reverse_region_name = None
        reverse_region_type = None
        reverse_error = None

        forward_method = None
        forward_match_type = None
        forward_region_name = None
        forward_latitude = None
        forward_longitude = None
        forward_road_address = None
        forward_lot_address = None
        forward_error = None

        # ====================================================
        # 입력 부족
        # ====================================================

        if (
            latitude is None
            or longitude is None
        ):
            status = "UNKNOWN"
            reason = (
                "MISSING_COORDINATE"
            )

        elif stored_region_id is None:
            status = "UNKNOWN"
            reason = (
                "MISSING_DISTRICT"
            )

        elif address_region_id is None:
            status = "UNKNOWN"
            reason = (
                "UNPARSEABLE_ADDRESS_DISTRICT"
            )

        elif len(matches) > 1:
            status = "UNKNOWN"
            reason = "MULTIPLE_MATCH"

        else:
            a = address_region_id
            d = stored_region_id
            p_region = (
                matched_region_id
            )

            # =================================================
            # 1차 LOCAL에서 바로 확정 가능한 경우
            # =================================================

            # A = D = P
            if (
                p_region is not None
                and a == d == p_region
            ):
                status = "VALID"
                reason = None

            # A = P != D
            elif (
                p_region is not None
                and a == p_region
                and d != a
            ):
                status = "UNKNOWN"
                reason = (
                    "DISTRICT_METADATA_MISMATCH"
                )

            # D = P != A
            elif (
                p_region is not None
                and d == p_region
                and a != d
            ):
                status = "UNKNOWN"
                reason = (
                    "ADDRESS_MISMATCH"
                )

            # =================================================
            # A = D이고 polygon만 충돌
            #
            # 예:
            # A=강남구, D=강남구, P=서초구
            # 또는
            # A=송파구, D=송파구, P=None
            #
            # 여기서는 절대 바로 INVALID 처리하지 않는다.
            # =================================================

            elif a == d:
                geocode_candidate_count += 1

                verification_method = (
                    "LOCAL_PLUS_REVERSE"
                )

                reverse = (
                    reverse_geocode(
                        longitude,
                        latitude,
                        kakao_key,
                    )
                )

                reverse_region_name = (
                    reverse["district"]
                )

                reverse_region_type = (
                    reverse["region_type"]
                )

                reverse_error = (
                    reverse["error"]
                )

                # ---------------------------------------------
                # reverse API 자체 실패
                # ---------------------------------------------

                if not reverse["ok"]:
                    status = "UNKNOWN"
                    reason = (
                        "GEOCODING_API_ERROR"
                    )

                # ---------------------------------------------
                # 좌표를 reverse했더니 주소/stored와 일치
                #
                # → 좌표 자체는 정상
                # → polygon source conflict
                # ---------------------------------------------

                elif (
                    reverse_region_name
                    == address_region_name
                    == stored_region_name
                ):
                    status = "VALID"
                    reason = (
                        "BOUNDARY_SOURCE_CONFLICT"
                    )

                # ---------------------------------------------
                # reverse 결과도 없으면
                # INVALID 확정 불가
                # ---------------------------------------------

                elif (
                    reverse_region_name
                    is None
                ):
                    status = "UNKNOWN"
                    reason = (
                        "REVERSE_GEOCODING_NO_RESULT"
                    )

                # ---------------------------------------------
                # reverse도 주소/stored와 불일치
                #
                # 이제 forward address로
                # 실제 주소 위치를 다시 확인.
                # ---------------------------------------------

                else:
                    verification_method = (
                        "LOCAL_REVERSE_FORWARD"
                    )

                    forward = (
                        forward_geocode(
                            p["road_address"],
                            p["lot_address"],
                            stored_region_name,
                            kakao_key,
                        )
                    )

                    forward_method = (
                        forward.get(
                            "method"
                        )
                    )

                    forward_match_type = (
                        forward.get(
                            "match_type"
                        )
                    )

                    forward_region_name = (
                        forward.get(
                            "district"
                        )
                    )

                    forward_latitude = (
                        forward.get(
                            "latitude"
                        )
                    )

                    forward_longitude = (
                        forward.get(
                            "longitude"
                        )
                    )

                    forward_road_address = (
                        forward.get(
                            "matched_road_address"
                        )
                    )

                    forward_lot_address = (
                        forward.get(
                            "matched_lot_address"
                        )
                    )

                    forward_error = (
                        forward.get(
                            "api_error"
                        )
                    )

                    # -----------------------------------------
                    # 상세주소까지 확인된 forward 결과가
                    # A/D와 일치
                    #
                    # => 현재 저장 좌표가 잘못됐다고
                    #    최종 확정할 수 있음
                    # -----------------------------------------

                    if (
                        forward.get(
                            "confirmed"
                        )
                        and
                        forward_region_name
                        == address_region_name
                        == stored_region_name
                    ):
                        status = "INVALID"

                        if (
                            p_region
                            is None
                        ):
                            reason = (
                                "COORDINATE_OUTSIDE_SEOUL"
                            )
                        else:
                            reason = (
                                "COORDINATE_DISTRICT_MISMATCH"
                            )

                    else:
                        # forward로도 확정 불가
                        status = "UNKNOWN"
                        reason = (
                            "GEOCODING_CONFLICT"
                        )

            # =================================================
            # A, D, P가 모두 다르거나
            # A != D이고 P=None 등
            # =================================================

            else:
                status = "UNKNOWN"
                reason = (
                    "THREE_WAY_MISMATCH"
                )

        results.append({
            "place_id":
                place_id,

            "place_name":
                p["name"],

            "expected_region_id":
                stored_region_id,

            "expected_region_name":
                stored_region_name,

            "matched_region_id":
                matched_region_id,

            "matched_region_name":
                matched_region_name,

            "address_region_id":
                address_region_id,

            "address_region_name":
                address_region_name,

            "address_source":
                address_source,

            "latitude":
                latitude,

            "longitude":
                longitude,

            "status":
                status,

            "reason":
                reason,

            "verification_method":
                verification_method,

            "reverse_region_name":
                reverse_region_name,

            "reverse_region_type":
                reverse_region_type,

            "reverse_error":
                reverse_error,

            "forward_method":
                forward_method,

            "forward_match_type":
                forward_match_type,

            "forward_region_name":
                forward_region_name,

            "forward_latitude":
                forward_latitude,

            "forward_longitude":
                forward_longitude,

            "forward_road_address":
                forward_road_address,

            "forward_lot_address":
                forward_lot_address,

            "forward_error":
                forward_error,

            "road_address":
                p["road_address"],

            "lot_address":
                p["lot_address"],
        })

    print(
        "Geocoding candidates:",
        geocode_candidate_count,
    )

    return pd.DataFrame(
        results
    )


# ============================================================
# REPORT
# ============================================================

def print_report(
    results,
):
    print(
        "\n===== SUMMARY ====="
    )

    counts = Counter(
        results["status"]
    )

    print(
        "TOTAL   =",
        len(results),
    )

    print(
        "VALID   =",
        counts.get(
            "VALID",
            0,
        ),
    )

    print(
        "INVALID =",
        counts.get(
            "INVALID",
            0,
        ),
    )

    print(
        "UNKNOWN =",
        counts.get(
            "UNKNOWN",
            0,
        ),
    )

    print(
        "\n===== REASONS ====="
    )

    print(
        results["reason"]
        .fillna("NONE")
        .value_counts()
        .to_string()
    )

    print(
        "\n===== VERIFICATION METHODS ====="
    )

    print(
        results[
            "verification_method"
        ]
        .value_counts()
        .to_string()
    )

    invalid = results[
        results["status"]
        == "INVALID"
    ]

    print(
        "\n===== INVALID ====="
    )

    cols = [
        "place_id",
        "place_name",
        "expected_region_name",
        "matched_region_name",
        "reverse_region_name",
        "forward_region_name",
        "latitude",
        "longitude",
        "forward_latitude",
        "forward_longitude",
        "road_address",
        "reason",
    ]

    if invalid.empty:
        print("(none)")
    else:
        print(
            invalid[cols]
            .head(100)
            .to_string(
                index=False
            )
        )

    unknown = results[
        results["status"]
        == "UNKNOWN"
    ]

    print(
        "\n===== UNKNOWN ====="
    )

    if unknown.empty:
        print("(none)")
    else:
        print(
            unknown[cols]
            .head(100)
            .to_string(
                index=False
            )
        )

    boundary = results[
        results["reason"]
        == "BOUNDARY_SOURCE_CONFLICT"
    ]

    print(
        "\n===== BOUNDARY SOURCE CONFLICT ====="
    )

    print(
        "count =",
        len(boundary),
    )

    if not boundary.empty:
        print(
            boundary[[
                "place_id",
                "place_name",
                "expected_region_name",
                "matched_region_name",
                "reverse_region_name",
                "road_address",
            ]]
            .head(100)
            .to_string(
                index=False
            )
        )


def write_review_csv(
    results,
):
    review = results[
        results[
            "verification_method"
        ] != "LOCAL_ONLY"
    ].copy()

    review.to_csv(
        REVIEW_CSV,
        index=False,
        encoding="utf-8-sig",
    )

    print(
        "\nGeocoding review CSV:",
        REVIEW_CSV,
    )

    print(
        "Review rows:",
        len(review),
    )


# ============================================================
# APPLY VALIDATION SNAPSHOT
# ============================================================

def apply_results(
    conn,
    results,
):
    sql = """
        INSERT INTO place_coordinate_validations (
            place_id,
            expected_district_region_id,
            matched_district_region_id,
            latitude,
            longitude,
            status,
            reason,
            validator_version,
            validated_at
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, NOW()
        )
        ON CONFLICT (place_id)
        DO UPDATE SET
            expected_district_region_id =
                EXCLUDED.expected_district_region_id,

            matched_district_region_id =
                EXCLUDED.matched_district_region_id,

            latitude =
                EXCLUDED.latitude,

            longitude =
                EXCLUDED.longitude,

            status =
                EXCLUDED.status,

            reason =
                EXCLUDED.reason,

            validator_version =
                EXCLUDED.validator_version,

            validated_at =
                NOW()
    """

    rows = []

    for _, r in results.iterrows():
        rows.append(
            (
                int(
                    r["place_id"]
                ),

                int(
                    r[
                        "expected_region_id"
                    ]
                )
                if pd.notna(
                    r[
                        "expected_region_id"
                    ]
                )
                else None,

                int(
                    r[
                        "matched_region_id"
                    ]
                )
                if pd.notna(
                    r[
                        "matched_region_id"
                    ]
                )
                else None,

                r["latitude"],
                r["longitude"],
                r["status"],

                (
                    None
                    if pd.isna(
                        r["reason"]
                    )
                    else r["reason"]
                ),

                VALIDATOR_VERSION,
            )
        )

    batch_size = 5000

    with conn.cursor() as cur:
        for start in range(
            0,
            len(rows),
            batch_size,
        ):
            batch = rows[
                start:
                start + batch_size
            ]

            cur.executemany(
                sql,
                batch,
            )

            print(
                "upserted",
                min(
                    start
                    + batch_size,
                    len(rows),
                ),
                "/",
                len(rows),
            )

    conn.commit()


# ============================================================
# MAIN
# ============================================================

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Write final V3 validation "
            "results to DB"
        ),
    )

    args = parser.parse_args()

    print(
        "Validator:",
        VALIDATOR_VERSION,
    )

    print(
        "Loading polygons..."
    )

    polygons = load_polygons()

    print(
        "Polygons:",
        len(polygons),
    )

    print(
        "CRS:",
        polygons.crs,
    )

    (
        db_url,
        kakao_key,
    ) = load_env()

    with psycopg.connect(
        db_url
    ) as conn:
        region_by_name = (
            load_regions(
                conn
            )
        )

        verify_region_mapping(
            polygons,
            region_by_name,
        )

        print(
            "Region mapping: OK"
        )

        print(
            "Loading places..."
        )

        places = load_places(
            conn
        )

        print(
            "Places:",
            len(places),
        )

        print(
            "Validating..."
        )

        results = build_results(
            places,
            polygons,
            region_by_name,
            kakao_key,
        )

        print_report(
            results
        )

        write_review_csv(
            results
        )

        if args.apply:
            print(
                "\n*** APPLY MODE ***"
            )

            apply_results(
                conn,
                results,
            )

            print(
                "Done."
            )

        else:
            print(
                "\nDRY RUN ONLY - "
                "DB unchanged."
            )


if __name__ == "__main__":
    main()
