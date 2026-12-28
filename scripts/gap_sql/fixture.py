"""`Scenario`를 로컬 Postgres에 넣고 운영 Gap SQL을 돌린다.

마이그레이션이 만든 실제 스키마에 넣으므로 제약조건(FK, CHECK, UNIQUE)도 같이 검사된다.
값은 소수 6자리까지만 쓴다 (ratio, metric_value 모두 numeric(*,6)).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from gap_sql.extract_sql import ExtractedSql, load_main_query, month_range
from gap_sql.reference import Scenario

SOURCE_CODES = (
    "NAVER_DATALAB",
    "TOURISM_RESOURCE_DEMAND_API",
    "REGION_VISITOR_API",
    "TOURISM_DEMAND_STRENGTH_API",
    "TOUR_API",
)
FETCHED_AT = datetime(2026, 9, 1, tzinfo=timezone.utc)


def load(conn: psycopg.Connection, s: Scenario) -> dict[int, int]:
    """시나리오를 넣고 {장소 인덱스: place_id}를 돌려준다."""
    cur = conn.cursor()
    src = {}
    for code in SOURCE_CODES:
        src[code] = cur.execute(
            "INSERT INTO external_sources (code, name) VALUES (%s, %s) RETURNING id", (code, code)
        ).fetchone()[0]

    region = {}
    for name in s.districts:
        region[name] = cur.execute(
            "INSERT INTO regions (region_type, name) VALUES ('DISTRICT', %s) RETURNING id", (name,)
        ).fetchone()[0]

    category = {}
    for code, m in s.mappings.items():
        cid = cur.execute(
            """INSERT INTO external_categories (source_id, scheme, level, external_code, external_name)
               VALUES (%s, 'TEST', 1, %s, %s) RETURNING id""",
            (src["TOUR_API"], code, code),
        ).fetchone()[0]
        category[code] = cid
        cur.execute(
            """INSERT INTO gap_metric_mappings (formula_version, external_category_id, sns_metric_code, navigation_metric_code)
               VALUES ('GAP_V1_PROXY', %s, %s, %s)""",
            (cid, m.sns_code, m.navigation_code),
        )

    raw = {}
    for key, b in s.batches.items():
        payload = {
            "results": [
                {"title": "REFERENCE", "data": [{"period": d.isoformat(), "ratio": r} for d, r in sorted(b.reference.items())]}
            ]
        }
        request = {"keywordGroups": [{"groupName": "REFERENCE", "keywords": ["국내여행"]}]}
        raw[key] = cur.execute(
            """INSERT INTO raw_naver_datalab_api (source_id, start_date, end_date, time_unit, request_payload, response_payload)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (src["NAVER_DATALAB"], b.start, b.end, b.time_unit, json.dumps(request), json.dumps(payload)),
        ).fetchone()[0]

    # 장소가 수천 곳이어도 왕복이 적도록 executemany(파이프라인)로 넣는다.
    place_ids = dict(enumerate(_insert_returning_ids(
        cur,
        "INSERT INTO places (name, district_region_id, status) VALUES (%s, %s, %s) RETURNING id",
        [(f"place-{i}", region[p.district] if p.district else None, p.status) for i, p in enumerate(s.places)],
    )))
    cur.executemany(
        "INSERT INTO place_external_categories (place_id, external_category_id) VALUES (%s, %s)",
        [(place_ids[i], category[p.category]) for i, p in enumerate(s.places) if p.category is not None],
    )
    with_naver = [i for i, p in enumerate(s.places) if p.naver]
    term_ids = _insert_returning_ids(
        cur,
        "INSERT INTO naver_search_terms (place_id, search_term, is_active) VALUES (%s, %s, %s) RETURNING id",
        [(place_ids[i], f"place-{i}", s.places[i].term_active) for i in with_naver],
    )
    cur.executemany(
        "INSERT INTO naver_search_interest (raw_naver_datalab_id, naver_search_term_id, period_start, ratio) VALUES (%s, %s, %s, %s)",
        [
            (raw[s.places[i].batch], term, month, ratio)
            for i, term in zip(with_naver, term_ids)
            for month, ratio in s.places[i].naver.items()
        ],
    )

    cur.executemany(
        """INSERT INTO region_metrics (region_id, source_id, metric_family, metric_code, period_month, metric_value, fetched_at)
           VALUES (%s, %s, 'CULTURAL_DEMAND', %s, %s, %s, %s)""",
        [(region[d], src["TOURISM_RESOURCE_DEMAND_API"], code, s.base_ym, v, FETCHED_AT) for (d, code), v in s.resource.items()],
    )
    cur.executemany(
        """INSERT INTO region_metrics (region_id, source_id, metric_family, metric_code, period_month, metric_value, fetched_at)
           VALUES (%s, %s, 'EXPENDITURE_STRENGTH', %s, %s, %s, %s)""",
        [(region[d], src["TOURISM_DEMAND_STRENGTH_API"], code, s.base_ym, v, FETCHED_AT) for (d, code), v in s.strength.items()],
    )
    cur.executemany(
        """INSERT INTO region_metrics (region_id, source_id, metric_family, metric_code, visitor_type_code, period_date, metric_value, fetched_at)
           VALUES (%s, %s, 'VISITOR', 'TOU_NUM', %s, %s, %s, %s)""",
        [(region[d], src["REGION_VISITOR_API"], t, day, v, FETCHED_AT) for (d, day, t), v in s.visitors.items()],
    )
    return place_ids


def _insert_returning_ids(cur: psycopg.Cursor, sql: str, rows: list[tuple]) -> list[int]:
    if not rows:
        return []
    cur.executemany(sql, rows, returning=True)
    ids = []
    while True:
        ids.append(cur.fetchone()[0])
        if not cur.nextset():
            break
    return ids


def run_sql(conn: psycopg.Connection, s: Scenario, query: ExtractedSql | None = None) -> list[dict]:
    """운영 SQL을 시나리오 기간으로 실행한다. 행은 place_id 순서."""
    q = query or load_main_query()
    visitor_start, visitor_end = month_range(s.base_ym)
    params = q.bind(
        naverStartDate=s.naver_start,
        naverEndDate=s.naver_end,
        baseYm=s.base_ym,
        visitorStartDate=visitor_start,
        visitorEndDate=visitor_end,
    )
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(q.sql, params).fetchall()


def load_and_run(conn: psycopg.Connection, s: Scenario) -> dict[int, dict]:
    """시나리오를 넣고 SQL을 돌려 {장소 인덱스: 결과 행}으로 돌려준다."""
    ids = load(conn, s)
    by_id = {pid: i for i, pid in ids.items()}
    return {by_id[r["place_id"]]: r for r in run_sql(conn, s)}
