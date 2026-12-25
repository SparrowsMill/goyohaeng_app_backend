"""주소 비교 함수(validate_place_coordinates.py) 단위 테스트."""
import pytest

import validate_place_coordinates as v


@pytest.mark.parametrize(
    "address, expected",
    [
        ("서울특별시 강남구 강남대로 396", ("강남대로", "396")),
        ("서울 강남구 강남대로 396 (역삼동)", ("강남대로", "396")),  # 괄호 제거
        ("서울 종로구 율곡로10길 105-1", ("율곡로10길", "105-1")),  # 길 + 부번
        ("서울시 중구 세종대로 지하 2", ("세종대로", "2")),  # 지하 표기
        ("서울 강남구 역삼동 123-4", None),  # 지번 주소
        ("", None),
        (None, None),
    ],
)
def test_road_signature(address, expected):
    assert v.road_signature(address) == expected


@pytest.mark.parametrize(
    "address, expected",
    [
        ("서울 강남구 역삼동 123-4", ("역삼동", False, "123-4")),
        ("서울 종로구 평창동 산 12", ("평창동", True, "12")),  # 산 번지
        ("서울 중구 명동2가 54", ("명동2가", False, "54")),  # ~가
        ("서울특별시 강남구 강남대로 396", None),
        (None, None),
    ],
)
def test_lot_signature(address, expected):
    assert v.lot_signature(address) == expected


@pytest.mark.parametrize(
    "road, lot, expected",
    [
        ("서울특별시 강남구 강남대로", None, ("강남구", "ROAD")),
        ("서울시 마포구 월드컵로 1", None, ("마포구", "ROAD")),
        ("서울 종로구", None, ("종로구", "ROAD")),
        ("서울강서구 공항대로 1", None, ("강서구", "ROAD")),
        (None, "서울 중구 명동2가 54", ("중구", "LOT")),
        ("경기도 성남시 분당구 판교로 1", None, (None, None)),
        (None, None, (None, None)),
        (float("nan"), None, (None, None)),
    ],
)
def test_extract_address_district(road, lot, expected):
    assert v.extract_address_district(road, lot) == expected


@pytest.mark.parametrize(
    "db_road, db_lot, api_road, api_lot, expected",
    [
        ("서울 강남구 강남대로 396", None, "서울특별시 강남구 강남대로 396 (역삼동)", None, (True, "ROAD_SIGNATURE")),
        (None, "서울 강남구 역삼동 123-4", None, "서울특별시 강남구 역삼동 123-4", (True, "LOT_SIGNATURE")),
        ("서울 강남구 강남대로 396", None, "서울 강남구 강남대로 398", None, (False, None)),
        (None, "서울 종로구 평창동 산 12", None, "서울 종로구 평창동 12", (False, None)),  # 산 여부가 다름
    ],
)
def test_addresses_match(db_road, db_lot, api_road, api_lot, expected):
    assert v.addresses_match(db_road, db_lot, api_road, api_lot) == expected


def test_underground_prefix_is_ignored_current_behavior():
    """현재 동작 기록: '지하 2'와 '2'를 같은 주소로 본다.
    지상/지하 건물번호를 구분해야 하는지는 팀 판단이 필요하다."""
    assert v.addresses_match("서울 중구 세종대로 지하 2", None, "서울 중구 세종대로 2", None) == (True, "ROAD_SIGNATURE")


@pytest.mark.xfail(reason="쉼표 뒤 상세주소가 붙으면 도로명 서명을 못 뽑는다")
def test_road_signature_with_comma_detail():
    assert v.road_signature("서울 강남구 테헤란로 123, 2층") == ("테헤란로", "123")
