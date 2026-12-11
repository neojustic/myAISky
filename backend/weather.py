"""
myAISky 기상 데이터 수집 모듈

데이터 소스 우선순위
  1) 기상청 초단기실황 API (공공데이터포털)  -> 환경변수 KMA_SERVICE_KEY 가 있을 때
  2) Open-Meteo (API 키 불필요한 공개 날씨 API)
  3) 데모 데이터 (네트워크가 막힌 샌드박스 대비)
"""

from __future__ import annotations

import os
import random
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from pydantic import BaseModel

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
