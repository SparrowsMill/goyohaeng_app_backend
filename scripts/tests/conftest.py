"""테스트 공통 설정.

이 파일은 pytest가 테스트 모듈보다 먼저 import한다. 그래서 여기서 DB 주소를
가짜(localhost)로 넣어두면:

1. `tour_operating_hours_normalize.py`처럼 import 시점에 DATABASE_URL을 요구하는
   모듈도 import할 수 있다.
2. 레포 루트의 `.env`(운영 Neon 주소)를 `load_dotenv()`가 읽더라도, load_dotenv는
   이미 설정된 환경변수를 덮어쓰지 않으므로 가짜 주소가 유지된다.

추가로 psycopg.connect를 감싸서 localhost가 아닌 호스트로의 연결을 즉시 실패시킨다.
"""
from __future__ import annotations

import os

FAKE_DB_URL = "postgresql://test:test@localhost:5432/goyohaeng_test"
for _key in ("DATABASE_URL", "DIRECT_URL"):
    os.environ[_key] = FAKE_DB_URL

import psycopg  # noqa: E402
import pytest  # noqa: E402
from psycopg.conninfo import conninfo_to_dict  # noqa: E402

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_real_connect = psycopg.connect


def _guarded_connect(conninfo: str = "", *args, **kwargs):
    params = conninfo_to_dict(conninfo, **{k: v for k, v in kwargs.items() if isinstance(v, (str, int))})
    host = str(params.get("host", "localhost"))
    if host not in LOCAL_HOSTS:
        raise RuntimeError(f"테스트에서 원격 DB 연결 차단: host={host!r}")
    return _real_connect(conninfo, *args, **kwargs)


psycopg.connect = _guarded_connect  # type: ignore[assignment]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """sql/api 마커가 없는 테스트는 unit으로 취급한다."""
    for item in items:
        if not any(item.get_closest_marker(m) for m in ("sql", "api")):
            item.add_marker(pytest.mark.unit)
