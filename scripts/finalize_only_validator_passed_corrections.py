import argparse
import csv
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

DATABASE_URL = (
    os.getenv("DIRECT_URL")
    or os.getenv("DATABASE_URL")
)

CANDIDATES = ROOT / "coordinate_auto_correct_candidates.csv"
COMPARISON = ROOT / "corrected_coordinate_district_comparison.csv"

PENDING_OUTPUT = (
    ROOT / "coordinate_corrected_but_still_invalid.csv"
)

EPS = 1e-7

parser = argparse.ArgumentParser()
parser.add_argument(
    "--apply",
    action="store_true",
)
args = parser.parse_args()


if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL / DIRECT_URL not found"
    )


def read_csv(path):
    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:
        return list(csv.DictReader(f))


candidates = read_csv(CANDIDATES)
comparisons = read_csv(COMPARISON)

candidate_by_id = {
    int(r["id"]): r
    for r in candidates
}

comparison_by_id = {
    int(r["id"]): r
    for r in comparisons
}


# --------------------------------------------------
# 최종 세 그룹
# --------------------------------------------------

# 새 좌표가 현재 기준에서도 확실히 통과
keep_new_ids = sorted([
    int(r["id"])
    for r in comparisons
    if r["comparison"] == "ALL_MATCH"
])

# 주소/Kakao는 새 좌표를 지지하지만
# polygon validator에서는 계속 INVALID
pending_ids = sorted([
    int(r["id"])
    for r in comparisons
    if r["comparison"]
    == "KAKAO_STORED_MATCH_POLYGON_MISMATCH"
])

# 이미 이전 단계에서 OLD로 돌린 불확실 케이스
uncertain_ids = sorted([
    int(r["id"])
    for r in comparisons
    if r["comparison"] not in {
        "ALL_MATCH",
        "KAKAO_STORED_MATCH_POLYGON_MISMATCH",
    }
])


print("===== FINAL PLAN =====")
print("KEEP NEW                    =", len(keep_new_ids))
print("ROLLBACK + ANALYZE LATER    =", len(pending_ids))
print("ALREADY OLD / UNCERTAIN     =", len(uncertain_ids))


if (
    len(keep_new_ids)
    + len(pending_ids)
    + len(uncertain_ids)
    != 100
):
    raise RuntimeError(
        "Expected exactly 100 correction candidates"
    )


# --------------------------------------------------
# 70건 별도 CSV 저장
# DB 수정 여부와 관계없이 생성
# --------------------------------------------------

pending_rows = []

for place_id in pending_ids:
    comparison = comparison_by_id[place_id]
    candidate = candidate_by_id[place_id]

    pending_rows.append({
        **comparison,
        "original_latitude":
            candidate["old_latitude"],
        "original_longitude":
            candidate["old_longitude"],
        "geocoded_latitude":
            candidate["new_latitude"],
        "geocoded_longitude":
            candidate["new_longitude"],
        "analysis_status":
            "PENDING_VALIDATOR_CONFLICT_ANALYSIS",
    })


if pending_rows:
    fieldnames = list(
        pending_rows[0].keys()
    )

    with PENDING_OUTPUT.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=fieldnames,
        )
        writer.writeheader()
        writer.writerows(pending_rows)


print()
print(
    "Pending analysis CSV =",
    PENDING_OUTPUT,
)


# --------------------------------------------------
# 현재 DB 상태 확인
#
# 예상:
# 10 ALL_MATCH -> NEW
# 70 pending   -> NEW
# 20 uncertain -> OLD
# --------------------------------------------------

all_ids = sorted(candidate_by_id.keys())

with psycopg.connect(DATABASE_URL) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, latitude, longitude
            FROM places
            WHERE id = ANY(%s)
            ORDER BY id
        """, (all_ids,))

        db_rows = cur.fetchall()


current_old = []
current_new = []
current_other = []

for place_id, lat, lon in db_rows:
    place_id = int(place_id)

    c = candidate_by_id[place_id]

    db_lat = float(lat)
    db_lon = float(lon)

    old_lat = float(c["old_latitude"])
    old_lon = float(c["old_longitude"])

    new_lat = float(c["new_latitude"])
    new_lon = float(c["new_longitude"])

    if (
        abs(db_lat - new_lat) < EPS
        and
        abs(db_lon - new_lon) < EPS
    ):
        current_new.append(place_id)

    elif (
        abs(db_lat - old_lat) < EPS
        and
        abs(db_lon - old_lon) < EPS
    ):
        current_old.append(place_id)

    else:
        current_other.append(place_id)


print()
print("===== CURRENT DB STATE =====")
print("NEW   =", len(current_new))
print("OLD   =", len(current_old))
print("OTHER =", len(current_other))


if current_other:
    raise RuntimeError(
        f"Unexpected coordinate state: {current_other}"
    )


# 현재 우리가 기대하는 상태도 확인
bad_keep = [
    i for i in keep_new_ids
    if i not in current_new
]

bad_pending = [
    i for i in pending_ids
    if i not in current_new
]

bad_uncertain = [
    i for i in uncertain_ids
    if i not in current_old
]


if bad_keep or bad_pending or bad_uncertain:
    print()
    print("Unexpected group state:")
    print("KEEP NEW not new =", bad_keep)
    print("PENDING not new  =", bad_pending)
    print("UNCERTAIN not old=", bad_uncertain)

    raise RuntimeError(
        "Current DB state differs from expected state. "
        "Nothing changed."
    )


# --------------------------------------------------
# DRY RUN
# --------------------------------------------------

if not args.apply:
    print()
    print("===== DRY RUN ONLY =====")
    print("No DB rows modified.")
    print()
    print(
        "After --apply:"
    )
    print(
        "NEW (confirmed corrections) =",
        len(keep_new_ids),
    )
    print(
        "OLD (pending + uncertain)   =",
        len(pending_ids)
        + len(uncertain_ids),
    )
    raise SystemExit(0)


# --------------------------------------------------
# APPLY
#
# 70 pending만 NEW -> OLD 복원
# --------------------------------------------------

with psycopg.connect(DATABASE_URL) as conn:
    try:
        with conn.cursor() as cur:

            cur.execute("""
                SELECT id, latitude, longitude
                FROM places
                WHERE id = ANY(%s)
                ORDER BY id
                FOR UPDATE
            """, (pending_ids,))

            locked = cur.fetchall()

            if len(locked) != len(pending_ids):
                raise RuntimeError(
                    "Could not lock all pending rows"
                )

            # transaction 안에서도 NEW 상태 확인
            for place_id, lat, lon in locked:
                place_id = int(place_id)
                c = candidate_by_id[place_id]

                expected_lat = float(
                    c["new_latitude"]
                )
                expected_lon = float(
                    c["new_longitude"]
                )

                if not (
                    abs(
                        float(lat) - expected_lat
                    ) < EPS
                    and
                    abs(
                        float(lon) - expected_lon
                    ) < EPS
                ):
                    raise RuntimeError(
                        f"{place_id}: "
                        "coordinate changed before rollback"
                    )

            rolled_back = 0

            for place_id in pending_ids:
                c = candidate_by_id[place_id]

                old_lat = float(
                    c["old_latitude"]
                )
                old_lon = float(
                    c["old_longitude"]
                )

                cur.execute("""
                    UPDATE places
                    SET
                        latitude = %s,
                        longitude = %s,
                        updated_at = NOW()
                    WHERE id = %s
                """, (
                    old_lat,
                    old_lon,
                    place_id,
                ))

                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"{place_id}: rollback failed"
                    )

                rolled_back += 1

        conn.commit()

    except Exception:
        conn.rollback()
        raise


print()
print("===== APPLY COMPLETE =====")
print(
    "rolled back pending =",
    rolled_back,
)


# --------------------------------------------------
# 최종 검증
#
# 10 -> NEW
# 90 -> OLD
# --------------------------------------------------

with psycopg.connect(DATABASE_URL) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, latitude, longitude
            FROM places
            WHERE id = ANY(%s)
        """, (all_ids,))

        final_rows = cur.fetchall()


final_new = 0
final_old = 0
wrong = []

for place_id, lat, lon in final_rows:
    place_id = int(place_id)
    c = candidate_by_id[place_id]

    db_lat = float(lat)
    db_lon = float(lon)

    old_lat = float(c["old_latitude"])
    old_lon = float(c["old_longitude"])

    new_lat = float(c["new_latitude"])
    new_lon = float(c["new_longitude"])

    if place_id in keep_new_ids:
        ok = (
            abs(db_lat - new_lat) < EPS
            and
            abs(db_lon - new_lon) < EPS
        )

        if ok:
            final_new += 1
        else:
            wrong.append(place_id)

    else:
        ok = (
            abs(db_lat - old_lat) < EPS
            and
            abs(db_lon - old_lon) < EPS
        )

        if ok:
            final_old += 1
        else:
            wrong.append(place_id)


print()
print("===== FINAL VERIFICATION =====")
print("NEW confirmed =", final_new)
print("OLD restored  =", final_old)
print("wrong         =", len(wrong))

if wrong:
    print("Wrong IDs =", wrong)
    raise RuntimeError(
        "Final verification failed"
    )

print()
print("FINAL STATE OK")
