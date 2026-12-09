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

VALIDATOR_VERSION = "SEOUL_ADDRESS_GEOCODE_V3"

REVIEW_CSV = (
    ROOT
    / "coordinate_validation_v3_geocoding_review.csv"
)

KAKAO_REVERSE_URL = (
    "https://dapi.kakao.com/v2/local/geo/"
    "coord2address.json"
)

KAKAO_FORWARD_URL = (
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
            "KAKAO_REST_API_KEY or KAKAO_API_KEY not found"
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
            f"Expected 25 districts, got {len(gdf)}"
        )

    if gdf.crs is None:
        raise RuntimeError(
            "Shapefile CRS is missing"
        )

    gdf = gdf.to_crs(epsg=4326)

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
            SELECT id, name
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
            f"Expected 25 DB districts, got {len(result)}"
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


def load_places(conn, place_ids=None):
    with conn.cursor() as cur:
        query = """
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
        """
        if place_ids is not None:
            query += " WHERE p.id = ANY(%s::bigint[])"
        query += " ORDER BY p.id"
        cur.execute(query, (place_ids,) if place_ids is not None else None)

        rows = cur.fetchall()

        cols = [
            d.name
            for d in cur.description
        ]

    return pd.DataFrame(
        rows,
        columns=cols,
        dtype=object,
    )


# ============================================================
# 1차 LOCAL에서만 사용하는 주소 구 추출
# ============================================================

def extract_address_district(
    road_address,
    lot_address,
):
    """
    1차 LOCAL 판정에서만 사용한다.

    2차 Reverse / 3차 Forward에서는
    district를 판정 기준으로 사용하지 않는다.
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

        value = str(address).strip()

        if not value:
            continue

        match = pattern.search(value)

        if match:
            return (
                match.group(1),
                source_name,
            )

    return None, None


# ============================================================
# ADDRESS NORMALIZATION / COMPARISON
# ============================================================

def clean_address_text(address):
    if (
        address is None
        or pd.isna(address)
    ):
        return None

    value = str(address).strip()

    if not value:
        return None

    # 괄호 안 건물명/법정동 등은 비교에서 제외
    value = re.sub(
        r"\s*\([^)]*\)\s*",
        " ",
        value,
    )

    # 서울 표기 통일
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


def road_signature(address):
    """
    구를 별도로 비교하지 않고
    도로명 + 건물번호만 추출한다.

    예:
    서울특별시 강남구 강남대로 396
    -> ("강남대로", "396")
    """

    value = clean_address_text(address)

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
    """
    지번주소 비교용.

    법정동/가 + 산 여부 + 본번/부번을 비교한다.
    """

    value = clean_address_text(address)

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
    api_road,
    api_lot,
):
    """
    구 자체를 판정하지 않고
    주소가 같은 위치를 의미하는지 비교한다.

    우선순위:
    1. 도로명 + 건물번호
    2. 법정동 + 지번
    3. 정규화된 전체주소 exact match
    """

    db_road_sig = road_signature(
        db_road
    )

    api_road_sig = road_signature(
        api_road
    )

    if (
        db_road_sig is not None
        and api_road_sig is not None
        and db_road_sig == api_road_sig
    ):
        return True, "ROAD_SIGNATURE"

    db_lot_sig = lot_signature(
        db_lot
    )

    api_lot_sig = lot_signature(
        api_lot
    )

    if (
        db_lot_sig is not None
        and api_lot_sig is not None
        and db_lot_sig == api_lot_sig
    ):
        return True, "LOT_SIGNATURE"

    db_road_norm = clean_address_text(
        db_road
    )

    api_road_norm = clean_address_text(
        api_road
    )

    if (
        db_road_norm
        and api_road_norm
        and db_road_norm == api_road_norm
    ):
        return True, "ROAD_TEXT_EXACT"

    db_lot_norm = clean_address_text(
        db_lot
    )

    api_lot_norm = clean_address_text(
        api_lot
    )

    if (
        db_lot_norm
        and api_lot_norm
        and db_lot_norm == api_lot_norm
    ):
        return True, "LOT_TEXT_EXACT"

    return False, None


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


def reverse_geocode_address(
    longitude,
    latitude,
    kakao_key,
):
    """
    현재 좌표 -> 주소.

    district 판정은 하지 않는다.
    도로명주소 / 지번주소만 반환한다.
    """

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
            "has_result": False,
            "road_address": None,
            "lot_address": None,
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
            "has_result": False,
            "road_address": None,
            "lot_address": None,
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
        "has_result": True,

        "road_address":
            road.get(
                "address_name"
            ),

        "lot_address":
            lot.get(
                "address_name"
            ),

        "error": None,
    }


def forward_geocode_address(
    db_road,
    db_lot,
    kakao_key,
):
    """
    DB 주소 -> Kakao 주소 + 좌표.

    반환된 주소 자체가 DB 주소와 일치할 때만
    confirmed=True.

    district 비교는 하지 않는다.
    """

    attempts = []

    def add_attempt(
        method,
        query,
    ):
        if (
            query is None
            or pd.isna(query)
        ):
            return

        value = str(
            query
        ).strip()

        if not value:
            return

        item = (
            method,
            value,
        )

        if item not in attempts:
            attempts.append(item)

    add_attempt(
        "ROAD_ORIGINAL",
        db_road,
    )

    add_attempt(
        "ROAD_CLEANED",
        clean_address_text(
            db_road
        ),
    )

    add_attempt(
        "LOT_ORIGINAL",
        db_lot,
    )

    add_attempt(
        "LOT_CLEANED",
        clean_address_text(
            db_lot
        ),
    )

    had_successful_api_response = False
    api_errors = []

    for method, query in attempts:
        try:
            payload = kakao_get(
                KAKAO_FORWARD_URL,
                {
                    "query": query,
                },
                kakao_key,
            )

            had_successful_api_response = True

        except Exception as exc:
            api_errors.append(
                f"{type(exc).__name__}: {exc}"
            )

            continue

        docs = payload.get(
            "documents",
            []
        )

        for doc in docs:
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

            api_road = road.get(
                "address_name"
            )

            api_lot = lot.get(
                "address_name"
            )

            matched, match_type = (
                addresses_match(
                    db_road,
                    db_lot,
                    api_road,
                    api_lot,
                )
            )

            if not matched:
                continue

            x = doc.get("x")
            y = doc.get("y")

            return {
                "ok": True,
                "confirmed": True,
                "method": method,
                "match_type": match_type,

                "road_address":
                    api_road,

                "lot_address":
                    api_lot,

                "latitude":
                    float(y)
                    if y is not None
                    else None,

                "longitude":
                    float(x)
                    if x is not None
                    else None,

                "error": None,
            }

    # API 호출 자체는 정상적으로 됐지만
    # DB 주소와 동일하다고 확정할 결과를 찾지 못함
    if had_successful_api_response:
        return {
            "ok": True,
            "confirmed": False,
            "method": None,
            "match_type": None,
            "road_address": None,
            "lot_address": None,
            "latitude": None,
            "longitude": None,
            "error": None,
        }

    # 모든 요청이 API 오류
    return {
        "ok": False,
        "confirmed": False,
        "method": None,
        "match_type": None,
        "road_address": None,
        "lot_address": None,
        "latitude": None,
        "longitude": None,

        "error":
            " | ".join(
                api_errors
            )
            if api_errors
            else "No usable address query",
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
    # 좌표가 존재하는 Place만 GeoDataFrame으로 변환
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

    # place_id -> [(region_id, district_name), ...]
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

    # 동일 좌표 / 동일 주소 중복 API 호출 방지
    reverse_cache = {}
    forward_cache = {}

    candidate_count = 0
    reverse_api_calls = 0
    forward_api_calls = 0

    # --------------------------------------------------------
    # A = address district
    # D = stored district
    # P = polygon district
    #
    # A / D / P는 1차에서만 사용.
    #
    # 2차부터:
    # DB address vs reverse address
    #
    # 3차:
    # DB address vs forward result address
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

        reverse_road_address = None
        reverse_lot_address = None
        reverse_match_type = None
        reverse_error = None

        forward_road_address = None
        forward_lot_address = None
        forward_latitude = None
        forward_longitude = None
        forward_method = None
        forward_match_type = None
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
            reason = (
                "MULTIPLE_MATCH"
            )

        else:
            # =================================================
            # 1차 LOCAL
            #
            # 여기까지만 구 사용.
            # =================================================

            a = address_region_id
            d = stored_region_id
            p_region = matched_region_id

            # -------------------------------------------------
            # A = D = P
            # -------------------------------------------------

            if (
                p_region is not None
                and a == d == p_region
            ):
                status = "VALID"
                reason = None

            # -------------------------------------------------
            # A = P != D
            #
            # 주소와 polygon은 일치,
            # stored district metadata만 다름
            # -------------------------------------------------

            elif (
                p_region is not None
                and a == p_region
                and d != a
            ):
                status = "UNKNOWN"

                reason = (
                    "DISTRICT_METADATA_MISMATCH"
                )

            # -------------------------------------------------
            # D = P != A
            #
            # stored와 polygon은 일치,
            # 주소만 다름
            # -------------------------------------------------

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
            # A = D인데 P만 충돌하거나 P=None
            #
            # 좌표 의심 후보.
            #
            # 여기서부터는 구를 판정에 사용하지 않는다.
            # =================================================

            elif a == d:
                candidate_count += 1

                verification_method = (
                    "LOCAL_PLUS_REVERSE"
                )

                reverse_key = (
                    round(
                        longitude,
                        7,
                    ),
                    round(
                        latitude,
                        7,
                    ),
                )

                if (
                    reverse_key
                    not in reverse_cache
                ):
                    reverse_cache[
                        reverse_key
                    ] = (
                        reverse_geocode_address(
                            longitude,
                            latitude,
                            kakao_key,
                        )
                    )

                    reverse_api_calls += 1

                reverse = (
                    reverse_cache[
                        reverse_key
                    ]
                )

                reverse_road_address = (
                    reverse.get(
                        "road_address"
                    )
                )

                reverse_lot_address = (
                    reverse.get(
                        "lot_address"
                    )
                )

                reverse_error = (
                    reverse.get(
                        "error"
                    )
                )

                # ---------------------------------------------
                # Reverse API 자체 실패
                #
                # 현재 좌표에 대한 판단 근거가 없으므로
                # Forward만 보고 INVALID 처리하지 않는다.
                # ---------------------------------------------

                if not reverse["ok"]:
                    status = "UNKNOWN"

                    reason = (
                        "GEOCODING_API_ERROR"
                    )

                else:
                    (
                        reverse_match,
                        reverse_match_type,
                    ) = addresses_match(
                        p["road_address"],
                        p["lot_address"],
                        reverse_road_address,
                        reverse_lot_address,
                    )

                    # -----------------------------------------
                    # 현재 좌표의 주소 == DB 주소
                    #
                    # 좌표 자체는 정상.
                    # polygon source와만 충돌.
                    # -----------------------------------------

                    if reverse_match:
                        status = "VALID"

                        reason = (
                            "BOUNDARY_SOURCE_CONFLICT"
                        )

                    # -----------------------------------------
                    # Reverse 주소가 DB 주소와 다르거나
                    # Reverse 결과가 없음.
                    #
                    # 이제 DB 주소 자체를 Forward로 확인.
                    # -----------------------------------------

                    else:
                        verification_method = (
                            "LOCAL_REVERSE_FORWARD"
                        )

                        forward_key = (
                            clean_address_text(
                                p["road_address"]
                            ),
                            clean_address_text(
                                p["lot_address"]
                            ),
                        )

                        if (
                            forward_key
                            not in forward_cache
                        ):
                            forward_cache[
                                forward_key
                            ] = (
                                forward_geocode_address(
                                    p["road_address"],
                                    p["lot_address"],
                                    kakao_key,
                                )
                            )

                            forward_api_calls += 1

                        forward = (
                            forward_cache[
                                forward_key
                            ]
                        )

                        forward_road_address = (
                            forward.get(
                                "road_address"
                            )
                        )

                        forward_lot_address = (
                            forward.get(
                                "lot_address"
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

                        forward_error = (
                            forward.get(
                                "error"
                            )
                        )

                        # -------------------------------------
                        # 현재 좌표 Reverse 주소는 DB와 달랐고,
                        # DB 주소를 Forward하니
                        # 동일 주소가 확실하게 검색됨.
                        #
                        # => 현재 좌표 오류 확정
                        # -------------------------------------

                        if forward.get(
                            "confirmed"
                        ):
                            status = "INVALID"

                            reason = (
                                "COORDINATE_ADDRESS_MISMATCH"
                            )

                        # -------------------------------------
                        # Forward에서도 확정 불가
                        # -------------------------------------

                        else:
                            status = "UNKNOWN"

                            if not forward["ok"]:
                                reason = (
                                    "GEOCODING_API_ERROR"
                                )

                            else:
                                reason = (
                                    "GEOCODING_CONFLICT"
                                )

            # =================================================
            # A, D, P가 복합적으로 충돌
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

            "reverse_road_address":
                reverse_road_address,

            "reverse_lot_address":
                reverse_lot_address,

            "reverse_match_type":
                reverse_match_type,

            "reverse_error":
                reverse_error,

            "forward_road_address":
                forward_road_address,

            "forward_lot_address":
                forward_lot_address,

            "forward_latitude":
                forward_latitude,

            "forward_longitude":
                forward_longitude,

            "forward_method":
                forward_method,

            "forward_match_type":
                forward_match_type,

            "forward_error":
                forward_error,

            "road_address":
                p["road_address"],

            "lot_address":
                p["lot_address"],
        })

    print(
        "Geocoding candidates:",
        candidate_count,
    )

    print(
        "Actual reverse API calls:",
        reverse_api_calls,
    )

    print(
        "Actual forward API calls:",
        forward_api_calls,
    )

    return pd.DataFrame(
        results
    )


# ============================================================
# REPORT
# ============================================================

def print_report(results):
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

    cols = [
        "place_id",
        "place_name",
        "expected_region_name",
        "matched_region_name",
        "road_address",
        "lot_address",
        "reverse_road_address",
        "reverse_lot_address",
        "reverse_match_type",
        "forward_road_address",
        "forward_lot_address",
        "forward_latitude",
        "forward_longitude",
        "forward_match_type",
        "reason",
    ]

    invalid = results[
        results["status"]
        == "INVALID"
    ]

    print(
        "\n===== INVALID ====="
    )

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
                "road_address",
                "lot_address",
                "reverse_road_address",
                "reverse_lot_address",
                "reverse_match_type",
            ]]
            .head(100)
            .to_string(
                index=False
            )
        )


def write_review_csv(results, review_csv=REVIEW_CSV):
    review = results[
        results[
            "verification_method"
        ] != "LOCAL_ONLY"
    ].copy()

    review.to_csv(
        review_csv,
        index=False,
        encoding="utf-8-sig",
    )

    print(
        "\nGeocoding review CSV:",
        review_csv,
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
    checked_places=None,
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
                    r["expected_region_id"]
                )
                if pd.notna(
                    r["expected_region_id"]
                )
                else None,

                int(
                    r["matched_region_id"]
                )
                if pd.notna(
                    r["matched_region_id"]
                )
                else None,

                r["latitude"] if pd.notna(r["latitude"]) else None,
                r["longitude"] if pd.notna(r["longitude"]) else None,
                r["status"],

                None
                if pd.isna(
                    r["reason"]
                )
                else r["reason"],

                VALIDATOR_VERSION,
            )
        )

    batch_size = 5000

    with conn.cursor() as cur:
        if checked_places is not None:
            # Lock and compare the inputs before publishing a targeted snapshot.
            for place in checked_places.itertuples(index=False):
                cur.execute(
                    """
                    SELECT id FROM places
                    WHERE id = %s
                      AND district_region_id IS NOT DISTINCT FROM %s
                      AND latitude IS NOT DISTINCT FROM %s
                      AND longitude IS NOT DISTINCT FROM %s
                      AND road_address IS NOT DISTINCT FROM %s
                      AND lot_address IS NOT DISTINCT FROM %s
                    FOR UPDATE
                    """,
                    (
                        int(place.id),
                        int(place.district_region_id)
                        if pd.notna(place.district_region_id) else None,
                        place.latitude if pd.notna(place.latitude) else None,
                        place.longitude if pd.notna(place.longitude) else None,
                        place.road_address,
                        place.lot_address,
                    ),
                )
                if cur.fetchone() is None:
                    raise RuntimeError(f"Validation inputs changed: place_id={place.id}")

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
                    start + batch_size,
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
            "Write final V3 validation results to DB"
        ),
    )

    parser.add_argument("--place-id", type=int, action="append")
    parser.add_argument("--review-csv", type=Path, default=REVIEW_CSV)
    parser.add_argument("--strict-api-errors", action="store_true")
    args = parser.parse_args()
    if args.place_id and any(place_id < 1 for place_id in args.place_id):
        parser.error("--place-id must be positive")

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

        places = load_places(conn, args.place_id)
        if places.empty:
            print("No matching places.")
            return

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

        write_review_csv(results, args.review_csv)
        if args.strict_api_errors and (results["reason"] == "GEOCODING_API_ERROR").any():
            raise RuntimeError("Geocoding API failed. Validation remains pending.")

        if args.apply:
            print(
                "\n*** APPLY MODE ***"
            )

            apply_results(
                conn,
                results,
                places if args.place_id is not None else None,
            )

            print(
                "Done."
            )

        else:
            print(
                "\nDRY RUN ONLY - DB unchanged."
            )


if __name__ == "__main__":
    main()
