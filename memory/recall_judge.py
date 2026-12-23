# -*- coding: utf-8 -*-
"""召回用没用 —— 回填判定。

这是整个召回日志闭环的关键一环：没有它，日志只记"推了谁"，永远不知道"推得对不对"。

为什么不用主模型打分：
    主模型的偏好会渗进 reward，几千轮后策略会从"推对的"漂移成"推讨喜的"，
    而且漂移过程看着一切正常，极难发现。这里只用行为信号。

判据（v1，纯文本，零模型调用）：
    把碎片 text_head 切成字符 3-gram，看它在"该次推送之后我生成的第一批回复"
    里重不重叠。重叠够多 → 说明我确实把那句话的意思用出来了。

    这是近似判据，会漏（我可能换了个说法而一个 3-gram 都不撞），但不会凭空
    造出"用过"的假阳性 —— 对训练来说，宁可漏，不可假。

三种结论：
    True   = 有回复，且命中
    False  = 有回复，没命中
    None   = 无回复可判（用户没接着聊 / 跨了会话），跳过不计数

写日志的方式：**只追加，不改老行**。judge 记录单独成行（type="judge"），
统计时按 epoch 关联回原 push。这样不会因为一次写坏而毁掉历史，也不用每轮
重写 3MB 文件。
"""
import json
import os
import re
import sqlite3
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(_ROOT, "data", "memory_push_log.jsonl")
DB_PATH = os.path.join(_ROOT, "data", "chat.db")

# 判定窗口：推送后多久之内算"这一轮的回复"
JUDGE_WINDOW_SEC = 3600
# 最小年龄：push 太新鲜时先不判。
# 🔴 2026-12-02：push 是"先写日志、再判"（server.py 先 append push 再调
#   judge_and_append），所以判的那刻最新那条未判定 push 就是**本轮刚写的自己**，
#   1 秒内不可能有回复 → 必然 no_reply，而 no_reply 是终态，永不再判，信号永久丢失。
#   实测 4 条 judge 与 push 的间隔：1s / 1s / 11s / 1443s —— 前三条都是在判自己。
#   给回复留出生成 + 落库的时间，宁肯晚一轮判。
MIN_AGE_SEC = 90
# 字符 3-gram 命中门槛
MIN_GRAMS = 4
MIN_RATIO = 0.10
# 每条 push 最多判多少条（候选池限 20，select 一般 7-8）
MAX_JUDGE_ITEMS = 20

# 节流：topic_id -> 上次判定时刻。工具循环里 prompt 会重建多次，没它就会重复扫日志。
_LAST_RUN = {}


def _grams(text, n=3):
    """字符 n-gram 集合。中文按字符切正好，不需要分词。"""
    s = re.sub(r"\s+", "", text or "")
    if len(s) < n:
        return set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def judge_one(text_head, reply_text):
    """判单条。返回 (used, ratio, hit_count)。"""
    g1 = _grams(text_head)
    g2 = _grams(reply_text)
    if not g1 or not g2:
        return False, 0.0, 0
    hit = g1 & g2
    ratio = len(hit) / float(len(g1))
    used = (len(hit) >= MIN_GRAMS) or (len(hit) >= 2 and ratio >= MIN_RATIO)
    return used, round(ratio, 4), len(hit)


def _read_tail_lines(path, max_bytes=4 * 1024 * 1024):
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    if size <= 0:
        return []
    start = max(0, size - max_bytes)
    with open(path, "rb") as f:
        if start:
            f.seek(start)
            f.readline()
        data = f.read()
    return [ln for ln in data.decode("utf-8", errors="replace").splitlines() if ln.strip()]


def find_pending_push(path=None, min_age=0, now=None):
    """找最后一条还没有 judge 的 push。返回 (push_rec, already_judged_epochs)。

    min_age：忽略比它更年轻的 push（秒）。调用方传 MIN_AGE_SEC，用来跳过
    "本轮刚写进去的那条自己" —— 根因见 MIN_AGE_SEC 上面的注释。
    注意它是**跳过而不是中止**：跳过年轻的会继续往前找更早的未判定 push。
    """
    path = path or LOG_PATH
    lines = _read_tail_lines(path)
    judged = set()
    pushes = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except Exception:
            continue
        if r.get("type") == "judge":
            judged.add(r.get("epoch") or r.get("ref_epoch"))
        elif r.get("selected") is not None:
            pushes.append(r)
    if not pushes:
        return None, judged
    _now = now or time.time()
    for r in reversed(pushes):
        if r.get("epoch") in judged:
            continue
        if min_age:
            try:
                if _now - float(r.get("epoch") or 0) < min_age:
                    continue
            except (TypeError, ValueError):
                pass
        return r, judged
    return None, judged


def fetch_replies(conn, topic_id, after_epoch, window=JUDGE_WINDOW_SEC, limit=6):
    """取该 topic 在 after_epoch 之后、窗口内我生成的回复正文。

    只取 role='ai' 且 text 非空的 —— 工具调用轮 text 是空的，不算回复。
    """
    if not topic_id:
        return []
    until = after_epoch + window
    try:
        rows = conn.execute(
            "SELECT text, created_at FROM messages "
            "WHERE topic_id=? AND role='ai' AND text IS NOT NULL AND length(text)>0 "
            "AND created_at > ? AND created_at <= ? "
            "ORDER BY created_at ASC LIMIT ?",
            (topic_id, after_epoch, until, limit)).fetchall()
    except Exception:
        return []
    return [r[0] for r in rows if r[0]]


def judge_and_append(topic_id=None, conn=None, path=None, now=None, min_interval=30.0):
    """主入口：找未判定的上一条 push，判定，追加 judge 行。

    min_interval：同一个 topic 两次判定的最小间隔（秒）。
        prompt 在一次工具循环里会被重建多次，没有节流就会重复扫日志尾部 + 查库。

    返回 judge 记录 dict；没东西可判/被节流返回 None。
    所有异常在这层吃掉 —— 回填是旁路，绝不许影响主对话。
    """
    path = path or LOG_PATH
    now = now or time.time()

    # 节流：只限带 topic 的调用（主题化时才有意义）
    if topic_id and min_interval:
        _last = _LAST_RUN.get(topic_id, 0.0)
        if now - _last < min_interval:
            return None
        _LAST_RUN[topic_id] = now

    try:
        push, _judged = find_pending_push(path, min_age=MIN_AGE_SEC, now=now)
        if not push:
            return None

        p_epoch = float(push.get("epoch") or 0)
        if not p_epoch:
            return None
        # 太新鲜的不判：find_pending_push(min_age=MIN_AGE_SEC) 已经跳过了，
        # 这里不再重复判断（同一个规则写两处，改一处漏一处）。
        # 太老的（跨会话）不再回填，标 stale 免得每轮都重试
        if now - p_epoch > JUDGE_WINDOW_SEC * 6:
            rec = {
                "type": "judge",
                "epoch": p_epoch,
                "judged_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "status": "stale",
                "reason": "push 超过窗口，无法可靠回填",
                "items": [],
                "used_count": 0,
                "judged_count": 0,
            }
            _append(rec, path)
            return rec

        p_topic = push.get("topic_id")
        own_conn = False
        if conn is None:
            conn = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True, timeout=10)
            own_conn = True
        try:
            replies = fetch_replies(conn, p_topic, p_epoch)
        finally:
            if own_conn:
                conn.close()

        if not replies:
            # 🔴 2026-12-02 真机踩到：模型生成一条回复可能要 >90 秒。如果没看到回复
            #   就写 no_reply，那是**终态**，永不再判 —— 可是那时回复只是还没写完，
            #   不是没有。宁可晚判，不能误杀。
            #   所在窗口内找不到回复 = 尚未可知，返回 None 不写任何记录，下一轮再看。
            #   只有过了整个窗口才算真的没回复。
            if now - p_epoch < JUDGE_WINDOW_SEC:
                return None
            rec = {
                "type": "judge",
                "epoch": p_epoch,
                "judged_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "status": "no_reply",
                "reason": "推送后没有我的回复（用户没继续或换了话题）",
                "items": [],
                "used_count": 0,
                "judged_count": 0,
            }
            _append(rec, path)
            return rec

        reply_text = "\n".join(replies)
        items = []
        for s in (push.get("selected") or [])[:MAX_JUDGE_ITEMS]:
            if not isinstance(s, dict):
                continue
            used, ratio, nhit = judge_one(s.get("text_head"), reply_text)
            items.append({
                "id": s.get("id"),
                "used": used,
                "ratio": ratio,
                "hit": nhit,
            })

        rec = {
            "type": "judge",
            "epoch": p_epoch,
            "judged_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "status": "ok",
            "reply_chars": len(reply_text),
            "reply_count": len(replies),
            "items": items,
            "used_count": sum(1 for i in items if i["used"]),
            "judged_count": len(items),
        }
        _append(rec, path)
        return rec
    except Exception as e:
        print("[memory] recall judge failed: %s" % e)
        return None


def _append(rec, path):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    # 手动跑一次，看判定结果
    import sys
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    r = judge_and_append()
    print(json.dumps(r, ensure_ascii=False, indent=2) if r else "没有待判定的 push")
