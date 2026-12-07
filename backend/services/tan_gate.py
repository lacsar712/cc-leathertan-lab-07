# -*- coding: utf-8 -*-
"""联读门闩 · 皮革鞣制台。"""
from __future__ import annotations
from typing import Any
from db import connect
from services import chain_join


def _snapshot_baseline(ref: str = "") -> dict[str, Any]:
    with connect() as conn:
        packs = {
        "hides": conn.execute("SELECT * FROM raw_hide ORDER BY id DESC LIMIT 8").fetchall(),
        "limes": conn.execute("SELECT * FROM lime_unhair ORDER BY id DESC LIMIT 8").fetchall(),
        "pickles": conn.execute("SELECT * FROM pickle_bath ORDER BY id DESC LIMIT 8").fetchall(),
        "drums": conn.execute("SELECT * FROM tan_drum ORDER BY id DESC LIMIT 8").fetchall(),
        "neuts": conn.execute("SELECT * FROM neutral_retan ORDER BY id DESC LIMIT 8").fetchall(),
        "dyes": conn.execute("SELECT * FROM dye_fatliquor ORDER BY id DESC LIMIT 8").fetchall(),
        "dries": conn.execute("SELECT * FROM dry_set ORDER BY id DESC LIMIT 8").fetchall(),
        "certs": conn.execute("SELECT * FROM tan_cert ORDER BY id DESC LIMIT 8").fetchall(),
        }
    out = {k: [dict(r) for r in rows] for k, rows in packs.items()}
    checks = []
    for k, rows in out.items():
        ok = bool(rows)
        checks.append({
            "title": k,
            "ok": ok,
            "detail": ("已有记录" if ok else "尚无记录") + (f" · 引用={ref}" if ref else ""),
        })
    from services.rules import rules_bundle
    return {
        "ref": ref,
        "pages": out,
        "rules": rules_bundle(),
        "readiness": {
            "summary_zh": "联读齐套概览（基线占位，功能题再钉门闩）",
            "checks": checks,
        },
    }


def snapshot(ref: str = "") -> dict[str, Any]:
    """LT07 鞣革总闸：基线八表联读之上，叠加加脂墙/挂杆屏/问询条三席同锁快照。"""
    data = _snapshot_baseline(ref)
    chain = chain_join.chain_snapshot(ref or "")
    data["chain"] = chain
    checks = data.setdefault("readiness", {}).setdefault("checks", [])
    for key, title in (("fat", "加脂分档墙"), ("drying", "干燥挂杆屏"), ("cert", "签章问询条")):
        seat = (chain.get("seats") or {}).get(key)
        if seat:
            checks.append({
                "title": title,
                "ref": key,
                "ok": bool(seat.get("ok")),
                "tone": seat.get("light"),
                "detail": seat.get("detail", ""),
            })
    if chain.get("locked_batches"):
        data["locked_batches"] = chain["locked_batches"]
    data["readiness"]["summary_zh"] = (
        "联读齐套概览：加脂不及格锁 → 烘干写口同事务封 → 签章只读已及格集合（三席同读库表联查层）"
    )
    return data


def triage() -> dict[str, Any]:
    items = []
    snap = snapshot()
    for c in snap["readiness"]["checks"]:
        if not c["ok"]:
            items.append({"kind": "缺册", "ref": c["title"], "text": c["detail"]})
    from services.rules import all_rule_entries
    for e in all_rule_entries():
        if e.get("status") in {"草稿", "试硫", "试排", "试压", "试灰", "试酸", "失败"}:
            items.append({"kind": "规则提示", "ref": e["slug"], "text": e["hint"]})
    for lb in chain_join.locked_batches():
        items.append({
            "kind": "不及格锁",
            "ref": lb.get("drum_no", ""),
            "text": f"加脂{lb.get('tier') or '不及格'}：{lb.get('reason') or ''}；"
                    "烘干写口已封、挂杆位不增、签章不放证",
        })
    return {"count": len(items), "items": items}


def board() -> dict[str, Any]:
    t = triage()
    from services.rules import rules_bundle
    return {"title": '皮革鞣制台', "triage": t,
            "chain_board": chain_join.chain_snapshot(""),
            "locks": chain_join.locked_batches(),
            "chain": '生皮点收 → 浸灰脱毛 → 软化浸酸 → 鞣制转鼓 → 中和复鞣 → 染色加脂 → 干燥定型 → 出厂鞣制签',
            "rules": rules_bundle()}
