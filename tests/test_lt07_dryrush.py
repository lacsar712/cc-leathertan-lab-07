# -*- coding: utf-8 -*-
"""LT07 红源 C · 红灯三十一号「偷干燥夹具」：同批双会话并发抢开烘干。

复现的缺陷（基线红灯）：
  dries_svc.create_item 是“先查后插”的无锁通用写口，两个烘干员用各自
  会话并发对同一批次点烘干时，两笔都能落 dry_set / 挂杆位，造成同批
  重复开烘、挂杆被偷占、合账双写对不上。

钉死的争用 invariant：
  同批（drum_no）并发开烘至多一笔成功；败者干净拒绝（4xx，非 500），
  dry_set / dry_claim / dry_rod / accepted intent 四表对账各只有一笔；
  不同批次互不阻塞。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest


BATCH_RACE = "DRUM-LT07-RACE"
BATCH_RACE_2 = "DRUM-LT07-RACE2"


def _setup_pass_batch(lt, drum_no: str = BATCH_RACE) -> None:
    """干净的已及格脂润批次（争用门测的是开烘原子性，不是不及格墙）。"""
    dyes = lt.svc("dyes_svc")
    dyes.create_item({
        "dye_no": f"DYE-{drum_no}", "drum_no": drum_no,
        "fat_pct": 14.0, "status": "已完成", "note": "加脂合格",
    }, "dispatcher")
    dyes.submit_inspection({
        "drum_no": drum_no, "score": 88, "tier": "合格",
        "reason": "抽检合格", "inspector": "质检-乙",
    }, "qc-yi")


def _race_two_http_sessions(lt, drum_no: str, path: str = "/api/dries"):
    """两个烘干员账号、两个会话 token、Barrier 齐发，返回两个响应。"""
    lt.add_user("dryer_a", role="dispatcher")
    lt.add_user("dryer_b", role="dispatcher")
    ta = lt.login("dryer_a")
    tb = lt.login("dryer_b")
    barrier = threading.Barrier(2, timeout=15)
    results: list[dict] = []
    lock = threading.Lock()

    def fire(token: str, dry_no: str, actor_hint: str):
        barrier.wait()
        r = lt.call("POST", path, {
            "dry_no": dry_no, "drum_no": drum_no,
            "moisture_pct": 12.6, "status": "未干", "zone": "A",
            "note": actor_hint,
        }, token=token)
        with lock:
            results.append(r)

    t1 = threading.Thread(target=fire, args=(ta, f"DRY-{drum_no}-A", "烘干员甲"))
    t2 = threading.Thread(target=fire, args=(tb, f"DRY-{drum_no}-B", "烘干员乙"))
    t1.start(); t2.start(); t1.join(20); t2.join(20)
    assert not t1.is_alive() and not t2.is_alive(), "并发线程超时"
    assert len(results) == 2
    return results


def test_c01_red31_双会话同批抢开烘干_至多一笔(lt):
    dries = lt.svc("dries_svc")
    _setup_pass_batch(lt)

    results = _race_two_http_sessions(lt, BATCH_RACE)
    ok = [r for r in results if r["status"] == 200]
    bad = [r for r in results if r["status"] >= 400]
    assert len(ok) == 1, f"应恰好一笔成功，实际 {results}"
    assert len(bad) == 1, f"应恰好一笔被拒，实际 {results}"
    assert bad[0]["status"] in (400, 409)
    assert any(k in str(bad[0]["data"].get("error", ""))
               for k in ("争用", "已开", "重复", "抢", "占用", "该批")), bad[0]

    # 四表双写对账：主档 / 批 claim / 挂杆台账 / accepted 意图 各一笔
    dry_rows = [r for r in dries.list_items() if r["drum_no"] == BATCH_RACE]
    assert len(dry_rows) == 1, dry_rows
    claims = lt.sql("SELECT * FROM dry_claim WHERE drum_no=?", (BATCH_RACE,))
    assert len(claims) == 1, claims
    rods = lt.sql("SELECT * FROM dry_rod WHERE drum_no=? AND status='占用'", (BATCH_RACE,))
    assert len(rods) == 1, rods
    assert dries.rod_count(BATCH_RACE) == 1
    hist = dries.intent_history(BATCH_RACE)
    accepted = [h for h in hist if h["decision"] == "accepted"]
    rejected = [h for h in hist if h["decision"] == "rejected"]
    assert len(accepted) == 1 and len(rejected) == 1, hist
    # 成功响应里的 item 与唯一主档一致，且挂杆位确实挂上
    win_item = ok[0]["data"]["item"]
    assert win_item["id"] == dry_rows[0]["id"]
    assert win_item.get("rod_no") == rods[0]["rod_no"]
    assert claims[0]["dry_id"] == dry_rows[0]["id"]
    assert claims[0]["rod_no"] == rods[0]["rod_no"]


def test_c02_服务层四线程同批抢开_仅一笔落库(lt):
    dries = lt.svc("dries_svc")
    _setup_pass_batch(lt, "DRUM-LT07-C2")
    drum = "DRUM-LT07-C2"

    def one(i: int):
        try:
            item = dries.create_item({
                "dry_no": f"DRY-C2-{i}", "drum_no": drum,
                "moisture_pct": 12.0 + i * 0.1, "status": "未干", "zone": "A",
            }, f"dryer-{i}")
            return ("ok", item)
        except Exception as e:  # 争用败者必须是业务拒绝而非崩溃
            return ("reject", str(e))

    with ThreadPoolExecutor(max_workers=4) as pool:
        outs = list(pool.map(one, range(4)))
    oks = [o for o in outs if o[0] == "ok"]
    rejects = [o for o in outs if o[0] == "reject"]
    assert len(oks) == 1, outs
    assert len(rejects) == 3
    assert len([r for r in dries.list_items() if r["drum_no"] == drum]) == 1
    assert dries.rod_count(drum) == 1


def test_c03_异批并发互不阻塞(lt):
    dries = lt.svc("dries_svc")
    _setup_pass_batch(lt, BATCH_RACE)
    _setup_pass_batch(lt, BATCH_RACE_2)

    r1 = _race_two_http_sessions(lt, BATCH_RACE)
    r2 = _race_two_http_sessions(lt, BATCH_RACE_2)
    # 每批各自一对竞争会话里仍只有一笔；但两批的成功者都应存在
    assert sum(1 for r in r1 if r["status"] == 200) == 1
    assert sum(1 for r in r2 if r["status"] == 200) == 1
    assert dries.rod_count(BATCH_RACE) == 1
    assert dries.rod_count(BATCH_RACE_2) == 1


def test_c04_不及格批并发点烘干_两笔皆封且零挂杆(lt):
    """争用红与不及格墙叠加：失败档下无论多少会话齐发，都不得有任何烘干落库。"""
    dyes = lt.svc("dyes_svc")
    drum = "DRUM-LT07-C4-FAIL"
    dyes.create_item({
        "dye_no": f"DYE-{drum}", "drum_no": drum, "fat_pct": 8.0, "status": "待染",
    }, "dispatcher")
    dyes.submit_inspection({
        "drum_no": drum, "score": 30, "tier": "不及格",
        "reason": "争用叠加失败墙：脂润严重不及格",
    }, "qc-jia")

    results = _race_two_http_sessions(lt, drum)
    assert all(r["status"] in (400, 409) for r in results), results
    dries = lt.svc("dries_svc")
    assert not [r for r in dries.list_items() if r["drum_no"] == drum]
    assert dries.rod_count(drum) == 0
    assert lt.sql("SELECT COUNT(*) AS c FROM dry_claim WHERE drum_no=?", (drum,))[0]["c"] == 0
