# -*- coding: utf-8 -*-
"""LT07 红源 B · 签章问询合账读门（工程形态乙的只读 invariant）。

复现的缺陷（基线红灯）：
  加脂不及格的批次，即便烘干册里被“偷塞”了挂杆/烘干记录（预排挂杆位），
  签章问询屏仍把它误标为可放证绿，签章可排程集合混入不及格脂润引用。

钉死的读法：
  签章只读取“已及格脂润集合”；不及格结论是硬否决，任何下游影子/旁路
  记录都不能把问询条抬绿；不及格意图只在历史轨。
"""
from __future__ import annotations

import pytest


BATCH_BAD = "DRUM-LT07-B-BAD"
BATCH_OK = "DRUM-LT07-B-OK"
REASON_B = "脂润抽检不及格：油分迁移不均，档线判定不通过"


def _fail_fat(lt, drum_no: str = BATCH_BAD) -> None:
    dyes = lt.svc("dyes_svc")
    dyes.create_item({
        "dye_no": f"DYE-{drum_no}", "drum_no": drum_no,
        "fat_pct": 9.8, "status": "待染", "note": "染色加脂",
    }, "dispatcher")
    dyes.submit_inspection({
        "drum_no": drum_no, "score": 51, "tier": "不及格",
        "reason": REASON_B, "inspector": "质检-甲",
    }, "qc-jia")


def _pass_chain(lt, drum_no: str = BATCH_OK) -> None:
    dyes = lt.svc("dyes_svc")
    dries = lt.svc("dries_svc")
    dyes.create_item({
        "dye_no": f"DYE-{drum_no}", "drum_no": drum_no,
        "fat_pct": 15.2, "status": "待染",
    }, "dispatcher")
    dyes.submit_inspection({
        "drum_no": drum_no, "score": 84, "tier": "合格",
        "reason": "脂润饱满均匀", "inspector": "质检-乙",
    }, "qc-yi")
    dries.create_item({
        "dry_no": f"DRY-{drum_no}", "drum_no": drum_no,
        "moisture_pct": 13.1, "status": "未干", "zone": "C",
    }, "dispatcher")


def test_b01_问询条_不及格批次必须红灯不可放证(lt):
    certs = lt.svc("certs_svc")
    _fail_fat(lt)

    q = certs.inquiry(BATCH_BAD)
    assert q["drum_no"] == BATCH_BAD
    assert q["light"] == "red"
    assert q["certifiable"] is False
    assert q["can_schedule"] is False
    assert any("不及格" in x for x in q["reasons"]), q["reasons"]
    assert REASON_B in " ".join(q["reasons"]) or REASON_B in str(q.get("fat", {}).get("reason", ""))

    r = lt.call("GET", f"/api/certs/inquiry?drum_no={BATCH_BAD}", token=lt.login())
    assert r["status"] == 200, r
    bar = r["data"]
    assert bar["seat"] == "cert-inquiry-bar"
    assert bar["light"] == "red"
    assert bar["certifiable"] is False
    # 问询条文案必须明示“不及格锁/禁止放证”，不得出现可放行绿文案
    blob = str(bar)
    assert ("不及格" in blob and ("锁" in blob or "禁" in blob or "拒" in blob))


def test_b02_偷干燥夹具_旁路直塞烘干记录也不能抬绿(lt):
    """红灯三十一号夹具复现：绕过写口直接往 dry_set 偷塞一条“已排烘干”，
    模拟基线‘烘干工序却预排挂杆位’。签章问询必须仍读脂润结论判红。"""
    certs = lt.svc("certs_svc")
    _fail_fat(lt)
    # 偷干燥夹具：直接 SQL 造一条烘干主档 + 一条挂杆占用（绕过 dries 门闩）
    lt.sql(
        "INSERT INTO dry_set(dry_no, drum_no, moisture_pct, status, note, actor, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        ("DRY-STOLEN-31", BATCH_BAD, 12.0, "烘干中", "偷塞预排挂杆", "dryer-thief",
         "2026-12-07T08:00:00+08:00", "2026-12-07T08:00:00+08:00"),
    )
    try:
        lt.sql(
            "INSERT INTO dry_rod(rod_no, zone, dryer_no, drum_no, status, actor, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("ROD-STOLEN-31", "A", "DRYER-1", BATCH_BAD, "占用", "dryer-thief",
             "2026-12-07T08:00:00+08:00", "2026-12-07T08:00:00+08:00"),
        )
    except Exception:
        pass  # 若实现尚未提供 dry_rod 表，本夹具的主断言仍是问询判红

    q = certs.inquiry(BATCH_BAD)
    assert q["light"] == "red", q
    assert q["certifiable"] is False
    # 联读层必须同时看见被偷塞的烘干记录，但脂润硬否决优先
    assert q["drying"].get("has_dry_record") is True or q["drying"].get("count", 0) >= 1


def test_b03_可排程集合只读已及格脂润(lt):
    certs = lt.svc("certs_svc")
    _fail_fat(lt, BATCH_BAD)
    _pass_chain(lt, BATCH_OK)

    queue = certs.schedulable_batches()
    assert BATCH_OK in queue["drum_nos"]
    assert BATCH_BAD not in queue["drum_nos"]
    # 集合内每一批都必须有 PASS 脂润结论
    for item in queue["items"]:
        assert item["fat"]["verdict"] == "PASS"
        assert item["fat"]["locked"] is False

    r = lt.call("GET", "/api/certs/queue", token=lt.login())
    assert r["status"] == 200, r
    assert BATCH_OK in r["data"]["drum_nos"]
    assert BATCH_BAD not in r["data"]["drum_nos"]


def test_b04_不及格脂润禁止走签写引用(lt):
    certs = lt.svc("certs_svc")
    _fail_fat(lt)
    token = lt.login()

    # 服务层直接签写必须被合账门拒绝
    with pytest.raises(ValueError, match="不及格|齐套|签章"):
        certs.create_item({
            "cert_no": "CERT-BAD-1", "drum_no": BATCH_BAD,
            "grade": 96.0, "status": "已签发",
        }, "dispatcher")

    # HTTP 签写同样 400
    r = lt.call("POST", "/api/certs", {
        "cert_no": "CERT-BAD-2", "drum_no": BATCH_BAD,
        "grade": 96.0, "status": "已签发",
    }, token=token)
    assert r["status"] == 400, r
    assert "不及格" in r["data"]["error"] or "齐套" in r["data"]["error"]
    # 即便库内已有一张历史草稿签（绕过签写口预置），转“已签发”也要被拦
    lt.sql(
        "INSERT INTO tan_cert(cert_no, drum_no, grade, status, note, actor, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        ("CERT-BAD-DRAFT", BATCH_BAD, 70.0, "草稿", "历史草稿", "clerck",
         "2026-12-07T08:00:00+08:00", "2026-12-07T08:00:00+08:00"),
    )
    draft_id = lt.sql("SELECT id FROM tan_cert WHERE cert_no=?", ("CERT-BAD-DRAFT",))[0]["id"]
    with pytest.raises(ValueError):
        certs.update_status(draft_id, "已签发", "dispatcher")
    assert certs.get_item(draft_id)["status"] == "草稿"  # 抬不上去


def test_b05_及格链问询绿灯且可签发(lt):
    certs = lt.svc("certs_svc")
    _pass_chain(lt)
    q = certs.inquiry(BATCH_OK)
    assert q["light"] == "green"
    assert q["certifiable"] is True
    cert = certs.create_item({
        "cert_no": "CERT-OK-1", "drum_no": BATCH_OK,
        "grade": 88.5, "status": "已签发", "note": "合账齐套",
    }, "dispatcher")
    assert cert["status"] == "已签发"
    r = lt.call("GET", f"/api/certs/inquiry?drum_no={BATCH_OK}", token=lt.login())
    assert r["data"]["light"] == "green"
