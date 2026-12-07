# -*- coding: utf-8 -*-
"""LT07 红源 A · 加脂不及格墙 → 同事务封烘干写口（工程形态：甲）。

复现的缺陷（基线红灯）：
  加脂抽检已判不及格，干燥定型写口仍登记成功、挂杆位已增，
  评分卡/挂杆屏/总闸却可能亮假绿，不及格理由无处回查。

纪律：本文件先于实现运行并必须见红；实现后逐断言转绿，禁跳过。
"""
from __future__ import annotations

import pytest


BATCH = "DRUM-LT07-A"
FAIL_REASON = "加脂油分分布不均，吸收率仅 41%，低于 60 分档线"


def _make_fail_fat(lt, drum_no: str = BATCH, score: float = 42.0,
                   reason: str = FAIL_REASON) -> dict:
    """搭出“加脂抽检不及格”的批次：先有加脂记录，再出不及格评分卡。"""
    dyes = lt.svc("dyes_svc")
    dyes.create_item({
        "dye_no": f"DYE-{drum_no}",
        "drum_no": drum_no,
        "fat_pct": 13.5,
        "status": "待染",
        "note": "加脂工序录入",
    }, "dispatcher")
    card = dyes.submit_inspection({
        "drum_no": drum_no,
        "score": score,
        "tier": "不及格",
        "reason": reason,
        "inspector": "质检-甲",
    }, "qc-jia")
    return card


def test_a01_分档墙_低分判不及格且评分卡带锁与理由(lt):
    dyes = lt.svc("dyes_svc")
    # 档位函数本身钉死三档墙（半修档位数字不得改变持久结论）
    assert dyes.tier_for_score(42) in ("不及格", "不合格")
    assert dyes.tier_for_score(72) in ("合格", "及格")
    assert dyes.tier_for_score(91) in ("优", "优秀")

    card = _make_fail_fat(lt)
    assert card["verdict"] == "FAIL"
    assert card["locked"] is True
    assert "不及格" in str(card["tier"])
    assert FAIL_REASON in card["reason"]

    # 理由回加脂评分详情：score_card 与 HTTP 评分卡同源
    detail = dyes.score_card(drum_no=BATCH)
    assert detail["locked"] is True
    assert FAIL_REASON in detail["reason"]
    assert detail["light"] == "red"

    r = lt.call("GET", f"/api/dyes/scorecard?drum_no={BATCH}", token=lt.login())
    assert r["status"] == 200, r
    sc = r["data"]
    assert sc["locked"] is True and sc["light"] == "red"
    assert FAIL_REASON in sc["reason"]
    # 加脂行状态被钉到失败档（缺陷档不抬绿）
    rows = [d for d in dyes.list_items() if d["drum_no"] == BATCH]
    assert rows and rows[0]["status"] == "失败"


def test_a02_持久不及格结论不被高分或调档翻转(lt):
    """半修评分档位（把分数改成高分或改阈值）不得清锁：结论以持久判定为准。"""
    dyes = lt.svc("dyes_svc")
    card = dyes.submit_inspection({
        "drum_no": "DRUM-LT07-A2",
        "score": 95,
        "verdict": "FAIL",  # 抽检复核仍判不及格（样本污染等）
        "tier": "不及格",
        "reason": "抽检样本污染，整批判不及格",
    }, "qc-jia")
    assert card["locked"] is True
    assert card["score"] == 95.0  # 高分也不能抬绿
    assert dyes.score_card(drum_no="DRUM-LT07-A2")["light"] == "red"


def test_a03_不及格同事务拒烘干_挂杆位零增(lt):
    """核心红：甲形态——同一拒绝语义下烘干登记不落主档、不占挂杆位。"""
    dries = lt.svc("dries_svc")
    _make_fail_fat(lt)

    dry_before = len(dries.list_items())
    rod_before = dries.rod_count(BATCH)
    board_before = dries.rod_board(BATCH)

    payload = {
        "dry_no": "DRY-LT07-A1",
        "drum_no": BATCH,
        "moisture_pct": 11.2,
        "status": "未干",
        "rod_no": "ROD-A-01",
        "zone": "A",
        "note": "班长点烘干",
    }
    with pytest.raises(ValueError) as ei:
        dries.create_item(payload, "dispatcher")
    msg = str(ei.value)
    assert "不及格" in msg
    assert FAIL_REASON in msg or "加脂" in msg

    # 挂杆位不涨、烘干主档零增
    assert len(dries.list_items()) == dry_before
    assert dries.rod_count(BATCH) == rod_before == 0
    board_after = dries.rod_board(BATCH)
    assert board_after["occupied"] == board_before["occupied"]
    assert not [r for r in dries.list_items() if r["drum_no"] == BATCH]

    # 被拒心愿只进不可变历史轨（rejected），不产生 accepted 意图/影子主档
    hist = dries.intent_history(BATCH)
    rejected = [h for h in hist if h["decision"] == "rejected"]
    assert rejected, "不及格的烘干心愿必须留历史轨"
    assert rejected[-1]["fat_verdict"] == "FAIL"
    assert not [h for h in hist if h["decision"] == "accepted"]


def test_a04_HTTP点烘干被封_错误回条且三席同锁(lt):
    dries = lt.svc("dries_svc")
    gate = lt.svc("tan_gate")
    _make_fail_fat(lt)
    token = lt.login()

    r = lt.call("POST", "/api/dries", {
        "dry_no": "DRY-LT07-A2", "drum_no": BATCH,
        "moisture_pct": 10.8, "status": "未干",
    }, token=token)
    assert r["status"] in (400, 409), r
    assert "不及格" in r["data"]["error"]

    r2 = lt.call("POST", "/api/dries/start", {
        "dry_no": "DRY-LT07-A3", "drum_no": BATCH, "moisture_pct": 11.0, "zone": "A",
    }, token=token)
    assert r2["status"] in (400, 409), r2
    assert "不及格" in r2["data"]["error"]

    # 挂杆屏席位
    rb = lt.call("GET", f"/api/dries/rod-board?drum_no={BATCH}", token=token)
    assert rb["status"] == 200
    assert rb["data"]["rod_count"] == 0
    assert rb["data"]["seat"]["light"] == "red"

    # 鞣革总闸联读：三席（不及格墙/挂杆屏/问询条）必须同读一个锁
    snap = lt.call("GET", f"/api/gate/snapshot?ref={BATCH}", token=token)
    assert snap["status"] == 200
    seats = snap["data"]["chain"]["seats"]
    assert seats["fat"]["light"] == "red"
    assert seats["drying"]["light"] == "red"
    assert seats["cert"]["light"] == "red"
    # 联读 checks 里加脂墙不得 ok
    fat_checks = [c for c in snap["data"]["readiness"]["checks"]
                  if c.get("ref") == "fat" or "加脂" in str(c.get("title", ""))]
    assert fat_checks and fat_checks[0]["ok"] is False


def test_a05_复检及格后解锁_烘干可登记_失败意图留历史(lt):
    """加脂复检及格 → 改读已及格集合：新烘干放行；旧不及格意图只读历史。"""
    dyes = lt.svc("dyes_svc")
    dries = lt.svc("dries_svc")
    _make_fail_fat(lt, score=38)
    with pytest.raises(ValueError):
        dries.create_item({
            "dry_no": "DRY-LT07-A-OLD", "drum_no": BATCH,
            "moisture_pct": 12.0, "status": "未干",
        }, "dispatcher")

    # 复检合格（新的持久 PASS 结论覆盖当前态，历史评分仍可查）
    card = dyes.submit_inspection({
        "drum_no": BATCH, "score": 76, "tier": "合格",
        "reason": "重新加脂后油分均匀，复检合格", "inspector": "质检-乙",
    }, "qc-yi")
    assert card["verdict"] == "PASS" and card["locked"] is False
    assert dyes.score_card(drum_no=BATCH)["light"] in ("green", "ok")

    item = dries.create_item({
        "dry_no": "DRY-LT07-A-NEW", "drum_no": BATCH,
        "moisture_pct": 12.4, "status": "未干", "zone": "B",
    }, "dispatcher")
    assert item["drum_no"] == BATCH
    assert dries.rod_count(BATCH) == 1
    hist = dries.intent_history(BATCH)
    decisions = [h["decision"] for h in hist]
    assert decisions.count("rejected") == 1 and decisions.count("accepted") == 1
    # 旧失败意图仍在历史轨且不可被签章当可签引用
    old_fail = [h for h in hist if h["decision"] == "rejected"][0]
    assert old_fail["fat_verdict"] == "FAIL"

    certs = lt.svc("certs_svc")
    inquiry = certs.inquiry(BATCH)
    assert inquiry["light"] == "green"
    assert inquiry["certifiable"] is True
    queue = certs.schedulable_batches()
    assert BATCH in queue["drum_nos"]
