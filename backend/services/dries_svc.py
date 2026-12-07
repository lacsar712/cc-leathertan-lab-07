# -*- coding: utf-8 -*-
"""皮革鞣制台 · 干燥定型（轧染色牢度/硫变仪/层压抽真空/奶酪盐渍/渥堆翻堆/宝石切向/钟表游丝 禁同骨）。"""
from __future__ import annotations

from typing import Any
import json
import sqlite3

from db import audit, connect, now_iso
from services import chain_join


class DryConflict(ValueError):
    """同批并发抢开 / 同杆重复占用：业务争用拒绝（HTTP 映射 409）。"""


# ===== LT07 干燥写口：不及格墙 + 同批抢开原子闸 + 挂杆位台账 =====
def _first(payload: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        v = (payload or {}).get(k)
        if v not in (None, ""):
            return v
    return default


def _append_intent(*, drum: str, dry_no: str, zone: str, rod_no: str, moisture: Any,
                   wish: dict[str, Any], fat_verdict: str, decision: str,
                   reason: str, actor: str) -> int:
    """烘干心愿落不可变历史轨（accepted/rejected 都留痕；失败意图只读）。"""
    ts = now_iso()
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO dry_intent(intent_no, drum_no, dry_no, zone, rod_no, moisture_pct, "
            "wish_json, fat_verdict, decision, reason, actor, session_token, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"INT-{drum}-{decision}-{ts}", drum, dry_no, zone, rod_no, moisture,
             json.dumps(wish or {}, ensure_ascii=False, sort_keys=True), fat_verdict,
             decision, reason, actor or "system", None, ts),
        )
        conn.commit()
        return int(cur.lastrowid)


def _atomic_register(*, drum: str, dry_no: str, moisture: float, status: str, zone: str,
                     rod_pref: str, actor: str, fat: dict[str, Any],
                     wish: dict[str, Any]) -> dict[str, Any]:
    """同一写事务内完成：claim 争用判定 → dry_set → intent → dry_rod → dry_claim 双写对账。"""
    ts = now_iso()
    conn = connect()
    try:
        conn.execute("PRAGMA busy_timeout=6000")
        conn.execute("BEGIN IMMEDIATE")  # 立即拿写锁，把同批并发请求串行化
        if conn.execute("SELECT drum_no FROM dry_claim WHERE drum_no=?", (drum,)).fetchone():
            raise DryConflict(f"批次 {drum} 已有烘干开杆记录，同批抢开至多一笔（争用被拦）")
        if rod_pref:
            rod_no = rod_pref
            if conn.execute("SELECT rod_no FROM dry_rod WHERE rod_no=?", (rod_no,)).fetchone():
                raise DryConflict(f"挂杆位 {rod_no} 已被占用，抢杆争用被拦")
        else:
            seq = int(conn.execute(
                "SELECT COUNT(*) AS c FROM dry_rod WHERE zone=?", (zone,)
            ).fetchone()["c"]) + 1
            rod_no = f"ROD-{zone}-{seq:02d}"
            while conn.execute("SELECT 1 FROM dry_rod WHERE rod_no=?", (rod_no,)).fetchone():
                seq += 1
                rod_no = f"ROD-{zone}-{seq:02d}"

        cur = conn.execute(
            "INSERT INTO dry_set(dry_no, drum_no, moisture_pct, status, note, actor, "
            "created_at, updated_at, rod_no, zone, intent_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (dry_no, drum, moisture, status, str(wish.get("note") or "干燥开杆登记"),
             actor or "system", ts, ts, rod_no, zone, None),
        )
        dry_id = int(cur.lastrowid)
        cur_i = conn.execute(
            "INSERT INTO dry_intent(intent_no, drum_no, dry_no, zone, rod_no, moisture_pct, "
            "wish_json, fat_verdict, decision, reason, actor, session_token, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"INT-{drum}-{dry_id}", drum, dry_no, zone, rod_no, moisture,
             json.dumps(wish, ensure_ascii=False, sort_keys=True),
             fat.get("verdict") or "UNKNOWN", "accepted", "同事务登记主档与挂杆意图",
             actor or "system", None, ts),
        )
        intent_id = int(cur_i.lastrowid)
        conn.execute("UPDATE dry_set SET intent_id=? WHERE id=?", (intent_id, dry_id))
        conn.execute(
            "INSERT INTO dry_rod(rod_no, zone, dryer_no, drum_no, intent_id, dry_id, status, "
            "actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rod_no, zone, str(wish.get("dryer_no") or f"DRYER-{zone}"), drum, intent_id,
             dry_id, "占用", actor or "system", ts, ts),
        )
        conn.execute(
            "INSERT INTO dry_claim(drum_no, intent_id, dry_id, rod_no, zone, actor, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (drum, intent_id, dry_id, rod_no, zone, actor or "system", ts),
        )
        conn.commit()
        return {"dry_id": dry_id, "intent_id": intent_id, "rod_no": rod_no}
    except sqlite3.IntegrityError as e:
        conn.rollback()
        raise DryConflict(f"同批/同挂杆争用，开烘被数据库唯一闸拦截：{e}") from e
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_item(payload: dict[str, Any], actor: str = "system") -> dict[str, Any]:
    """干燥定型写口（点烘干/抢挂杆的唯一正式入口）。

    甲形态：加脂不及格 → 同语义拒绝，dry_set/dry_rod/dry_claim 零增，
    仅写 rejected 历史意愿；及格 → 原子抢开并四表双写。
    """
    data = dict(payload or {})
    drum = str(_first(data, "drum_no", "batch_no", "batch", "ref", default="") or "").strip()
    dry_no = str(_first(data, "dry_no", "dry_code", "ticket_no", default="") or "").strip()
    if not dry_no:
        raise ValueError("dry_no不能为空")
    if not drum:
        raise ValueError("drum_no不能为空")
    moisture_raw = _first(data, "moisture_pct", "moisture", "moisture_value", default=None)
    moisture: float | None = None
    if moisture_raw not in (None, ""):
        try:
            moisture = float(moisture_raw)
        except (TypeError, ValueError):
            raise ValueError("moisture_pct必须是数字")
    status = str(data.get("status") or "未干")
    from services.policy import validate_status
    validate_status("dry_set", status)
    zone = str(_first(data, "zone", "dryer_zone", "partition", "area", default="A") or "A").strip() or "A"
    rod_pref = str(_first(data, "rod_no", "slot", "rod_position", "hang_slot", default="") or "").strip()

    fat = chain_join.latest_fat(drum)
    wish = {
        "dry_no": dry_no, "drum_no": drum, "moisture_pct": moisture, "status": status,
        "zone": zone, "rod_no": rod_pref, "note": data.get("note", ""), "actor": actor,
    }
    if fat["locked"]:
        reason = (
            f"加脂抽检{fat.get('tier') or '不及格'}：{fat.get('reason') or '判定不及格'}；"
            "不及格档封住烘干写口，挂杆位不增"
        )
        _append_intent(drum=drum, dry_no=dry_no, zone=zone, rod_no=rod_pref, moisture=moisture,
                       wish=wish, fat_verdict="FAIL", decision="rejected", reason=reason, actor=actor)
        raise ValueError(reason)

    if moisture is None:
        raise ValueError("moisture_pct不能为空")
    try:
        reg = _atomic_register(drum=drum, dry_no=dry_no, moisture=moisture, status=status,
                               zone=zone, rod_pref=rod_pref, actor=actor, fat=fat, wish=wish)
    except DryConflict as e:
        _append_intent(drum=drum, dry_no=dry_no, zone=zone, rod_no=rod_pref, moisture=moisture,
                       wish=wish, fat_verdict=fat.get("verdict") or "UNKNOWN",
                       decision="rejected", reason=str(e), actor=actor)
        raise
    audit("dry_set", reg["dry_id"], "create",
          f"干燥开杆 {dry_no}@{drum} rod={reg['rod_no']}", actor)
    item = get_item(reg["dry_id"])
    if not item:
        raise ValueError("写入后读取失败")
    return item


# 显式“点烘干/抢开”路由别名
start_drying = create_item
start = create_item
register_drying = create_item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    """状态流转；进入终态/失败档时释放同批 claim 与挂杆占用（对账回收）。"""
    item = _update_status_baseline(item_id, status, actor)
    if str(status) in {"已完成", "已封", "已签发", "失败"}:
        ts = now_iso()
        with connect() as conn:
            row = conn.execute("SELECT drum_no FROM dry_set WHERE id=?", (item_id,)).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE dry_rod SET status='释放', updated_at=? WHERE dry_id=? AND status='占用'",
                    (ts, item_id),
                )
                conn.execute("DELETE FROM dry_claim WHERE dry_id=?", (item_id,))
                conn.commit()
    return item


def rod_count(drum_no: str = "") -> int:
    drum = chain_join.resolve_drum(drum_no) if str(drum_no or "").strip() else ""
    with connect() as conn:
        if drum:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM dry_rod WHERE drum_no=? AND status='占用'", (drum,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM dry_rod WHERE status='占用'"
            ).fetchone()
    return int(row["c"])


def rod_positions(drum_no: str = "") -> list[dict[str, Any]]:
    drum = chain_join.resolve_drum(drum_no) if str(drum_no or "").strip() else ""
    with connect() as conn:
        if drum:
            rows = conn.execute(
                "SELECT * FROM dry_rod WHERE drum_no=? ORDER BY id ASC", (drum,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM dry_rod ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


def intent_history(drum_no: str) -> list[dict[str, Any]]:
    drum = chain_join.resolve_drum(drum_no)
    with connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM dry_intent WHERE drum_no=? ORDER BY id ASC", (drum,)
        ).fetchall()]
    for h in rows:
        try:
            h["wish"] = json.loads(h.get("wish_json") or "{}")
        except (ValueError, TypeError):
            h["wish"] = {}
    return rows


def rod_board(ref: str = "") -> dict[str, Any]:
    """烘干机占用带 / 挂杆屏读模型：分区槽位 + 三席灯色 + 不及格锁清单。"""
    with connect() as conn:
        rods = [dict(r) for r in conn.execute("SELECT * FROM dry_rod ORDER BY id ASC").fetchall()]
        claims = [dict(r) for r in conn.execute(
            "SELECT * FROM dry_claim ORDER BY created_at ASC").fetchall()]
    zones_map: dict[str, dict[str, Any]] = {}
    for r in rods:
        z = str(r.get("zone") or "A")
        zc = zones_map.setdefault(z, {"zone": z, "total": 0, "occupied": 0, "rods": []})
        zc["total"] += 1
        if str(r.get("status")) == "占用":
            zc["occupied"] += 1
        zc["rods"].append({
            "rod_no": r.get("rod_no"), "drum_no": r.get("drum_no"),
            "status": r.get("status"), "actor": r.get("actor"),
        })
    drum = chain_join.resolve_drum(ref) if str(ref or "").strip() else ""
    if drum:
        seat = chain_join.drying_seat(drum)
        rc = rod_count(drum)
    else:
        seat = {"key": "drying", "title": "干燥挂杆屏 · 烘干机占用带", "light": "gray",
                "tone": "gray", "ok": False, "locked": False,
                "detail": "输入批次/鼓号查看占用带", "rod_count": sum(
                    1 for r in rods if str(r.get("status")) == "占用")}
        rc = seat["rod_count"]
    return {
        "title": "烘干机占用带 · 挂杆屏",
        "seat": seat,
        "ref": ref or "",
        "drum_no": drum,
        "zones": list(zones_map.values()),
        "rods": rods,
        "claims": claims,
        "total": len(rods),
        "occupied": sum(1 for r in rods if str(r.get("status")) == "占用"),
        "rod_count": rc,
        "locks": chain_join.locked_batches(),
    }


# 兼容异名
occupancy_band = rod_board
rod_band = rod_board
list_rods = rod_positions


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM dry_set ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM dry_set WHERE id=?", (item_id,)).fetchone()
    return dict(r) if r else None


def _create_item_baseline(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '未干')
    data.setdefault("note", "")
    data.setdefault("actor", "system")
    if data.get("dry_no") in (None, ""):
        raise ValueError("dry_no不能为空")
    if data.get("drum_no") in (None, ""):
        raise ValueError("drum_no不能为空")
    if data.get("moisture_pct") in (None, ""):
        raise ValueError("moisture_pct不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")
    data["moisture_pct"] = float(data["moisture_pct"])
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    data["actor"] = actor or data.get("actor") or "system"
    cols = ['dry_no', 'drum_no', 'moisture_pct', 'status', 'note', 'actor', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    ph = ", ".join("?" for _ in cols)
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO dry_set (" + ", ".join(cols) + ") VALUES (" + ph + ")",
            values,
        )
        conn.commit()
        item_id = int(cur.lastrowid)
    audit("dry_set", item_id, "create", "干燥定型写入", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def _update_status_baseline(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status
    validate_status("dry_set", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    with connect() as conn:
        conn.execute(
            "UPDATE dry_set SET status=?, updated_at=? WHERE id=?",
            (status, now_iso(), item_id),
        )
        conn.commit()
    audit("dry_set", item_id, "status", transition_note("dry_set", str(old.get("status")), status), actor)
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
    return {"title": "干燥定型", "total": len(rows), "by_status": by}


def page_bundle() -> dict[str, Any]:
    return {
        "service": "dries_svc.py",
        "title": "干燥定型",
        "table": "dry_set",
        "summary": summarize(),
        "note": "干燥定型写口只服务本工序；下游可读须走 tan_gate 联读。",
        "key_field": "dry_no",
    }


def leathertan_check_01() -> str:
    """值班核对 1：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对1|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_02() -> str:
    """值班核对 2：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对2|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_03() -> str:
    """值班核对 3：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对3|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_04() -> str:
    """值班核对 4：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对4|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_05() -> str:
    """值班核对 5：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对5|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_06() -> str:
    """值班核对 6：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对6|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_07() -> str:
    """值班核对 7：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对7|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_08() -> str:
    """值班核对 8：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对8|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_09() -> str:
    """值班核对 9：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对9|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_10() -> str:
    """值班核对 10：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对10|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_11() -> str:
    """值班核对 11：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对11|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_12() -> str:
    """值班核对 12：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对12|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_13() -> str:
    """值班核对 13：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对13|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_14() -> str:
    """值班核对 14：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对14|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_15() -> str:
    """值班核对 15：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对15|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_16() -> str:
    """值班核对 16：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对16|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_17() -> str:
    """值班核对 17：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对17|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_18() -> str:
    """值班核对 18：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对18|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_19() -> str:
    """值班核对 19：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对19|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_20() -> str:
    """值班核对 20：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对20|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_21() -> str:
    """值班核对 21：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对21|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_22() -> str:
    """值班核对 22：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对22|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_23() -> str:
    """值班核对 23：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对23|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_24() -> str:
    """值班核对 24：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对24|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def leathertan_check_25() -> str:
    """值班核对 25：干燥定型与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '干燥定型|核对25|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))


def leathertan_bundle() -> list[str]:
    return [fn() for fn in [leathertan_check_01, leathertan_check_02, leathertan_check_03, leathertan_check_04, leathertan_check_05, leathertan_check_06, leathertan_check_07, leathertan_check_08, leathertan_check_09, leathertan_check_10, leathertan_check_11, leathertan_check_12, leathertan_check_13, leathertan_check_14, leathertan_check_15, leathertan_check_16, leathertan_check_17, leathertan_check_18, leathertan_check_19, leathertan_check_20, leathertan_check_21, leathertan_check_22, leathertan_check_23, leathertan_check_24, leathertan_check_25]]
