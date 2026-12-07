# -*- coding: utf-8 -*-
"""LT07 库表联查层 · 加脂(评分卡) ↔ 干燥(挂杆/claim/意愿) ↔ 签章(问询) 跨表联读。

设计原则（对应任务选定的工程形态：甲为主写门，乙的只读 invariant 落到联读层）：
- 不及格结论以 fat_inspection 的持久 verdict 为准，dye_fatliquor.status='失败'
  为兜底信号；绝不按分数阈值当场重算，因此“半修评分档位/改分数”不能清锁。
- 干燥写口（dries_svc）在同一写事务内做失败墙判定 + 同批 claim + 挂杆台账双写。
- 签章问询/排程集合只读本层的 PASS 结论；FAIL 是硬否决，旁路偷塞的 dry 记录
  不能抬绿。失败烘干意愿只在 dry_intent 历史轨。
"""
from __future__ import annotations

from typing import Any

from db import connect

FAIL_TIERS = {"不及格", "不合格", "fail", "failed", "F"}
PASS_TIERS = {"优", "优秀", "良", "合格", "及格", "已及格", "pass", "passed", "P"}
FAIL_STATUSES = {"失败", "不及格", "不合格"}
PASS_STATUSES = {"已完成", "已封", "已签发", "合格", "及格", "已及格", "正式", "优秀"}
SIGN_STATUSES = {"已签发", "已完成", "正式", "已封"}

LIGHT_RED = "red"
LIGHT_GREEN = "green"
LIGHT_AMBER = "amber"
LIGHT_GRAY = "gray"


def _g(row, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    try:
        keys = row.keys()
    except Exception:
        return default
    if key in keys:
        return row[key]
    return default


def normalize_verdict(verdict: Any = None, tier: Any = None, status: Any = None) -> str:
    """把各类档位/状态/显式结论归一为 PASS / FAIL / UNKNOWN。"""
    v = str(verdict or "").strip().upper()
    t = str(tier or "").strip()
    s = str(status or "").strip()
    if v == "FAIL" or t in FAIL_TIERS or s in FAIL_STATUSES:
        return "FAIL"
    if v == "PASS" or t in PASS_TIERS or s in PASS_STATUSES:
        return "PASS"
    return "UNKNOWN"


def resolve_drum(ref: str) -> str:
    """把页面/接口传入的任意引用（鼓号/批号/染号/烘干号/签号/评分引用）归并到 drum_no。"""
    ref = str(ref or "").strip()
    if not ref:
        return ""
    with connect() as conn:
        for table, cols in (
            ("fat_inspection", ("drum_no", "dye_no", "batch_no")),
            ("dye_fatliquor", ("drum_no", "dye_no")),
            ("dry_set", ("drum_no", "dry_no")),
            ("dry_claim", ("drum_no",)),
            ("tan_cert", ("drum_no", "cert_no")),
        ):
            where = " OR ".join(f"{c}=?" for c in cols)
            row = conn.execute(
                f"SELECT drum_no FROM {table} WHERE {where} ORDER BY id DESC LIMIT 1",
                tuple(ref for _ in cols),
            ).fetchone()
            if row and _g(row, "drum_no"):
                return str(row["drum_no"])
    return ref


def latest_fat(ref: str) -> dict[str, Any]:
    """批次最新脂润结论（评分卡视角）。"""
    drum = resolve_drum(ref)
    if not drum:
        return {
            "drum_no": "", "verdict": "UNKNOWN", "locked": False,
            "light": LIGHT_GRAY, "tier": "", "score": None,
            "reason": "未指定批次", "source": "none",
        }
    with connect() as conn:
        insp = conn.execute(
            "SELECT * FROM fat_inspection WHERE drum_no=? ORDER BY id DESC LIMIT 1", (drum,)
        ).fetchone()
        dye = conn.execute(
            "SELECT * FROM dye_fatliquor WHERE drum_no=? ORDER BY id DESC LIMIT 1", (drum,)
        ).fetchone()

    if insp is not None:
        verdict = str(_g(insp, "verdict", "") or "").strip().upper()
        if verdict not in ("PASS", "FAIL"):
            verdict = normalize_verdict(tier=_g(insp, "tier"))
        tier = str(_g(insp, "tier", "") or "")
        reason = str(_g(insp, "fail_reason", "") or "")
        score = _g(insp, "score")
        source = "fat_inspection"
        inspection_id = _g(insp, "id")
    elif dye is not None:
        verdict = normalize_verdict(
            verdict=_g(dye, "fat_verdict"), tier=_g(dye, "tier"), status=_g(dye, "status")
        )
        tier = str(_g(dye, "tier", "") or ("不及格" if verdict == "FAIL" else ("合格" if verdict == "PASS" else "")))
        reason = str(_g(dye, "fail_reason", "") or _g(dye, "note", "") or "")
        score = _g(dye, "score")
        source = "dye_fatliquor"
        inspection_id = None
    else:
        verdict, tier, reason, score, source, inspection_id = "UNKNOWN", "", "", None, "none", None

    locked = verdict == "FAIL"
    if locked and not reason:
        reason = f"加脂抽检{tier or '不及格'}，不及格档封住烘干写口"
    light = LIGHT_RED if locked else (LIGHT_GREEN if verdict == "PASS" else LIGHT_GRAY)
    return {
        "drum_no": drum,
        "verdict": verdict,
        "locked": locked,
        "light": light,
        "tier": tier,
        "score": score,
        "reason": reason,
        "source": source,
        "inspection_id": inspection_id,
        "dye_id": _g(dye, "id") if dye is not None else None,
        "dye_no": (_g(dye, "dye_no") if dye is not None else None) or (_g(insp, "dye_no") if insp is not None else None),
        "status": _g(dye, "status") if dye is not None else None,
    }


def batch_drying(ref: str) -> dict[str, Any]:
    """批次干燥态：主档记录、挂杆台账、活跃 claim、意愿历史计数。"""
    drum = resolve_drum(ref)
    if not drum:
        return {"drum_no": "", "count": 0, "has_dry_record": False, "rod_count": 0,
                "occupied_rods": [], "claim": None, "accepted_intents": 0,
                "rejected_intents": 0, "latest": None}
    with connect() as conn:
        dry_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM dry_set WHERE drum_no=? ORDER BY id DESC", (drum,)).fetchall()]
        rod_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM dry_rod WHERE drum_no=? ORDER BY id ASC", (drum,)).fetchall()]
        claim = conn.execute("SELECT * FROM dry_claim WHERE drum_no=?", (drum,)).fetchone()
        intents = [dict(r) for r in conn.execute(
            "SELECT * FROM dry_intent WHERE drum_no=? ORDER BY id ASC", (drum,)).fetchall()]
    occupied = [r for r in rod_rows if str(r.get("status")) == "占用"]
    accepted = [h for h in intents if h.get("decision") == "accepted"]
    rejected = [h for h in intents if h.get("decision") == "rejected"]
    return {
        "drum_no": drum,
        "count": len(dry_rows),
        "has_dry_record": bool(dry_rows),
        "latest": dry_rows[0] if dry_rows else None,
        "dry_rows": dry_rows,
        "rods": rod_rows,
        "rod_count": len(occupied),
        "occupied_rods": occupied,
        "claim": dict(claim) if claim is not None else None,
        "intents": intents,
        "accepted_intents": len(accepted),
        "rejected_intents": len(rejected),
    }


def cert_eligibility(ref: str) -> dict[str, Any]:
    """签章合账门：返回问询条灯色与可排程/可签结论（三席共用）。"""
    drum = resolve_drum(ref)
    fat = latest_fat(drum)
    dry = batch_drying(drum)
    reasons: list[str] = []
    if fat["locked"]:
        light = LIGHT_RED
        certifiable = False
        can_schedule = False
        tier_txt = fat["tier"] or "不及格"
        reasons.append(
            f"加脂抽检{tier_txt}：{fat['reason'] or '判定不通过'}；"
            "不及格锁未解除，禁止烘干开杆与签章放证"
        )
    elif fat["verdict"] == "PASS":
        if dry["has_dry_record"]:
            light = LIGHT_GREEN
            certifiable = True
            can_schedule = True
            reasons.append("脂润已及格且干燥挂杆已登记，跨表合账齐套，可排程签章")
        else:
            light = LIGHT_AMBER
            certifiable = False
            can_schedule = False
            reasons.append("加脂已及格，但干燥定型尚无挂杆登记，合账未齐套")
    else:
        light = LIGHT_GRAY
        certifiable = False
        can_schedule = False
        reasons.append("尚无加脂抽检及格结论，该批次不在可签读集合")
    return {
        "drum_no": drum,
        "light": light,
        "tone": light,
        "certifiable": certifiable,
        "can_schedule": can_schedule,
        "reasons": reasons,
        "fat": fat,
        "drying": {k: v for k, v in dry.items() if k not in ("dry_rows", "rods", "intents")},
    }


def schedulable_batches() -> dict[str, Any]:
    """签章可排程集合：只含最新脂润 PASS 且干燥已登记的批次；FAIL/UNKNOWN 一律不入集。"""
    drums: list[str] = []
    with connect() as conn:
        for r in conn.execute("SELECT DISTINCT drum_no FROM fat_inspection WHERE drum_no IS NOT NULL AND drum_no<>''"):
            drums.append(r["drum_no"])
        for r in conn.execute("SELECT DISTINCT drum_no FROM dye_fatliquor WHERE drum_no IS NOT NULL AND drum_no<>''"):
            if r["drum_no"] not in drums:
                drums.append(r["drum_no"])
    items: list[dict[str, Any]] = []
    for drum in drums:
        elig = cert_eligibility(drum)
        if elig["certifiable"] and elig["fat"]["verdict"] == "PASS":
            items.append({
                "drum_no": drum,
                "fat": {k: elig["fat"][k] for k in ("verdict", "tier", "score", "light", "reason", "locked")},
                "drying": {k: elig["drying"][k] for k in ("count", "rod_count", "has_dry_record")},
                "light": "green",
            })
    items.sort(key=lambda x: x["drum_no"])
    return {"count": len(items), "drum_nos": [i["drum_no"] for i in items], "items": items}


def locked_batches() -> list[dict[str, Any]]:
    """当前处于加脂不及格锁的批次清单（总闸看板/阻断队列用）。"""
    drums: list[str] = []
    with connect() as conn:
        for r in conn.execute("SELECT DISTINCT drum_no FROM fat_inspection WHERE drum_no IS NOT NULL AND drum_no<>''"):
            drums.append(r["drum_no"])
        for r in conn.execute("SELECT DISTINCT drum_no FROM dye_fatliquor WHERE drum_no IS NOT NULL AND drum_no<>''"):
            if r["drum_no"] not in drums:
                drums.append(r["drum_no"])
    out = []
    for drum in drums:
        fat = latest_fat(drum)
        if fat["locked"]:
            out.append({"drum_no": drum, "tier": fat["tier"], "score": fat["score"], "reason": fat["reason"]})
    out.sort(key=lambda x: x["drum_no"])
    return out


def drying_seat(ref: str) -> dict[str, Any]:
    """挂杆屏/占用带席位灯色：脂润失败即红（即使有旁路偷塞记录也不绿）。"""
    fat = latest_fat(ref)
    dry = batch_drying(ref)
    if fat["locked"]:
        light = LIGHT_RED
        detail = f"加脂不及格锁：{fat['reason']}"
    elif fat["verdict"] == "PASS" and dry["has_dry_record"]:
        light = LIGHT_GREEN
        detail = f"已挂杆 {dry['rod_count']} 位，烘干主档 {dry['count']} 笔"
    elif fat["verdict"] == "PASS":
        light = LIGHT_AMBER
        detail = "脂润已及格，等待开烘干挂杆"
    else:
        light = LIGHT_GRAY
        detail = "无加脂评分结论"
    return {
        "key": "drying", "title": "干燥挂杆屏 · 烘干机占用带",
        "light": light, "tone": light, "ok": light == LIGHT_GREEN,
        "locked": fat["locked"], "detail": detail,
        "rod_count": dry["rod_count"], "dry_count": dry["count"],
        "active_claim": bool(dry["claim"]),
    }


def fat_seat(ref: str) -> dict[str, Any]:
    fat = latest_fat(ref)
    return {
        "key": "fat", "title": "加脂分档墙 · 脂润评分卡片",
        "light": fat["light"], "tone": fat["light"], "ok": fat["verdict"] == "PASS",
        "locked": fat["locked"], "detail": f"{fat['tier'] or '未评'} · {fat['reason'] or '暂无评分'}",
        "tier": fat["tier"], "score": fat["score"], "reason": fat["reason"],
    }


def cert_seat(ref: str) -> dict[str, Any]:
    elig = cert_eligibility(ref)
    return {
        "key": "cert", "title": "出厂鞣制签 · 签章问询条",
        "light": elig["light"], "tone": elig["light"], "ok": elig["certifiable"],
        "locked": elig["fat"]["locked"], "detail": "；".join(elig["reasons"]),
        "certifiable": elig["certifiable"], "can_schedule": elig["can_schedule"],
    }


def chain_snapshot(ref: str = "") -> dict[str, Any]:
    """鞣革总闸联读用的三席快照 + 跨表对账。"""
    drum = resolve_drum(ref) if str(ref or "").strip() else ""
    if drum:
        seats = {"fat": fat_seat(drum), "drying": drying_seat(drum), "cert": cert_seat(drum)}
        dry = batch_drying(drum)
        reconcile = {
            "drum_no": drum,
            "dry_set_rows": dry["count"],
            "rod_rows_occupied": dry["rod_count"],
            "active_claim": bool(dry["claim"]),
            "accepted_intents": dry["accepted_intents"],
            "rejected_intents": dry["rejected_intents"],
            "consistent": (
                dry["count"] == dry["accepted_intents"]
                and dry["rod_count"] == dry["accepted_intents"]
                and (dry["accepted_intents"] == 0 or bool(dry["claim"]))
            ),
        }
    else:
        seats = {}
        reconcile = None
    return {
        "ref": ref or "",
        "drum_no": drum,
        "seats": seats,
        "locked_batches": locked_batches(),
        "schedulable": schedulable_batches(),
        "reconcile": reconcile,
    }
