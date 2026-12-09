import argparse
import csv
import glob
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

CANDIDATES = (
    ROOT
    / "coordinate_auto_correct_candidates.csv"
)

COMPARISON = (
    ROOT
    / "corrected_coordinate_district_comparison.csv"
)

# 우리가 지금 "확실한 geocoding 결과"로 인정할 두 경우
KEEP_NEW_CLASSES = {
    "ALL_MATCH",
    "KAKAO_STORED_MATCH_POLYGON_MISMATCH",
}

EPS = 1e-7


parser = argparse.ArgumentParser()

parser.add_argument(
    "--apply",
    action="store_true",
    help="Actually modify places coordinates",
)

args = parser.parse_args()


if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL / DIRECT_URL not found"
    )


# --------------------------------------------------
# 가장 최근 correction backup 찾기
# --------------------------------------------------

backup_files = sorted(
    glob.glob(
        str(
            ROOT
            / "coordinate_correction_backup_*.csv"
        )
    )
)

if not backup_files:
    raise RuntimeError(
        "No coordinate correction backup found"
    )

BACKUP = Path(backup_files[-1])

print("backup =", BACKUP)


# --------------------------------------------------
# CSV 읽기
# --------------------------------------------------

with BACKUP.open(
    encoding="utf-8-sig",
    newline="",
) as f:
    backup_rows = list(
        csv.DictReader(f)
    )

with CANDIDATES.open(
    encoding="utf-8-sig",
    newline="",
) as f:
    candidate_rows = list(
        csv.DictReader(f)
    )

with COMPARISON.open(
    encoding="utf-8-sig",
    newline="",
) as f:
    comparison_rows = list(
        csv.DictReader(f)
    )


backup_by_id = {
    int(r["id"]): r
    for r in backup_rows
}

candidate_by_id = {
    int(r["id"]): r
    for r in candidate_rows
}

comparison_by_id = {
    int(r["id"]): r
    for r in comparison_rows
}


candidate_ids = sorted(
    candidate_by_id.keys()
)


# --------------------------------------------------
# 구조 sanity check
# --------------------------------------------------

if len(candidate_ids) != 100:
    raise RuntimeError(
        f"Expected 100 candidates, "
        f"got {len(candidate_ids)}"
    )


missing_backup = [
    i
    for i in candidate_ids
    if i not in backup_by_id
]

missing_comparison = [
    i
    for i in candidate_ids
    if i not in comparison_by_id
]

if missing_backup:
    raise RuntimeError(
        f"Missing backup rows: "
        f"{missing_backup}"
    )

if missing_comparison:
    raise RuntimeError(
        f"Missing comparison rows: "
        f"{missing_comparison}"
    )


# --------------------------------------------------
# 최종 상태 결정
#
# 80건:
#   KEEP_NEW_CLASSES
#   -> new coordinate 유지
#
# 20건:
#   나머지
#   -> backup old coordinate로 복구
# --------------------------------------------------

keep_new_ids = []

restore_old_ids = []


for place_id in candidate_ids:
    comparison = (
        comparison_by_id[
            place_id
        ]["comparison"]
    )

    if comparison in KEEP_NEW_CLASSES:
        keep_new_ids.append(place_id)
    else:
        restore_old_ids.append(place_id)


print()
print("===== FINAL PLAN =====")
print(
    "total candidates =",
    len(candidate_ids),
)
print(
    "KEEP NEW         =",
    len(keep_new_ids),
)
print(
    "RESTORE OLD      =",
    len(restore_old_ids),
)


print()
print("===== RESTORE OLD CASES =====")

for place_id in restore_old_ids:
    c = comparison_by_id[place_id]

    print(
        f"{place_id} | "
        f"{c['name']} | "
        f"{c['comparison']} | "
        f"stored={c['stored_district']} | "
        f"kakao={c['kakao_district']} | "
        f"polygon={c['polygon_district']}"
    )


# --------------------------------------------------
# backup old 좌표와 candidate old 좌표도
# 서로 같은지 확인
# --------------------------------------------------

for place_id in candidate_ids:
    backup = backup_by_id[place_id]
    candidate = candidate_by_id[place_id]

    backup_lat = float(
        backup["old_latitude"]
    )
    backup_lon = float(
        backup["old_longitude"]
    )

    candidate_lat = float(
        candidate["old_latitude"]
    )
    candidate_lon = float(
        candidate["old_longitude"]
    )

    if (
        abs(
            backup_lat
            - candidate_lat
        ) >= EPS
        or
        abs(
            backup_lon
            - candidate_lon
        ) >= EPS
    ):
        raise RuntimeError(
            f"{place_id}: "
            f"backup old coordinate "
            f"!= candidate old coordinate"
        )


# --------------------------------------------------
# 현재 DB 상태 확인
#
# 현재 좌표가 old 또는 new 중 하나여야 함.
# 그 외 값이면 작업 중단.
# --------------------------------------------------

with psycopg.connect(
    DATABASE_URL
) as conn:

    with conn.cursor() as cur:

        cur.execute("""
            SELECT
                id,
                name,
                latitude,
                longitude
            FROM places
            WHERE id = ANY(%s)
            ORDER BY id
        """, (candidate_ids,))

        current_rows = (
            cur.fetchall()
        )


if len(current_rows) != 100:
    raise RuntimeError(
        f"Expected 100 DB rows, "
        f"got {len(current_rows)}"
    )


current_old = []
current_new = []
current_other = []


for (
    place_id,
    name,
    latitude,
    longitude,
) in current_rows:

    candidate = (
        candidate_by_id[
            int(place_id)
        ]
    )

    old_lat = float(
        candidate["old_latitude"]
    )
    old_lon = float(
        candidate["old_longitude"]
    )

    new_lat = float(
        candidate["new_latitude"]
    )
    new_lon = float(
        candidate["new_longitude"]
    )

    db_lat = float(latitude)
    db_lon = float(longitude)

    is_old = (
        abs(db_lat - old_lat) < EPS
        and
        abs(db_lon - old_lon) < EPS
    )

    is_new = (
        abs(db_lat - new_lat) < EPS
        and
        abs(db_lon - new_lon) < EPS
    )

    if is_new:
        current_new.append(
            int(place_id)
        )

    elif is_old:
        current_old.append(
            int(place_id)
        )

    else:
        current_other.append({
            "id":
                int(place_id),

            "name":
                name,

            "latitude":
                db_lat,

            "longitude":
                db_lon,
        })


print()
print("===== CURRENT DB STATE =====")
print(
    "currently OLD =",
    len(current_old),
)
print(
    "currently NEW =",
    len(current_new),
)
print(
    "OTHER         =",
    len(current_other),
)


if current_other:
    print()
    print("Unexpected current coordinates:")

    for r in current_other:
        print(r)

    raise RuntimeError(
        "Unexpected coordinate state. "
        "Nothing will be changed."
    )


# --------------------------------------------------
# 기본은 DRY RUN
# --------------------------------------------------

if not args.apply:

    print()
    print(
        "===== DRY RUN ONLY ====="
    )

    print(
        "No DB rows were modified."
    )

    print()
    print(
        "Expected final state after --apply:"
    )

    print(
        "corrected NEW =",
        len(keep_new_ids),
    )

    print(
        "restored OLD  =",
        len(restore_old_ids),
    )

    print()
    print(
        "Run with --apply "
        "only after checking this output."
    )

    raise SystemExit(0)


# --------------------------------------------------
# APPLY
#
# 하나의 transaction에서:
#
# 1. 100건 모두 backup old 좌표로 복원
# 2. 확실한 80건만 new 좌표로 적용
#
# SELECT FOR UPDATE로 row lock
# --------------------------------------------------

with psycopg.connect(
    DATABASE_URL
) as conn:

    try:

        with conn.cursor() as cur:

            cur.execute("""
                SELECT
                    id,
                    latitude,
                    longitude
                FROM places
                WHERE id = ANY(%s)
                ORDER BY id
                FOR UPDATE
            """, (candidate_ids,))

            locked_rows = (
                cur.fetchall()
            )


            # ------------------------------
            # transaction 안에서도 다시
            # 현재 상태 검증
            # ------------------------------

            for (
                place_id,
                latitude,
                longitude,
            ) in locked_rows:

                place_id = int(
                    place_id
                )

                candidate = (
                    candidate_by_id[
                        place_id
                    ]
                )

                db_lat = float(
                    latitude
                )
                db_lon = float(
                    longitude
                )

                old_lat = float(
                    candidate[
                        "old_latitude"
                    ]
                )
                old_lon = float(
                    candidate[
                        "old_longitude"
                    ]
                )

                new_lat = float(
                    candidate[
                        "new_latitude"
                    ]
                )
                new_lon = float(
                    candidate[
                        "new_longitude"
                    ]
                )

                is_old = (
                    abs(
                        db_lat
                        - old_lat
                    ) < EPS
                    and
                    abs(
                        db_lon
                        - old_lon
                    ) < EPS
                )

                is_new = (
                    abs(
                        db_lat
                        - new_lat
                    ) < EPS
                    and
                    abs(
                        db_lon
                        - new_lon
                    ) < EPS
                )

                if not (
                    is_old
                    or is_new
                ):
                    raise RuntimeError(
                        f"Place {place_id}: "
                        f"coordinate changed "
                        f"before transaction"
                    )


            # ------------------------------
            # STEP 1:
            # 100건 전부 원래 좌표로 복원
            # ------------------------------

            restored = 0

            for place_id in candidate_ids:

                backup = (
                    backup_by_id[
                        place_id
                    ]
                )

                old_lat = float(
                    backup[
                        "old_latitude"
                    ]
                )

                old_lon = float(
                    backup[
                        "old_longitude"
                    ]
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
                        f"{place_id}: "
                        f"restore failed"
                    )

                restored += 1


            # ------------------------------
            # STEP 2:
            # 확실한 80건만 새 좌표 적용
            # ------------------------------

            corrected = 0

            for place_id in keep_new_ids:

                candidate = (
                    candidate_by_id[
                        place_id
                    ]
                )

                new_lat = float(
                    candidate[
                        "new_latitude"
                    ]
                )

                new_lon = float(
                    candidate[
                        "new_longitude"
                    ]
                )

                cur.execute("""
                    UPDATE places
                    SET
                        latitude = %s,
                        longitude = %s,
                        updated_at = NOW()
                    WHERE id = %s
                """, (
                    new_lat,
                    new_lon,
                    place_id,
                ))

                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"{place_id}: "
                        f"correction failed"
                    )

                corrected += 1


        conn.commit()


    except Exception:
        conn.rollback()
        raise


print()
print("===== APPLY COMPLETE =====")
print(
    "restored first =",
    restored,
)
print(
    "corrected NEW  =",
    corrected,
)
print(
    "kept OLD       =",
    len(restore_old_ids),
)


# --------------------------------------------------
# 최종 verification
# --------------------------------------------------

with psycopg.connect(
    DATABASE_URL
) as conn:

    with conn.cursor() as cur:

        cur.execute("""
            SELECT
                id,
                latitude,
                longitude
            FROM places
            WHERE id = ANY(%s)
        """, (candidate_ids,))

        final_rows = (
            cur.fetchall()
        )


final_new = 0
final_old = 0
final_wrong = []


for (
    place_id,
    latitude,
    longitude,
) in final_rows:

    place_id = int(
        place_id
    )

    candidate = (
        candidate_by_id[
            place_id
        ]
    )

    db_lat = float(
        latitude
    )
    db_lon = float(
        longitude
    )

    old_lat = float(
        candidate[
            "old_latitude"
        ]
    )
    old_lon = float(
        candidate[
            "old_longitude"
        ]
    )

    new_lat = float(
        candidate[
            "new_latitude"
        ]
    )
    new_lon = float(
        candidate[
            "new_longitude"
        ]
    )

    should_be_new = (
        place_id
        in keep_new_ids
    )

    if should_be_new:
        ok = (
            abs(
                db_lat
                - new_lat
            ) < EPS
            and
            abs(
                db_lon
                - new_lon
            ) < EPS
        )

        if ok:
            final_new += 1
        else:
            final_wrong.append(
                place_id
            )

    else:
        ok = (
            abs(
                db_lat
                - old_lat
            ) < EPS
            and
            abs(
                db_lon
                - old_lon
            ) < EPS
        )

        if ok:
            final_old += 1
        else:
            final_wrong.append(
                place_id
            )


print()
print(
    "===== FINAL VERIFICATION ====="
)
print(
    "NEW correct =",
    final_new,
)
print(
    "OLD restored=",
    final_old,
)
print(
    "wrong       =",
    len(final_wrong),
)

if final_wrong:
    print(
        "Wrong IDs:",
        final_wrong,
    )
    raise RuntimeError(
        "Final verification failed"
    )

print()
print(
    "FINAL STATE OK"
)
