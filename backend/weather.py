"""
myAISky 기상 데이터 수집 모듈

데이터 소스: Korea Meteorological Administration (KMA) — 기상청 단기예보 조회서비스 (공공데이터포털)
  - 초단기실황(getUltraSrtNcst): 기온 / 습도 / 풍속 / 강수형태  (서울 nx=55, ny=127)
  - 초단기예보(getUltraSrtFcst): 하늘상태(SKY) -> 맑음 / 구름많음 / 흐림  (보조)
  - 단기예보(getVilageFcst):     향후 12시간 기온(TMP) 트렌드  (보조)
기상청 호출이 실패하면 데모 데이터로 대체한다 (데모 데이터는 DB에 적재하지 않음).

인증키는 환경 변수 KMA_SERVICE_KEY 에서 읽는다. 프로젝트 루트의 .env 파일도 자동으로 읽는다.
"""

from __future__ import annotations

import os
import random
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv
from pydantic import BaseModel

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

KST = timezone(timedelta(hours=9))

KMA_BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "").strip()  # 공공데이터포털 인증키
CITY_NAME = os.getenv("MYAISKY_CITY", "서울")
# 기상청 격자 좌표 (서울)
KMA_NX, KMA_NY = int(os.getenv("KMA_NX", "55")), int(os.getenv("KMA_NY", "127"))

KMA_SOURCE_NAME = "Korea Meteorological Administration (KMA)"
SOURCE_NAMES = {"kma": KMA_SOURCE_NAME, "mock": "Demo data"}

HTTP_TIMEOUT = 8
CACHE_TTL = int(os.getenv("MYAISKY_CACHE_TTL", "300"))  # 초. 대시보드 폴링이 API 호출 한도를 소모하지 않도록


# ---------------------------------------------------------------------------
# 데이터 모델
# ---------------------------------------------------------------------------
class WeatherData(BaseModel):
    city: str
    temperature: float  # °C
    humidity: Optional[float] = None  # %
    wind_speed: Optional[float] = None  # m/s
    condition: str  # 사람이 읽는 상태 (맑음, 비 등)
    icon: str = "cloudy"  # sunny | partly | cloudy | rain | sleet | snow | shower
    precipitation: Optional[float] = None  # 1시간 강수량(mm)
    source: str  # kma | mock
    source_name: str = KMA_SOURCE_NAME  # 화면·로그에 표시하는 출처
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
    if KMA_SERVICE_KEY:  # 예외 메시지의 요청 URL에 인증키가 섞여 대시보드에 노출되지 않도록
        message = message.replace(KMA_SERVICE_KEY, "***")
    AGENT_LOGS.append(LogEntry(time=datetime.now(KST).strftime("%H:%M:%S"), level=level, message=message))


# ---------------------------------------------------------------------------
# 기상청 코드표
# ---------------------------------------------------------------------------
# 강수형태(PTY): 0 없음, 1 비, 2 비/눈, 3 눈, 5 빗방울, 6 빗방울눈날림, 7 눈날림
PTY_CODES = {
    "1": ("비", "rain"), "2": ("비/눈", "sleet"), "3": ("눈", "snow"),
    "4": ("소나기", "shower"), "5": ("빗방울", "rain"), "6": ("빗방울/눈날림", "sleet"), "7": ("눈날림", "snow"),
}
# 하늘상태(SKY): 1 맑음, 3 구름많음, 4 흐림
SKY_CODES = {"1": ("맑음", "sunny"), "3": ("구름많음", "partly"), "4": ("흐림", "cloudy")}



# ---------------------------------------------------------------------------
# 기상청 API 호출
# ---------------------------------------------------------------------------
def _ncst_base(now: datetime) -> datetime:
    """초단기실황: 매시 정각 자료가 약 40분 이후 제공 -> 45분 이전이면 한 시간 전 자료."""
    if now.minute < 45:
        now -= timedelta(hours=1)
    return now.replace(minute=0, second=0, microsecond=0)


def _ultra_fcst_base(now: datetime) -> datetime:
    """초단기예보: 매시 30분 발표, 약 45분 이후 제공."""
    if now.minute < 45:
        now -= timedelta(hours=1)
    return now.replace(minute=30, second=0, microsecond=0)


def _vilage_base(now: datetime) -> datetime:
    """단기예보: 02/05/08/11/14/17/20/23시 발표, 약 10분 이후 제공."""
    t = now - timedelta(minutes=10)
    hours = [h for h in (2, 5, 8, 11, 14, 17, 20, 23) if h <= t.hour]
    if not hours:
        return (t - timedelta(days=1)).replace(hour=23, minute=0, second=0, microsecond=0)
    return t.replace(hour=hours[-1], minute=0, second=0, microsecond=0)


def _kma_request(operation: str, base: datetime, num_rows: int) -> list[dict]:
    """기상청 API 공통 호출. 정상 응답이 아니면 예외."""
    if not KMA_SERVICE_KEY:
        raise RuntimeError("KMA_SERVICE_KEY 미설정")
    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": num_rows,
        "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"),
        "base_time": base.strftime("%H%M"),
        "nx": KMA_NX,
        "ny": KMA_NY,
    }
    resp = requests.get(f"{KMA_BASE_URL}/{operation}", params=params, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    try:
        body = resp.json()["response"]
    except ValueError:
        # 인증 실패 등은 JSON이 아닌 XML로 응답한다
        raise RuntimeError(f"{operation}: JSON이 아닌 응답 ({resp.text[:120]!r})") from None
    header = body["header"]
    if header["resultCode"] != "00":
        raise RuntimeError(f"{operation}: {header['resultCode']} {header['resultMsg']}")
    return body["body"]["items"]["item"]


def _kma_sky(now: datetime) -> Optional[str]:
    """초단기예보에서 현재 시각에 가장 가까운 하늘상태(SKY) 코드."""
    items = [it for it in _kma_request("getUltraSrtFcst", _ultra_fcst_base(now), 60) if it["category"] == "SKY"]
    if not items:
        return None
    items.sort(key=lambda it: it["fcstDate"] + it["fcstTime"])
    return items[0]["fcstValue"]


def _kma_trend(now: datetime, current_temp: float, hours: int = 12) -> list[dict]:
    """단기예보 TMP로 현재부터 12시간 기온 트렌드."""
    items = _kma_request("getVilageFcst", _vilage_base(now), 400)
    now_key = now.strftime("%Y%m%d%H00")
    future = sorted(
        (it["fcstDate"] + it["fcstTime"], float(it["fcstValue"]))
        for it in items
        if it["category"] == "TMP" and it["fcstDate"] + it["fcstTime"] > now_key
    )
    trend = [{"time": now.strftime("%H:00"), "temp": current_temp}]
    trend += [{"time": f"{k[8:10]}:{k[10:12]}", "temp": v} for k, v in future[: hours - 1]]
    return trend


def fetch_kma_weather() -> WeatherData:
    """기상청 초단기실황 + 초단기예보(SKY) + 단기예보(트렌드) 조합."""
    now = datetime.now(KST)
    base = _ncst_base(now)
    obs = {it["category"]: it["obsrValue"] for it in _kma_request("getUltraSrtNcst", base, 10)}
    if "T1H" not in obs:
        raise RuntimeError("초단기실황 응답에 기온(T1H) 없음")
    temperature = float(obs["T1H"])

    pty = str(obs.get("PTY", "0"))
    if pty in PTY_CODES:  # 비/눈이 오면 강수형태가 우선
        condition, icon = PTY_CODES[pty]
    else:
        try:
            sky = _kma_sky(now)
        except Exception as exc:  # noqa: BLE001 - 하늘상태는 보조 정보
            add_log(f"초단기예보(SKY) 조회 실패: {exc}", "WARN")
            sky = None
        condition, icon = SKY_CODES.get(sky or "", ("강수 없음", "partly"))

    try:
        trend = _kma_trend(now, temperature)
    except Exception as exc:  # noqa: BLE001 - 트렌드는 보조 정보
        add_log(f"단기예보 트렌드 조회 실패 → 트렌드 없이 표시: {exc}", "WARN")
        trend = []

    rn1 = obs.get("RN1", "0")
    try:
        precipitation = float(rn1)
    except ValueError:  # "강수없음", "1mm 미만" 같은 문자열
        precipitation = 0.0

    return WeatherData(
        city=CITY_NAME,
        temperature=temperature,
        humidity=float(obs["REH"]) if "REH" in obs else None,
        wind_speed=float(obs["WSD"]) if "WSD" in obs else None,
        condition=condition,
        icon=icon,
        precipitation=precipitation,
        source="kma",
        source_name=KMA_SOURCE_NAME,
        observed_at=base.isoformat(),
        hourly_trend=trend,
    )


# ---------------------------------------------------------------------------
# 데모 데이터 (기상청 호출 실패 시 폴백)
# ---------------------------------------------------------------------------
def mock_weather() -> WeatherData:
    """네트워크가 차단된 샌드박스용 데모 데이터."""
    now = datetime.now(KST)
    base = 4.0 + random.uniform(-1.5, 1.5)
    trend = [
        {"time": (now + timedelta(hours=h)).strftime("%H:00"), "temp": round(base + 3 * random.uniform(-1, 1), 1)}
        for h in range(12)
    ]
    return WeatherData(
        city=CITY_NAME, temperature=round(base, 1), humidity=55.0, wind_speed=2.1,
        condition="구름 조금 (데모)", icon="partly", source="mock", source_name=SOURCE_NAMES["mock"], observed_at=now.isoformat(), hourly_trend=trend,
    )


# ---------------------------------------------------------------------------
# 통합 진입점 (캐시 포함)
# ---------------------------------------------------------------------------
_cache_lock = threading.Lock()
_cache: tuple[float, WeatherData] | None = None


def get_current_weather(force: bool = False) -> WeatherData:
    """기상청(KMA) 초단기실황을 수집, 실패하면 데모 데이터. CACHE_TTL 동안은 캐시를 반환 (force=True면 새로 수집)."""
    global _cache
    with _cache_lock:
        if not force and _cache and time.monotonic() - _cache[0] < CACHE_TTL:
            return _cache[1]

        try:
            data = fetch_kma_weather()
            add_log(f"{KMA_SOURCE_NAME} 초단기실황 수집 성공: {data.temperature}°C, {data.condition}", "INFO")
        except Exception as exc:  # noqa: BLE001 - 실패하면 데모 데이터로 대체
            add_log(f"{KMA_SOURCE_NAME} 수집 실패 → 데모 데이터 사용 ({exc})", "WARN")
            data = mock_weather()
        _cache = (time.monotonic(), data)
        return data
