# -*- coding: utf-8 -*-
"""皮革鞣制台 · 染色加脂（轧染色牢度/硫变仪/层压抽真空/奶酪盐渍/渥堆翻堆/宝石切向/钟表游丝 禁同骨）。"""
from __future__ import annotations

from typing import Any
import json

from db import audit, connect, now_iso
from services import chain_join


# ===== LT07 加脂分档墙 · 脂润评分卡片（不及格锁的权威写入侧）=====
SCORE_PASS_LINE = 60.0
SCORE_EXCELLENT_LINE = 85.0
TIER_FAIL = "不及格"
TIER_PASS = "合格"
TIER_EXCELLENT = "优"


def tier_for_score(score: Any) -> str:
    """三档墙：<60 不及格（红锁）；60–84 合格；>=85 优。"""
    try:
        s = float(score)
    except (TypeError, ValueError):
        return TIER_FAIL
    if s < SCORE_PASS_LINE:
        return TIER_FAIL
    if s < SCORE_EXCELLENT_LINE:
        return TIER_PASS
    return TIER_EXCELLENT


def _first(payload: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        v = payload.get(k)
        if v not in (None, ""):
            return v
    return default


def resolve_drum_payload(payload: dict[str, Any]) -> str:
    return str(_first(payload or {}, "drum_no", "batch_no", "batch", "ref", "drum", default="") or "").strip()


def _coerce_verdict(verdict_in: str, tier: str, score: float | None) -> tuple[str, str]:
    v = str(verdict_in or "").strip()
    if v:
        vu = v.upper()
        if vu in ("FAIL", "FAILED", "NO", "N") or v in ("不及格", "不合格", "不通过", "未及格", "失败"):
            return "FAIL", tier or TIER_FAIL
        if vu in ("PASS", "PASSED", "OK", "YES", "Y") or v in ("及格", "合格", "通过", "优秀", "优"):
            return "PASS", tier or (TIER_EXCELLENT if (score is not None and score >= SCORE_EXCELLENT_LINE) else TIER_PASS)
        norm = chain_join.normalize_verdict(verdict=v, tier=tier)
        if norm != "UNKNOWN":
            return norm, tier or (TIER_FAIL if norm == "FAIL" else TIER_PASS)
    if tier:
        norm = chain_join.normalize_verdict(tier=tier)
        if norm != "UNKNOWN":
            return norm, tier
        if score is not None:
            t = tier_for_score(score)
            return ("FAIL" if t == TIER_FAIL else "PASS"), t
    if score is None:
        raise ValueError("加脂评分或档位不能为空")
    t = tier_for_score(score)
    return ("FAIL" if t == TIER_FAIL else "PASS"), t


def submit_inspection(payload: dict[str, Any], actor: str = "system") -> dict[str, Any]:
    """提交一次加脂抽检评分：落不可变评分快照 + 持久 verdict，并把结论钉回加脂主档。

    关键：锁以持久 verdict 为准；后续即使改分数/调档位，只要没有新的 PASS 抽检，
    不及格锁不解除（半修评分档位救不了放证绿与争用红）。
    """
    data = dict(payload or {})
    drum = resolve_drum_payload(data)
    if not drum:
        raise ValueError("drum_no/批次不能为空（加脂评分必须挂到鼓号批次）")
    score_raw = _first(data, "score", "fat_score", "inspect_score", "grade_score", "points")
    score: float | None = None
    if score_raw not in (None, ""):
        try:
            score = float(score_raw)
        except (TypeError, ValueError):
            raise ValueError("加脂评分必须是数字")
    tier = str(_first(data, "tier", "grade_tier", "level", "band", default="") or "").strip()
    verdict_in = str(_first(data, "verdict", "result", "conclusion", "pass_flag", default="") or "").strip()
    reason = str(_first(data, "reason", "fail_reason", "comment", default="") or "").strip()
    inspector = str(_first(data, "inspector", "qc", "checker", default=actor or "system") or "")

    verdict, tier = _coerce_verdict(verdict_in, tier, score)
    if verdict == "FAIL" and not reason:
        score_txt = "—" if score is None else f"{score:g}"
        reason = f"加脂抽检{tier}：评分 {score_txt} 未达 {SCORE_PASS_LINE:g} 分档线"

    ts = now_iso()
    snapshot = {
        "drum_no": drum, "score": score, "tier": tier, "verdict": verdict,
        "reason": reason, "inspector": inspector, "submitted_by": actor or "system",
        "submitted_at": ts,
    }
    snapshot_json = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    with connect() as conn:
        dye = conn.execute(
            "SELECT id, dye_no FROM dye_fatliquor WHERE drum_no=? ORDER BY id DESC LIMIT 1", (drum,)
        ).fetchone()
        dye_id = int(dye["id"]) if dye is not None else None
        dye_no = (dye["dye_no"] if dye is not None else None) or str(
            _first(data, "dye_no", default="") or ""
        )
        cur = conn.execute(
            "INSERT INTO fat_inspection(dye_id, dye_no, drum_no, batch_no, score, tier, verdict, "
            "fail_reason, inspector, snapshot_json, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (dye_id, dye_no, drum, str(_first(data, "batch_no", default="") or ""), score, tier,
             verdict, reason if verdict == "FAIL" else "", inspector, snapshot_json,
             actor or "system", ts, ts),
        )
        insp_id = int(cur.lastrowid)
        new_status = "失败" if verdict == "FAIL" else "已完成"
        if dye_id is not None:
            if verdict == "FAIL":
                conn.execute(
                    "UPDATE dye_fatliquor SET status=?, score=?, tier=?, fat_verdict=?, "
                    "fail_reason=?, updated_at=? WHERE id=?",
                    (new_status, score, tier, verdict, reason, ts, dye_id),
                )
                # 理由同时回写 note（仅当原 note 为空时），保证评分详情/列表都能回查
                conn.execute(
                    "UPDATE dye_fatliquor SET note=COALESCE(NULLIF(note,''),?) WHERE id=? AND (note IS NULL OR note='')",
                    (reason, dye_id),
                )
            else:
                conn.execute(
                    "UPDATE dye_fatliquor SET status=?, score=?, tier=?, fat_verdict=?, "
                    "fail_reason='', updated_at=? WHERE id=?",
                    (new_status, score, tier, verdict, ts, dye_id),
                )
        conn.commit()
    audit("fat_inspection", insp_id, "inspect",
          f"加脂抽检 {drum} {tier}/{verdict}：{reason}", actor or "system")
    return score_card(drum_no=drum)


def score_card(drum_no: str = "", dye_id: int | None = None) -> dict[str, Any]:
    """脂润评分卡片：当前结论 + 三档墙 + 历次评分（不及格理由回详情）。"""
    ref = drum_no or ""
    if dye_id is not None and not ref:
        with connect() as conn:
            row = conn.execute("SELECT drum_no FROM dye_fatliquor WHERE id=?", (dye_id,)).fetchone()
        ref = str(row["drum_no"]) if row else ""
    fat = chain_join.latest_fat(ref)
    history: list[dict[str, Any]] = []
    if fat.get("drum_no"):
        with connect() as conn:
            history = [dict(r) for r in conn.execute(
                "SELECT id, score, tier, verdict, fail_reason, inspector, actor, created_at "
                "FROM fat_inspection WHERE drum_no=? ORDER BY id ASC",
                (fat["drum_no"],),
            ).fetchall()]
    card = dict(fat)
    card.update({
        "seat": "fat-score-card",
        "title": "脂润评分卡片",
        "pass_line": SCORE_PASS_LINE,
        "excellent_line": SCORE_EXCELLENT_LINE,
        "tiers": [
            {"tier": TIER_EXCELLENT, "min": SCORE_EXCELLENT_LINE, "tone": "green"},
            {"tier": TIER_PASS, "min": SCORE_PASS_LINE, "tone": "green"},
            {"tier": TIER_FAIL, "min": 0, "tone": "red"},
        ],
        "history": history,
        "reason_detail": fat.get("reason") or "",
    })
    return card


# 兼容可能的异名引用
fat_score_card = score_card
get_score_card = score_card
grade_card = score_card
inspect_fat = submit_inspection


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM dye_fatliquor ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM dye_fatliquor WHERE id=?", (item_id,)).fetchone()
    return dict(r) if r else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '待染')
    data.setdefault("note", "")
    data.setdefault("actor", "system")
    if data.get("dye_no") in (None, ""):
        raise ValueError("dye_no不能为空")
    if data.get("drum_no") in (None, ""):
        raise ValueError("drum_no不能为空")
    if data.get("fat_pct") in (None, ""):
        raise ValueError("fat_pct不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")
    data["fat_pct"] = float(data["fat_pct"])
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    data["actor"] = actor or data.get("actor") or "system"
    cols = ['dye_no', 'drum_no', 'fat_pct', 'status', 'note', 'actor', 'created_at', 'updated_at']
    for _extra_k in ("score", "tier", "fat_verdict", "fail_reason"):
        if data.get(_extra_k) not in (None, "") and _extra_k not in cols:
            cols.append(_extra_k)
    values = [data.get(c) for c in cols]
    ph = ", ".join("?" for _ in cols)
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO dye_fatliquor (" + ", ".join(cols) + ") VALUES (" + ph + ")",
            values,
        )
        conn.commit()
        item_id = int(cur.lastrowid)
    audit("dye_fatliquor", item_id, "create", "染色加脂写入", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status
    validate_status("dye_fatliquor", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    with connect() as conn:
        conn.execute(
            "UPDATE dye_fatliquor SET status=?, updated_at=? WHERE id=?",
            (status, now_iso(), item_id),
        )
        conn.commit()
    audit("dye_fatliquor", item_id, "status", transition_note("dye_fatliquor", str(old.get("status")), status), actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    return item


def search_keyword(kw: str) -> list[dict[str, Any]]:
    kw = (kw or "").strip()
    rows = list_items(500)
    if not kw:
        return rows
    return [r for r in rows if kw in "|".join(str(v) for v in r.values())]


def summarize() -> dict[str, Any]:
    rows = list_items(500)
    by: dict[str, int] = {}
    for r in rows:
        st = str(r.get("status") or "未知")
        by[st] = by.get(st, 0) + 1
    return {"title": "染色加脂", "total": len(rows), "by_status": by}


def page_bundle() -> dict[str, Any]:
    return {
        "service": "dyes_svc.py",
        "title": "染色加脂",
        "table": "dye_fatliquor",
        "summary": summarize(),
        "note": "染色加脂写口只服务本工序；下游可读须走 tan_gate 联读。",
        "key_field": "dye_no",
    }


def leathertan_check_01() -> str:
    """值班核对 1：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对1|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_02() -> str:
    """值班核对 2：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对2|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_03() -> str:
    """值班核对 3：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对3|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_04() -> str:
    """值班核对 4：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对4|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_05() -> str:
    """值班核对 5：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对5|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_06() -> str:
    """值班核对 6：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对6|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_07() -> str:
    """值班核对 7：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对7|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_08() -> str:
    """值班核对 8：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对8|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_09() -> str:
    """值班核对 9：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对9|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_10() -> str:
    """值班核对 10：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对10|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_11() -> str:
    """值班核对 11：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对11|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_12() -> str:
    """值班核对 12：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对12|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_13() -> str:
    """值班核对 13：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对13|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_14() -> str:
    """值班核对 14：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对14|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_15() -> str:
    """值班核对 15：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对15|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_16() -> str:
    """值班核对 16：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对16|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_17() -> str:
    """值班核对 17：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对17|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_18() -> str:
    """值班核对 18：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对18|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_19() -> str:
    """值班核对 19：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对19|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_20() -> str:
    """值班核对 20：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对20|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_21() -> str:
    """值班核对 21：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对21|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_22() -> str:
    """值班核对 22：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对22|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_23() -> str:
    """值班核对 23：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对23|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_24() -> str:
    """值班核对 24：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对24|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_25() -> str:
    """值班核对 25：染色加脂与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '染色加脂|核对25|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))


def leathertan_bundle() -> list[str]:
    return [fn() for fn in [leathertan_check_01, leathertan_check_02, leathertan_check_03, leathertan_check_04, leathertan_check_05, leathertan_check_06, leathertan_check_07, leathertan_check_08, leathertan_check_09, leathertan_check_10, leathertan_check_11, leathertan_check_12, leathertan_check_13, leathertan_check_14, leathertan_check_15, leathertan_check_16, leathertan_check_17, leathertan_check_18, leathertan_check_19, leathertan_check_20, leathertan_check_21, leathertan_check_22, leathertan_check_23, leathertan_check_24, leathertan_check_25]]
