"""사람 채점(human labeling) 파이프라인의 공통 부품.

영업시간 파서, 좌표 검사처럼 "프로그램이 판정한 결과를 사람이 채점해서 맞는지 본다"는
작업은 모두 같은 순서를 따른다.

    프로그램 판정으로 층 나누기 → 층별 표본 추출 → 채점 시트 저장 → 사람 채점 → 평가

이 파일은 영역과 상관없는 부분(뽑기, 저장, 평가 계산)만 담는다.
시트에 어떤 칸을 넣을지, 무엇을 "틀렸다"로 볼지는 각 영역 스크립트가 정한다.
"""
from __future__ import annotations

import csv
import math
import random
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

Row = dict[str, object]

# stratified_sample이 뽑힌 행에 붙이는 칸 이름
STRATUM = "_stratum"
STRATUM_SIZE = "_stratum_size"
STRATUM_K = "_stratum_k"


def stratified_sample(  # 층별로 배정표 수만큼 무작위로 뽑는다. 같은 seed면 언제나 같은 결과
    rows: Iterable[Row],
    stratum_of: Callable[[Row], str],
    allocation: Mapping[str, int | None],
    seed: int,
    sort_key: Callable[[Row], object],
    shuffle: bool = True,
) -> list[Row]:
    """
    allocation 값이 None이면 그 층은 전부 뽑는다 (전수 검토).
    배정표에 없는 층이 데이터에 있으면 멈춘다. 새 분류가 생긴 것을 모르고 지나가지 않기 위해서다.
    뽑힌 행에는 층 이름, 층 크기, 그 층에서 뽑은 수가 붙는다 (나중에 가중 평균을 낼 때 쓴다).
    shuffle=True면 채점자가 같은 층을 몰아서 보지 않도록 전체 순서를 섞는다.
    """
    strata: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        strata[stratum_of(r)].append(r)

    unknown = set(strata) - set(allocation)
    if unknown:
        raise SystemExit(f"배정표에 없는 층이 있습니다: {sorted(unknown)}")

    rng = random.Random(seed)
    picked: list[Row] = []
    for name in sorted(strata):  # 층 순서와 층 안의 순서를 고정해야 seed가 같을 때 결과도 같다
        members = sorted(strata[name], key=sort_key)
        k = allocation[name]
        k = len(members) if k is None else min(k, len(members))
        for r in rng.sample(members, k):
            picked.append({**r, STRATUM: name, STRATUM_SIZE: len(members), STRATUM_K: k})
    if shuffle:
        rng.shuffle(picked)
    return picked


def stratum_counts(rows: Iterable[Row]) -> dict[str, int]:  # 뽑힌 행을 층별로 센다 (출력용)
    counts: dict[str, int] = defaultdict(int)
    for r in rows:
        counts[str(r[STRATUM])] += 1
    return dict(sorted(counts.items()))


def refuse_overwrite(path: Path, force: bool) -> None:  # 채점 중인 시트를 실수로 덮어쓰지 않게 막는다
    if path.exists() and not force:
        raise SystemExit(f"{path.name}이 이미 있습니다. 채점 내용을 지키기 위해 중단합니다 (--force로 덮어쓰기).")


def write_sheet(path: Path, fields: list[str], rows: Iterable[Mapping[str, object]]) -> int:  # 채점 시트를 엑셀에서 한글이 안 깨지게 저장한다
    n = 0
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)
            n += 1
    return n


def read_sheet(path: Path) -> list[dict[str, str]]:  # 채점이 끝난 시트를 읽는다
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


# ============================================================
# 평가 계산
# ============================================================

def wilson_interval(errors: int, n: int, z: float = 1.96) -> tuple[float, float]:  # 비율의 95% 신뢰구간. 0건이나 n건일 때도 쓸 수 있다
    """
    표본이 작거나 오류가 0건이어도 쓸 수 있는 구간이다.
    예: 30건 중 0건 틀림 → (0, 0.114). "실제 오류율은 11.4%보다 낮을 것"이라는 뜻.
    """
    if n == 0:
        return (0.0, 1.0)
    p = errors / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


@dataclass
class StratumResult:
    stratum: str
    population: int   # 층 전체 크기
    labeled: int      # 채점된 수 (UNSURE, 빈칸 제외)
    errors: int
    unsure: int

    @property
    def rate(self) -> float:
        return self.errors / self.labeled if self.labeled else float("nan")

    @property
    def interval(self) -> tuple[float, float]:
        return wilson_interval(self.errors, self.labeled)


def summarize(  # 층별 오류율과, 층 크기로 가중한 전체 오류율을 계산한다
    rows: Iterable[Mapping[str, str]],
    stratum_col: str,
    size_col: str,
    judge: Callable[[Mapping[str, str]], bool | None],
) -> tuple[list[StratumResult], float]:
    """
    judge(row)는 True(틀림), False(맞음), None(판단 불가 또는 미채점)을 돌려준다.
    None인 행은 오류율 계산에서 빠지고 unsure로 따로 센다.

    전체 오류율은 단순 평균이 아니라 층 크기로 가중한다.
    작은 층을 전부 뽑고 큰 층을 조금 뽑았기 때문에, 단순 평균을 내면 작은 층이 과대 반영된다.
    """
    groups: dict[str, list[Mapping[str, str]]] = defaultdict(list)
    for r in rows:
        groups[r[stratum_col]].append(r)

    results: list[StratumResult] = []
    for name in sorted(groups):
        members = groups[name]
        verdicts = [judge(r) for r in members]
        results.append(StratumResult(
            stratum=name,
            population=int(members[0][size_col]),
            labeled=sum(v is not None for v in verdicts),
            errors=sum(v is True for v in verdicts),
            unsure=sum(v is None for v in verdicts),
        ))

    scored = [s for s in results if s.labeled]
    total = sum(s.population for s in scored)
    weighted = sum(s.population * s.rate for s in scored) / total if total else float("nan")
    return results, weighted
