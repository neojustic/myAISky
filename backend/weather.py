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
from urllib.parse import quote, quote_plus, unquote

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
    stale: bool = False  # True면 기상청 호출 실패로 마지막 정상 데이터(캐시)를 대신 표시 중 (DB 적재 안 함)
    cached_at: Optional[str] = None  # stale일 때 캐시 데이터를 수집한 시각 (ISO 8601, KST)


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


def mask_secret(text: str) -> str:
    """인증키 원문과 URL 인코딩된 형태를 모두 *** 로 가린다."""
    if not KMA_SERVICE_KEY:
        return text
    variants = {KMA_SERVICE_KEY, quote(KMA_SERVICE_KEY, safe=""), quote_plus(KMA_SERVICE_KEY), unquote(KMA_SERVICE_KEY)}
    for v in sorted(variants, key=len, reverse=True):
        if v:
            text = text.replace(v, "***")
    return text


def add_log(message: str, level: str = "INFO") -> None:
    message = mask_secret(message)  # 예외 메시지의 요청 URL에 인증키가 섞여 대시보드에 노출되지 않도록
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


class KmaError(RuntimeError):
    """기상청 호출 실패. kind: config | auth | http | result | timeout | network | format | parse"""

    def __init__(self, kind: str, message: str):
        super().__init__(mask_secret(message))
        self.kind = kind


# 공공데이터포털 XML 오류 응답의 returnReasonCode 중 인증키 관련 코드
_AUTH_REASON_CODES = {"20", "30", "31", "32", "33"}  # 접근거부 / 키 미등록 / 기한만료 / 미등록 IP / 서명오류


def _xml_tag(text: str, tag: str) -> Optional[str]:
    start, end = text.find(f"<{tag}>"), text.find(f"</{tag}>")
    if start == -1 or end == -1:
        return None
    return text[start + len(tag) + 2:end].strip()


def _kma_request(operation: str, base: datetime, num_rows: int) -> list[dict]:
    """기상청 API 공통 호출. 정상 응답이 아니면 KmaError (메시지에 인증키·요청 URL을 넣지 않음)."""
    if not KMA_SERVICE_KEY:
        raise KmaError("config", "KMA_SERVICE_KEY 미설정")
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
    try:
        resp = requests.get(f"{KMA_BASE_URL}/{operation}", params=params, timeout=HTTP_TIMEOUT)
    except requests.Timeout:
        raise KmaError("timeout", f"{operation}: 응답 시간 초과({HTTP_TIMEOUT}초)") from None
    except requests.RequestException as exc:  # ConnectionError 등. 예외 문자열엔 URL(인증키)이 섞일 수 있어 타입명만 남김
        raise KmaError("network", f"{operation}: 네트워크 오류 ({type(exc).__name__})") from None

    status = resp.status_code
    if status in (401, 403):
        raise KmaError("auth", f"{operation}: HTTP {status} 인증 거부 — 인증키 확인 필요 (공공데이터포털 활용신청/키 등록 상태)")
    if status >= 400:
        raise KmaError("http", f"{operation}: HTTP {status} 오류")

    try:
        body = resp.json()["response"]
    except (ValueError, KeyError, TypeError):
        # 인증 실패·서비스 장애 시 JSON이 아닌 XML로 응답한다
        text = resp.text or ""
        reason = _xml_tag(text, "returnReasonCode")
        auth_msg = _xml_tag(text, "returnAuthMsg") or _xml_tag(text, "errMsg") or "알 수 없음"
        if reason in _AUTH_REASON_CODES or "SERVICE_KEY" in auth_msg:
            raise KmaError("auth", f"{operation}: 인증 오류 {reason or '-'} {auth_msg} — 인증키 확인 필요") from None
        if reason == "22":
            raise KmaError("result", f"{operation}: 일일 호출 한도 초과 (22 {auth_msg})") from None
        raise KmaError("format", f"{operation}: JSON이 아닌 응답 (reason={reason or '-'}, {auth_msg})") from None

    try:
        header = body["header"]
        code, msg = str(header["resultCode"]), header.get("resultMsg", "")
    except (KeyError, TypeError):
        raise KmaError("parse", f"{operation}: 응답 헤더 형식 오류") from None
    if code != "00":
        raise KmaError("result", f"{operation}: resultCode {code} {msg}")
    try:
        return body["body"]["items"]["item"]
    except (KeyError, TypeError):
        raise KmaError("parse", f"{operation}: 응답 본문(items) 형식 오류") from None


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


def _num(value) -> Optional[float]:
    """기상청 관측값을 float로. 문자열("강수없음")·결측값(-998.9, 900 이상 등)·None은 None."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= -900 or v >= 900:
        return None
    return v


def fetch_kma_weather() -> WeatherData:
    """기상청 초단기실황 + 초단기예보(SKY) + 단기예보(트렌드) 조합."""
    now = datetime.now(KST)
    base = _ncst_base(now)
    obs = {it.get("category"): it.get("obsrValue") for it in _kma_request("getUltraSrtNcst", base, 10)}
    temperature = _num(obs.get("T1H"))
    if temperature is None:
        raise KmaError("parse", "초단기실황 응답에 기온(T1H) 없음 또는 결측")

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

    precipitation = _num(obs.get("RN1", "0"))  # "강수없음", "1mm 미만" 같은 문자열·결측은 0.0
    if precipitation is None:
        precipitation = 0.0

    return WeatherData(
        city=CITY_NAME,
        temperature=temperature,
        humidity=_num(obs.get("REH")),
        wind_speed=_num(obs.get("WSD")),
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
_cache: tuple[float, WeatherData] | None = None  # 응답 캐시 (TTL)
_last_good: tuple[float, WeatherData] | None = None  # 마지막 기상청 수집 성공 데이터 (실패 시 폴백용, mock으로 덮어쓰지 않음)
_auth_block_until: float = 0.0  # 401/403 등 인증 오류 후 재호출 대기 종료 시각 (monotonic)
AUTH_COOLDOWN = int(os.getenv("MYAISKY_AUTH_COOLDOWN", "300"))  # 초

_CONDITION_ICONS = {name: icon for name, icon in list(PTY_CODES.values()) + list(SKY_CODES.values())}
_ERROR_LABELS = {
    "config": "설정 오류", "auth": "인증 오류", "http": "HTTP 오류", "result": "API 결과 오류",
    "timeout": "타임아웃", "network": "네트워크 오류", "format": "응답 형식 오류", "parse": "파싱 오류",
}


def _classify(exc: Exception) -> tuple[str, str]:
    """(kind, 인증키가 가려진 메시지)."""
    if isinstance(exc, KmaError):
        return exc.kind, str(exc)
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "parse", mask_secret(f"{type(exc).__name__}: {exc}")
    return "unknown", mask_secret(f"{type(exc).__name__}: {exc}")


def _last_good_from_db() -> Optional[tuple[float, WeatherData]]:
    """프로세스 재시작 직후 메모리 캐시가 비었으면 DB 최신 레코드로 최소 데이터를 복원."""
    try:
        from .database import list_weather_logs

        rows = list_weather_logs(1, 0)
    except Exception as exc:  # noqa: BLE001 - DB 복원은 best-effort
        add_log(f"DB 캐시 복원 실패: {exc}", "WARN")
        return None
    if not rows:
        return None
    r = rows[0]
    try:
        age = max(0.0, (datetime.now(KST) - datetime.fromisoformat(r.timestamp)).total_seconds())
    except ValueError:
        age = 0.0
    data = WeatherData(
        city=CITY_NAME, temperature=r.temperature, condition=r.condition,
        icon=_CONDITION_ICONS.get(r.condition, "cloudy"), source="kma", source_name=KMA_SOURCE_NAME,
        observed_at=r.timestamp,
    )
    return time.monotonic() - age, data


def _fallback(reason: str) -> WeatherData:
    """마지막 정상 기상청 데이터(stale 표시) → 없으면 DB 최신 레코드 → 최후에 데모 데이터."""
    global _last_good
    origin = "메모리"
    if _last_good is None:
        _last_good = _last_good_from_db()
        origin = "DB"
    if _last_good is not None:
        saved_at, good = _last_good
        age = int(time.monotonic() - saved_at)
        cached_at = (datetime.now(KST) - timedelta(seconds=age)).isoformat(timespec="seconds")
        add_log(f"{reason} → 마지막 정상 데이터 캐시 폴백 ({origin}, {age // 60}분 {age % 60}초 전 수집, DB 적재 안 함)", "WARN")
        return good.model_copy(update={"stale": True, "cached_at": cached_at})
    add_log(f"{reason} → 캐시 없음, 데모 데이터 사용", "WARN")
    return mock_weather()


def get_current_weather(force: bool = False) -> WeatherData:
    """기상청(KMA) 수집 → 실패 시 마지막 정상 데이터(stale) → 최후에 데모 데이터.

    CACHE_TTL 동안은 캐시를 반환 (force=True면 새로 수집). 인증 오류 후 AUTH_COOLDOWN 동안은 호출을 생략.
    """
    global _cache, _last_good, _auth_block_until
    with _cache_lock:
        if not force and _cache and time.monotonic() - _cache[0] < CACHE_TTL:
            return _cache[1]

        remaining = int(_auth_block_until - time.monotonic())
        if remaining > 0:
            data = _fallback(f"{KMA_SOURCE_NAME} 인증 오류 쿨다운 중 (남은 {remaining}초) → 호출 생략")
        else:
            try:
                data = fetch_kma_weather()
                add_log(f"{KMA_SOURCE_NAME} 초단기실황 수집 성공: {data.temperature}°C, {data.condition}", "INFO")
                _last_good = (time.monotonic(), data)
                _auth_block_until = 0.0
            except Exception as exc:  # noqa: BLE001 - 실패하면 캐시/데모 데이터로 대체
                kind, msg = _classify(exc)
                if kind == "auth":
                    _auth_block_until = time.monotonic() + AUTH_COOLDOWN
                    add_log(f"인증 오류 감지 → {AUTH_COOLDOWN}초 동안 기상청 재호출 중지", "ERROR")
                data = _fallback(f"{KMA_SOURCE_NAME} 수집 실패 [{_ERROR_LABELS.get(kind, kind)}] {msg}")
        _cache = (time.monotonic(), data)
        return data
