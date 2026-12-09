import importlib.util
import math
import sys
from collections import Counter
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]

VALIDATOR_PATH = (
    ROOT
    / "scripts"
    / "validate_place_coordinates.py"
)

BOUNDARY_FILE = (
    ROOT
    / "coordinate_corrected_but_still_invalid.csv"
)


# ============================================================
# utilities
# ============================================================

def norm_col(value):
    return (
        str(value)
        .strip()
        .lower()
        .replace("-", "_")
        .replace(" ", "_")
    )


def find_column(columns, candidates):
    mapping = {
        norm_col(c): c
        for c in columns
    }

    for candidate in candidates:
        if candidate in mapping:
            return mapping[candidate]

    return None


def almost_equal(a, b, tol=1e-6):
    try:
        if pd.isna(a) or pd.isna(b):
            return False

        return (
            abs(float(a) - float(b))
            <= tol
        )

    except Exception:
        return False


# ============================================================
# correction CSV discovery
# ============================================================

def discover_correction_csv():
    """
    old/new 좌표가 모두 들어 있는 correction CSV를 자동 탐색.
    """

    candidates = []

    csv_paths = list(
        ROOT.glob("*.csv")
    ) + list(
        (ROOT / "scripts").glob("*.csv")
    )

    for path in csv_paths:
        try:
            df = pd.read_csv(
                path,
                nrows=5,
            )
        except Exception:
            continue

        cols = list(df.columns)

        place_id = find_column(
            cols,
            [
                "place_id",
                "placeid",
                "id",
            ],
        )

        old_lat = find_column(
            cols,
            [
                "old_latitude",
                "old_lat",
                "original_latitude",
                "original_lat",
                "before_latitude",
                "previous_latitude",
            ],
        )

        old_lon = find_column(
            cols,
            [
                "old_longitude",
                "old_lon",
                "original_longitude",
                "original_lon",
                "before_longitude",
                "previous_longitude",
            ],
        )

        new_lat = find_column(
            cols,
            [
                "new_latitude",
                "new_lat",
                "corrected_latitude",
                "corrected_lat",
                "candidate_latitude",
                "candidate_lat",
            ],
        )

        new_lon = find_column(
            cols,
            [
                "new_longitude",
                "new_lon",
                "corrected_longitude",
                "corrected_lon",
                "candidate_longitude",
                "candidate_lon",
            ],
        )

        if all([
            place_id,
            old_lat,
            old_lon,
            new_lat,
            new_lon,
        ]):
            try:
                full = pd.read_csv(path)
            except Exception:
                continue

            score = 0

            # 우리가 찾는 파일은 당시 약 100건짜리 correction 후보.
            if 80 <= len(full) <= 120:
                score += 100

            if "correct" in path.name.lower():
                score += 20

            if "coordinate" in path.name.lower():
                score += 10

            candidates.append(
                (
                    score,
                    path,
                    full,
                    {
                        "place_id": place_id,
                        "old_lat": old_lat,
                        "old_lon": old_lon,
                        "new_lat": new_lat,
                        "new_lon": new_lon,
                    },
                )
            )

    if not candidates:
        print(
            "\nERROR: old/new 좌표가 들어 있는 "
            "correction CSV를 자동으로 찾지 못했습니다."
        )

        print(
            "\n현재 발견된 coordinate/correction CSV:"
        )

        for path in sorted(
            ROOT.glob("*.csv")
        ):
            if (
                "coord" in path.name.lower()
                or "correct" in path.name.lower()
            ):
                try:
                    df = pd.read_csv(
                        path,
                        nrows=1,
                    )

                    print(
                        f"- {path.name}"
                    )

                    print(
                        "  columns =",
                        list(df.columns),
                    )

                except Exception:
                    pass

        sys.exit(2)

    candidates.sort(
        key=lambda x: x[0],
        reverse=True,
    )

    return candidates[0]


# ============================================================
# validator import
# ============================================================

def load_validator():
    spec = (
        importlib.util
        .spec_from_file_location(
            "validator_v3_regression",
            VALIDATOR_PATH,
        )
    )

    module = (
        importlib.util
        .module_from_spec(spec)
    )

    spec.loader.exec_module(module)

    return module


# ============================================================
# generic place object helpers
# ============================================================

def get_value(row, names):
    if isinstance(row, dict):
        for name in names:
            if name in row:
                return row[name]

    if hasattr(row, "_asdict"):
        d = row._asdict()

        for name in names:
            if name in d:
                return d[name]

    for name in names:
        if hasattr(row, name):
            return getattr(row, name)

    return None


def extract_place_id(row):
    return get_value(
        row,
        [
            "place_id",
            "id",
        ],
    )


def extract_lat(row):
    return get_value(
        row,
        [
            "latitude",
            "lat",
        ],
    )


def extract_lon(row):
    return get_value(
        row,
        [
            "longitude",
            "lon",
            "lng",
        ],
    )


def override_places(
    places,
    overrides,
    current_coords,
):
    """
    validator가 DB에서 읽어 온 places의 좌표를
    DB에 쓰지 않고 메모리에서만 old 좌표로 변경한다.
    """

    # pandas DataFrame
    if isinstance(
        places,
        pd.DataFrame,
    ):
        id_col = find_column(
            places.columns,
            [
                "place_id",
                "id",
            ],
        )

        lat_col = find_column(
            places.columns,
            [
                "latitude",
                "lat",
            ],
        )

        lon_col = find_column(
            places.columns,
            [
                "longitude",
                "lon",
                "lng",
            ],
        )

        if not all([
            id_col,
            lat_col,
            lon_col,
        ]):
            raise RuntimeError(
                "Could not identify id/lat/lon "
                "columns in places DataFrame."
            )

        result = places.copy()

        for idx, row in result.iterrows():
            pid = int(row[id_col])

            if pid not in overrides:
                continue

            current_coords[pid] = (
                row[lat_col],
                row[lon_col],
            )

            old_lat, old_lon = (
                overrides[pid]
            )

            result.at[
                idx,
                lat_col,
            ] = old_lat

            result.at[
                idx,
                lon_col,
            ] = old_lon

        return result

    # list[dict]
    if isinstance(
        places,
        list,
    ):
        result = []

        for row in places:
            if isinstance(row, dict):
                copied = dict(row)

                pid = extract_place_id(
                    copied
                )

                if (
                    pid is not None
                    and int(pid) in overrides
                ):
                    pid = int(pid)

                    current_coords[pid] = (
                        extract_lat(copied),
                        extract_lon(copied),
                    )

                    old_lat, old_lon = (
                        overrides[pid]
                    )

                    if "latitude" in copied:
                        copied[
                            "latitude"
                        ] = old_lat
                    elif "lat" in copied:
                        copied[
                            "lat"
                        ] = old_lat

                    if "longitude" in copied:
                        copied[
                            "longitude"
                        ] = old_lon
                    elif "lon" in copied:
                        copied[
                            "lon"
                        ] = old_lon
                    elif "lng" in copied:
                        copied[
                            "lng"
                        ] = old_lon

                result.append(
                    copied
                )

            else:
                # namedtuple/object는 수정 방식이 validator 구현에
                # 따라 달라질 수 있으므로 여기서는 안전하게 중단.
                raise RuntimeError(
                    "Unsupported place row type: "
                    f"{type(row)}"
                )

        return result

    raise RuntimeError(
        "Unsupported places container type: "
        f"{type(places)}"
    )


def records_from_results(results):
    if isinstance(
        results,
        pd.DataFrame,
    ):
        return results.to_dict(
            orient="records"
        )

    if isinstance(
        results,
        list,
    ):
        output = []

        for row in results:
            if isinstance(row, dict):
                output.append(row)

            elif hasattr(
                row,
                "_asdict",
            ):
                output.append(
                    row._asdict()
                )

        return output

    if isinstance(
        results,
        tuple,
    ):
        for item in results:
            rows = records_from_results(
                item
            )

            if rows:
                return rows

    return []


# ============================================================
# classification
# ============================================================

def load_boundary_ids():
    if not BOUNDARY_FILE.exists():
        return set()

    try:
        df = pd.read_csv(
            BOUNDARY_FILE
        )
    except Exception:
        return set()

    id_col = find_column(
        df.columns,
        [
            "place_id",
            "id",
        ],
    )

    if not id_col:
        return set()

    return set(
        int(x)
        for x in df[id_col]
        .dropna()
        .tolist()
    )


def summarize_group(
    title,
    ids,
    result_by_id,
):
    rows = [
        result_by_id[pid]
        for pid in ids
        if pid in result_by_id
    ]

    status_counter = Counter(
        str(
            row.get(
                "status",
                "MISSING",
            )
        )
        for row in rows
    )

    reason_counter = Counter(
        str(
            row.get(
                "reason",
                "MISSING",
            )
        )
        for row in rows
    )

    print(
        f"\n===== {title} ====="
    )

    print(
        "expected rows:",
        len(ids),
    )

    print(
        "result rows:",
        len(rows),
    )

    print(
        "\nSTATUS:"
    )

    for key, value in (
        status_counter
        .most_common()
    ):
        print(
            f"  {key}: {value}"
        )

    print(
        "\nREASON:"
    )

    for key, value in (
        reason_counter
        .most_common()
    ):
        print(
            f"  {key}: {value}"
        )

    problem_rows = [
        row
        for row in rows
        if row.get("status")
        != "VALID"
    ]

    if problem_rows:
        print(
            "\nNON-VALID DETAILS:"
        )

        for row in problem_rows:
            print(
                " ",
                row.get(
                    "place_id"
                ),
                "|",
                row.get(
                    "place_name"
                ),
                "|",
                row.get(
                    "status"
                ),
                "|",
                row.get(
                    "reason"
                ),
            )


# ============================================================
# main
# ============================================================

def main():
    (
        score,
        correction_path,
        correction_df,
        cols,
    ) = discover_correction_csv()

    print(
        "===== CORRECTION HISTORY ====="
    )

    print(
        "file:",
        correction_path,
    )

    print(
        "rows:",
        len(correction_df),
    )

    print(
        "columns:",
        cols,
    )

    overrides = {}

    correction_meta = {}

    for _, row in (
        correction_df.iterrows()
    ):
        try:
            pid = int(
                row[
                    cols[
                        "place_id"
                    ]
                ]
            )

            old_lat = float(
                row[
                    cols[
                        "old_lat"
                    ]
                ]
            )

            old_lon = float(
                row[
                    cols[
                        "old_lon"
                    ]
                ]
            )

            new_lat = float(
                row[
                    cols[
                        "new_lat"
                    ]
                ]
            )

            new_lon = float(
                row[
                    cols[
                        "new_lon"
                    ]
                ]
            )

        except Exception:
            continue

        overrides[pid] = (
            old_lat,
            old_lon,
        )

        correction_meta[pid] = {
            "old_lat": old_lat,
            "old_lon": old_lon,
            "new_lat": new_lat,
            "new_lon": new_lon,
        }

    print(
        "usable correction rows:",
        len(overrides),
    )

    validator = load_validator()

    if not hasattr(
        validator,
        "load_places",
    ):
        raise RuntimeError(
            "Validator does not expose "
            "load_places()."
        )

    if not hasattr(
        validator,
        "build_results",
    ):
        raise RuntimeError(
            "Validator does not expose "
            "build_results()."
        )

    original_load_places = (
        validator.load_places
    )

    original_build_results = (
        validator.build_results
    )

    current_coords = {}
    captured = {}

    def wrapped_load_places(
        *args,
        **kwargs,
    ):
        places = original_load_places(
            *args,
            **kwargs,
        )

        return override_places(
            places,
            overrides,
            current_coords,
        )

    def wrapped_build_results(
        *args,
        **kwargs,
    ):
        results = (
            original_build_results(
                *args,
                **kwargs,
            )
        )

        captured[
            "results"
        ] = results

        return results

    validator.load_places = (
        wrapped_load_places
    )

    validator.build_results = (
        wrapped_build_results
    )

    print(
        "\n===== RUNNING CURRENT V3 "
        "WITH PRE-CORRECTION COORDINATES ====="
    )

    print(
        "DB UPDATE: NONE"
    )

    print(
        "All coordinate overrides "
        "exist in memory only.\n"
    )

    # current validator main을 그대로 실행.
    validator.main()

    results = records_from_results(
        captured.get(
            "results"
        )
    )

    if not results:
        raise RuntimeError(
            "Could not capture validator results."
        )

    result_by_id = {}

    for row in results:
        pid = row.get(
            "place_id"
        )

        if pid is None:
            pid = row.get("id")

        if pid is not None:
            result_by_id[
                int(pid)
            ] = row

    # --------------------------------------------------------
    # 당시 현재 DB 상태를 이용해
    # kept-new / restored-old 분류
    # --------------------------------------------------------

    kept_new = set()
    restored_old = set()
    unknown_state = set()

    for pid, meta in (
        correction_meta.items()
    ):
        if pid not in current_coords:
            continue

        cur_lat, cur_lon = (
            current_coords[pid]
        )

        if (
            almost_equal(
                cur_lat,
                meta["new_lat"],
            )
            and
            almost_equal(
                cur_lon,
                meta["new_lon"],
            )
        ):
            kept_new.add(pid)

        elif (
            almost_equal(
                cur_lat,
                meta["old_lat"],
            )
            and
            almost_equal(
                cur_lon,
                meta["old_lon"],
            )
        ):
            restored_old.add(pid)

        else:
            unknown_state.add(pid)

    boundary_ids = (
        load_boundary_ids()
        & restored_old
    )

    uncertain_ids = (
        restored_old
        - boundary_ids
    )

    print(
        "\n\n===================================="
    )

    print(
        "REGRESSION TEST RESULT"
    )

    print(
        "===================================="
    )

    print(
        "\nHistorical classification:"
    )

    print(
        "  corrected/new still in DB:",
        len(kept_new),
    )

    print(
        "  restored old:",
        len(restored_old),
    )

    print(
        "  boundary false-positive set:",
        len(boundary_ids),
    )

    print(
        "  restored but not boundary:",
        len(uncertain_ids),
    )

    print(
        "  coordinate state unknown:",
        len(unknown_state),
    )

    summarize_group(
        "A. HISTORICAL CONFIRMED CORRECTIONS",
        kept_new,
        result_by_id,
    )

    summarize_group(
        "B. HISTORICAL BOUNDARY FALSE POSITIVES",
        boundary_ids,
        result_by_id,
    )

    summarize_group(
        "C. HISTORICAL UNCERTAIN / RESTORED",
        uncertain_ids,
        result_by_id,
    )

    if unknown_state:
        summarize_group(
            "D. CURRENT STATE DOES NOT MATCH OLD/NEW",
            unknown_state,
            result_by_id,
        )

    print(
        "\n===================================="
    )

    print(
        "WHAT WE WANT"
    )

    print(
        "===================================="
    )

    print(
        """
A. historical confirmed corrections
   → old coordinates should be detected as INVALID
     or at least strong repair candidates.

B. historical boundary false positives
   → should NOT become INVALID.
   Ideally VALID / BOUNDARY_SOURCE_CONFLICT.

C. historical uncertain
   → UNKNOWN is acceptable.
   INVALID only if the current strict evidence
   can genuinely prove it.

READ ONLY.
NO DATABASE UPDATE WAS PERFORMED.
"""
    )


if __name__ == "__main__":
    main()
