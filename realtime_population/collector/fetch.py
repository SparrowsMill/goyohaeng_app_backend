"""서울시 실시간 인구데이터(citydata_ppltn) 수집기.

장소마다 API를 호출해 필요한 필드만 뽑고, 기준 시각(PPLTN_TIME) 날짜별 CSV에 붙인다.
같은 (AREA_CD, PPLTN_TIME) 행은 다시 쓰지 않는다. 그래서 같은 시각에 여러 번 돌려도 안전하다.

    python -m collector.fetch                # collector/areas.txt의 장소 전부 수집
    python -m collector.fetch --discover     # POI001~POI150을 호출해 areas.txt를 만든다

키는 환경변수 SEOUL_API_KEY에서 읽는다. 없으면 저장소 루트의 .env를 읽는다.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

ROOT = Path(__file__).resolve().parent.parent
AREAS_FILE = Path(__file__).resolve().parent / "areas.txt"
OUT_DIR = ROOT / "data" / "collected"

API_URL = "http://openapi.seoul.go.kr:8088/{key}/json/citydata_ppltn/1/5/{area}"
PPLTN_TIME_FORMAT = "%Y-%m-%d %H:%M"

# (CSV 컬럼, API 필드, 변환 함수)
_INT, _FLOAT, _STR = "int", "float", "str"
FIELD_MAP: list[tuple[str, str, str]] = [
    ("area_cd", "AREA_CD", _STR),
    ("area_nm", "AREA_NM", _STR),
    ("ppltn_time", "PPLTN_TIME", _STR),
    ("congest_lvl", "AREA_CONGEST_LVL", _STR),
    ("ppltn_min", "AREA_PPLTN_MIN", _INT),
    ("ppltn_max", "AREA_PPLTN_MAX", _INT),
    ("male_rate", "MALE_PPLTN_RATE", _FLOAT),
    ("female_rate", "FEMALE_PPLTN_RATE", _FLOAT),
    *[(f"rate_{a}", f"PPLTN_RATE_{a}", _FLOAT) for a in (0, 10, 20, 30, 40, 50, 60, 70)],
    ("resnt_rate", "RESNT_PPLTN_RATE", _FLOAT),
    ("non_resnt_rate", "NON_RESNT_PPLTN_RATE", _FLOAT),
    ("replace_yn", "REPLACE_YN", _STR),
]
REQUIRED = ("AREA_CD", "PPLTN_TIME", "AREA_PPLTN_MIN", "AREA_PPLTN_MAX")
COLUMNS = [c for c, _, _ in FIELD_MAP] + ["collected_at"]
DEDUP_KEY = ("area_cd", "ppltn_time")


class ApiError(Exception):
    """API가 데이터 대신 오류를 돌려줬거나 응답을 해석할 수 없을 때."""


# ---------------------------------------------------------------- 파싱

def _convert(value, kind: str, field: str):
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    try:
        if kind == _INT:
            return int(float(value))
        if kind == _FLOAT:
            return float(value)
    except (TypeError, ValueError) as e:
        raise ApiError(f"{field} 값을 숫자로 바꿀 수 없음: {value!r}") from e
    return str(value).strip()


def _result_code(obj: dict) -> tuple[str | None, str | None]:
    if "RESULT.CODE" in obj:
        return obj.get("RESULT.CODE"), obj.get("RESULT.MESSAGE")
    res = obj.get("RESULT")
    if isinstance(res, dict):
        return res.get("RESULT.CODE"), res.get("RESULT.MESSAGE")
    return None, None


def parse_response(body: str) -> dict:
    """API 응답 본문 하나를 CSV 한 행(dict)으로 바꾼다. 오류 응답이면 ApiError."""
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        # 인증키 오류 등은 json을 요청해도 XML로 온다.
        first = body.strip().splitlines()[0][:120] if body.strip() else "(빈 응답)"
        raise ApiError(f"JSON이 아닌 응답: {first}") from e
    if not isinstance(data, dict):
        raise ApiError("응답 최상위가 객체가 아님")

    items = data.get("SeoulRtd.citydata_ppltn")
    if not items:
        code, msg = _result_code(data)
        raise ApiError(f"{code or '결과 없음'}: {msg or ''}".strip())
    item = items[0]

    missing = [f for f in REQUIRED if _convert(item.get(f), _STR, f) is None]
    if missing:
        raise ApiError(f"필수 필드 없음: {', '.join(missing)}")

    row = {col: _convert(item.get(field), kind, field) for col, field, kind in FIELD_MAP}
    try:
        datetime.strptime(row["ppltn_time"], PPLTN_TIME_FORMAT)
    except ValueError as e:
        raise ApiError(f"PPLTN_TIME 형식이 다름: {row['ppltn_time']!r}") from e
    if row["ppltn_min"] > row["ppltn_max"]:
        raise ApiError(f"인구 최소({row['ppltn_min']})가 최대({row['ppltn_max']})보다 큼")
    return row


# ---------------------------------------------------------------- 저장 (중복 방지)

def csv_path_for(ppltn_time: str, out_dir: Path) -> Path:
    day = datetime.strptime(ppltn_time, PPLTN_TIME_FORMAT)
    return out_dir / day.strftime("%Y-%m") / f"{day:%Y-%m-%d}.csv"


def _existing_keys(path: Path) -> set[tuple[str, str]]:
    if not path.exists():
        return set()
    with path.open(encoding="utf-8", newline="") as f:
        return {tuple(r[k] for k in DEDUP_KEY) for r in csv.DictReader(f)}


def write_rows(rows: Iterable[dict], out_dir: Path = OUT_DIR) -> int:
    """행을 날짜별 CSV에 붙인다. 이미 있는 (area_cd, ppltn_time)은 건너뛴다. 새로 쓴 행 수를 돌려준다."""
    by_path: dict[Path, list[dict]] = {}
    for r in rows:
        by_path.setdefault(csv_path_for(r["ppltn_time"], out_dir), []).append(r)

    added = 0
    for path, group in by_path.items():
        seen = _existing_keys(path)
        new = []
        for r in group:
            key = tuple(str(r[k]) for k in DEDUP_KEY)
            if key in seen:
                continue
            seen.add(key)
            new.append(r)
        if not new:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        is_new_file = not path.exists()
        with path.open("a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
            if is_new_file:
                w.writeheader()
            for r in new:
                w.writerow({c: ("" if r.get(c) is None else r.get(c)) for c in COLUMNS})
        added += len(new)
    return added


# ---------------------------------------------------------------- 호출

Fetcher = Callable[[str], str]


def http_fetcher(key: str, timeout: float = 20) -> Fetcher:
    def fetch(area: str) -> str:
        url = API_URL.format(key=key, area=area)
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read().decode("utf-8")
    return fetch


def fetch_one(area: str, fetcher: Fetcher, retries: int = 1,
              sleep: Callable[[float], None] = time.sleep) -> dict:
    """한 장소를 호출해 파싱한다. 네트워크 오류나 ERROR-5xx면 retries번 더 시도한다."""
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return parse_response(fetcher(area))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
        except ApiError as e:
            last = e
            if "ERROR-5" not in str(e):
                break  # 서버 일시 오류가 아니면 다시 해도 같다
        if attempt < retries:
            sleep(1.0)
    raise ApiError(str(last)) from last


def collect(areas: list[str], fetcher: Fetcher, out_dir: Path = OUT_DIR,
            now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
            sleep: Callable[[float], None] = time.sleep) -> tuple[int, dict[str, str]]:
    """장소 목록을 수집한다. 한 장소가 실패해도 나머지는 계속한다. (새로 쓴 행 수, {장소: 오류})."""
    collected_at = now().strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, failures = [], {}
    for area in areas:
        try:
            row = fetch_one(area, fetcher, sleep=sleep)
        except ApiError as e:
            failures[area] = str(e)
            continue
        row["collected_at"] = collected_at
        rows.append(row)
    return write_rows(rows, out_dir), failures


# ---------------------------------------------------------------- 장소 목록

def load_areas(path: Path = AREAS_FILE) -> list[str]:
    """areas.txt: 한 줄에 '장소코드<TAB>장소명'. #으로 시작하는 줄과 빈 줄은 무시."""
    areas = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            areas.append(line.split("\t")[0].strip())
    return areas


def discover(fetcher: Fetcher, codes: Iterable[str],
             sleep: Callable[[float], None] = time.sleep) -> list[tuple[str, str]]:
    found = []
    for code in codes:
        try:
            row = parse_response(fetcher(code))
            found.append((row["area_cd"], row["area_nm"] or ""))
        except (ApiError, urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        sleep(0.1)
    return found


# ---------------------------------------------------------------- 진입점

def load_key() -> str:
    key = os.environ.get("SEOUL_API_KEY", "").strip()
    if not key:
        env = ROOT / ".env"
        if env.exists():
            for line in env.read_text(encoding="utf-8").splitlines():
                if line.startswith("SEOUL_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not key:
        sys.exit("SEOUL_API_KEY가 없습니다 (환경변수 또는 .env).")
    return key


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--discover", action="store_true", help="POI001~POI150을 호출해 areas.txt를 만든다")
    p.add_argument("--out", type=Path, default=OUT_DIR)
    args = p.parse_args(argv)
    fetcher = http_fetcher(load_key())

    if args.discover:
        found = discover(fetcher, (f"POI{i:03d}" for i in range(1, 151)))
        lines = ["# 장소코드<TAB>장소명. `python -m collector.fetch --discover`로 생성"]
        lines += [f"{c}\t{n}" for c, n in found]
        AREAS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"장소 {len(found)}곳 → {AREAS_FILE.relative_to(ROOT)}")
        return 0 if found else 1

    areas = load_areas()
    added, failures = collect(areas, fetcher, args.out)
    print(f"장소 {len(areas)}곳 중 성공 {len(areas) - len(failures)}, 실패 {len(failures)}, 새 행 {added}")
    for area, err in failures.items():
        print(f"  실패 {area}: {err}")
    return 1 if areas and len(failures) == len(areas) else 0


if __name__ == "__main__":
    sys.exit(main())
