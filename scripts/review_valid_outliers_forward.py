import json
import math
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

TARGET_IDS = [43580, 57611, 159165]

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
            "status": "NO_RESULT",
            "matched_address": None,
            "district": None,
            "latitude": None,
            "longitude": None,
        }

    doc = docs[0]

    road = doc.get("road_address") or {}
    lot = doc.get("address") or {}

    return {
        "status": "OK",
        "matched_address": (
            road.get("address_name")
            or lot.get("address_name")
            or doc.get("address_name")
        ),
        "district": (
            road.get("region_2depth_name")
            or lot.get("region_2depth_name")
        ),
        "latitude": float(doc["y"]),
        "longitude": float(doc["x"]),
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
                p.road_address,
                p.lot_address,
                p.latitude,
                p.longitude,
                r.name AS stored_district
            FROM places p
            LEFT JOIN regions r
              ON r.id = p.district_region_id
            WHERE p.id = ANY(%s)
            ORDER BY p.id
        """, (TARGET_IDS,))

        cols = [d.name for d in cur.description]

        rows = [
            dict(zip(cols, row))
            for row in cur.fetchall()
        ]


print("===== FORWARD REVIEW =====")

for row in rows:
    address = (
        row["road_address"]
        or row["lot_address"]
    )

    db_lat = (
        float(row["latitude"])
        if row["latitude"] is not None
        else None
    )

    db_lon = (
        float(row["longitude"])
        if row["longitude"] is not None
        else None
    )

    print()
    print(
        f"[{row['id']}] {row['name']}"
    )
    print(
        f"DB address   : {address}"
    )
    print(
        f"DB coordinate: {db_lat}, {db_lon}"
    )

    if not address:
        print("FORWARD      : NO_ADDRESS")
        continue

    try:
        geo = forward_geocode(address)
    except Exception as e:
        print(f"FORWARD      : ERROR {e}")
        continue

    print(
        f"FORWARD      : {geo['status']}"
    )
    print(
        f"Kakao address: {geo['matched_address']}"
    )
    print(
        f"Kakao district: {geo['district']}"
    )
    print(
        f"Kakao coord  : "
        f"{geo['latitude']}, {geo['longitude']}"
    )

    if (
        geo["status"] == "OK"
        and db_lat is not None
        and db_lon is not None
    ):
        distance = haversine_m(
            db_lat,
            db_lon,
            geo["latitude"],
            geo["longitude"],
        )

        print(
            f"Distance     : {distance:.2f} m"
        )
