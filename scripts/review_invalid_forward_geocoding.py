import csv
import json
import math
import os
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

OUTPUT = ROOT / "invalid_forward_geocoding_review.csv"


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
            "geocode_status": "NO_RESULT",
            "geocoded_address": None,
            "geocoded_district": None,
            "new_latitude": None,
            "new_longitude": None,
        }

    doc = docs[0]

    road = doc.get("road_address") or {}
    lot = doc.get("address") or {}

    return {
        "geocode_status": "OK",

        "geocoded_address": (
            road.get("address_name")
            or lot.get("address_name")
            or doc.get("address_name")
        ),

        "geocoded_district": (
            road.get("region_2depth_name")
            or lot.get("region_2depth_name")
        ),

        "new_latitude": float(doc["y"]),
        "new_longitude": float(doc["x"]),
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


def decide(row):
    if row["geocode_status"] != "OK":
        return "REVIEW_NO_GEOCODE_RESULT"

    if not row["geocoded_district"]:
        return "REVIEW_NO_GEOCODE_DISTRICT"

    if not row["stored_district"]:
        return "REVIEW_NO_STORED_DISTRICT"

    if row["geocoded_district"] != row["stored_district"]:
        return "REVIEW_DISTRICT_MISMATCH"

    if (
        row["new_latitude"] is None
        or row["new_longitude"] is None
    ):
        return "REVIEW_NO_NEW_COORDINATE"

    return "SAFE_TO_CORRECT"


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
                v.reason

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

        cols = [d.name for d in cur.description]

        rows = [
            dict(zip(cols, row))
            for row in cur.fetchall()
        ]


print("INVALID rows:", len(rows))

results = []


for i, row in enumerate(rows, start=1):
    address = (
        row["road_address"]
        or row["lot_address"]
    )

    print(
        f"[{i:03d}/{len(rows)}] "
        f"{row['id']} {row['name']} "
        f"reason={row['reason']}"
    )

    if not address:
        geo = {
            "geocode_status": "NO_ADDRESS",
            "geocoded_address": None,
            "geocoded_district": None,
            "new_latitude": None,
            "new_longitude": None,
        }

    else:
        try:
            geo = forward_geocode(address)

        except Exception as e:
            geo = {
                "geocode_status": f"ERROR: {e}",
                "geocoded_address": None,
                "geocoded_district": None,
                "new_latitude": None,
                "new_longitude": None,
            }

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

    distance_m = None

    if (
        old_lat is not None
        and old_lon is not None
        and geo["new_latitude"] is not None
        and geo["new_longitude"] is not None
    ):
        distance_m = haversine_m(
            old_lat,
            old_lon,
            geo["new_latitude"],
            geo["new_longitude"],
        )

    result = {
        **row,
        **geo,

        "old_latitude": old_lat,
        "old_longitude": old_lon,

        "distance_m": (
            round(distance_m, 2)
            if distance_m is not None
            else None
        ),
    }

    result["decision"] = decide(result)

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

    "geocode_status",
    "geocoded_address",
    "geocoded_district",

    "new_latitude",
    "new_longitude",

    "distance_m",

    "decision",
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

counts = {}

for r in results:
    key = r["decision"]
    counts[key] = counts.get(key, 0) + 1

for key in sorted(counts):
    print(f"{key:30s} = {counts[key]}")


print()
print("===== DISTANCE SUMMARY =====")

distances = [
    r["distance_m"]
    for r in results
    if r["distance_m"] is not None
]

if distances:
    distances_sorted = sorted(distances)

    def percentile(p):
        idx = int(
            round(
                (len(distances_sorted) - 1) * p
            )
        )
        return distances_sorted[idx]

    print("median =", percentile(0.50), "m")
    print("p90    =", percentile(0.90), "m")
    print("p95    =", percentile(0.95), "m")
    print("p99    =", percentile(0.99), "m")
    print("max    =", max(distances), "m")


print()
print("===== REVIEW ROWS =====")

review_rows = [
    r
    for r in results
    if r["decision"] != "SAFE_TO_CORRECT"
]

for r in review_rows:
    print(
        f"{r['id']} | "
        f"{r['name']} | "
        f"{r['reason']} | "
        f"{r['decision']} | "
        f"stored={r['stored_district']} | "
        f"kakao={r['geocoded_district']} | "
        f"address={r['road_address'] or r['lot_address']}"
    )


print()
print("total =", len(results))
print(
    "safe =",
    sum(
        r["decision"] == "SAFE_TO_CORRECT"
        for r in results
    )
)
print(
    "review =",
    len(review_rows)
)

print()
print(f"CSV written: {OUTPUT}")
