from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]

CSV_PATH = (
    ROOT
    / "coordinate_validation_v3_geocoding_review.csv"
)


def main():
    if not CSV_PATH.exists():
        raise RuntimeError(
            f"Review CSV not found: {CSV_PATH}"
        )

    df = pd.read_csv(CSV_PATH)

    conflicts = df[
        df["reason"] == "GEOCODING_CONFLICT"
    ].copy()

    if conflicts.empty:
        print("No GEOCODING_CONFLICT rows.")
        return

    # 서울 여부를 단순 좌표 범위로 확정하지 않는다.
    # 다만 현재 좌표가 극단적으로 서울에서 벗어났는지
    # 검토용 flag만 제공한다.
    #
    # 이 값은 validation status를 결정하지 않는다.
    conflicts["obviously_not_seoul_coordinate"] = (
        (conflicts["latitude"] < 37.0)
        | (conflicts["latitude"] > 38.0)
        | (conflicts["longitude"] < 126.0)
        | (conflicts["longitude"] > 128.0)
    )

    cols = [
        "place_id",
        "place_name",
        "latitude",
        "longitude",
        "road_address",
        "lot_address",
        "matched_region_name",
        "reverse_road_address",
        "reverse_lot_address",
        "reverse_match_type",
        "forward_road_address",
        "forward_lot_address",
        "forward_latitude",
        "forward_longitude",
        "forward_match_type",
        "reverse_error",
        "forward_error",
        "obviously_not_seoul_coordinate",
    ]

    print(
        "\n===== GEOCODING CONFLICT REVIEW ====="
    )

    print(
        conflicts[cols].to_string(
            index=False
        )
    )

    print(
        "\n===== OBVIOUSLY NON-SEOUL COORD ====="
    )

    obvious = conflicts[
        conflicts[
            "obviously_not_seoul_coordinate"
        ]
    ]

    if obvious.empty:
        print("(none)")
    else:
        print(
            obvious[
                [
                    "place_id",
                    "place_name",
                    "latitude",
                    "longitude",
                    "road_address",
                ]
            ].to_string(
                index=False
            )
        )

    print(
        "\n===== PLAUSIBLE SEOUL COORD ====="
    )

    plausible = conflicts[
        ~conflicts[
            "obviously_not_seoul_coordinate"
        ]
    ]

    if plausible.empty:
        print("(none)")
    else:
        print(
            plausible[
                [
                    "place_id",
                    "place_name",
                    "latitude",
                    "longitude",
                    "road_address",
                    "reverse_road_address",
                    "reverse_lot_address",
                ]
            ].to_string(
                index=False
            )
        )

    output = (
        ROOT
        / "coordinate_validation_v3_conflicts_only.csv"
    )

    conflicts[cols].to_csv(
        output,
        index=False,
        encoding="utf-8-sig",
    )

    print(
        "\nSaved:",
        output,
    )

    print(
        "Rows:",
        len(conflicts),
    )

    print(
        "\nREAD ONLY - DB unchanged."
    )


if __name__ == "__main__":
    main()
