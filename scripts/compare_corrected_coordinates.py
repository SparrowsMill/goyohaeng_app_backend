import csv
import json
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

import geopandas as gpd
import pandas as pd
from dotenv import load_dotenv
from shapely.geometry import Point


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

KAKAO_KEY = (
    os.getenv("KAKAO_REST_API_KEY")
    or os.getenv("KAKAO_API_KEY")
)

INPUT = ROOT / "coordinate_auto_correct_candidates.csv"
OUTPUT = ROOT / "corrected_coordinate_district_comparison.csv"

SHAPEFILE = (
    ROOT
    / "scripts"
    / "data"
    / "seoul_district_boundary"
    / "DRL_DST_AS.shp"
)


if not KAKAO_KEY:
    raise RuntimeError(
        "Kakao REST API key not found"
    )

if not INPUT.exists():
    raise RuntimeError(
        f"Input CSV not found: {INPUT}"
    )

if not SHAPEFILE.exists():
    raise RuntimeError(
        f"Shapefile not found: {SHAPEFILE}"
    )


# --------------------------------------------------
# Kakao: 좌표 -> 행정구역
# --------------------------------------------------

def kakao_region(longitude, latitude):
    params = urllib.parse.urlencode({
        "x": longitude,
        "y": latitude,
    })

    url = (
        "https://dapi.kakao.com/"
        "v2/local/geo/coord2regioncode.json"
        f"?{params}"
    )

    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"KakaoAK {KAKAO_KEY}"
        },
    )

    with urllib.request.urlopen(
        req,
        timeout=15,
    ) as response:
        data = json.loads(
            response.read().decode("utf-8")
        )

    docs = data.get("documents", [])

    if not docs:
        return {
            "kakao_status": "NO_RESULT",
            "kakao_district": None,
            "kakao_legal_dong": None,
            "kakao_admin_dong": None,
        }

    legal = next(
        (
            d for d in docs
            if d.get("region_type") == "B"
        ),
        None,
    )

    admin = next(
        (
            d for d in docs
            if d.get("region_type") == "H"
        ),
        None,
    )

    selected = legal or admin

    return {
        "kakao_status": "OK",

        "kakao_district":
            selected.get("region_2depth_name")
            if selected
            else None,

        "kakao_legal_dong":
            legal.get("region_3depth_name")
            if legal
            else None,

        "kakao_admin_dong":
            admin.get("region_3depth_name")
            if admin
            else None,
    }


# --------------------------------------------------
# 1. correction candidate 읽기
# --------------------------------------------------

with INPUT.open(
    "r",
    encoding="utf-8-sig",
    newline="",
) as f:
    rows = list(csv.DictReader(f))


print("Candidates:", len(rows))


# --------------------------------------------------
# 2. 서울 자치구 polygon 로드
# --------------------------------------------------

print("Loading Seoul district polygons...")

districts = gpd.read_file(
    SHAPEFILE,
    encoding="cp949",
)

if districts.crs is None:
    raise RuntimeError(
        "Shapefile CRS is missing"
    )

districts = districts.to_crs(
    "EPSG:4326"
)

# 같은 구가 여러 geometry로 존재할 가능성을 고려하여 dissolve
districts = (
    districts[
        ["HAD_NAM", "geometry"]
    ]
    .dropna(
        subset=["HAD_NAM"]
    )
    .dissolve(
        by="HAD_NAM",
        as_index=False,
    )
)

print(
    "Polygon districts:",
    len(districts),
)


# --------------------------------------------------
# 3. new coordinate -> polygon district
# --------------------------------------------------

points_df = pd.DataFrame({
    "id": [
        int(r["id"])
        for r in rows
    ],

    "latitude": [
        float(r["new_latitude"])
        for r in rows
    ],

    "longitude": [
        float(r["new_longitude"])
        for r in rows
    ],
})


points_gdf = gpd.GeoDataFrame(
    points_df,
    geometry=[
        Point(lon, lat)
        for lat, lon in zip(
            points_df["latitude"],
            points_df["longitude"],
        )
    ],
    crs="EPSG:4326",
)


joined = gpd.sjoin(
    points_gdf,
    districts,
    how="left",
    predicate="intersects",
)


polygon_by_id = {}

for place_id, group in joined.groupby("id"):
    names = [
        name
        for name in group["HAD_NAM"].tolist()
        if pd.notna(name)
    ]

    unique_names = sorted(
        set(names)
    )

    if len(unique_names) == 0:
        polygon_by_id[int(place_id)] = None

    elif len(unique_names) == 1:
        polygon_by_id[int(place_id)] = (
            unique_names[0]
        )

    else:
        polygon_by_id[int(place_id)] = (
            "MULTIPLE:"
            + "|".join(unique_names)
        )


# --------------------------------------------------
# 4. Kakao와 비교
# --------------------------------------------------

results = []


for i, row in enumerate(
    rows,
    start=1,
):
    place_id = int(row["id"])

    new_lat = float(
        row["new_latitude"]
    )

    new_lon = float(
        row["new_longitude"]
    )

    stored = row["stored_district"]

    polygon = polygon_by_id.get(
        place_id
    )

    print(
        f"[{i:03d}/{len(rows)}] "
        f"{place_id} {row['name']}"
    )

    try:
        kakao = kakao_region(
            new_lon,
            new_lat,
        )

    except Exception as e:
        kakao = {
            "kakao_status":
                f"ERROR: {e}",
            "kakao_district":
                None,
            "kakao_legal_dong":
                None,
            "kakao_admin_dong":
                None,
        }

    kakao_district = (
        kakao["kakao_district"]
    )

    # ----------------------------------
    # 비교 결과 분류
    # ----------------------------------

    if kakao_district is None:
        comparison = "KAKAO_NO_RESULT"

    elif (
        stored == kakao_district
        and stored == polygon
    ):
        comparison = "ALL_MATCH"

    elif (
        stored == kakao_district
        and polygon != stored
    ):
        comparison = (
            "KAKAO_STORED_MATCH_"
            "POLYGON_MISMATCH"
        )

    elif (
        kakao_district == polygon
        and stored != kakao_district
    ):
        comparison = (
            "KAKAO_POLYGON_MATCH_"
            "STORED_MISMATCH"
        )

    elif (
        stored == polygon
        and kakao_district != stored
    ):
        comparison = (
            "STORED_POLYGON_MATCH_"
            "KAKAO_MISMATCH"
        )

    else:
        comparison = "THREE_WAY_MISMATCH"

    results.append({
        "id":
            place_id,

        "name":
            row["name"],

        "road_address":
            row["road_address"],

        "stored_district":
            stored,

        "new_latitude":
            new_lat,

        "new_longitude":
            new_lon,

        "kakao_status":
            kakao["kakao_status"],

        "kakao_district":
            kakao_district,

        "kakao_legal_dong":
            kakao["kakao_legal_dong"],

        "kakao_admin_dong":
            kakao["kakao_admin_dong"],

        "polygon_district":
            polygon,

        "comparison":
            comparison,

        "old_latitude":
            row["old_latitude"],

        "old_longitude":
            row["old_longitude"],

        "distance_m":
            row["distance_m"],
    })

    time.sleep(0.05)


# --------------------------------------------------
# 5. CSV 저장
# --------------------------------------------------

fieldnames = [
    "id",
    "name",

    "road_address",
    "stored_district",

    "new_latitude",
    "new_longitude",

    "kakao_status",
    "kakao_district",
    "kakao_legal_dong",
    "kakao_admin_dong",

    "polygon_district",

    "comparison",

    "old_latitude",
    "old_longitude",
    "distance_m",
]


with OUTPUT.open(
    "w",
    encoding="utf-8-sig",
    newline="",
) as f:
    writer = csv.DictWriter(
        f,
        fieldnames=fieldnames,
    )

    writer.writeheader()
    writer.writerows(results)


# --------------------------------------------------
# 6. Summary
# --------------------------------------------------

print()
print("===== SUMMARY =====")

counts = {}

for r in results:
    key = r["comparison"]
    counts[key] = (
        counts.get(key, 0)
        + 1
    )

for key in sorted(counts):
    print(
        f"{key:45s} = "
        f"{counts[key]}"
    )


print()
print(
    "===== KAKAO=STORED BUT "
    "POLYGON!=STORED ====="
)

problem_rows = [
    r
    for r in results
    if r["comparison"]
    == (
        "KAKAO_STORED_MATCH_"
        "POLYGON_MISMATCH"
    )
]

for r in problem_rows:
    print(
        f"{r['id']} | "
        f"{r['name']} | "
        f"stored={r['stored_district']} | "
        f"kakao={r['kakao_district']} | "
        f"polygon={r['polygon_district']} | "
        f"coord=("
        f"{r['new_latitude']}, "
        f"{r['new_longitude']}) | "
        f"{r['road_address']}"
    )


print()
print(
    "===== OTHER DISAGREEMENTS ====="
)

for r in results:
    if r["comparison"] in {
        "ALL_MATCH",
        (
            "KAKAO_STORED_MATCH_"
            "POLYGON_MISMATCH"
        ),
    }:
        continue

    print(
        f"{r['id']} | "
        f"{r['name']} | "
        f"{r['comparison']} | "
        f"stored={r['stored_district']} | "
        f"kakao={r['kakao_district']} | "
        f"polygon={r['polygon_district']}"
    )


print()
print(
    f"CSV written: {OUTPUT}"
)
