"""영업시간 파서(tour_operating_hours_normalize.py) 단위 테스트."""
import pytest

import tour_operating_hours_normalize as t

ALL_DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


def parse(content_type_id, operating, rest):
    result = t.parse_weekly_schedule(content_type_id, operating, rest)
    return result, t.normalized_week_display(result.rows)


# ---------------------------------------------------------------------------
# parse_weekly_schedule: 분류
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "ctype, operating, rest, expected",
    [
        ("12", "09:00~18:00", "매주 월요일", "PARSE_SIMPLE_WEEKLY"),
        ("12", "09:00~18:00", "연중무휴", "PARSE_SIMPLE_WEEKLY"),
        ("39", "11:00~22:00 (브레이크타임 15:00~17:00)", "매주 일요일", "PARSE_SIMPLE_WEEKLY"),
        ("12", "24시간", None, "PARSE_24_HOURS"),
        ("12", "00:00~24:00", None, "PARSE_24_HOURS"),
        ("12", "평일 09:00~18:00 / 주말 10:00~17:00", None, "PARSE_WEEKDAY_WEEKEND"),
        ("12", "월~금 09:00~18:00", "매주 토, 일요일", "PARSE_SINGLE_DAY_SCOPE"),
        ("12", "- 월요일~금요일 10:30~21:00\n- 토요일~일요일 10:30~20:30", "연중무휴", "PARSE_MULTI_DAY_SCOPE"),
        ("12", None, "매주 월요일", "PARSE_CLOSED_DAYS_ONLY"),
        ("12", None, None, "NO_TIME_TEXT"),
        ("15", "10:00~18:00", None, "RAW_ONLY_EVENT"),
        ("32", "입실시간: 15:00", None, "RAW_ONLY_LODGING"),
    ],
)
def test_classification(ctype, operating, rest, expected):
    result, _ = parse(ctype, operating, rest)
    assert result.classification == expected


@pytest.mark.parametrize(
    "ctype, operating, rest, expected",
    [
        # 휴무 정보가 없으면 어느 요일에 적용되는지 모른다
        ("12", "09:00~18:00", None, "SKIP_REST_AMBIGUOUS"),
        # 계절 규칙
        ("12", "09:00~18:00", "하절기 휴무", "SKIP_REST_AMBIGUOUS"),
        # 연중무휴인데 예외가 붙음
        ("12", "09:00~18:00", "연중무휴 (단, 설날 휴무)", "SKIP_REST_AMBIGUOUS"),
        # 자정을 넘는 영업은 표현할 수 없음
        ("12", "10:00~02:00", "매주 월요일", "SKIP_TIME_AMBIGUOUS"),
        # 브레이크타임이 2개
        ("39", "11:00~22:00 브레이크타임 15:00~16:00 브레이크타임 17:00~17:30", "매주 월요일", "SKIP_TIME_AMBIGUOUS"),
        # 위험 키워드
        ("38", "※ 점포별 상이함", "※ 점포별 상이함", "SKIP_TIME_AMBIGUOUS"),
        # 요일 그룹별 시간이 자정을 넘음
        ("39", "- 월요일~목요일 18:00~02:00\n- 금요일~토요일 18:00~04:00", "매주 일요일", "SKIP_DAY_SCOPE_AMBIGUOUS"),
        # 요일이 '/'로 끊겨 한 그룹에 시간이 없음
        ("12", "- 화요일 / 목요일~금요일 09:00~18:00\n- 수요일 09:00~20:00\n- 토요일~일요일 09:00~17:00", None,
         "SKIP_DAY_SCOPE_AMBIGUOUS"),
        # 마지막 요일 그룹 뒤에만 브레이크타임 (전체에 적용되는지 모름)
        ("39", "- 월요일~금요일 11:00~22:00\n- 토요일~일요일 11:00~21:00 (브레이크타임 15:00~16:00, 17:00~17:30)",
         "연중무휴", "SKIP_DAY_SCOPE_AMBIGUOUS"),
        # 계절(월) 구분. 참고: 파서는 '3월'의 '월'을 월요일로 읽고 건너뛴다. 결과는 안전하지만 이유가 다르다
        ("14", "- 3월~11월 10:00~18:00\n- 12월~2월 10:00~17:00", "매주 월요일", "SKIP_DAY_SCOPE_AMBIGUOUS"),
        # 시설별 시간 ([공원] / [동물원] / [놀이동산])
        ("12", "[공원]- 05:00~22:00[동물원]- 10:00~17:00[놀이동산]- 평일 10:00~18:30- 주말 10:00~19:30", "연중무휴",
         "SKIP_MULTI_FACILITY_OR_PREFIX"),
        # 전체 시간 뒤에 평일/주말별 준비시간이 따로 붙음
        ("39", "- 11:00~23:00\n- 준비시간(평일) 15:00~17:00\n- 준비시간(주말) 16:00~17:00", "연중무휴",
         "SKIP_MULTI_FACILITY_OR_PREFIX"),
    ],
)
def test_ambiguous_input_is_skipped_not_guessed(ctype, operating, rest, expected):
    result, _ = parse(ctype, operating, rest)
    assert result.classification == expected
    assert result.normalized is False
    assert result.rows is None


# ---------------------------------------------------------------------------
# parse_weekly_schedule: 요일별 결과
# ---------------------------------------------------------------------------

def test_simple_weekly_closed_day():
    _, week = parse("12", "09:00~18:00", "매주 월요일")
    assert week["MON"] == "CLOSED"
    assert all(week[d] == "09:00-18:00" for d in ALL_DAYS if d != "MON")


def test_break_time_applies_to_open_days_only():
    _, week = parse("39", "11:00~22:00 (브레이크타임 15:00~17:00)", "매주 일요일")
    assert week["SUN"] == "CLOSED"
    assert week["MON"] == "11:00-22:00 / BREAK 15:00-17:00"


def test_weekday_weekend_split():
    _, week = parse("12", "평일 09:00~18:00 / 주말 10:00~17:00", None)
    assert [week[d] for d in ALL_DAYS] == ["09:00-18:00"] * 5 + ["10:00-17:00"] * 2


def test_multi_day_scope_explicit_day_groups():
    _, week = parse("12", "- 월요일 15:00~22:00\n- 화요일~금요일 13:00~22:00\n- 주말 11:00~22:00", "연중무휴")
    assert [week[d] for d in ALL_DAYS] == ["15:00-22:00"] + ["13:00-22:00"] * 4 + ["11:00-22:00"] * 2


def test_multi_day_scope_bracket_groups_with_break_and_closed_day():
    # [평일]에만 준비시간, [토요일]은 따로, 일요일은 휴무
    _, week = parse("39", "[평일]\n- 11:00~22:00\n- 준비시간 14:30~17:00\n[토요일]\n- 11:00~21:00", "매주 일요일")
    assert all(week[d] == "11:00-22:00 / BREAK 14:30-17:00" for d in ALL_DAYS[:5])
    assert week["SAT"] == "11:00-21:00"
    assert week["SUN"] == "CLOSED"


@pytest.mark.parametrize("rest", [None, "연중무휴"])
def test_24_hours_all_week(rest):
    _, week = parse("12", "24시간", rest)
    assert all(week[d] == "24H" for d in ALL_DAYS)


def test_closed_days_only_does_not_invent_open_rows():
    result, week = parse("12", None, "매주 월요일")
    assert len(result.rows) == 1
    assert week["MON"] == "CLOSED"
    assert all(week[d] == "" for d in ALL_DAYS if d != "MON")


def test_normalized_flag_matches_rows():
    for args in [("12", "09:00~18:00", "매주 월요일"), ("12", "09:00~18:00", None)]:
        result = t.parse_weekly_schedule(*args)
        assert result.normalized == (result.rows is not None)


# ---------------------------------------------------------------------------
# 시간/요일 헬퍼
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, expected",
    [
        ("09:00~18:00", [("09:00:00", "18:00:00")]),
        ("9:30-18:00", [("09:30:00", "18:00:00")]),
        ("09:00 – 18:00, 19:00-21:00", [("09:00:00", "18:00:00"), ("19:00:00", "21:00:00")]),
        ("00:00~24:00", [("00:00:00", "24:00:00")]),
        ("09:00~24:30", []),  # 24시는 24:00만 허용
        ("영업시간 문의", []),
        (None, []),
    ],
)
def test_find_time_ranges(text, expected):
    assert [(r.start, r.end) for r in t.find_time_ranges(text)] == expected


@pytest.mark.parametrize(
    "start, end, expected",
    [
        (1, 5, {1, 2, 3, 4, 5}),
        (3, 3, {3}),
        (5, 1, {5, 6, 7, 1}),  # 금~월: 주를 넘는 범위
        (7, 1, {7, 1}),
    ],
)
def test_expand_day_range(start, end, expected):
    assert t.expand_day_range(start, end) == expected


@pytest.mark.parametrize(
    "rest, kind, days",
    [
        ("매주 월요일", "CLOSED_DAYS", {1}),
        ("매주 금~월", "CLOSED_DAYS", {5, 6, 7, 1}),
        ("월, 화", "CLOSED_DAYS", {1, 2}),
        ("연중무휴", "ALWAYS_OPEN", set()),
        (None, "EMPTY", set()),
        ("매월 셋째 주 월요일", "AMBIGUOUS", set()),
    ],
)
def test_parse_rest_days(rest, kind, days):
    got_kind, got_days, _ = t.parse_rest_days(rest)
    assert (got_kind, got_days) == (kind, days)


@pytest.mark.parametrize(
    "start, end, expected",
    [("09:00:00", "18:00:00", True), ("22:00:00", "02:00:00", False), ("09:00:00", "24:00:00", False)],
)
def test_valid_non_overnight(start, end, expected):
    assert t.valid_non_overnight(t.TimeRange(start, end)) is expected


def test_normalize_hhmm_rejects_24_with_minutes():
    with pytest.raises(ValueError):
        t.normalize_hhmm("24", "30")


# ---------------------------------------------------------------------------
# 발견한 엣지 케이스: 현재 코드는 기대와 다르게 동작한다 (xfail, strict).
# 수정 여부는 팀이 결정. 고치면 xfail을 지울 것 (strict라 통과하면 알려줌).
# ---------------------------------------------------------------------------

@pytest.mark.xfail(reason="24시간 문구 안의 '(일요일 휴무)'를 무시하고 일요일도 24H로 만든다")
def test_24h_with_inline_sunday_closure():
    result, week = parse("12", "24시간 (일요일 휴무)", "연중무휴")
    assert result.classification.startswith("SKIP") or week["SUN"] != "24H"


@pytest.mark.xfail(reason="'오전 10시~오후 8시' 형식은 지원하지 않아 SKIP된다 (안전하지만 커버리지 손실)")
def test_korean_am_pm_format():
    _, week = parse("12", "오전 10시~오후 8시", "매주 월요일")
    assert week["TUE"] == "10:00-20:00"
