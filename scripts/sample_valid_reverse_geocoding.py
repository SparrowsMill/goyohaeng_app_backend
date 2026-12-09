import csv
import json
import os
import random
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

SAMPLE_SIZE = 300
RANDOM_SEED = 20261208

OUTPUT = ROOT / "valid_reverse_geocoding_sample_300.csv"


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
            "reverse_road_name": None,
            "reverse_building_no": None,
            "reverse_legal_dong": None,
            "reverse_main_no": None,
            "reverse_sub_no": None,
        }

    doc = docs[0]

    road = doc.get("road_address") or {}
    lot = doc.get("address") or {}

    building_main = road.get("main_building_no")
    building_sub = road.get("sub_building_no")

    if building_main:
        building_no = building_main
        if building_sub and building_sub != "0":
            building_no = f"{building_main}-{building_sub}"
    else:
        building_no = None

    return {
        "reverse_status": "OK",

        "reverse_road_address":
            road.get("address_name"),

        "reverse_lot_address":
            lot.get("address_name"),

        "reverse_district":
            road.get("region_2depth_name")
            or lot.get("region_2depth_name"),

        "reverse_road_name":
            road.get("road_name"),

        "reverse_building_no":
            building_no,

        "reverse_legal_dong":
            lot.get("region_3depth_name"),

        "reverse_main_no":
            lot.get("main_address_no"),

        "reverse_sub_no":
            lot.get("sub_address_no"),
    }


def normalize_space(text):
    if not text:
        return None

    return re.sub(
        r"\s+",
        " ",
        str(text).strip(),
    )


def extract_db_district(address):
    if not address:
        return None

    m = re.search(
        r"(?:서울특별시|서울시|서울)\s*([가-힣]+구)(?:\s|$)",
        address,
    )

    return m.group(1) if m else None


def extract_db_road(address):
    """
    예:
    서울특별시 강남구 강남대로 396
    -> ('강남대로', '396')

    서울특별시 용산구 한강대로 405
    -> ('한강대로', '405')
    """

    if not address:
        return None, None

    text = normalize_space(address)

    m = re.search(
        r"([가-힣0-9·.\-]+(?:로|길))\s+(\d+(?:-\d+)?)",
        text,
    )

    if not m:
        return None, None

    return m.group(1), m.group(2)


def compare_address(row):
    """
    자동 확정이 아니라 review priority를 만들기 위한 비교.

    PASS_STRONG:
      district + road name + building number 일치

    PASS_DISTRICT_ONLY:
      district는 일치하지만 상세 도로주소 비교 불가/불일치

    REVIEW_DISTRICT_MISMATCH:
      reverse district 자체가 stored/db address district와 다름

    REVIEW_DETAIL_MISMATCH:
      district는 같지만 road/building이 명확하게 다름
    """

    db_address = (
        row.get("road_address")
        or row.get("lot_address")
    )

    db_district = extract_db_district(db_address)

    db_road_name, db_building_no = (
        extract_db_road(row.get("road_address"))
    )

    reverse_district = row.get("reverse_district")
    reverse_road_name = row.get("reverse_road_name")
    reverse_building_no = row.get("reverse_building_no")

    stored_district = row.get("stored_district")

    # Kakao 자체가 결과를 못 줌
    if row.get("reverse_status") != "OK":
        return "REVIEW_NO_REVERSE_RESULT"

    # 자치구 수준부터 충돌
    if (
        reverse_district
        and stored_district
        and reverse_district != stored_district
    ):
        return "REVIEW_DISTRICT_MISMATCH"

    if (
        reverse_district
        and db_district
        and reverse_district != db_district
    ):
        return "REVIEW_DISTRICT_MISMATCH"

    # 도로명 + 건물번호까지 명확하게 일치
    if (
        db_road_name
        and db_building_no
        and reverse_road_name
        and reverse_building_no
    ):
        if (
            db_road_name == reverse_road_name
            and db_building_no == reverse_building_no
        ):
            return "PASS_STRONG"

        return "REVIEW_DETAIL_MISMATCH"

    # 자치구는 맞지만 상세 비교 정보 부족
    return "PASS_DISTRICT_ONLY"


with psycopg.connect(DATABASE_URL) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                p.id,
                p.name,
                p.road_address,
                p.lot_address,
                p.latitude,
                p.longitude,
                r.name AS stored_district,

                EXISTS (
                    SELECT 1
                    FROM place_external_ids pei
                    JOIN external_sources es
                      ON es.id = pei.source_id
                    WHERE pei.place_id = p.id
                      AND es.code = 'TOUR_API'
                ) AS has_tour_api,

                EXISTS (
                    SELECT 1
                    FROM place_external_ids pei
                    JOIN external_sources es
                      ON es.id = pei.source_id
                    WHERE pei.place_id = p.id
                      AND es.code = 'SMALL_BUSINESS_API'
                ) AS has_small_business

            FROM place_coordinate_validations v
            JOIN places p
              ON p.id = v.place_id
            LEFT JOIN regions r
              ON r.id = p.district_region_id

            WHERE v.status = 'VALID'
              AND p.latitude IS NOT NULL
              AND p.longitude IS NOT NULL
              AND (
                    p.road_address IS NOT NULL
                    OR p.lot_address IS NOT NULL
              )

            ORDER BY p.id
        """)

        columns = [d.name for d in cur.description]

        population = [
            dict(zip(columns, row))
            for row in cur.fetchall()
        ]


print("VALID eligible population:", len(population))

if len(population) < SAMPLE_SIZE:
    raise RuntimeError(
        f"Population {len(population)} "
        f"is smaller than sample size {SAMPLE_SIZE}"
    )


rng = random.Random(RANDOM_SEED)

sample = rng.sample(
    population,
    SAMPLE_SIZE,
)

sample.sort(key=lambda x: x["id"])

print(
    f"Sampled {len(sample)} rows "
    f"(seed={RANDOM_SEED})"
)


results = []


for i, row in enumerate(sample, start=1):
    latitude = float(row["latitude"])
    longitude = float(row["longitude"])

    print(
        f"[{i:03d}/{SAMPLE_SIZE}] "
        f"{row['id']} {row['name']}"
    )

    try:
        reverse = reverse_geocode(
            longitude,
            latitude,
        )

    except Exception as e:
        reverse = {
            "reverse_status": f"ERROR: {e}",
            "reverse_road_address": None,
            "reverse_lot_address": None,
            "reverse_district": None,
            "reverse_road_name": None,
            "reverse_building_no": None,
            "reverse_legal_dong": None,
            "reverse_main_no": None,
            "reverse_sub_no": None,
        }

    result = {
        **row,
        **reverse,
    }

    result["review_result"] = compare_address(
        result
    )

    results.append(result)

    time.sleep(0.05)


fieldnames = [
    "id",
    "name",

    "stored_district",

    "road_address",
    "lot_address",

    "latitude",
    "longitude",

    "has_tour_api",
    "has_small_business",

    "reverse_status",

    "reverse_district",
    "reverse_road_address",
    "reverse_lot_address",

    "reverse_road_name",
    "reverse_building_no",

    "reverse_legal_dong",
    "reverse_main_no",
    "reverse_sub_no",

    "review_result",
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
            k: result.get(k)
            for k in fieldnames
        })


print()
print("===== SAMPLE SUMMARY =====")

counts = {}

for r in results:
    key = r["review_result"]
    counts[key] = counts.get(key, 0) + 1

for key in sorted(counts):
    print(
        f"{key:30s} = {counts[key]}"
    )


print()
print("===== REVIEW SAMPLE =====")

review_rows = [
    r
    for r in results
    if r["review_result"].startswith("REVIEW")
]

for r in review_rows[:50]:
    print(
        f"{r['id']} | "
        f"{r['name']} | "
        f"{r['review_result']} | "
        f"DB={r['road_address'] or r['lot_address']} | "
        f"REV={r['reverse_road_address'] or r['reverse_lot_address']}"
    )


print()
print("review rows =", len(review_rows))
print(f"CSV written: {OUTPUT}")
