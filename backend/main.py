"""
myAISky - AI Weather & Agent Monitoring Dashboard (FastAPI 백엔드)

실행 (프로젝트 루트에서):
    run.bat
    또는  uvicorn backend.main:app --reload --port 8000
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .database import (
    DB_PATH,
    WeatherLogRecord,
    count_weather_logs,
    get_weather_log,
    init_db,
    insert_weather_log_if_new,
    list_weather_logs,
)
from .weather import (
    AGENT_LOGS,
    CITY_NAME,
    KMA_NX,
    KMA_NY,
    KMA_SERVICE_KEY,
    KMA_SOURCE_NAME,
    KST,
    LogEntry,
    Report,
    WeatherData,
    add_log,
    get_current_weather,
)

# ---------------------------------------------------------------------------
# 경로 설정 (실행 위치와 무관하게 이 파일 기준 절대경로 사용)
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"
STATIC_DIR = FRONTEND_DIR / "static"
IMAGES_DIR = FRONTEND_DIR / "images"
INDEX_HTML = FRONTEND_DIR / "index.html"

COLLECT_INTERVAL = int(os.getenv("MYAISKY_COLLECT_INTERVAL", "600"))  # 자동 적재 주기(초), 0이면 끔

RUN_GUIDE = """
==================================================================
 myAISky 서버 실행 안내
------------------------------------------------------------------
 [로컬]      pip install -r requirements.txt
             run.bat   (또는 uvicorn backend.main:app --reload)
             -> http://127.0.0.1:8000

 [샌드박스]  uvicorn backend.main:app --host 0.0.0.0 --port 8000

 [기상청 API 키]  프로젝트 루트 .env 에 KMA_SERVICE_KEY=... 설정
                  (또는 환경 변수 KMA_SERVICE_KEY)

 API: GET /api/weather · GET /api/logs · POST /api/sync · POST /api/report
      GET/POST /api/history · GET /api/history/{id}
==================================================================
"""


def store_weather(w: WeatherData) -> WeatherLogRecord | None:
    """수집한 기상 데이터를 SQLite에 적재 (같은 관측 시각은 한 번만, 데모 데이터는 적재 안 함)."""
    if w.source == "mock":
        add_log("데모 데이터는 DB에 적재하지 않음", "WARN")
        return None
    if w.stale:  # 캐시 폴백 데이터는 새 관측이 아니므로 적재하지 않음
        return None
    record, created = insert_weather_log_if_new(w.temperature, w.condition, w.observed_at)
    if created:
        add_log(f"DB 적재 완료 #{record.id}: {record.temperature}°C, {record.condition} ({w.source_name})", "INFO")
    return record


def collect_and_store(force: bool = True) -> tuple[WeatherData, WeatherLogRecord | None]:
    w = get_current_weather(force=force)
    return w, store_weather(w)


async def auto_collector() -> None:
    """COLLECT_INTERVAL 마다 기상청 데이터를 수집해 DB에 자동 적재."""
    while True:
        try:
            await asyncio.to_thread(collect_and_store)
        except Exception as exc:  # noqa: BLE001 - 수집 루프는 죽지 않게
            add_log(f"자동 수집 실패: {exc}", "ERROR")
        await asyncio.sleep(COLLECT_INTERVAL)


@asynccontextmanager
async def lifespan(_: FastAPI):
    print(RUN_GUIDE)
    init_db()
    add_log("myAISky 에이전트 부팅 완료 — 24/7 Sandbox 모드", "AGENT")
    add_log(f"SQLite 적재 허브 준비 완료: {DB_PATH.name} ({count_weather_logs()}건)", "INFO")
    add_log(f"관측 지점: {CITY_NAME} (nx={KMA_NX}, ny={KMA_NY})", "INFO")
    add_log(f"데이터 소스: {KMA_SOURCE_NAME} 초단기실황(getUltraSrtNcst)", "INFO")
    if not KMA_SERVICE_KEY:
        add_log("KMA_SERVICE_KEY 없음 → 데모 데이터만 표시 (DB 적재 안 함)", "WARN")
    task = None
    if COLLECT_INTERVAL > 0:
        add_log(f"자동 수집 시작: {COLLECT_INTERVAL // 60}분 간격으로 DB 적재", "AGENT")
        task = asyncio.create_task(auto_collector())
    yield
    if task:
        task.cancel()


app = FastAPI(title="myAISky", description="AI Weather & Agent Monitoring Dashboard", lifespan=lifespan)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")


# ---------------------------------------------------------------------------
# 대시보드
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(INDEX_HTML)


# ---------------------------------------------------------------------------
# 실시간 기상 / 에이전트 API
# ---------------------------------------------------------------------------
@app.get("/api/weather", response_model=WeatherData)
def api_weather() -> WeatherData:
    """현재 날씨 (캐시 사용). 새 관측 시각이면 DB에도 자동 적재."""
    w = get_current_weather()
    store_weather(w)
    return w


@app.get("/api/logs", response_model=list[LogEntry])
def api_logs(limit: int = Query(50, ge=1, le=100)) -> list[LogEntry]:
    return list(AGENT_LOGS)[-limit:]


@app.post("/api/sync", response_model=WeatherData)
def api_sync() -> WeatherData:
    """수동 동기화: 최신 기상 데이터를 받아와 DB에도 적재."""
    add_log("수동 데이터 동기화 요청 수신", "AGENT")
    w, _ = collect_and_store(force=True)
    return w


@app.post("/api/report", response_model=Report)
def api_report() -> Report:
    add_log("리포트 생성 요청 수신 → 분석 시작", "AGENT")
    w = get_current_weather()
    temps = [p["temp"] for p in w.hourly_trend]
    trend_txt = ""
    if temps:
        diff = temps[-1] - temps[0]
        direction = "상승" if diff > 0.5 else "하강" if diff < -0.5 else "보합"
        trend_txt = f" 12시간 구간 기온은 최저 {min(temps):.1f}°C ~ 최고 {max(temps):.1f}°C, 전반적으로 {direction} 추세입니다."
    advice = "외출 시 두꺼운 외투를 권장합니다." if w.temperature < 5 else (
        "가벼운 겉옷이 적당합니다." if w.temperature < 18 else "가벼운 옷차림이 좋습니다.")
    summary = (f"{w.city} 현재 {w.temperature:.1f}°C, {w.condition}, 습도 {w.humidity or 0:.0f}%, "
               f"풍속 {w.wind_speed or 0:.1f}m/s.{trend_txt} {advice}")
    add_log("리포트 생성 완료", "AGENT")
    return Report(generated_at=datetime.now(KST).isoformat(), summary=summary, weather=w)


# ---------------------------------------------------------------------------
# SQLite 적재 이력 API
# ---------------------------------------------------------------------------
class HistoryPage(BaseModel):
    total: int
    items: list[WeatherLogRecord]


@app.post("/api/history", response_model=WeatherLogRecord, status_code=201)
def api_history_collect(response: Response) -> WeatherLogRecord:
    """기상 데이터를 새로 받아와 weather_logs 테이블에 적재.

    201: 새로 적재 / 200: 같은 관측 시각이 이미 있어 기존 레코드 반환 / 503: 기상청 수집 실패
    """
    add_log("기상 데이터 수집 → DB 적재 요청 수신", "AGENT")
    w = get_current_weather(force=True)
    if w.source == "mock" or w.stale:
        raise HTTPException(status_code=503, detail="기상청(KMA) 데이터 수집 실패 (데모/캐시 데이터는 적재하지 않음)")
    record, created = insert_weather_log_if_new(w.temperature, w.condition, w.observed_at)
    if created:
        add_log(f"DB 적재 완료 #{record.id}: {record.temperature}°C, {record.condition} ({w.source_name})", "INFO")
    else:
        response.status_code = 200
    return record


@app.get("/api/history", response_model=HistoryPage)
def api_history_list(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> HistoryPage:
    """적재된 기상 이력 조회 (최신순)."""
    return HistoryPage(total=count_weather_logs(), items=list_weather_logs(limit, offset))


@app.get("/api/history/{log_id}", response_model=WeatherLogRecord)
def api_history_get(log_id: int) -> WeatherLogRecord:
    record = get_weather_log(log_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"weather_logs id={log_id} 없음")
    return record
