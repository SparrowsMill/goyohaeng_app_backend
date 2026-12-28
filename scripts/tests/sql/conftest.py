"""`pytest -m sql` 공통 설정: 로컬 Postgres에 마이그레이션을 적용한 새 DB를 만든다.

- 접속 주소: 환경변수 TEST_PG_ADMIN_URL (기본: docker-compose.test.yml의 localhost:55432).
  상위 conftest가 localhost가 아닌 호스트 연결을 막으므로 Neon에는 닿을 수 없다.
- 세션마다 `gap_test_<pid>` DB를 새로 만들고 `prisma/migrations/*/migration.sql`을 이름 순서로
  적용한다. Prisma CLI를 쓰지 않는 이유: CI와 Windows에서 Node 설치 없이 돌리기 위해서다.
  Prisma도 같은 파일을 같은 순서로 실행한다.
- 이 폴더의 테스트 모듈은 `pytestmark = pytest.mark.sql`을 직접 단다.
- 테스트마다 트랜잭션을 열고 끝나면 ROLLBACK한다. 그래서 테스트끼리 데이터가 섞이지 않는다.
"""
from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = sorted((REPO_ROOT / "prisma/migrations").glob("*/migration.sql"))
ADMIN_URL = os.environ.get("TEST_PG_ADMIN_URL", "postgresql://test:test@localhost:55432/goyohaeng_test")



@pytest.fixture(scope="session")
def pg_url() -> str:
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as e:
        pytest.fail(
            f"로컬 Postgres에 연결할 수 없다 ({ADMIN_URL}).\n"
            "  docker compose -f docker-compose.test.yml up -d --wait\n"
            f"원인: {e}",
            pytrace=False,
        )
    dbname = f"gap_test_{os.getpid()}"
    admin.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
    admin.execute(f'CREATE DATABASE "{dbname}"')
    url = make_conninfo(ADMIN_URL, dbname=dbname)
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            for path in MIGRATIONS:
                try:
                    conn.execute(path.read_text(encoding="utf-8"))
                except psycopg.Error as e:
                    pytest.fail(f"마이그레이션 실패: {path.parent.name}: {e}", pytrace=False)
        yield url
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
        admin.close()


@pytest.fixture
def db(pg_url: str):
    """테스트 하나 동안 쓰는 연결. 끝나면 모든 변경을 되돌린다."""
    assert conninfo_to_dict(pg_url)["host"] in {"localhost", "127.0.0.1", "::1"}
    with psycopg.connect(pg_url) as conn:
        yield conn
        conn.rollback()
