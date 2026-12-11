"""
myAISky SQLite 적재 허브

- backend/weather_logs.db 파일을 앱 시작 시 자동 생성 (없을 때만)
- 테이블: weather_logs(id, temperature, condition, timestamp)
- 모든 쿼리는 파라미터 바인딩(?)을 사용해 SQL 인젝션을 방지
- 요청마다 새 커넥션을 열고 닫아 FastAPI 워커 스레드 간 공유 문제를 피함
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from pydantic import BaseModel

DB_PATH = Path(os.getenv("MYAISKY_DB_PATH", Path(__file__).resolve().parent / "weather_logs.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS weather_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    temperature REAL    NOT NULL,
    condition   TEXT    NOT NULL,
    timestamp   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_weather_logs_timestamp ON weather_logs (timestamp);
"""


class WeatherLogRecord(BaseModel):
    id: int
    temperature: float
    condition: str
    timestamp: str  # ISO 8601 (KST)


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """커밋/롤백/종료를 보장하는 커넥션 컨텍스트."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """DB 파일과 테이블을 자동 생성 (이미 있으면 그대로 둠)."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_connection() as conn:
        conn.execute("PRAGMA journal_mode=WAL")  # 읽기/쓰기 동시성 개선
        conn.executescript(SCHEMA)


def insert_weather_log(temperature: float, condition: str, timestamp: str) -> WeatherLogRecord:
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO weather_logs (temperature, condition, timestamp) VALUES (?, ?, ?)",
            (float(temperature), str(condition), str(timestamp)),
        )
        new_id = cur.lastrowid
    return WeatherLogRecord(id=new_id, temperature=temperature, condition=condition, timestamp=timestamp)


def insert_weather_log_if_new(
    temperature: float, condition: str, timestamp: str
) -> tuple[WeatherLogRecord, bool]:
    """같은 관측 시각(timestamp) 데이터가 없을 때만 INSERT. (레코드, 새로 넣었는지) 반환.

    BEGIN IMMEDIATE 로 쓰기 잠금을 먼저 잡아, 백그라운드 수집과 API 요청이 동시에
    들어와도 같은 관측 시각이 두 번 적재되지 않게 한다.
    """
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs WHERE timestamp = ? LIMIT 1",
            (str(timestamp),),
        ).fetchone()
        if row:
            return WeatherLogRecord(**dict(row)), False
        cur = conn.execute(
            "INSERT INTO weather_logs (temperature, condition, timestamp) VALUES (?, ?, ?)",
            (float(temperature), str(condition), str(timestamp)),
        )
        new_id = cur.lastrowid
    return WeatherLogRecord(id=new_id, temperature=temperature, condition=condition, timestamp=timestamp), True


def list_weather_logs(limit: int = 50, offset: int = 0) -> list[WeatherLogRecord]:
    """최신순 조회."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return [WeatherLogRecord(**dict(r)) for r in rows]


def get_weather_log(log_id: int) -> WeatherLogRecord | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs WHERE id = ?", (log_id,)
        ).fetchone()
    return WeatherLogRecord(**dict(row)) if row else None


def count_weather_logs() -> int:
    with get_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM weather_logs").fetchone()[0]
