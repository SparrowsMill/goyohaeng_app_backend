import argparse
import os
from pathlib import Path

import pandas as pd
import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "invalid_coordinate_correction_review.csv"

TOL = 1e-6


def same(a, b):
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= TOL


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually restore corrected coordinates to old coordinates",
    )
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")

    db_url = (
        os.getenv("DIRECT_URL")
        or os.getenv("DATABASE_URL")
    )

    if not db_url:
        raise RuntimeError(
            "DIRECT_URL or DATABASE_URL not found"
        )

    df = pd.read_csv(HISTORY)

    required = {
        "id",
        "old_latitude",
        "old_longitude",
        "new_latitude",
        "new_longitude",
    }

    missing = required - set(df.columns)
    if missing:
        raise RuntimeError(
            f"Missing columns: {sorted(missing)}"
        )

    history = {
        int(row["id"]): {
            "old_lat": float(row["old_latitude"]),
            "old_lon": float(row["old_longitude"]),
            "new_lat": float(row["new_latitude"]),
            "new_lon": float(row["new_longitude"]),
        }
        for _, row in df.iterrows()
    }

    ids = list(history.keys())

    with psycopg.connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, latitude, longitude
                FROM places
                WHERE id = ANY(%s)
                """,
                (ids,),
            )

            current = {
                int(pid): (lat, lon)
                for pid, lat, lon in cur.fetchall()
            }

        already_old = []
        currently_new = []
        other = []
        missing_ids = []

        for pid, h in history.items():
            if pid not in current:
                missing_ids.append(pid)
                continue

            lat, lon = current[pid]

            if same(lat, h["old_lat"]) and same(lon, h["old_lon"]):
                already_old.append(pid)

            elif same(lat, h["new_lat"]) and same(lon, h["new_lon"]):
                currently_new.append(pid)

            else:
                other.append(
                    (
                        pid,
                        lat,
                        lon,
                        h["old_lat"],
                        h["old_lon"],
                        h["new_lat"],
                        h["new_lon"],
                    )
                )

        print("===== PRE-V3 BASELINE RESTORE =====")
        print("history rows :", len(history))
        print("already OLD  :", len(already_old))
        print("currently NEW:", len(currently_new))
        print("OTHER        :", len(other))
        print("missing IDs  :", len(missing_ids))

        print("\nNEW -> OLD:")
        print(sorted(currently_new))

        if other:
            print("\nERROR: coordinates matching neither OLD nor NEW:")
            for x in other:
                print(x)

            print("\nABORTING. DB unchanged.")
            conn.rollback()
            return

        if missing_ids:
            print("\nERROR: IDs missing from places:")
            print(sorted(missing_ids))
            print("\nABORTING. DB unchanged.")
            conn.rollback()
            return

        if not args.apply:
            print("\nDRY RUN ONLY - DB unchanged.")
            conn.rollback()
            return

        changed = 0

        with conn.cursor() as cur:
            for pid in currently_new:
                h = history[pid]

                # optimistic concurrency:
                # current coordinate가 여전히 NEW일 때만 OLD로 복원
                cur.execute(
                    """
                    UPDATE places
                    SET
                        latitude = %s,
                        longitude = %s
                    WHERE id = %s
                      AND ABS(latitude - %s) <= %s
                      AND ABS(longitude - %s) <= %s
                    """,
                    (
                        h["old_lat"],
                        h["old_lon"],
                        pid,
                        h["new_lat"],
                        TOL,
                        h["new_lon"],
                        TOL,
                    ),
                )

                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"Concurrent/unexpected change for place_id={pid}. "
                        "Entire transaction will roll back."
                    )

                changed += 1

        conn.commit()

        print("\nAPPLIED.")
        print("restored NEW -> OLD:", changed)
        print("already OLD unchanged:", len(already_old))


if __name__ == "__main__":
    main()
