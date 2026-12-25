"""collector.fetch 테스트. 네트워크에 접속하지 않는다 (fetcher를 가짜로 주입)."""
import csv
import json
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest

from collector.fetch import (
    COLUMNS, ApiError, collect, csv_path_for, discover, fetch_one, load_areas,
    parse_response, write_rows,
)

FIXTURE = Path(__file__).parent / "fixtures" / "citydata_ppltn_POI001.json"
NO_SLEEP = lambda s: None  # noqa: E731


@pytest.fixture
def body() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def with_item(body: str, **changes) -> str:
    """fixture 응답의 첫 장소 항목을 바꾼 본문. 값이 None이면 필드를 지운다."""
    data = json.loads(body)
    item = data["SeoulRtd.citydata_ppltn"][0]
    for k, v in changes.items():
        if v is None:
            item.pop(k, None)
        else:
            item[k] = v
    return json.dumps(data, ensure_ascii=False)


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- 파싱

class TestParse:
    def test_real_response(self, body):
        row = parse_response(body)
        assert row["area_cd"] == "POI001"
        assert row["area_nm"] == "강남 MICE 관광특구"
        assert row["ppltn_time"] == "2026-12-25 15:15"
        assert row["congest_lvl"] == "붐빔"
        assert (row["ppltn_min"], row["ppltn_max"]) == (38000, 40000)
        assert row["female_rate"] == pytest.approx(60.8)
        assert row["rate_70"] == pytest.approx(3.1)
        assert row["replace_yn"] == "N"

    def test_numbers_as_strings_are_converted(self, body):
        row = parse_response(with_item(body, AREA_PPLTN_MIN="1000", AREA_PPLTN_MAX="1200.0"))
        assert (row["ppltn_min"], row["ppltn_max"]) == (1000, 1200)

    def test_optional_field_missing_or_blank_is_none(self, body):
        row = parse_response(with_item(body, MALE_PPLTN_RATE=None, PPLTN_RATE_0=""))
        assert row["male_rate"] is None
        assert row["rate_0"] is None

    @pytest.mark.parametrize("field", ["AREA_CD", "PPLTN_TIME", "AREA_PPLTN_MIN", "AREA_PPLTN_MAX"])
    def test_required_field_missing(self, body, field):
        with pytest.raises(ApiError, match=field):
            parse_response(with_item(body, **{field: None}))

    def test_non_numeric_population(self, body):
        with pytest.raises(ApiError, match="숫자"):
            parse_response(with_item(body, AREA_PPLTN_MIN="약 3만"))

    def test_bad_time_format(self, body):
        with pytest.raises(ApiError, match="PPLTN_TIME"):
            parse_response(with_item(body, PPLTN_TIME="2026/12/25 15:15"))

    def test_min_greater_than_max(self, body):
        with pytest.raises(ApiError, match="최소"):
            parse_response(with_item(body, AREA_PPLTN_MIN=50000))

    def test_error_code_top_level(self):
        # 없는 장소코드(POI999)를 호출했을 때 실제로 받은 응답
        body = '{"RESULT.CODE":"ERROR-500","RESULT.MESSAGE":"서버 오류입니다."}'
        with pytest.raises(ApiError, match="ERROR-500"):
            parse_response(body)

    def test_error_code_nested(self):
        body = '{"RESULT": {"RESULT.CODE": "INFO-200", "RESULT.MESSAGE": "해당하는 데이터가 없습니다."}}'
        with pytest.raises(ApiError, match="INFO-200"):
            parse_response(body)

    def test_xml_response_for_bad_key(self):
        # 잘못된 인증키면 json을 요청해도 XML이 온다 (실제 응답)
        body = "<RESULT><CODE>INFO-100</CODE><MESSAGE><![CDATA[인증키가 유효하지 않습니다.]]></MESSAGE></RESULT>"
        with pytest.raises(ApiError, match="JSON이 아닌"):
            parse_response(body)

    def test_empty_body(self):
        with pytest.raises(ApiError):
            parse_response("")


# ---------------------------------------------------------------- 중복 방지

def make_row(area="POI001", time="2026-12-25 15:15", lo=100, hi=200, collected="2026-12-25T06:20:00Z"):
    return {"area_cd": area, "area_nm": "x", "ppltn_time": time, "ppltn_min": lo,
            "ppltn_max": hi, "collected_at": collected}


class TestWriteRows:
    def test_path_is_by_ppltn_date(self, tmp_path):
        assert csv_path_for("2026-12-31 23:55", tmp_path) == tmp_path / "2026-12" / "2026-12-31.csv"

    def test_same_key_written_once_across_runs(self, tmp_path):
        assert write_rows([make_row()], tmp_path) == 1
        # 다음 정각에 다시 돌았는데 API 기준 시각이 그대로인 경우
        assert write_rows([make_row(collected="2026-12-25T07:20:00Z")], tmp_path) == 0
        rows = read_csv(tmp_path / "2026-12" / "2026-12-25.csv")
        assert len(rows) == 1
        assert rows[0]["collected_at"] == "2026-12-25T06:20:00Z"  # 처음 것을 유지

    def test_same_key_within_one_batch(self, tmp_path):
        assert write_rows([make_row(), make_row()], tmp_path) == 1

    def test_different_time_or_area_are_new(self, tmp_path):
        write_rows([make_row()], tmp_path)
        assert write_rows([make_row(time="2026-12-25 16:15"), make_row(area="POI002")], tmp_path) == 2
        assert len(read_csv(tmp_path / "2026-12" / "2026-12-25.csv")) == 3

    def test_header_written_once_and_columns_fixed(self, tmp_path):
        write_rows([make_row()], tmp_path)
        write_rows([make_row(time="2026-12-25 16:15")], tmp_path)
        lines = (tmp_path / "2026-12" / "2026-12-25.csv").read_text(encoding="utf-8").splitlines()
        assert lines[0] == ",".join(COLUMNS)
        assert sum(1 for l in lines if l.startswith("area_cd,")) == 1

    def test_rows_split_by_date(self, tmp_path):
        write_rows([make_row(time="2026-12-25 23:55"), make_row(time="2026-12-26 00:05")], tmp_path)
        assert (tmp_path / "2026-12" / "2026-12-25.csv").exists()
        assert (tmp_path / "2026-12" / "2026-12-26.csv").exists()

    def test_none_written_as_blank(self, tmp_path):
        r = make_row()
        r["male_rate"] = None
        write_rows([r], tmp_path)
        assert read_csv(tmp_path / "2026-12" / "2026-12-25.csv")[0]["male_rate"] == ""


# ---------------------------------------------------------------- 호출 / 수집 흐름

class TestFetchAndCollect:
    def test_retry_on_server_error_then_success(self, body):
        calls = []
        def fetcher(area):
            calls.append(area)
            return '{"RESULT.CODE":"ERROR-500","RESULT.MESSAGE":"x"}' if len(calls) == 1 else body
        assert fetch_one("POI001", fetcher, sleep=NO_SLEEP)["area_cd"] == "POI001"
        assert len(calls) == 2

    def test_retry_on_network_error(self, body):
        calls = []
        def fetcher(area):
            calls.append(area)
            if len(calls) == 1:
                raise urllib.error.URLError("timeout")
            return body
        assert fetch_one("POI001", fetcher, sleep=NO_SLEEP)["area_cd"] == "POI001"

    def test_no_retry_on_non_server_error(self):
        calls = []
        def fetcher(area):
            calls.append(area)
            return "<RESULT><CODE>INFO-100</CODE></RESULT>"
        with pytest.raises(ApiError):
            fetch_one("POI001", fetcher, sleep=NO_SLEEP)
        assert len(calls) == 1

    def test_one_failure_does_not_stop_others(self, body, tmp_path):
        def fetcher(area):
            if area == "POI002":
                raise urllib.error.URLError("down")
            return with_item(body, AREA_CD=area)
        now = lambda: datetime(2026, 12, 25, 6, 20, tzinfo=timezone.utc)  # noqa: E731
        added, failures = collect(["POI001", "POI002", "POI003"], fetcher, tmp_path, now=now, sleep=NO_SLEEP)
        assert added == 2
        assert list(failures) == ["POI002"]
        rows = read_csv(tmp_path / "2026-12" / "2026-12-25.csv")
        assert [r["area_cd"] for r in rows] == ["POI001", "POI003"]
        assert rows[0]["collected_at"] == "2026-12-25T06:20:00Z"

    def test_collect_twice_is_idempotent(self, body, tmp_path):
        fetcher = lambda area: body  # noqa: E731
        collect(["POI001"], fetcher, tmp_path, sleep=NO_SLEEP)
        added, _ = collect(["POI001"], fetcher, tmp_path, sleep=NO_SLEEP)
        assert added == 0


class TestAreas:
    def test_load_areas_skips_comments_and_names(self, tmp_path):
        f = tmp_path / "areas.txt"
        f.write_text("# 주석\nPOI001\t강남 MICE 관광특구\n\nPOI002\n", encoding="utf-8")
        assert load_areas(f) == ["POI001", "POI002"]

    def test_discover_keeps_only_valid(self, body):
        def fetcher(code):
            if code == "POI999":
                return '{"RESULT.CODE":"ERROR-500","RESULT.MESSAGE":"x"}'
            return with_item(body, AREA_CD=code)
        assert discover(fetcher, ["POI001", "POI999"], sleep=NO_SLEEP) == [("POI001", "강남 MICE 관광특구")]
