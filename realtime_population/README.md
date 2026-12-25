# 서울시 실시간 인구 수집 (`data/realtime-population` 브랜치 전용)

고요지수 검증을 위해 서울시 실시간 인구데이터(`citydata_ppltn`)를 주요 장소 121곳(`collector/areas.txt`)에서 매시 수집한다.
이 브랜치는 `main`에 병합하지 않는다. 수집 결과는 이 브랜치에만 쌓인다.

## 동작

- `main`의 `.github/workflows/realtime-population-collect.yml`이 매시 5분에 돈다. GitHub `schedule`은 기본 브랜치의 워크플로만 실행하기 때문에 이 파일은 `main`에 둔다.
- 워크플로는 이 브랜치를 체크아웃해 `python -m collector.fetch`를 실행하고, `data/collected/YYYY-MM/YYYY-MM-DD.csv`를 이 브랜치에 커밋한다.
- 한 행은 (장소, 기준 시각 `PPLTN_TIME`) 하나다. 같은 키는 다시 쓰지 않는다. 그래서 cron이 늦거나 겹쳐도 중복이 생기지 않는다.
- 인구는 범위(`ppltn_min`~`ppltn_max`)로만 제공된다. `replace_yn`이 Y인 행은 분석에서 따로 본다.

## 로컬 실행

```bash
cd realtime_population
python -m collector.fetch             # 한 번 수집 (키: 환경변수 또는 realtime_population/.env의 SEOUL_API_KEY)
python -m collector.fetch --discover  # 장소 목록 다시 만들기 (POI001~POI150 호출)
pip install -r requirements-dev.txt && python -m pytest   # 네트워크 없이 fixture로만 테스트
```

수집기는 표준 라이브러리만 쓴다.

## 데이터 출처와 이용 조건

> **출처: 서울특별시, 서울 열린데이터광장 「서울시 실시간 인구데이터」 (OA-21778)**
> https://data.seoul.go.kr/dataList/OA-21778/S/1/datasetView.do

- 이 데이터를 쓰거나 결과를 공개할 때는 위 출처를 표시한다. 데이터셋 페이지에 "데이터 제공 협의에 따라 본 데이터를 재이용할 때에는 출처를 표시해야 합니다"라고 되어 있다.
- 인구는 통신사 기지국 신호로 추정한 값이라 실제 현장 인구와 다를 수 있다. 2025-09-17부터 KT·SKT 두 통신사 데이터를 쓴다.
- 데이터셋 페이지(2026-12-25 확인)에는 공공누리 유형, 재배포 제한, 호출 횟수 한도가 적혀 있지 않았다. 한 번에 한 장소씩만 호출할 수 있다.
- 과거 데이터는 제공되지 않는다. 그래서 이 브랜치에서 매시 수집해 쌓는다.
