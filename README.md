# myAISky

AI Weather & Agent Monitoring Dashboard — FastAPI 백엔드 + 정적 웹 대시보드 + SQLite 기상 이력 저장소.

## 폴더 구조

```
myAISky/
├── run.bat                 # 서버 실행 (uvicorn backend.main:app --reload)
├── requirements.txt
├── backend/
│   ├── main.py             # FastAPI 앱 진입점 · API 라우트 · 정적 파일 마운트
│   ├── weather.py          # 기상청 / Open-Meteo / 데모 데이터 수집, 에이전트 로그
│   ├── database.py         # SQLite 적재 허브 (weather_logs.db 자동 생성)
│   └── weather_logs.db     # 실행 시 자동 생성 (git 제외)
└── frontend/
    ├── index.html          # 대시보드
    ├── static/css/style.css
    ├── static/js/app.js
    └── images/sky.jpg
```

## 실행

```bat
pip install -r requirements.txt
run.bat
```

브라우저에서 http://127.0.0.1:8000 으로 접속합니다. API 문서는 http://127.0.0.1:8000/docs 에서 볼 수 있습니다.

기상청 API 키를 쓰려면 실행 전에 `$env:KMA_SERVICE_KEY="발급받은_디코딩_키"` 를 설정합니다. 키가 없으면 Open-Meteo를 쓰고, 네트워크가 막혀 있으면 데모 데이터를 씁니다.

## API

| Method | Path | 설명 |
|---|---|---|
| GET | `/api/weather` | 현재 기상 데이터 |
| POST | `/api/sync` | 수동 동기화 (수집 + DB 적재) |
| POST | `/api/report` | 리포트 생성 |
| GET | `/api/logs` | 에이전트 로그 (메모리) |
| POST | `/api/history` | 기상 데이터 수집 후 `weather_logs`에 적재 |
| GET | `/api/history?limit=50&offset=0` | 적재 이력 조회 (최신순) |
| GET | `/api/history/{id}` | 단건 조회 |

### SQLite 스키마 (`backend/weather_logs.db`)

| 컬럼 | 타입 | 설명 |
|---|---|---|
| id | INTEGER PK AUTOINCREMENT | |
| temperature | REAL | °C |
| condition | TEXT | 맑음, 비 등 |
| timestamp | TEXT | 관측 시각 (ISO 8601, KST) |

DB 위치는 환경변수 `MYAISKY_DB_PATH` 로 바꿀 수 있습니다.
