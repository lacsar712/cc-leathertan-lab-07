# -*- coding: utf-8 -*-
from __future__ import annotations
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DATA = Path(os.environ.get("LEATHERTAN_DATA") or "/data")
DB_PATH = DATA / "leathertan.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_hide(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  hide_lot TEXT NOT NULL,
  species TEXT NOT NULL,
  wet_kg REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS lime_unhair(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  lime_no TEXT NOT NULL,
  hide_lot TEXT NOT NULL,
  lime_pct REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS pickle_bath(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pickle_no TEXT NOT NULL,
  hide_lot TEXT NOT NULL,
  ph REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS tan_drum(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  drum_no TEXT NOT NULL,
  hide_lot TEXT NOT NULL,
  chrome_pct REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS neutral_retan(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  neut_no TEXT NOT NULL,
  drum_no TEXT NOT NULL,
  retan_pct REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS dye_fatliquor(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dye_no TEXT NOT NULL,
  drum_no TEXT NOT NULL,
  fat_pct REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT,
  score REAL,
  tier TEXT,
  fat_verdict TEXT,
  fail_reason TEXT
);
CREATE TABLE IF NOT EXISTS dry_set(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dry_no TEXT NOT NULL,
  drum_no TEXT NOT NULL,
  moisture_pct REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT,
  rod_no TEXT,
  zone TEXT,
  intent_id INTEGER
);
CREATE TABLE IF NOT EXISTS tan_cert(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cert_no TEXT NOT NULL,
  drum_no TEXT NOT NULL,
  grade REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
-- LT07 加脂抽检评分卡（分档墙的持久结论；不及格锁的唯一权威来源）
CREATE TABLE IF NOT EXISTS fat_inspection(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dye_id INTEGER,
  dye_no TEXT,
  drum_no TEXT NOT NULL,
  batch_no TEXT,
  score REAL,
  tier TEXT NOT NULL,
  verdict TEXT NOT NULL,
  fail_reason TEXT,
  inspector TEXT,
  snapshot_json TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
-- LT07 烘干心愿不可变历史轨（accepted/rejected 全留痕，失败意图只读）
CREATE TABLE IF NOT EXISTS dry_intent(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intent_no TEXT,
  drum_no TEXT NOT NULL,
  dry_no TEXT,
  zone TEXT,
  rod_no TEXT,
  moisture_pct REAL,
  wish_json TEXT,
  fat_verdict TEXT,
  decision TEXT NOT NULL,
  reason TEXT,
  actor TEXT,
  session_token TEXT,
  created_at TEXT
);
-- LT07 挂杆位台账（烘干机占用带/挂杆屏）
CREATE TABLE IF NOT EXISTS dry_rod(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rod_no TEXT NOT NULL UNIQUE,
  zone TEXT NOT NULL,
  dryer_no TEXT,
  drum_no TEXT,
  intent_id INTEGER,
  dry_id INTEGER,
  status TEXT NOT NULL,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
-- LT07 同批活跃开烘 claim：drum_no 主键是争用“至多一笔”的数据库级闸门
CREATE TABLE IF NOT EXISTS dry_claim(
  drum_no TEXT PRIMARY KEY,
  intent_id INTEGER,
  dry_id INTEGER,
  rod_no TEXT,
  zone TEXT,
  actor TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT, row_id INTEGER, action TEXT, detail TEXT, actor TEXT, created_at TEXT
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        cols = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return False
    return any(r["name"] == column for r in cols)


def ensure_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        # 旧库增量列迁移（CREATE TABLE IF NOT EXISTS 不会补列）
        migrations = [
            ("dye_fatliquor", "score", "REAL"),
            ("dye_fatliquor", "tier", "TEXT"),
            ("dye_fatliquor", "fat_verdict", "TEXT"),
            ("dye_fatliquor", "fail_reason", "TEXT"),
            ("dry_set", "rod_no", "TEXT"),
            ("dry_set", "zone", "TEXT"),
            ("dry_set", "intent_id", "INTEGER"),
        ]
        for table, column, decl in migrations:
            if not _column_exists(conn, table, column):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fat_inspection_drum ON fat_inspection(drum_no)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dry_intent_drum ON dry_intent(drum_no)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dry_rod_drum ON dry_rod(drum_no, status)")
        conn.commit()


def audit(table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (table, row_id, action, detail, actor, now_iso()),
        )
        conn.commit()
