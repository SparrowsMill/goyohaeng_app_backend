"""운영 Gap Score SQL을 TS 소스에서 그대로 꺼낸다.

SQL을 테스트용으로 복사해두면 서비스 코드가 바뀌어도 테스트는 옛 SQL을 검증하게 된다.
그래서 매번 `gap-score-calculation.service.ts`의 Prisma `$queryRaw` 템플릿을 읽고,
`${expr}`를 psycopg 이름 파라미터 `%(expr)s`로 바꾼다. Prisma도 `${}`를 문자열로
끼워넣지 않고 바인드 파라미터로 보내므로 의미가 같다.

    python -m gap_sql.extract_sql            # 본 계산 SQL 출력
    python -m gap_sql.extract_sql --params   # 파라미터 이름만 출력
"""
from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GAP_SERVICE_TS = REPO_ROOT / "src/external-api/automation/gap-score-calculation.service.ts"

# 본 계산 SQL은 `$queryRaw<RawGapScoreRow[]>` 바로 뒤의 템플릿이다.
MAIN_QUERY_ANCHOR = re.compile(r"\$queryRaw<\s*RawGapScoreRow\[\]\s*>\s*`")
PLACEHOLDER = re.compile(r"\$\{\s*([A-Za-z_]\w*)\s*\}")
STRING_CONST = re.compile(r"^const\s+([A-Z_][A-Z0-9_]*)\s*=\s*'([^'\\]*)'\s*;", re.MULTILINE)


@dataclass(frozen=True)
class ExtractedSql:
    sql: str
    """psycopg용 SQL. 파라미터는 `%(name)s` 형태다."""
    params: tuple[str, ...]
    """SQL에 나오는 파라미터 이름 (처음 나온 순서, 중복 제거)."""
    constants: dict[str, str]
    """TS 파일 최상단 문자열 상수 (예: FORMULA_VERSION)."""

    def bind(self, **values: object) -> dict[str, object]:
        """상수는 자동으로 채우고, 나머지 파라미터는 빠짐없이 받았는지 확인한다."""
        merged: dict[str, object] = {**self.constants, **values}
        missing = [p for p in self.params if p not in merged]
        extra = [k for k in values if k not in self.params]
        if missing or extra:
            raise ValueError(f"파라미터 불일치: missing={missing} extra={extra}")
        return {p: merged[p] for p in self.params}


def _template_body(ts_text: str, anchor: re.Pattern[str]) -> str:
    matches = list(anchor.finditer(ts_text))
    if len(matches) != 1:
        raise ValueError(f"SQL 템플릿 위치를 하나로 정할 수 없다: {len(matches)}개 발견")
    start = matches[0].end()
    end = ts_text.find("`", start)
    if end < 0:
        raise ValueError("SQL 템플릿의 닫는 백틱이 없다")
    return ts_text[start:end]


def extract(ts_text: str, anchor: re.Pattern[str] = MAIN_QUERY_ANCHOR) -> ExtractedSql:
    body = _template_body(ts_text, anchor)

    for m in re.finditer(r"\$\{[^}]*\}", body):
        if not PLACEHOLDER.fullmatch(m.group(0)):
            raise ValueError(f"단순 이름이 아닌 템플릿 식은 지원하지 않는다: {m.group(0)}")

    params: list[str] = []

    def to_param(m: re.Match[str]) -> str:
        name = m.group(1)
        if name not in params:
            params.append(name)
        return f"%({name})s"

    # psycopg는 %를 파라미터 표식으로 읽으므로 SQL 안의 리터럴 %는 먼저 이스케이프한다.
    sql = PLACEHOLDER.sub(to_param, body.replace("%", "%%"))
    constants = dict(STRING_CONST.findall(ts_text))
    return ExtractedSql(sql=sql, params=tuple(params), constants=constants)


def load_main_query(path: Path = GAP_SERVICE_TS) -> ExtractedSql:
    return extract(path.read_text(encoding="utf-8"))


def month_range(base_ym: str) -> tuple[date, date]:
    """TS `getMonthRange`와 같다: YYYYMM → (그 달 1일, 그 달 말일)."""
    if not re.fullmatch(r"\d{6}", base_ym):
        raise ValueError(f"invalid YYYYMM: {base_ym}")
    year, month = int(base_ym[:4]), int(base_ym[4:])
    if not 1 <= month <= 12:
        raise ValueError(f"invalid YYYYMM: {base_ym}")
    first = date(year, month, 1)
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return first, date.fromordinal(nxt.toordinal() - 1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--params", action="store_true", help="파라미터 이름만 출력")
    args = parser.parse_args()
    q = load_main_query()
    if args.params:
        print("\n".join(q.params))
        print("constants:", q.constants)
    else:
        print(q.sql)


if __name__ == "__main__":
    main()
