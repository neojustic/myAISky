"""
myAISky - AI Weather & Agent Monitoring Dashboard (1교시: FastAPI 미니 백엔드)

데이터 소스 우선순위
  1) 기상청 초단기실황 API (공공데이터포털)  -> 환경변수 KMA_SERVICE_KEY 가 있을 때
  2) Open-Meteo (API 키 불필요한 공개 날씨 API)
  3) 데모 데이터 (네트워크가 막힌 샌드박스 대비)

실행:  uvicorn app:app --reload --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import os
import random
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# 기본 설정
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"
KST = timezone(timedelta(hours=9))

KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "")  # 공공데이터포털 '일반 인증키(Decoding)'
CITY_NAME = os.getenv("MYAISKY_CITY", "서울")
# 기상청 격자 좌표 (서울 종로구 기준) / Open-Meteo 위경도
KMA_NX, KMA_NY = int(os.getenv("KMA_NX", "60")), int(os.getenv("KMA_NY", "127"))
LAT, LON = float(os.getenv("MYAISKY_LAT", "37.5665")), float(os.getenv("MYAISKY_LON", "126.9780"))

HTTP_TIMEOUT = 5


# ---------------------------------------------------------------------------
# 데이터 모델
# ---------------------------------------------------------------------------
class WeatherData(BaseModel):
    city: str
    temperature: float  # °C
    humidity: Optional[float] = None  # %
    wind_speed: Optional[float] = None  # m/s
    condition: str  # 사람이 읽는 상태 (맑음, 비 등)
    source: str  # kma | open-meteo | mock
    observed_at: str  # ISO 8601 (KST)
    hourly_trend: list[dict] = []  # [{"time": "14:00", "temp": 3.2}, ...]


class LogEntry(BaseModel):
    time: str
    level: str  # INFO | WARN | ERROR | AGENT
    message: str


class Report(BaseModel):
    generated_at: str
    summary: str
    weather: WeatherData


# ---------------------------------------------------------------------------
# AI 에이전트 로그 (메모리 내 링버퍼)
# ---------------------------------------------------------------------------
AGENT_LOGS: deque[LogEntry] = deque(maxlen=100)


def add_log(message: str, level: str = "INFO") -> None:
    AGENT_LOGS.append(LogEntry(time=datetime.now(KST).strftime("%H:%M:%S"), level=level, message=message))


# ---------------------------------------------------------------------------
# 기상 데이터 수집 함수
# ---------------------------------------------------------------------------
PTY_CODES = {"0": "강수 없음", "1": "비", "2": "비/눈", "3": "눈", "5": "빗방울", "6": "빗방울/눈날림", "7": "눈날림"}

WMO_CODES = {
    0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "안개",
    51: "이슬비", 53: "이슬비", 55: "이슬비", 61: "비", 63: "비", 65: "강한 비",
    71: "눈", 73: "눈", 75: "강한 눈", 80: "소나기", 81: "소나기", 82: "강한 소나기",
    95: "뇌우", 96: "뇌우(우박)", 99: "뇌우(우박)",
}


def _kma_base_datetime(now: datetime) -> tuple[str, str]:
    """초단기실황은 매시 정각 자료가 약 40분 이후 제공되므로, 45분 이전이면 한 시간 전 자료를 요청."""
    if now.minute < 45:
        now -= timedelta(hours=1)
    return now.strftime("%Y%m%d"), now.strftime("%H00")


def fetch_kma_weather() -> WeatherData:
    """기상청 단기예보 조회서비스 - 초단기실황(getUltraSrtNcst) 초안."""
    if not KMA_SERVICE_KEY:
        raise RuntimeError("KMA_SERVICE_KEY 미설정")

    now = datetime.now(KST)
    base_date, base_time = _kma_base_datetime(now)
    url = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": 10,
        "dataType": "JSON",
        "base_date": base_date,
        "base_time": base_time,
        "nx": KMA_NX,
        "ny": KMA_NY,
    }
    resp = requests.get(url, params=params, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    body = resp.json()["response"]
    if body["header"]["resultCode"] != "00":
        raise RuntimeError(f"KMA 오류: {body['header']['resultMsg']}")

    # category -> obsrValue  (T1H 기온, REH 습도, WSD 풍속, PTY 강수형태, RN1 1시간 강수량)
    items = {it["category"]: it["obsrValue"] for it in body["body"]["items"]["item"]}
    return WeatherData(
        city=CITY_NAME,
        temperature=float(items["T1H"]),
        humidity=float(items.get("REH", 0)),
        wind_speed=float(items.get("WSD", 0)),
        condition=PTY_CODES.get(str(items.get("PTY", "0")), "알 수 없음"),
        source="kma",
        observed_at=datetime.strptime(base_date + base_time, "%Y%m%d%H%M").replace(tzinfo=KST).isoformat(),
        hourly_trend=_fetch_open_meteo_trend_safe(),  # 기상청 실황에는 시계열이 없어 트렌드는 보조 소스 사용
    )


def _fetch_open_meteo_raw() -> dict:
    resp = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": LAT,
            "longitude": LON,
            "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
            "hourly": "temperature_2m",
            "wind_speed_unit": "ms",
            "timezone": "Asia/Seoul",
            "forecast_days": 2,
        },
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def _trend_from_open_meteo(data: dict, hours: int = 12) -> list[dict]:
    times, temps = data["hourly"]["time"], data["hourly"]["temperature_2m"]
    now_key = datetime.now(KST).strftime("%Y-%m-%dT%H:00")
    start = times.index(now_key) if now_key in times else 0
    start = max(0, start - hours // 2)
    return [{"time": t[11:16], "temp": v} for t, v in zip(times[start:start + hours], temps[start:start + hours])]


def _fetch_open_meteo_trend_safe() -> list[dict]:
    try:
        return _trend_from_open_meteo(_fetch_open_meteo_raw())
    except Exception:
        return []


def fetch_open_meteo_weather() -> WeatherData:
    """Open-Meteo 공개 날씨 API (키 불필요)."""
    data = _fetch_open_meteo_raw()
    cur = data["current"]
    return WeatherData(
        city=CITY_NAME,
        temperature=cur["temperature_2m"],
        humidity=cur.get("relative_humidity_2m"),
        wind_speed=cur.get("wind_speed_10m"),
        condition=WMO_CODES.get(cur.get("weather_code", -1), "알 수 없음"),
        source="open-meteo",
        observed_at=datetime.fromisoformat(cur["time"]).replace(tzinfo=KST).isoformat(),
        hourly_trend=_trend_from_open_meteo(data),
    )


def mock_weather() -> WeatherData:
    """네트워크가 차단된 샌드박스용 데모 데이터."""
    now = datetime.now(KST)
    base = 4.0 + random.uniform(-1.5, 1.5)
    trend = [
        {"time": (now + timedelta(hours=h)).strftime("%H:00"), "temp": round(base + 3 * random.uniform(-1, 1), 1)}
        for h in range(-6, 6)
    ]
    return WeatherData(
        city=CITY_NAME, temperature=round(base, 1), humidity=55.0, wind_speed=2.1,
        condition="구름 조금 (데모)", source="mock", observed_at=now.isoformat(), hourly_trend=trend,
    )


def get_current_weather() -> WeatherData:
    """KMA -> Open-Meteo -> Mock 순서로 시도."""
    for name, fetcher in (("기상청 API", fetch_kma_weather), ("Open-Meteo", fetch_open_meteo_weather)):
        try:
            data = fetcher()
            add_log(f"{name} 수집 성공: {data.temperature}°C, {data.condition}", "INFO")
            return data
        except Exception as exc:  # noqa: BLE001 - 초안 단계: 모든 실패를 다음 소스로 폴백
            add_log(f"{name} 수집 실패 → 다음 소스로 폴백 ({exc})", "WARN")
    add_log("모든 외부 소스 실패 → 데모 데이터 사용", "WARN")
    return mock_weather()


# ---------------------------------------------------------------------------
# FastAPI 앱
# ---------------------------------------------------------------------------
RUN_GUIDE = """
==================================================================
 myAISky 서버 실행 안내
------------------------------------------------------------------
 [로컬]      pip install -r requirements.txt
             uvicorn app:app --reload --port 8000
             -> http://127.0.0.1:8000

 [샌드박스]  uvicorn app:app --host 0.0.0.0 --port 8000
             (외부 접속 허용, 컨테이너/원격 환경용)

 [기상청 API 사용 시]
   PowerShell : $env:KMA_SERVICE_KEY="발급받은_디코딩_키"
   bash       : export KMA_SERVICE_KEY="발급받은_디코딩_키"

 API: GET /api/weather · GET /api/logs · POST /api/sync · POST /api/report
==================================================================
"""


@asynccontextmanager
async def lifespan(_: FastAPI):
    print(RUN_GUIDE)
    add_log("myAISky 에이전트 부팅 완료 — 24/7 Sandbox 모드", "AGENT")
    add_log(f"관측 지점: {CITY_NAME} (nx={KMA_NX}, ny={KMA_NY})", "INFO")
    add_log("기상청 키 감지됨" if KMA_SERVICE_KEY else "기상청 키 없음 → Open-Meteo 우선 사용", "INFO")
    yield


app = FastAPI(title="myAISky", description="AI Weather & Agent Monitoring Dashboard", lifespan=lifespan)

# /images/sky.jpg 로 정적 서빙 (실행 위치와 무관하게 app.py 기준 절대경로 사용)
IMAGES_DIR.mkdir(exist_ok=True)
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")


@app.get("/api/weather", response_model=WeatherData)
def api_weather() -> WeatherData:
    return get_current_weather()


@app.get("/api/logs", response_model=list[LogEntry])
def api_logs(limit: int = 50) -> list[LogEntry]:
    return list(AGENT_LOGS)[-limit:]


@app.post("/api/sync", response_model=WeatherData)
def api_sync() -> WeatherData:
    add_log("수동 데이터 동기화 요청 수신", "AGENT")
    return get_current_weather()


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


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return DASHBOARD_HTML


# ---------------------------------------------------------------------------
# 대시보드 HTML/CSS/JS
# ---------------------------------------------------------------------------
DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>myAISky · AI Weather & Agent Monitoring</title>
<style>
  :root {
    --cream: #F8F5EE;
    --ink: #2E2A24;
    --muted: #8A8275;
    --accent: #C9824B;
    --line: #E6DFD0;
    --charcoal: #26282B;
    --charcoal-2: #1E2023;
    --ok: #4CAF7A;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: "Pretendard", "Apple SD Gothic Neo", "Malgun Gothic", "Segoe UI", sans-serif;
    color: var(--ink);
    min-height: 100vh;
    padding: 40px 24px;
    background-color: #9DB8CF;
    background-image: url('/images/sky.jpg');
    background-size: cover;
    background-position: center;
    background-attachment: fixed;
    background-repeat: no-repeat;
  }
  .container {
    max-width: 1200px;
    margin: 0 auto;
    background: rgba(248, 245, 238, 0.94);
    border-radius: 24px;
    box-shadow: 0 20px 60px rgba(30, 40, 60, 0.25), 0 2px 8px rgba(30, 40, 60, 0.08);
    padding: 36px 40px 40px;
    backdrop-filter: blur(6px);
  }

  /* Header */
  header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 28px; }
  h1 { font-size: 34px; font-weight: 800; letter-spacing: -0.5px; }
  h1 span { color: var(--accent); }
  .subtitle { color: var(--muted); font-size: 14px; margin-top: 4px; letter-spacing: 0.3px; }
  .badge {
    display: inline-flex; align-items: center; gap: 8px; white-space: nowrap;
    background: #fff; border: 1px solid var(--line); border-radius: 999px;
    padding: 8px 14px; font-size: 13px; font-weight: 600;
    box-shadow: 0 2px 6px rgba(0,0,0,0.05);
  }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--ok); position: relative; }
  .dot::after {
    content: ""; position: absolute; inset: -4px; border-radius: 50%;
    border: 2px solid var(--ok); opacity: 0; animation: pulse 2s infinite;
  }
  @keyframes pulse { 0% { transform: scale(.6); opacity: .8; } 100% { transform: scale(1.6); opacity: 0; } }

  /* Stat cards */
  .stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 20px; }
  .card {
    background: #fff; border: 1px solid var(--line); border-radius: 16px;
    padding: 20px; box-shadow: 0 4px 14px rgba(80, 60, 30, 0.06);
  }
  .stat-label { font-size: 12px; color: var(--muted); font-weight: 600; text-transform: uppercase; letter-spacing: .6px; }
  .stat-value { font-size: 28px; font-weight: 800; margin-top: 8px; font-variant-numeric: tabular-nums; }
  .stat-sub { font-size: 12px; color: var(--muted); margin-top: 4px; }

  /* Main split */
  .main { display: grid; grid-template-columns: 1.4fr 1fr; gap: 20px; margin-bottom: 20px; }
  .card h2 { font-size: 16px; font-weight: 700; margin-bottom: 14px; display: flex; justify-content: space-between; align-items: center; }
  .card h2 small { font-size: 12px; color: var(--muted); font-weight: 500; }
  .analysis { display: flex; align-items: center; gap: 20px; padding: 6px 0 18px; border-bottom: 1px solid var(--line); margin-bottom: 16px; }
  .big-temp { font-size: 56px; font-weight: 800; line-height: 1; font-variant-numeric: tabular-nums; }
  .cond { font-size: 18px; font-weight: 600; }
  .meta { font-size: 13px; color: var(--muted); margin-top: 4px; }
  #trend { width: 100%; height: 200px; display: block; }
  #trend text { font-size: 11px; fill: var(--muted); }

  .log-panel {
    background: var(--charcoal); color: #D7D9DC; border-radius: 16px; padding: 20px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.25); display: flex; flex-direction: column; min-height: 380px;
  }
  .log-panel h2 { font-size: 16px; font-weight: 700; color: #fff; margin-bottom: 12px; display: flex; justify-content: space-between; }
  .log-panel h2 small { color: #8C9096; font-weight: 500; font-size: 12px; }
  #logs {
    flex: 1; overflow-y: auto; max-height: 360px; background: var(--charcoal-2); border-radius: 10px;
    padding: 12px; font-family: "JetBrains Mono", Consolas, monospace; font-size: 12.5px; line-height: 1.7;
  }
  .log-line { white-space: pre-wrap; word-break: break-all; }
  .log-time { color: #6B7078; }
  .lv-INFO { color: #7FB8E6; } .lv-WARN { color: #E6C07F; } .lv-ERROR { color: #E68A7F; } .lv-AGENT { color: #9BE6A8; }

  /* Control panel */
  .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
  .btn {
    border: none; border-radius: 12px; padding: 12px 20px; font-size: 14px; font-weight: 700;
    cursor: pointer; transition: transform .1s, box-shadow .2s, opacity .2s;
  }
  .btn:active { transform: translateY(1px); }
  .btn:disabled { opacity: .5; cursor: wait; }
  .btn-primary { background: var(--charcoal); color: #fff; box-shadow: 0 4px 12px rgba(0,0,0,.18); }
  .btn-accent { background: var(--accent); color: #fff; box-shadow: 0 4px 12px rgba(201,130,75,.35); }
  .auto { margin-left: auto; font-size: 13px; color: var(--muted); display: flex; align-items: center; gap: 6px; }
  #report {
    margin-top: 16px; padding: 16px; border-radius: 12px; background: var(--cream);
    border: 1px dashed var(--line); font-size: 14px; line-height: 1.7; display: none;
  }

  @media (max-width: 900px) {
    .stats { grid-template-columns: repeat(2, 1fr); }
    .main { grid-template-columns: 1fr; }
    header { flex-direction: column; }
    .container { padding: 24px; }
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>my<span>AI</span>Sky</h1>
      <p class="subtitle">AI Weather &amp; Agent Monitoring Dashboard</p>
    </div>
    <div class="badge"><span class="dot"></span>24/7 Sandbox Active</div>
  </header>

  <section class="stats">
    <div class="card"><div class="stat-label">현재 기온</div><div class="stat-value" id="s-temp">--</div><div class="stat-sub" id="s-city">-</div></div>
    <div class="card"><div class="stat-label">습도</div><div class="stat-value" id="s-hum">--</div><div class="stat-sub">Relative Humidity</div></div>
    <div class="card"><div class="stat-label">풍속</div><div class="stat-value" id="s-wind">--</div><div class="stat-sub">Wind Speed</div></div>
    <div class="card"><div class="stat-label">데이터 소스</div><div class="stat-value" id="s-src" style="font-size:22px">--</div><div class="stat-sub" id="s-sync">마지막 동기화 -</div></div>
  </section>

  <section class="main">
    <div class="card">
      <h2>실시간 기상 데이터 분석 <small id="obs-time"></small></h2>
      <div class="analysis">
        <div class="big-temp" id="big-temp">--°</div>
        <div>
          <div class="cond" id="cond">불러오는 중…</div>
          <div class="meta" id="meta"></div>
        </div>
      </div>
      <h2>온도 트렌드 <small>12시간</small></h2>
      <svg id="trend" viewBox="0 0 600 200" preserveAspectRatio="none"></svg>
    </div>

    <div class="log-panel">
      <h2>AI 에이전트 실시간 로그 <small>auto-refresh 5s</small></h2>
      <div id="logs"></div>
    </div>
  </section>

  <section class="card">
    <h2>Manual Control Panel <small>수동 제어</small></h2>
    <div class="controls">
      <button class="btn btn-primary" id="btn-sync">⟳ 데이터 동기화</button>
      <button class="btn btn-accent" id="btn-report">📝 리포트 생성</button>
      <label class="auto"><input type="checkbox" id="auto" checked> 60초 자동 동기화</label>
    </div>
    <div id="report"></div>
  </section>
</div>

<script>
const $ = (id) => document.getElementById(id);
const fmt = (v, d = 1) => (v === null || v === undefined) ? '-' : Number(v).toFixed(d);
const SRC = { 'kma': '기상청', 'open-meteo': 'Open-Meteo', 'mock': 'Demo' };

function render(w) {
  $('s-temp').textContent = fmt(w.temperature) + '°C';
  $('s-city').textContent = w.city;
  $('s-hum').textContent = fmt(w.humidity, 0) + '%';
  $('s-wind').textContent = fmt(w.wind_speed) + ' m/s';
  $('s-src').textContent = SRC[w.source] || w.source;
  $('s-sync').textContent = '마지막 동기화 ' + new Date().toLocaleTimeString('ko-KR');
  $('big-temp').textContent = fmt(w.temperature) + '°';
  $('cond').textContent = w.condition;
  $('meta').textContent = `${w.city} · 습도 ${fmt(w.humidity, 0)}% · 풍속 ${fmt(w.wind_speed)} m/s`;
  $('obs-time').textContent = '관측 ' + new Date(w.observed_at).toLocaleString('ko-KR');
  drawTrend(w.hourly_trend || []);
}

function drawTrend(points) {
  const svg = $('trend');
  if (!points.length) { svg.innerHTML = '<text x="300" y="100" text-anchor="middle">트렌드 데이터 없음</text>'; return; }
  const W = 600, H = 200, P = { l: 34, r: 12, t: 14, b: 26 };
  const temps = points.map(p => p.temp);
  let min = Math.min(...temps), max = Math.max(...temps);
  if (max - min < 2) { min -= 1; max += 1; }
  const x = i => P.l + (W - P.l - P.r) * (points.length === 1 ? 0.5 : i / (points.length - 1));
  const y = t => P.t + (H - P.t - P.b) * (1 - (t - min) / (max - min));
  const line = points.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.temp).toFixed(1)}`).join(' ');
  const area = `${line} L${x(points.length - 1)},${H - P.b} L${x(0)},${H - P.b} Z`;
  let html = `<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#C9824B" stop-opacity=".35"/><stop offset="1" stop-color="#C9824B" stop-opacity="0"/></linearGradient></defs>`;
  [min, (min + max) / 2, max].forEach(t => {
    html += `<line x1="${P.l}" x2="${W - P.r}" y1="${y(t)}" y2="${y(t)}" stroke="#EEE8DB"/>`;
    html += `<text x="${P.l - 6}" y="${y(t) + 4}" text-anchor="end">${t.toFixed(0)}°</text>`;
  });
  html += `<path d="${area}" fill="url(#g)"/><path d="${line}" fill="none" stroke="#C9824B" stroke-width="2.5" stroke-linejoin="round"/>`;
  points.forEach((p, i) => {
    html += `<circle cx="${x(i)}" cy="${y(p.temp)}" r="3" fill="#fff" stroke="#C9824B" stroke-width="2"><title>${p.time} ${p.temp}°C</title></circle>`;
    if (i % 2 === 0) html += `<text x="${x(i)}" y="${H - 6}" text-anchor="middle">${p.time}</text>`;
  });
  svg.innerHTML = html;
}

async function loadLogs() {
  try {
    const logs = await (await fetch('/api/logs?limit=80')).json();
    const box = $('logs');
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
    box.innerHTML = logs.map(l => {
      const div = document.createElement('div');
      div.textContent = l.message;
      return `<div class="log-line"><span class="log-time">[${l.time}]</span> <span class="lv-${l.level}">${l.level.padEnd(5)}</span> ${div.innerHTML}</div>`;
    }).join('');
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (e) { /* 서버 재시작 중 등 */ }
}

async function call(method, url, btn) {
  if (btn) btn.disabled = true;
  try {
    const res = await fetch(url, { method });
    if (!res.ok) throw new Error(res.status);
    return await res.json();
  } finally {
    if (btn) btn.disabled = false;
    loadLogs();
  }
}

async function loadWeather() { render(await call('GET', '/api/weather')); }

$('btn-sync').onclick = async (e) => render(await call('POST', '/api/sync', e.currentTarget));
$('btn-report').onclick = async (e) => {
  const r = await call('POST', '/api/report', e.currentTarget);
  render(r.weather);
  const box = $('report');
  box.style.display = 'block';
  box.innerHTML = `<strong>AI 리포트 · ${new Date(r.generated_at).toLocaleString('ko-KR')}</strong><br>`;
  box.appendChild(document.createTextNode(r.summary));
};

loadWeather();
loadLogs();
setInterval(loadLogs, 5000);
setInterval(() => { if ($('auto').checked) loadWeather(); }, 60000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    import uvicorn

    print(RUN_GUIDE)
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=True)
