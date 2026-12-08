import csv
import json
import os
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

OUTPUT = ROOT / "unknown_geocoding_review.csv"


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
        return json.loads(response.read().decode("utf-8"))


def reverse_geocode(longitude, latitude):
    data = kakao_get(
        "https://dapi.kakao.com/v2/local/geo/coord2regioncode.json",
        {
            "x": longitude,
            "y": latitude,
        },
    )

    docs = data.get("documents", [])

    # H = 행정동, B = 법정동.
    # 자치구 확인에는 둘 중 어느 쪽도 사용할 수 있으나
    # 가능하면 법정동(B)을 우선 기록한다.
    legal = next(
        (d for d in docs if d.get("region_type") == "B"),
        None,
    )

    admin = next(
        (d for d in docs if d.get("region_type") == "H"),
        None,
    )

    selected = legal or admin

    if not selected:
        return {
            "kakao_status": "NO_RESULT",
            "kakao_district": None,
            "kakao_region_3depth": None,
            "kakao_region_type": None,
        }

    return {
        "kakao_status": "OK",
        "kakao_district": selected.get("region_2depth_name"),
        "kakao_region_3depth": selected.get("region_3depth_name"),
        "kakao_region_type": selected.get("region_type"),
    }


def forward_geocode(address):
    data = kakao_get(
        "https://dapi.kakao.com/v2/local/search/address.json",
        {
            "query": address,
        },
    )

    docs = data.get("documents", [])

    if not docs:
        return {
            "kakao_status": "NO_RESULT",
            "kakao_district": None,
            "kakao_region_3depth": None,
            "kakao_latitude": None,
            "kakao_longitude": None,
            "kakao_matched_address": None,
        }

    doc = docs[0]

    road = doc.get("road_address") or {}
    lot = doc.get("address") or {}

    district = (
        road.get("region_2depth_name")
        or lot.get("region_2depth_name")
    )

    region_3depth = (
        road.get("region_3depth_name")
        or lot.get("region_3depth_name")
    )

    matched_address = (
        road.get("address_name")
        or lot.get("address_name")
        or doc.get("address_name")
    )

    return {
        "kakao_status": "OK",
        "kakao_district": district,
        "kakao_region_3depth": region_3depth,
        "kakao_latitude": doc.get("y"),
        "kakao_longitude": doc.get("x"),
        "kakao_matched_address": matched_address,
    }


with psycopg.connect(DATABASE_URL) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                p.id,
                p.name,
                r.name AS stored_district,
                p.road_address,
                p.lot_address,
                p.latitude,
                p.longitude,
                v.reason,
                mr.name AS polygon_district
            FROM place_coordinate_validations v
            JOIN places p
              ON p.id = v.place_id
            LEFT JOIN regions r
              ON r.id = p.district_region_id
            LEFT JOIN regions mr
              ON mr.id = v.matched_district_region_id
            WHERE v.status = 'UNKNOWN'
            ORDER BY p.id
        """)

        columns = [d.name for d in cur.description]
        rows = [
            dict(zip(columns, row))
            for row in cur.fetchall()
        ]


print(f"UNKNOWN rows: {len(rows)}")

results = []

for row in rows:
    latitude = row["latitude"]
    longitude = row["longitude"]

    print(
        f"[{row['id']}] {row['name']} "
        f"reason={row['reason']}"
    )

    try:
        if latitude is not None and longitude is not None:
            geo = reverse_geocode(
                float(longitude),
                float(latitude),
            )
            method = "REVERSE"

        else:
            address = (
                row["road_address"]
                or row["lot_address"]
            )

            if not address:
                geo = {
                    "kakao_status": "NO_ADDRESS",
                    "kakao_district": None,
                    "kakao_region_3depth": None,
                    "kakao_latitude": None,
                    "kakao_longitude": None,
                    "kakao_matched_address": None,
                }
            else:
                geo = forward_geocode(address)

            method = "FORWARD"

    except Exception as e:
        geo = {
            "kakao_status": f"ERROR: {e}",
            "kakao_district": None,
            "kakao_region_3depth": None,
            "kakao_latitude": None,
            "kakao_longitude": None,
            "kakao_matched_address": None,
        }

        method = (
            "REVERSE"
            if latitude is not None and longitude is not None
            else "FORWARD"
        )

    results.append({
        **row,
        "review_method": method,
        **geo,
    })


fieldnames = [
    "id",
    "name",
    "reason",
    "review_method",

    "stored_district",
    "polygon_district",

    "road_address",
    "lot_address",

    "latitude",
    "longitude",

    "kakao_status",
    "kakao_district",
    "kakao_region_3depth",

    "kakao_latitude",
    "kakao_longitude",
    "kakao_matched_address",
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
print("===== REVIEW SUMMARY =====")

for r in results:
    print(
        f"{r['id']} | "
        f"{r['name']} | "
        f"{r['reason']} | "
        f"{r['review_method']} | "
        f"stored={r['stored_district']} | "
        f"polygon={r['polygon_district']} | "
        f"kakao={r.get('kakao_district')} | "
        f"{r.get('kakao_status')}"
    )

print()
print(f"CSV written: {OUTPUT}")
