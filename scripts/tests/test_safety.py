"""테스트가 운영 DB에 닿지 않는다는 것 자체를 검증한다."""
import psycopg
import pytest

import tour_operating_hours_normalize as normalize


def test_module_reads_fake_local_url_not_dotenv():
    assert "localhost" in normalize.DATABASE_URL


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@ep-example-pooler.ap-southeast-1.aws.neon.tech/db",
        "host=db.example.com dbname=x",
    ],
)
def test_remote_connection_is_blocked(url):
    with pytest.raises(RuntimeError, match="원격 DB 연결 차단"):
        psycopg.connect(url)
