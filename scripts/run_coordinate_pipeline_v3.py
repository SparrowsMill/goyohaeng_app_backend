import argparse
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = ROOT / "scripts" / "validate_place_coordinates.py"
REPAIR = ROOT / "scripts" / "apply_verified_coordinate_repairs_v3.py"
BATCH_SIZE = 250


def run(command):
    subprocess.run([str(arg) for arg in command], cwd=ROOT, check=True)


def run_pipeline(place_ids, apply, strict_api_errors=False):
    targets = [arg for place_id in place_ids for arg in ("--place-id", str(place_id))]
    strict = ["--strict-api-errors"] if strict_api_errors else []
    apply_flag = ["--apply"] if apply else []

    with TemporaryDirectory(prefix="goyohaeng-v3-") as directory:
        initial = ["--review-csv", Path(directory) / "initial.csv"]
        # Keep the customary review export for manual full runs.
        final = ["--review-csv", Path(directory) / "final.csv"] if place_ids else []

        print("[1/3] Initial V3 validation", flush=True)
        run([sys.executable, VALIDATOR, *targets, *initial, *strict])

        print("[2/3] Verified coordinate repair", flush=True)
        run([sys.executable, REPAIR, *initial, *strict, *apply_flag])

        print("[3/3] Final V3 validation", flush=True)
        run([sys.executable, VALIDATOR, *targets, *final, *strict, *apply_flag])


def run_tour_pending(apply):
    import os

    import psycopg
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    db_url = os.getenv("DIRECT_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        raise RuntimeError("DIRECT_URL or DATABASE_URL not found")

    # Exiting this dedicated session releases the job lock, even on failure.
    with psycopg.connect(db_url, autocommit=True) as conn:
        locked = conn.execute(
            "SELECT pg_try_advisory_lock(47806, 3)"
        ).fetchone()[0]
        if not locked:
            print("Tour coordinate pipeline is already running.", flush=True)
            return

        pending = conn.execute(
            """
            SELECT place_id FROM place_coordinate_validations
            WHERE status = 'UNKNOWN' AND reason = 'TOUR_SYNC_PENDING'
            ORDER BY place_id
            """
        ).fetchall()

        print(f"Tour places pending coordinate validation: {len(pending)}", flush=True)
        for start in range(0, len(pending), BATCH_SIZE):
            place_ids = [row[0] for row in pending[start:start + BATCH_SIZE]]
            run_pipeline(place_ids, apply, strict_api_errors=True)


def main():
    parser = argparse.ArgumentParser()
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--place-id", action="append", type=int)
    targets.add_argument("--tour-pending", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    if args.place_id and any(place_id < 1 for place_id in args.place_id):
        parser.error("--place-id must be positive")

    if args.tour_pending:
        run_tour_pending(args.apply)
    else:
        run_pipeline(args.place_id or [], args.apply)
    print("PIPELINE COMPLETE" if args.apply else "DRY RUN COMPLETE")


if __name__ == "__main__":
    main()
