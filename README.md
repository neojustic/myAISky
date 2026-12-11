# myAISky

AI Weather & Agent Monitoring Dashboard — FastAPI 백엔드 + 정적 웹 대시보드 + SQLite 기상 이력 저장소.

## 폴더 구조

```
myAISky/
├── run.bat                 # 서버 실행 (uvicorn backend.main:app --reload)
├── requirements.txt
├── .env.example            # .env 로 복사해 KMA_SERVICE_KEY 설정 (.env 는 git 제외)
├── backend/
│   ├── main.py             # FastAPI 앱 진입점 · API 라우트 · 정적 파일 마운트
│   ├── weather.py          # 기상청(KMA) 초단기실황 / 데모 데이터 수집, 에이전트 로그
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

### 기상청 API 키 설정

`.env.example` 을 `.env` 로 복사하고 공공데이터포털에서 발급받은 '기상청_단기예보 조회서비스' 인증키를 넣습니다. `.env` 는 git에 올라가지 않습니다.

```
KMA_SERVICE_KEY=발급받은_인증키
KMA_NX=55
KMA_NY=127
```

| 기상청 API | 용도 |
|---|---|
| 초단기실황 `getUltraSrtNcst` | 현재 기온 · 습도 · 풍속 · 강수형태 · 1시간 강수량 |
| 초단기예보 `getUltraSrtFcst` | 하늘상태(SKY) → 맑음 / 구름많음 / 흐림 |
| 단기예보 `getVilageFcst` | 향후 12시간 기온 트렌드 |

데이터 소스는 Korea Meteorological Administration (KMA) 초단기실황(`getUltraSrtNcst`, 서울 nx=55, ny=127)입니다. 키가 없거나 기상청 호출이 실패하면 데모 데이터를 표시하며, 데모 데이터는 DB에 적재하지 않습니다. 외부 API 호출은 5분간 캐시합니다(`MYAISKY_CACHE_TTL`).

### 자동 적재

서버가 켜져 있는 동안 10분마다(`MYAISKY_COLLECT_INTERVAL`, 초 단위, 0이면 끔) 기상 데이터를 수집해 `weather_logs` 에 저장합니다. `/api/weather` 와 `/api/sync` 호출 때도 저장합니다. 같은 관측 시각은 한 번만 저장하고, 데모 데이터는 저장하지 않습니다.

## API

| Method | Path | 설명 |
|---|---|---|
| GET | `/api/weather` | 현재 기상 데이터 (새 관측이면 DB 자동 적재) |
| POST | `/api/sync` | 수동 동기화 (수집 + DB 적재) |
| POST | `/api/report` | 리포트 생성 |
| GET | `/api/logs` | 에이전트 로그 (메모리) |
| POST | `/api/history` | 기상 데이터 수집 후 `weather_logs`에 적재 (201 새로 적재 / 200 이미 있음) |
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
