import csv
import os
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

DATABASE_URL = (
    os.getenv("DIRECT_URL")
    or os.getenv("DATABASE_URL")
)

INPUT = ROOT / "coordinate_auto_correct_candidates.csv"

timestamp = datetime.now(
    timezone.utc
).strftime("%Y%m%dT%H%M%SZ")

BACKUP = ROOT / f"coordinate_correction_backup_{timestamp}.csv"


if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL / DIRECT_URL not found"
    )


with INPUT.open(
    "r",
    encoding="utf-8-sig",
    newline="",
) as f:
    rows = list(csv.DictReader(f))


if not rows:
    raise RuntimeError(
        "No correction candidates found"
    )


print("candidates =", len(rows))


# -----------------------------------------
# 1. 현재 DB 값을 읽어서
#    review 시점 이후 변경 여부 확인
# -----------------------------------------

ids = [
    int(row["id"])
    for row in rows
]

candidate_by_id = {
    int(row["id"]): row
    for row in rows
}


with psycopg.connect(DATABASE_URL) as conn:
    with conn.cursor() as cur:

        cur.execute("""
            SELECT
                id,
                name,
                latitude,
                longitude,
                road_address,
                lot_address,
                district_region_id,
                updated_at
            FROM places
            WHERE id = ANY(%s)
            ORDER BY id
        """, (ids,))

        columns = [
            desc.name
            for desc in cur.description
        ]

        current_rows = [
            dict(zip(columns, row))
            for row in cur.fetchall()
        ]


if len(current_rows) != len(rows):
    raise RuntimeError(
        f"Expected {len(rows)} places, "
        f"but found {len(current_rows)}"
    )


# -----------------------------------------
# 2. 백업
# -----------------------------------------

backup_fields = [
    "id",
    "name",

    "old_latitude",
    "old_longitude",

    "new_latitude",
    "new_longitude",

    "road_address",
    "lot_address",

    "district_region_id",
    "updated_at",
]


with BACKUP.open(
    "w",
    encoding="utf-8-sig",
    newline="",
) as f:

    writer = csv.DictWriter(
        f,
        fieldnames=backup_fields,
    )

    writer.writeheader()

    for db_row in current_rows:
        candidate = candidate_by_id[
            int(db_row["id"])
        ]

        writer.writerow({
            "id": db_row["id"],
            "name": db_row["name"],

            "old_latitude":
                db_row["latitude"],

            "old_longitude":
                db_row["longitude"],

            "new_latitude":
                candidate["new_latitude"],

            "new_longitude":
                candidate["new_longitude"],

            "road_address":
                db_row["road_address"],

            "lot_address":
                db_row["lot_address"],

            "district_region_id":
                db_row["district_region_id"],

            "updated_at":
                db_row["updated_at"],
        })


print("backup =", BACKUP)


# -----------------------------------------
# 3. stale check
#
# review 당시 old coordinate와
# 현재 DB coordinate가 달라졌다면
# 자동 수정하지 않는다.
# -----------------------------------------

safe_rows = []
stale_rows = []

EPS = 1e-7


for db_row in current_rows:
    place_id = int(db_row["id"])

    candidate = candidate_by_id[
        place_id
    ]

    current_lat = (
        float(db_row["latitude"])
        if db_row["latitude"] is not None
        else None
    )

    current_lon = (
        float(db_row["longitude"])
        if db_row["longitude"] is not None
        else None
    )

    reviewed_old_lat = float(
        candidate["old_latitude"]
    )

    reviewed_old_lon = float(
        candidate["old_longitude"]
    )

    same_as_reviewed = (
        current_lat is not None
        and current_lon is not None
        and abs(
            current_lat - reviewed_old_lat
        ) < EPS
        and abs(
            current_lon - reviewed_old_lon
        ) < EPS
    )

    if same_as_reviewed:
        safe_rows.append(candidate)
    else:
        stale_rows.append({
            "id": place_id,
            "name": db_row["name"],
            "current_latitude":
                current_lat,
            "current_longitude":
                current_lon,
            "reviewed_old_latitude":
                reviewed_old_lat,
            "reviewed_old_longitude":
                reviewed_old_lon,
        })


print()
print("===== PRE-UPDATE CHECK =====")
print("safe  =", len(safe_rows))
print("stale =", len(stale_rows))


if stale_rows:
    print()
    print("STALE ROWS:")

    for row in stale_rows:
        print(
            f"{row['id']} | "
            f"{row['name']} | "
            f"current=("
            f"{row['current_latitude']}, "
            f"{row['current_longitude']}) | "
            f"reviewed=("
            f"{row['reviewed_old_latitude']}, "
            f"{row['reviewed_old_longitude']})"
        )


if len(safe_rows) != len(rows):
    raise RuntimeError(
        "Some rows changed after review. "
        "No coordinates were updated."
    )


# -----------------------------------------
# 4. Transaction UPDATE
# -----------------------------------------

updated = 0


with psycopg.connect(DATABASE_URL) as conn:

    try:
        with conn.cursor() as cur:

            for row in safe_rows:

                place_id = int(
                    row["id"]
                )

                old_lat = float(
                    row["old_latitude"]
                )

                old_lon = float(
                    row["old_longitude"]
                )

                new_lat = float(
                    row["new_latitude"]
                )

                new_lon = float(
                    row["new_longitude"]
                )

                cur.execute("""
                    UPDATE places
                    SET
                        latitude = %s,
                        longitude = %s,
                        updated_at = NOW()
                    WHERE id = %s
                      AND ABS(
                          latitude::double precision
                          - %s
                      ) < 0.0000001
                      AND ABS(
                          longitude::double precision
                          - %s
                      ) < 0.0000001
                """, (
                    new_lat,
                    new_lon,
                    place_id,
                    old_lat,
                    old_lon,
                ))

                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"Place {place_id}: "
                        f"expected update count 1, "
                        f"got {cur.rowcount}"
                    )

                updated += 1

        conn.commit()

    except Exception:
        conn.rollback()
        raise


print()
print("===== UPDATE COMPLETE =====")
print("updated =", updated)
print("backup  =", BACKUP)
