# -*- coding: utf-8 -*-
"""LT07 皮革鞣制台 · 三红源共享夹具。

任务纪律：先分别跑 test_lt07_fatfail_a / test_lt07_certask_b /
test_lt07_dryrush 三源见红灯，再改实现。本文件只提供测试基础设施，
不含任何业务门闩实现。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class LTClient:
    """走 http_core.handle 的进程内 HTTP 客户端 + 直连服务的夹具。"""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        self.tmp = Path(tmp_path)
        monkeypatch.setenv("LEATHERTAN_DATA", str(self.tmp))
        import db

        monkeypatch.setattr(db, "DATA", self.tmp)
        monkeypatch.setattr(db, "DB_PATH", self.tmp / "leathertan.sqlite3")
        db.ensure_db()
        import auth

        auth.ensure_users()
        auth._SESSIONS.clear()
        from http_core import handle

        self._handle = handle
        self.db = db
        self.auth = auth

    # ---- HTTP 面（与 main.py 同一 handle，覆盖路由/鉴权/序列化）----
    def call(self, method: str, path: str, body=None, token: str | None = None,
             cookies: dict | None = None, headers: dict | None = None) -> dict:
        h = dict(headers or {})
        if token:
            h["X-Leathertan-Token"] = token
        st, raw, _ct, _set_c, _del_c, redir = self._handle(
            method, path, body if body is not None else {}, cookies or {}, h
        )
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            data = raw
        return {"status": st, "data": data, "redirect": redir}

    def login(self, username: str = "dispatcher", password: str = "leathertan") -> str:
        r = self.call("POST", "/api/login", {"username": username, "password": password})
        assert r["status"] == 200, r
        return r["data"]["token"]

    def add_user(self, username: str, role: str = "dispatcher", password: str = "leathertan") -> None:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO users(username, password, role) VALUES (?, ?, ?)",
                (username, password, role),
            )
            conn.commit()

    # ---- 业务服务面（直连，便于断言台账/对账）----
    def svc(self, name: str):
        return __import__(f"services.{name}", fromlist=[name])

    def sql(self, sql: str, params: tuple = ()):
        with self.db.connect() as conn:
            cur = conn.execute(sql, params)
            conn.commit()
            return [dict(r) for r in cur.fetchall()]


@pytest.fixture()
def lt(tmp_path, monkeypatch) -> LTClient:
    return LTClient(tmp_path, monkeypatch)
