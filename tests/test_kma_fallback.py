"""
기상청(KMA) 호출 실패 시 캐시 폴백 / 예외 처리 검증 (네트워크 사용 안 함, requests.get 모킹)

실행 (프로젝트 루트에서):
    .venv\\Scripts\\python.exe tests\\test_kma_fallback.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

# --- 백엔드 모듈 임포트 전에 임시 DB / 가짜 인증키 설정 (.env 보다 우선) -----------------
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP_DIR = tempfile.mkdtemp(prefix="myaisky_test_")
TEMP_DB = Path(_TMP_DIR) / "test_weather_logs.db"
os.environ["MYAISKY_DB_PATH"] = str(TEMP_DB)
FAKE_KEY = "TEST+KEY/abc==SECRET%2Fxyz"  # +, /, =, % 를 넣어 URL 인코딩 형태 마스킹까지 검사
os.environ["KMA_SERVICE_KEY"] = FAKE_KEY
os.environ["MYAISKY_COLLECT_INTERVAL"] = "0"

import requests  # noqa: E402

from backend import database, weather  # noqa: E402
from backend.main import store_weather  # noqa: E402

assert database.DB_PATH == TEMP_DB, "테스트는 반드시 임시 DB를 사용해야 함"
assert weather.KMA_SERVICE_KEY == FAKE_KEY


# --- 가짜 응답 ------------------------------------------------------------------------------
class FakeResp:
    def __init__(self, status_code=200, json_body=None, text=""):
        self.status_code = status_code
        self._json = json_body
        self.text = text

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


def _ok(items):
    return FakeResp(json_body={"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
                                            "body": {"items": {"item": items}}}})


def make_success(t1h="5.8", rn1="0", reh="60", wsd="1.2", pty="0"):
    tomorrow = (datetime.now(weather.KST) + timedelta(days=1)).strftime("%Y%m%d")

    def fake_get(url, params=None, timeout=None):
        op = url.rsplit("/", 1)[-1]
        if op == "getUltraSrtNcst":
            obs = {"T1H": t1h, "RN1": rn1, "REH": reh, "WSD": wsd, "PTY": pty}
            return _ok([{"category": k, "obsrValue": v} for k, v in obs.items() if v is not None])
        if op == "getUltraSrtFcst":
            return _ok([{"category": "SKY", "fcstDate": tomorrow, "fcstTime": "0000", "fcstValue": "4"}])
        if op == "getVilageFcst":
            return _ok([{"category": "TMP", "fcstDate": tomorrow, "fcstTime": f"{h:02d}00", "fcstValue": str(h)}
                        for h in range(12)])
        raise AssertionError(op)

    return fake_get


def fail_403(url, params=None, timeout=None):
    return FakeResp(status_code=403, text="Forbidden")


def fail_xml_auth(url, params=None, timeout=None):
    xml = ("<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
           "<returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
           "<returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")
    return FakeResp(status_code=200, text=xml)


def fail_result_code(url, params=None, timeout=None):
    return FakeResp(json_body={"response": {"header": {"resultCode": "10", "resultMsg": "INVALID_REQUEST_PARAMETER_ERROR"}}})


def fail_timeout(url, params=None, timeout=None):
    raise requests.Timeout(f"Read timed out. url={url}?serviceKey={FAKE_KEY}")


def fail_connection(url, params=None, timeout=None):
    raise requests.ConnectionError(f"Max retries exceeded with url: /x?serviceKey={requests.utils.quote(FAKE_KEY, safe='')}")


# --- 테스트 ---------------------------------------------------------------------------------
def db_count() -> int:
    return database.count_weather_logs()


class KmaFallbackTest(unittest.TestCase):
    def setUp(self):
        database.init_db()
        with closing(sqlite3.connect(TEMP_DB)) as conn:  # 임시 DB만 비움
            conn.execute("DELETE FROM weather_logs")
            conn.commit()
        weather._cache = None
        weather._last_good = None
        weather._auth_block_until = 0.0
        weather.AGENT_LOGS.clear()

    def tearDown(self):
        # 어떤 경우에도 인증키(원문/URL 인코딩)가 로그에 남으면 안 됨
        encoded = {FAKE_KEY, requests.utils.quote(FAKE_KEY, safe=""), requests.utils.quote(FAKE_KEY)}
        for entry in weather.AGENT_LOGS:
            for k in encoded:
                self.assertNotIn(k, entry.message, f"인증키 노출: {entry.message}")
            self.assertNotIn("SECRET", entry.message, f"인증키 일부 노출: {entry.message}")

    def _success(self, **kw):
        with mock.patch.object(weather.requests, "get", side_effect=make_success(**kw)):
            w = weather.get_current_weather(force=True)
        self.assertEqual(w.source, "kma")
        self.assertFalse(w.stale)
        return w

    def _fail(self, side_effect):
        with mock.patch.object(weather.requests, "get", side_effect=side_effect) as m:
            w = weather.get_current_weather(force=True)
        return w, m

    def _assert_stale_from(self, w, good):
        self.assertEqual(w.source, "kma", "실패 시 데모가 아니라 마지막 정상 데이터여야 함")
        self.assertTrue(w.stale)
        self.assertIsNotNone(w.cached_at)
        self.assertEqual(w.temperature, good.temperature)
        self.assertEqual(w.observed_at, good.observed_at)
        before = db_count()
        self.assertIsNone(store_weather(w), "캐시 폴백 데이터는 적재하지 않아야 함")
        self.assertEqual(db_count(), before, "캐시 폴백으로 새 DB 행이 생기면 안 됨")
        self.assertTrue(any("캐시 폴백" in e.message for e in weather.AGENT_LOGS))

    # (a) 성공
    def test_a_success(self):
        w = self._success()
        self.assertEqual(w.temperature, 5.8)
        self.assertEqual(w.condition, "흐림")
        self.assertTrue(w.hourly_trend)
        store_weather(w)
        self.assertEqual(db_count(), 1)
        store_weather(w)  # 같은 관측 시각은 중복 적재 안 함
        self.assertEqual(db_count(), 1)

    # (b) HTTP 403 → 캐시 폴백 + 쿨다운
    def test_b_http_403(self):
        good = self._success()
        w, _ = self._fail(fail_403)
        self._assert_stale_from(w, good)
        self.assertTrue(any("HTTP 403" in e.message and "인증키 확인 필요" in e.message for e in weather.AGENT_LOGS))
        # 쿨다운 동안은 기상청을 다시 호출하지 않음
        w2, m = self._fail(fail_403)
        m.assert_not_called()
        self.assertTrue(w2.stale)
        self.assertTrue(any("쿨다운" in e.message for e in weather.AGENT_LOGS))

    # (c) XML 인증 오류 본문
    def test_c_xml_auth_error(self):
        good = self._success()
        w, _ = self._fail(fail_xml_auth)
        self._assert_stale_from(w, good)
        self.assertTrue(any("SERVICE_KEY_IS_NOT_REGISTERED_ERROR" in e.message for e in weather.AGENT_LOGS))
        self.assertGreater(weather._auth_block_until, 0)

    # (d) resultCode 오류
    def test_d_result_code(self):
        good = self._success()
        w, _ = self._fail(fail_result_code)
        self._assert_stale_from(w, good)
        self.assertTrue(any("resultCode 10" in e.message for e in weather.AGENT_LOGS))
        self.assertEqual(weather._auth_block_until, 0.0, "인증 오류가 아니면 쿨다운 없음")

    # (e) 타임아웃 / 연결 오류 (예외 문자열의 URL·인증키가 로그에 새지 않아야 함)
    def test_e_timeout_and_connection(self):
        good = self._success()
        w, _ = self._fail(fail_timeout)
        self._assert_stale_from(w, good)
        self.assertTrue(any("타임아웃" in e.message for e in weather.AGENT_LOGS))
        w, _ = self._fail(fail_connection)
        self._assert_stale_from(w, good)
        self.assertTrue(any("네트워크 오류" in e.message for e in weather.AGENT_LOGS))

    # (f) 파싱: RN1="강수없음"은 정상 처리, T1H 결측(-998.9)은 파싱 오류 → 캐시 폴백
    def test_f_parse(self):
        w = self._success(rn1="강수없음", reh="-998.9")
        self.assertEqual(w.precipitation, 0.0)
        self.assertIsNone(w.humidity)
        good = w
        w, _ = self._fail(make_success(t1h="-998.9"))
        self._assert_stale_from(w, good)
        self.assertTrue(any("파싱 오류" in e.message for e in weather.AGENT_LOGS))

    # 실패해도 마지막 정상 캐시가 데모 데이터로 덮어써지지 않음
    def test_g_last_good_not_overwritten(self):
        good = self._success()
        for fe in (fail_result_code, fail_timeout, fail_result_code):
            w, _ = self._fail(fe)
            self._assert_stale_from(w, good)
        self.assertEqual(weather._last_good[1].source, "kma")
        self.assertFalse(weather._last_good[1].stale)

    # 메모리·DB 모두 비었으면 최후 수단으로 데모 데이터 (적재 안 함)
    def test_h_empty_cache_falls_back_to_mock(self):
        w, _ = self._fail(fail_timeout)
        self.assertEqual(w.source, "mock")
        self.assertIsNone(store_weather(w))
        self.assertEqual(db_count(), 0)
        self.assertIsNone(weather._last_good, "데모 데이터가 last-good 캐시에 들어가면 안 됨")

    # 재시작 직후(메모리 비어 있음)에는 DB 최신 레코드로 복원
    def test_i_rebuild_from_db(self):
        good = self._success()
        store_weather(good)
        self.assertEqual(db_count(), 1)
        weather._last_good = None  # 프로세스 재시작 흉내
        weather._cache = None
        w, _ = self._fail(fail_403)
        self.assertEqual(w.source, "kma")
        self.assertTrue(w.stale)
        self.assertEqual(w.temperature, good.temperature)
        self.assertEqual(w.condition, good.condition)
        self.assertEqual(w.observed_at, good.observed_at)
        self.assertIsNone(store_weather(w))
        self.assertEqual(db_count(), 1, "DB 복원 폴백도 새 행을 만들면 안 됨")

    # 쿨다운이 끝난 뒤 성공하면 stale 해제
    def test_j_recovery_after_cooldown(self):
        self._success()
        self._fail(fail_403)
        weather._auth_block_until = 0.0  # 쿨다운 종료 흉내
        w = self._success(t1h="7.1")
        self.assertEqual(w.temperature, 7.1)
        self.assertIsNone(w.cached_at)


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    try:
        TEMP_DB.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(str(TEMP_DB) + suffix).unlink(missing_ok=True)
    except OSError:
        pass
    sys.exit(0 if result.wasSuccessful() else 1)
