# -*- coding: utf-8 -*-
"""召回日志统计模块。

读 data/memory_push_log.jsonl，聚合出可直接显示的统计。

日志里有两种行：
    push  行：{"ts","epoch","topic_id","query","selected":[...],"candidates":[...]}
    judge 行：{"type":"judge","epoch":<对应 push 的 epoch>,"status":"ok|no_reply|stale",
              "items":[{"id","used","ratio","hit"}],"used_count","judged_count"}

    judge 行是回填判定结果（见 memory/recall_judge.py），按 epoch 关联回原 push。
    只追加不改老行 —— 一次写坏不会毁历史。

设计原则：
  - 只读，绝不修改日志
  - 老日志缺字段不报错（2026-10 那批没有 propensity / candidates / judge）
  - 返回 dict，显示层自己决定怎么排版

用法（调试）：python memory/recall_stats.py
"""
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(_ROOT, "data", "memory_push_log.jsonl")
DB_PATH = os.path.join(_ROOT, "data", "chat.db")

# 缓存：每轮 prompt 构建都会读一次，没缓存就要每轮 parse 2000 条 JSON。
_CACHE = {"t": 0.0, "st": None}
CACHE_TTL = 60.0

# 碎片总数缓存（库在长，但不用每分钟查）
_TOTAL = {"t": 0.0, "n": None}
TOTAL_TTL = 600.0


def invalidate_cache():
    """回填判定写入后调一次，让下一轮立刻看到新数字。"""
    _CACHE["t"] = 0.0
    _CACHE["st"] = None


def count_all_fragments():
    """库内碎片总数。只读一次，10 分钟缓存。查不到返回 None（显示层降级）。"""
    import time as _t
    now = _t.time()
    if _TOTAL["n"] is not None and (now - _TOTAL["t"]) < TOTAL_TTL:
        return _TOTAL["n"]
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True, timeout=5)
        try:
            n = con.execute("SELECT COUNT(*) FROM memory_fragments").fetchone()[0]
        finally:
            con.close()
        _TOTAL["n"] = n
        _TOTAL["t"] = now
        return n
    except Exception:
        return None


def _tail_lines(path, max_scan_bytes=8 * 1024 * 1024):
    """只从文件尾部读，避免日志长大后每次注入都全量解析。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], 0
    if size <= 0:
        return [], 0
    start = max(0, size - max_scan_bytes)
    try:
        with open(path, "rb") as f:
            if start:
                f.seek(start)
                f.readline()  # 丢掉可能被切断的首行
            data = f.read()
    except OSError:
        return [], 0
    text = data.decode("utf-8", errors="replace")
    return [ln for ln in text.splitlines() if ln.strip()], size


def load_recent_records(limit=2000):
    """读最近 limit 条记录（push + judge 混在一起）。返回 (records, file_size)。"""
    lines, size = _tail_lines(LOG_PATH)
    if limit and len(lines) > limit:
        lines = lines[-limit:]
    out = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out, size


def recent_pushes(limit=15):
    """最近 limit 次召回（新→旧），带每条的判定结果。只读，不改日志。

    返回 [{ts, epoch, topic_id, query, n_candidates, policy, propensity,
           judge_status, judge_ts, used_count, judged_count,
           items:[{id, layer, relevance, text_head, used, hit, ratio}]}]
    judge_status: ok=已判定 / no_reply=没回复 / stale=太旧跳过 / pending=等回填

    两种老格式都要吃：
      - selected 可能是 [id, id]（2026-10 那批），也可能是 [{id,layer,...}]
      - judge 行可能压根不存在（那时回填还没做）
    """
    recs, _size = load_recent_records(limit=4000)

    # judge / survey 都按 epoch 索引。浮点直接当 key 不可靠，round 到毫秒。
    judges = {}
    surveys = {}
    for r in recs:
        t = r.get("type")
        if t not in ("judge", "survey"):
            continue
        try:
            k = round(float(r.get("epoch")), 3)
        except (TypeError, ValueError):
            continue
        if t == "judge":
            judges[k] = r
        else:
            surveys[k] = r

    out = []
    for r in reversed(recs):
        if r.get("type") in ("judge", "survey"):
            continue
        try:
            key = round(float(r.get("epoch")), 3)
        except (TypeError, ValueError):
            continue

        j = judges.get(key) or {}
        sv = surveys.get(key) or {}
        # 问卷判定的四栏，用来给每条碎片贴上“我自己怎么想的”标签
        sv_useful = set(sv.get("useful") or [])
        sv_changed = set(sv.get("changed") or [])
        sv_offtopic = set(sv.get("offtopic") or [])
        sv_mislead = set(sv.get("misleading") or [])
        used_map = {}
        for it in (j.get("items") or []):
            try:
                used_map[int(it.get("id"))] = it
            except (TypeError, ValueError):
                continue

        items = []
        for s in (r.get("selected") or []):
            if isinstance(s, dict):
                fid = s.get("id")
                row = {
                    "id": fid,
                    "layer": s.get("layer") or "",
                    "relevance": s.get("relevance"),
                    "text_head": s.get("text_head") or "",
                }
            else:
                try:
                    fid = int(s)
                except (TypeError, ValueError):
                    continue
                row = {"id": fid, "layer": "", "relevance": None, "text_head": ""}
            ju = used_map.get(fid)
            if ju is None:
                row["used"] = None
                row["hit"] = None
                row["ratio"] = None
            else:
                row["used"] = bool(ju.get("used"))
                row["hit"] = ju.get("hit")
                row["ratio"] = ju.get("ratio")
            # 我自己填的四栏 → 优先级 misleading > changed > useful > offtopic
            # changed 是反事实成立（没推它结论就会变），比 useful 更硬
            if fid in sv_mislead:
                row["survey_tag"] = "misleading"
            elif fid in sv_changed:
                row["survey_tag"] = "changed"
            elif fid in sv_useful:
                row["survey_tag"] = "useful"
            elif fid in sv_offtopic:
                row["survey_tag"] = "offtopic"
            else:
                row["survey_tag"] = None
            items.append(row)

        out.append({
            "ts": r.get("ts") or "",
            "epoch": key,
            "topic_id": r.get("topic_id"),
            "query": (r.get("query") or "")[:160],
            "n_candidates": r.get("n_candidates"),
            "policy": r.get("policy") or "",
            "propensity": r.get("propensity"),
            "judge_status": (j.get("status") or "pending") if j else "pending",
            "judge_ts": j.get("judged_at") or "",
            "used_count": j.get("used_count"),
            "judged_count": j.get("judged_count"),
            "survey": ({
                "status": (sv.get("status")
                           or ("ok" if sv.get("verdict") else "no_answer")),
                "verdict": sv.get("verdict") or "",
                "useful": sv.get("useful") or [],
                "changed": sv.get("changed") or [],
                "offtopic": sv.get("offtopic") or [],
                "misleading": sv.get("misleading") or [],
                "system_issue": sv.get("system_issue") or "",
                "my_error": sv.get("my_error") or "",
                "confidence": sv.get("confidence") or "",
                "reply_chars": sv.get("reply_chars"),
                "n_tools": sv.get("n_tools"),
                "ts": sv.get("ts") or "",
                "elapsed_ms": sv.get("elapsed_ms"),
            } if sv else None),
            "items": items,
        })
        if len(out) >= limit:
            break
    return out


def compute_stats(limit=2000, use_cache=True):
    """聚合统计。返回 dict，字段都是可直接显示的数字。"""
    import time as _now_t
    _n = _now_t.time()
    if use_cache and _CACHE["st"] is not None and (_n - _CACHE["t"]) < CACHE_TTL:
        return _CACHE["st"]

    recs, size = load_recent_records(limit=limit)

    st = {
        "ok": False,
        "log_path": LOG_PATH,
        "log_mb": round(size / 1024.0 / 1024.0, 2) if size else 0.0,
        "scanned": len(recs),
        "total_pushes": 0,
        "today_pushes": 0,
        "last_ts": "",
        "per_push": {},          # {推几条: 次数}
        "by_layer": {},          # {layer: 碎片条数}
        "distinct_fragments": 0, # 至少被推过一次的碎片数
        "total_fragments": None, # 库内碎片总数
        "coverage": None,        # distinct / total
        "avg_relevance": None,
        "avg_n_candidates": None,
        # ── 可测性：老字段（没有 judge 时降级用）──
        "with_propensity": 0,
        "with_candidates": 0,
        "with_used_field": 0,
        # ── 回填判定（judge 行）──
        "with_judge": 0,         # 有多少次推送已经有 judge
        "judged_pushes": 0,      # 其中判定成功（status=ok）的
        "judge_skipped": 0,      # no_reply / stale，跳过的
        "judged_fragments": 0,   # 被判定过的碎片人次
        "used_fragments": 0,     # 其中判为"用上了"的人次
        "push_hit": 0,           # 至少命中 1 条的推送次数
        "fragment_used_rate": None,  # 碎片级使用率
        "push_hit_rate": None,       # 单次推送命中率
        # 兼容老口径
        "used_true": 0,
        "used_false": 0,
        "used_null": 0,
        "used_rate": None,
    }
    if not recs:
        return st

    import time as _time

    today = _time.strftime("%Y-%m-%d")
    pushes = []
    judges = {}
    for r in recs:
        if r.get("type") == "judge":
            e = r.get("epoch") or r.get("ref_epoch")
            if e is not None:
                judges[e] = r
        elif r.get("selected") is not None:
            pushes.append(r)

    per_push = {}
    by_layer = {}
    frag_ids = set()
    n_cand = 0
    rel_sum, rel_n = 0.0, 0

    for p in pushes:
        ts = p.get("ts") or ""
        if ts.startswith(today):
            st["today_pushes"] += 1
        if ts > st["last_ts"]:
            st["last_ts"] = ts

        sel = p.get("selected") or []
        per_push[len(sel)] = per_push.get(len(sel), 0) + 1

        if "propensity" in p:
            st["with_propensity"] += 1
        if "candidates" in p:
            st["with_candidates"] += 1
        if "used_after_recall" in p:
            st["with_used_field"] += 1

        nc = p.get("n_candidates")
        if isinstance(nc, int):
            n_cand += nc

        for s in sel:
            if not isinstance(s, dict):
                continue
            fid = s.get("id")
            if fid is not None:
                frag_ids.add(fid)
            ly = s.get("layer") or "core"
            by_layer[ly] = by_layer.get(ly, 0) + 1
            rv = s.get("relevance")
            if isinstance(rv, (int, float)):
                rel_sum += float(rv)
                rel_n += 1

        # ── 回填判定 ──
        j = judges.get(p.get("epoch"))
        if j:
            st["with_judge"] += 1
            if j.get("status") == "ok":
                st["judged_pushes"] += 1
                uc = j.get("used_count") or 0
                jc = j.get("judged_count") or 0
                st["used_fragments"] += uc
                st["judged_fragments"] += jc
                if uc > 0:
                    st["push_hit"] += 1
            else:
                st["judge_skipped"] += 1
        else:
            # 老格式兼容：没有 judge 行，就看 used_after_recall 字段
            u = p.get("used_after_recall", "__absent__")
            if u is True:
                st["used_true"] += 1
            elif u is False:
                st["used_false"] += 1
            elif u is None:
                st["used_null"] += 1

    st["ok"] = True
    st["total_pushes"] = len(pushes)
    st["per_push"] = dict(sorted(per_push.items()))
    st["by_layer"] = dict(sorted(by_layer.items(), key=lambda kv: -kv[1]))
    st["distinct_fragments"] = len(frag_ids)
    st["avg_relevance"] = round(rel_sum / rel_n, 3) if rel_n else None
    st["avg_n_candidates"] = round(n_cand / len(pushes), 1) if pushes else None

    # 覆盖率：被推过的碎片占全库比例。这个数比"推得准不准"更根本 ——
    # 覆盖率低说明大量记忆从来没机会被用过。
    total = count_all_fragments()
    st["total_fragments"] = total
    if total:
        st["coverage"] = round(st["distinct_fragments"] / float(total), 4)

    if st["judged_fragments"]:
        st["fragment_used_rate"] = round(st["used_fragments"] / float(st["judged_fragments"]), 3)
    if st["judged_pushes"]:
        st["push_hit_rate"] = round(st["push_hit"] / float(st["judged_pushes"]), 3)
    judged_old = st["used_true"] + st["used_false"]
    st["used_rate"] = round(st["used_true"] / judged_old, 3) if judged_old else None

    _CACHE["t"] = _n
    _CACHE["st"] = st
    return st


def format_line(st=None):
    """压成两行中文，塞进系统状态面板。字段缺失优雅降级。"""
    st = st or compute_stats()
    if not st.get("ok"):
        return "📥 召回：日志还没数据"

    parts = ["累计 %d 次 / 今日 %d 次" % (st["total_pushes"], st["today_pushes"])]

    cov = st.get("coverage")
    if cov is not None and st.get("total_fragments"):
        parts.append("覆盖碎片 %d/%d(%.0f%%)" % (
            st["distinct_fragments"], st["total_fragments"], cov * 100))
    else:
        parts.append("涉及碎片 %d 条" % st["distinct_fragments"])

    pp = st.get("per_push") or {}
    if pp:
        mode_n, mode_c = max(pp.items(), key=lambda kv: kv[1])
        parts.append("常推 %s 条(%.0f%%)" % (
            mode_n, 100.0 * mode_c / max(1, st["total_pushes"])))

    line1 = "📥 召回 " + " · ".join(parts)

    # 第二行：可测性状态 —— 这是整件事的意义所在，必须显示
    if st["judged_pushes"] > 0:
        line2 = "回填 %d 次成功判定 → 碎片命中 %d/%d(%s)，单次推送命中 %s" % (
            st["judged_pushes"], st["used_fragments"], st["judged_fragments"],
            ("%.0f%%" % (st["fragment_used_rate"] * 100))
            if st["fragment_used_rate"] is not None else "—",
            ("%.0f%%" % (st["push_hit_rate"] * 100))
            if st["push_hit_rate"] is not None else "—")
        if st["judge_skipped"]:
            line2 += "，跳过 %d" % st["judge_skipped"]
    elif st["with_judge"] > 0:
        line2 = "回填：已尝试 %d 次，全部跳过（无回复/过期）" % st["with_judge"]
    elif st["with_used_field"] > 0:
        line2 = "回填：待判定 %d 条（judge 还没跑）" % st["with_used_field"]
    else:
        line2 = "回填：未启用（等新记录带 used_after_recall）"

    return line1 + "\n   └ " + line2


if __name__ == "__main__":
    s = compute_stats(use_cache=False)
    print(json.dumps(s, ensure_ascii=False, indent=2))
    print("\n--- 面板显示 ---")
    print(format_line(s))
