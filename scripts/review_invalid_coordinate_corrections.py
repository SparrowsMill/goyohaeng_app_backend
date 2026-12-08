import csv
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

DATABASE_URL = (
    os.getenv("DIRECT_URL")
    or os.getenv("DATABASE_URL")
)

KAKAO_KEY = (
    os.getenv("KAKAO_REST_API_KEY")
    or os.getenv("KAKAO_API_KEY")
)

OUTPUT = ROOT / "invalid_coordinate_correction_review.csv"


if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL / DIRECT_URL not found")

if not KAKAO_KEY:
    raise RuntimeError(
        "Kakao REST API key not found. "
        "Expected KAKAO_REST_API_KEY or KAKAO_API_KEY in .env"
    )


def kakao_get(url, params):
    query = urllib.parse.urlencode(params)

    req = urllib.request.Request(
        f"{url}?{query}",
        headers={
            "Authorization": f"KakaoAK {KAKAO_KEY}"
        },
    )

    with urllib.request.urlopen(req, timeout=15) as response:
        return json.loads(
            response.read().decode("utf-8")
        )


def clean_address(address):
    """
    Kakao 검색 실패 가능성을 줄이기 위해
    뒤쪽 괄호 표현만 제거한 버전도 준비한다.

    예:
    서울특별시 송파구 오금로 1 (신천동)
    -> 서울특별시 송파구 오금로 1
    """
    if not address:
        return None

    cleaned = re.sub(
        r"\s*\([^)]*\)\s*$",
        "",
        address,
    ).strip()

    return cleaned


def reverse_geocode(longitude, latitude):
    data = kakao_get(
        "https://dapi.kakao.com/v2/local/geo/coord2address.json",
        {
            "x": longitude,
            "y": latitude,
        },
    )

    docs = data.get("documents", [])

    if not docs:
        return {
            "reverse_status": "NO_RESULT",
            "reverse_road_address": None,
            "reverse_lot_address": None,
            "reverse_district": None,
        }

    doc = docs[0]

    road = doc.get("road_address") or {}
    lot = doc.get("address") or {}

    return {
        "reverse_status": "OK",

        "reverse_road_address":
            road.get("address_name"),

        "reverse_lot_address":
            lot.get("address_name"),

        "reverse_district":
            road.get("region_2depth_name")
            or lot.get("region_2depth_name"),
    }


def forward_geocode_once(address):
    data = kakao_get(
        "https://dapi.kakao.com/v2/local/search/address.json",
        {
            "query": address,
        },
    )

    docs = data.get("documents", [])

    if not docs:
        return None

    doc = docs[0]

    road = doc.get("road_address") or {}
    lot = doc.get("address") or {}

    return {
        "forward_status": "OK",

        "forward_address": (
            road.get("address_name")
            or lot.get("address_name")
            or doc.get("address_name")
        ),

        "forward_road_address":
            road.get("address_name"),

        "forward_lot_address":
            lot.get("address_name"),

        "forward_district": (
            road.get("region_2depth_name")
            or lot.get("region_2depth_name")
        ),

        "new_latitude":
            float(doc["y"]),

        "new_longitude":
            float(doc["x"]),
    }


def forward_geocode(road_address, lot_address):
    """
    우선순위:
    1. 원래 road_address
    2. road_address 괄호 제거
    3. lot_address
    4. lot_address 괄호 제거

    어떤 주소 문자열로 성공했는지도 기록한다.
    """

    candidates = []

    if road_address:
        candidates.append(
            ("ROAD_ORIGINAL", road_address)
        )

        cleaned = clean_address(road_address)

        if cleaned and cleaned != road_address:
            candidates.append(
                ("ROAD_CLEANED", cleaned)
            )

    if lot_address:
        candidates.append(
            ("LOT_ORIGINAL", lot_address)
        )

        cleaned = clean_address(lot_address)

        if cleaned and cleaned != lot_address:
            candidates.append(
                ("LOT_CLEANED", cleaned)
            )

    seen = set()

    for method, address in candidates:
        if not address or address in seen:
            continue

        seen.add(address)

        result = forward_geocode_once(address)

        if result:
            return {
                **result,
                "forward_query_method": method,
                "forward_query_address": address,
            }

    return {
        "forward_status": "NO_RESULT",
        "forward_query_method": None,
        "forward_query_address": None,
        "forward_address": None,
        "forward_road_address": None,
        "forward_lot_address": None,
        "forward_district": None,
        "new_latitude": None,
        "new_longitude": None,
    }


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)

    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1)
        * math.cos(phi2)
        * math.sin(dlambda / 2) ** 2
    )

    c = 2 * math.atan2(
        math.sqrt(a),
        math.sqrt(1 - a),
    )

    return r * c


with psycopg.connect(DATABASE_URL) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                p.id,
                p.name,

                v.reason,

                p.road_address,
                p.lot_address,

                r.name AS stored_district,

                p.latitude,
                p.longitude

            FROM place_coordinate_validations v

            JOIN places p
              ON p.id = v.place_id

            LEFT JOIN regions r
              ON r.id = p.district_region_id

            WHERE v.status = 'INVALID'

              AND v.reason IN (
                  'COORDINATE_DISTRICT_MISMATCH',
                  'COORDINATE_OUTSIDE_SEOUL'
              )

            ORDER BY p.id
        """)

        columns = [d.name for d in cur.description]

        rows = [
            dict(zip(columns, row))
            for row in cur.fetchall()
        ]


print("INVALID rows:", len(rows))

results = []


for i, row in enumerate(rows, start=1):
    old_lat = (
        float(row["latitude"])
        if row["latitude"] is not None
        else None
    )

    old_lon = (
        float(row["longitude"])
        if row["longitude"] is not None
        else None
    )

    print(
        f"[{i:03d}/{len(rows)}] "
        f"{row['id']} {row['name']}"
    )

    # ----------------------------------
    # 1. 기존 좌표 reverse geocoding
    # ----------------------------------

    if old_lat is None or old_lon is None:
        reverse = {
            "reverse_status": "NO_COORDINATE",
            "reverse_road_address": None,
            "reverse_lot_address": None,
            "reverse_district": None,
        }

    else:
        try:
            reverse = reverse_geocode(
                old_lon,
                old_lat,
            )

        except Exception as e:
            reverse = {
                "reverse_status": f"ERROR: {e}",
                "reverse_road_address": None,
                "reverse_lot_address": None,
                "reverse_district": None,
            }

    time.sleep(0.05)

    # ----------------------------------
    # 2. 저장 주소 forward geocoding
    # ----------------------------------

    try:
        forward = forward_geocode(
            row["road_address"],
            row["lot_address"],
        )

    except Exception as e:
        forward = {
            "forward_status": f"ERROR: {e}",
            "forward_query_method": None,
            "forward_query_address": None,
            "forward_address": None,
            "forward_road_address": None,
            "forward_lot_address": None,
            "forward_district": None,
            "new_latitude": None,
            "new_longitude": None,
        }

    # ----------------------------------
    # 3. old ↔ new 거리
    # ----------------------------------

    distance_m = None

    if (
        old_lat is not None
        and old_lon is not None
        and forward["new_latitude"] is not None
        and forward["new_longitude"] is not None
    ):
        distance_m = haversine_m(
            old_lat,
            old_lon,
            forward["new_latitude"],
            forward["new_longitude"],
        )

    result = {
        **row,

        "old_latitude": old_lat,
        "old_longitude": old_lon,

        **reverse,
        **forward,

        "distance_m": (
            round(distance_m, 2)
            if distance_m is not None
            else None
        ),

        # 사람이 CSV에서 직접 판단할 수 있게 비워 둔다.
        "review_decision": "",
        "review_note": "",
    }

    results.append(result)

    time.sleep(0.05)


fieldnames = [
    "id",
    "name",
    "reason",

    "stored_district",

    "road_address",
    "lot_address",

    "old_latitude",
    "old_longitude",

    "reverse_status",
    "reverse_district",
    "reverse_road_address",
    "reverse_lot_address",

    "forward_status",
    "forward_query_method",
    "forward_query_address",

    "forward_district",
    "forward_address",
    "forward_road_address",
    "forward_lot_address",

    "new_latitude",
    "new_longitude",

    "distance_m",

    "review_decision",
    "review_note",
]


with OUTPUT.open(
    "w",
    newline="",
    encoding="utf-8-sig",
) as f:
    writer = csv.DictWriter(
        f,
        fieldnames=fieldnames,
    )

    writer.writeheader()

    for result in results:
        writer.writerow({
            key: result.get(key)
            for key in fieldnames
        })


print()
print("===== SUMMARY =====")

reverse_ok = sum(
    r["reverse_status"] == "OK"
    for r in results
)

forward_ok = sum(
    r["forward_status"] == "OK"
    for r in results
)

forward_no_result = sum(
    r["forward_status"] == "NO_RESULT"
    for r in results
)

district_match = sum(
    r["forward_status"] == "OK"
    and r["forward_district"]
    == r["stored_district"]
    for r in results
)

district_mismatch = sum(
    r["forward_status"] == "OK"
    and r["forward_district"]
    and r["stored_district"]
    and r["forward_district"]
    != r["stored_district"]
    for r in results
)

print("total                    =", len(results))
print("reverse OK               =", reverse_ok)
print("forward OK               =", forward_ok)
print("forward NO_RESULT        =", forward_no_result)
print("forward district match   =", district_match)
print("forward district mismatch=", district_mismatch)


print()
print("===== FORWARD FAILURES =====")

for r in results:
    if r["forward_status"] != "OK":
        print(
            f"{r['id']} | "
            f"{r['name']} | "
            f"{r['forward_status']} | "
            f"{r['road_address'] or r['lot_address']}"
        )


print()
print(f"CSV written: {OUTPUT}")
