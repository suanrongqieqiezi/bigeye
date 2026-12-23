# -*- coding: utf-8 -*-
"""反思工单 —— 把每轮答卷里的话变成一条条能关掉的工单。

## 这模块解决什么

`recall_survey.py` 每轮会写一份答卷，里面有两段自由文本：
  - system_issue  系统哪里该改
  - my_error      我自己哪里想错了

这两段以前只躺在日志里，面板上瞄一眼就过去了。能看见 ≠ 会改。
做成工单的意思是：它有编号、有状态（待处理/已解决/不理它）、能被一条条關掉。

## 为什么状态不写进日志

日志是**事实来源**，只追加；状态是**人的处置**，会反复变。
混在一起的话，重放日志就会把处置记录冲掉；而且答卷是模型写的，
它不该有权限自己把工单标成已解决。所以分两个文件。

## 数据流

    data/memory_push_log.jsonl   type=="survey" 的行   →  提工单（只读）
    data/reflection_status.json  {工单id: {status, ts, note}}  →  合并成最终状态

日志里没有的东西造不出来，所以这里永远不会凭空多出工单。

用法（调试）：python memory/reflection_items.py
"""
import json
import os
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATUS_PATH = os.path.join(_ROOT, "data", "reflection_status.json")

# 工单状态。open=待处理，done=已解决，ignored=看过但不打算改（存在即合理，
# 没有这一档的话「不想改」会被迫标成 done，统计就假了）
STATUSES = ("open", "done", "ignored")

# 少于这个字数当成没写。模型偶尔会吐「无」「N/A」，当工单列出来是噪音。
MIN_CHARS = 8

_KIND_LABEL = {"system": "系统问题", "mine": "我的判断失误"}


def _load_status():
    """读处置记录。文件坏了就返回空 —— 宁可丢掉处置，不能让面板整个打不开。"""
    try:
        with open(STATUS_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        return {}


def _save_status(d):
    """原子写：先写 .tmp 再 replace。中途断电不会留下半截 JSON。"""
    os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
    tmp = STATUS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATUS_PATH)


def _item_id(epoch, kind):
    """工单 id：epoch 精确到毫秒 + 类型。

    不用自增序号：日志会回滚、会重放，自增号会串位；epoch 是那轮答卷的
    唯一指纹，重读多少次都指向同一条。
    """
    return "%.3f-%s" % (epoch, kind)


def collect(limit=300, include_closed=True):
    """把所有答卷里的两段话提成工单，合并处置状态，新→旧排序。

    返回 {"items":[...], "counts":{open,done,ignored,total}, "error":"" }

    排序规则：待处理的排前面（要干的事先看见），同组内按时间新→旧。
    """
    out = {"items": [], "counts": {"open": 0, "done": 0, "ignored": 0, "total": 0},
           "error": ""}
    try:
        from memory.recall_stats import load_recent_records
        recs, _size = load_recent_records(limit=4000)
    except Exception as e:
        out["error"] = "读日志失败: %s" % e
        return out

    status = _load_status()
    items = []
    for r in recs:
        if r.get("type") != "survey":
            continue
        try:
            epoch = float(r.get("epoch"))
        except (TypeError, ValueError):
            continue

        pushed = r.get("pushed") or []
        pushed_ids = []
        for p in pushed:
            if isinstance(p, dict) and p.get("id") is not None:
                pushed_ids.append(p.get("id"))
            elif isinstance(p, (int, float, str)):
                pushed_ids.append(p)

        for kind, field in (("system", "system_issue"), ("mine", "my_error")):
            text = (r.get(field) or "").strip()
            if len(text) < MIN_CHARS:
                continue
            iid = _item_id(epoch, kind)
            st = status.get(iid) or {}
            s = st.get("status")
            if s not in STATUSES:
                s = "open"
            items.append({
                "id": iid,
                "kind": kind,
                "kind_label": _KIND_LABEL[kind],
                "text": text,
                "ts": r.get("ts") or "",
                "epoch": epoch,
                "topic_id": r.get("topic_id") or "",
                "verdict": r.get("verdict") or "",
                "n_pushed": len(pushed_ids),
                "pushed": pushed_ids,
                "status": s,
                "status_ts": st.get("ts") or "",
                "note": st.get("note") or "",
            })

    # 去重：同一 id 只留一条（日志理论上不该重复，但回滚重放会）
    seen = {}
    for it in items:
        seen[it["id"]] = it
    items = list(seen.values())

    for it in items:
        out["counts"][it["status"]] += 1
    out["counts"]["total"] = len(items)

    if include_closed:
        keep = items
    else:
        keep = [it for it in items if it["status"] == "open"]

    # 待处理在前，再按时间新→旧
    keep.sort(key=lambda it: (it["status"] != "open", -it["epoch"]))
    out["items"] = keep[:limit]
    return out


def set_status(item_id, status, note=""):
    """改一条工单的状态。返回 (ok, msg)。

    只认 STATUSES 里的值。传别的一律拒绝 —— 免得前端笔误把一条工单
    塞进一个统计里不存在的类目，悄悄消失。
    """
    item_id = (item_id or "").strip()
    status = (status or "").strip()
    if not item_id:
        return False, "缺 id"
    if status not in STATUSES:
        return False, "status 只能是 %s" % "/".join(STATUSES)
    d = _load_status()
    d[item_id] = {"status": status, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                  "note": (note or "")[:500]}
    try:
        _save_status(d)
    except Exception as e:
        return False, "写状态失败: %s" % e
    return True, "已标为 %s" % status


if __name__ == "__main__":
    import sys
    import io
    # 直接 python memory/reflection_items.py 跑时 sys.path 里没有项目根，
    # import memory.* 会报 No module named 'memory'。补一下才能单独调试。
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    r = collect()
    print("counts:", r["counts"], "error:", r["error"] or "-")
    for it in r["items"]:
        print("-" * 66)
        print("[%s] %s  %s  (%s)" % (it["status"], it["ts"], it["kind_label"], it["id"]))
        print("  推了 %d 条 · 问卷结论 %s" % (it["n_pushed"], it["verdict"]))
        print("  " + it["text"][:200].replace("\n", " "))
