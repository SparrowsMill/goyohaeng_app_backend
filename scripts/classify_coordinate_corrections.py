import csv
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

INPUT = ROOT / "invalid_coordinate_correction_review.csv"
AUTO_OUTPUT = ROOT / "coordinate_auto_correct_candidates.csv"
REVIEW_OUTPUT = ROOT / "coordinate_manual_review.csv"
FULL_OUTPUT = ROOT / "coordinate_correction_classified.csv"


VALID_INVALID_REASONS = {
    "COORDINATE_DISTRICT_MISMATCH",
    "COORDINATE_OUTSIDE_SEOUL",
}


def normalize_text(text):
    if text is None:
        return None

    text = str(text).strip()

    if not text:
        return None

    # 마지막 괄호 부가정보 제거
    # 예: "... 112 (신천동)" -> "... 112"
    text = re.sub(
        r"\s*\([^)]*\)\s*$",
        "",
        text,
    )

    # 서울 / 서울시 / 서울특별시 차이는 무시
    text = re.sub(
        r"^서울특별시\s+",
        "서울 ",
        text,
    )
    text = re.sub(
        r"^서울시\s+",
        "서울 ",
        text,
    )

    # 연속 공백 정리
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def extract_district(address):
    """
    서울특별시 송파구 ...
    서울시 송파구 ...
    서울 송파구 ...
    -> 송파구
    """
    if not address:
        return None

    m = re.search(
        r"(?:서울특별시|서울시|서울)\s*"
        r"([가-힣]+구)(?:\s|$)",
        str(address),
    )

    return m.group(1) if m else None


def extract_road_and_building(address):
    """
    예:
    서울특별시 송파구 올림픽로35길 112
      -> ("올림픽로35길", "112")

    서울특별시 강남구 역삼로107길 20-30
      -> ("역삼로107길", "20-30")

    서울특별시 성북구 성북동
      -> (None, None)
    """
    if not address:
        return None, None

    address = normalize_text(address)

    # 도로명은 마지막이 대로/로/길.
    # 숫자가 포함된 올림픽로35길 등의 형태도 허용.
    # 도로명 앞에 "지하" 등이 붙어도 허용
    m = re.search(
        r"([가-힣A-Za-z0-9·.\-]+(?:대로|로|길))"
        r"\s+"
        r"(?:지하\s+)?"
        r"(\d+(?:-\d+)?)"
        r"(?:\s|$)",
        address,
    )

    if not m:
        return None, None

    road_name = m.group(1)
    building_no = m.group(2)

    return road_name, building_no


def bool_text(value):
    return "TRUE" if value else "FALSE"


with INPUT.open(
    "r",
    encoding="utf-8-sig",
    newline="",
) as f:
    reader = csv.DictReader(f)
    rows = list(reader)


print("input rows =", len(rows))

classified = []


for row in rows:
    # -----------------------------------
    # E: 이미 V2 INVALID인가?
    # -----------------------------------
    condition_e = (
        row.get("reason")
        in VALID_INVALID_REASONS
    )

    # -----------------------------------
    # A: DB road_address에
    #    도로명 + 건물번호가 존재하는가?
    # -----------------------------------
    db_district = extract_district(
        row.get("road_address")
    )

    db_road_name, db_building_no = (
        extract_road_and_building(
            row.get("road_address")
        )
    )

    condition_a = (
        db_district is not None
        and db_road_name is not None
        and db_building_no is not None
    )

    # -----------------------------------
    # B: forward geocoding 성공했고
    #    새 좌표가 실제로 존재하는가?
    # -----------------------------------
    condition_b = (
        row.get("forward_status") == "OK"
        and row.get("new_latitude")
        not in (None, "")
        and row.get("new_longitude")
        not in (None, "")
    )

    # -----------------------------------
    # C:
    # DB road_address와
    # Kakao forward 결과의
    #
    # district + road_name + building_no
    # 가 모두 같은가?
    # -----------------------------------

    # Kakao가 road_address를 반환했다면
    # 그것을 가장 우선해서 비교.
    kakao_road_address = (
        row.get("forward_road_address")
    )

    kakao_district = extract_district(
        kakao_road_address
    )

    kakao_road_name, kakao_building_no = (
        extract_road_and_building(
            kakao_road_address
        )
    )

    condition_c = (
        condition_a
        and kakao_district is not None
        and kakao_road_name is not None
        and kakao_building_no is not None
        and db_district == kakao_district
        and db_road_name == kakao_road_name
        and db_building_no == kakao_building_no
    )

    # -----------------------------------
    # D:
    # forward district == stored district
    # -----------------------------------
    stored_district = (
        row.get("stored_district")
        or None
    )

    forward_district = (
        row.get("forward_district")
        or None
    )

    condition_d = (
        stored_district is not None
        and forward_district is not None
        and stored_district
        == forward_district
    )

    # -----------------------------------
    # 최종:
    # E AND A AND B AND C AND D
    # -----------------------------------
    auto_correct = (
        condition_e
        and condition_a
        and condition_b
        and condition_c
        and condition_d
    )

    fail_reasons = []

    if not condition_e:
        fail_reasons.append(
            "NOT_V2_INVALID"
        )

    if not condition_a:
        fail_reasons.append(
            "DB_ROAD_ADDRESS_NOT_PRECISE"
        )

    if not condition_b:
        fail_reasons.append(
            "FORWARD_GEOCODING_FAILED"
        )

    if condition_a and condition_b and not condition_c:
        fail_reasons.append(
            "FORWARD_ADDRESS_DETAIL_MISMATCH"
        )

    if condition_b and not condition_d:
        fail_reasons.append(
            "FORWARD_DISTRICT_MISMATCH"
        )

    result = {
        **row,

        "db_parsed_district":
            db_district,

        "db_parsed_road_name":
            db_road_name,

        "db_parsed_building_no":
            db_building_no,

        "kakao_parsed_district":
            kakao_district,

        "kakao_parsed_road_name":
            kakao_road_name,

        "kakao_parsed_building_no":
            kakao_building_no,

        "condition_A":
            bool_text(condition_a),

        "condition_B":
            bool_text(condition_b),

        "condition_C":
            bool_text(condition_c),

        "condition_D":
            bool_text(condition_d),

        "condition_E":
            bool_text(condition_e),

        "correction_decision":
            (
                "AUTO_CORRECT"
                if auto_correct
                else "MANUAL_REVIEW"
            ),

        "failure_reasons":
            ";".join(fail_reasons),
    }

    classified.append(result)


extra_fields = [
    "db_parsed_district",
    "db_parsed_road_name",
    "db_parsed_building_no",

    "kakao_parsed_district",
    "kakao_parsed_road_name",
    "kakao_parsed_building_no",

    "condition_A",
    "condition_B",
    "condition_C",
    "condition_D",
    "condition_E",

    "correction_decision",
    "failure_reasons",
]


fieldnames = (
    list(rows[0].keys())
    + extra_fields
)


def write_csv(path, data):
    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=fieldnames,
        )

        writer.writeheader()
        writer.writerows(data)


auto_rows = [
    r
    for r in classified
    if r["correction_decision"]
    == "AUTO_CORRECT"
]

review_rows = [
    r
    for r in classified
    if r["correction_decision"]
    == "MANUAL_REVIEW"
]


write_csv(
    FULL_OUTPUT,
    classified,
)

write_csv(
    AUTO_OUTPUT,
    auto_rows,
)

write_csv(
    REVIEW_OUTPUT,
    review_rows,
)


print()
print("===== CORRECTION SUMMARY =====")
print("total         =", len(classified))
print("AUTO_CORRECT  =", len(auto_rows))
print("MANUAL_REVIEW =", len(review_rows))


print()
print("===== CONDITION FAILURES =====")

for condition in [
    "condition_A",
    "condition_B",
    "condition_C",
    "condition_D",
    "condition_E",
]:
    failed = sum(
        r[condition] == "FALSE"
        for r in classified
    )

    print(
        f"{condition} failed = {failed}"
    )


print()
print("===== MANUAL REVIEW ROWS =====")

for r in review_rows:
    print(
        f"{r['id']} | "
        f"{r['name']} | "
        f"{r['failure_reasons']} | "
        f"DB={r.get('road_address')} | "
        f"KAKAO={r.get('forward_road_address')} | "
        f"METHOD={r.get('forward_query_method')}"
    )


print()
print("Full:")
print(FULL_OUTPUT)

print()
print("Auto-correct candidates:")
print(AUTO_OUTPUT)

print()
print("Manual review:")
print(REVIEW_OUTPUT)
