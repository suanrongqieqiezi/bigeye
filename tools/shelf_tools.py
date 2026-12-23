#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识书架：把 knowledge 层看成「册 + 待归档堆」，给模型一个能浏览的目录。

【为什么不建分类字段】实测（2026-11-13）：
  · 333 条正文共 339 个 tags，其中 330 个只出现一次 —— tags 是书名，不是类目。
  · 旧 knowledge_pages（65 页 / 939 版）是上一次书架尝试：2026-08-25 后断更，
    server.py 从不读它，page_key 是用户原话前 12 字（自动生成，不是人分的类）。
  · topic_id 在 knowledge 层 345/364 为空，且它指的是「聊天任务 id」不是知识主题。
两次失败都不是"没分类"，是"没人负责把书放上去"。先按类目分，只会把散页装进抽屉，
变成带格子的垃圾桶。

所以这里不建分类，只做两件模型真会用到的事：
  1. 列出已有的「册」（成体系的长页）—— 写新知识前先看，避免第 N 次重写同一件事；
  2. 聚出「待归档堆」（同一主题被写了 3 条以上、却还没成册）—— 整理时照单收。
两者都是**派生**的，改数据不用改代码，也不会像 tags 那样越用越碎。
"""
import os
import sys
import json
import time
import sqlite3

from .registry import register_tool

ROOT_DIR = (os.path.dirname(sys.executable) if getattr(sys, 'frozen', False)
            else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BOOK_MIN_CHARS = 1500      # 到这个长度才算「册」（低于此是散页，不是书）
PILE_SIM = 0.80            # 成堆阈值。实测 0.70 会把 304/333 塌成一坨（噪声地板 p50=0.79）
PILE_MIN = 3               # 少于 3 条不算堆，是散点
BOOK_MATCH_SIM = 0.88      # 名字对不上时的向量兜底门槛（本语料噪声地板 0.79，
                           # 「记忆注入调参」vs「LMEv2 评测册」实测 0.848，用 0.82 会指错册）
CACHE_TTL = 600

_cache = {"ts": 0.0, "key": "", "text": ""}


def _db_path():
    """与 memory.fragment_store 同一套解析，别在两处各写一遍。"""
    try:
        from memory.fragment_store import get_store
        return get_store().db_path
    except Exception:
        return os.path.join(ROOT_DIR, "data", "chat.db")


def _title_of(text, maxlen=42):
    """取第一行当书名。知识页约定以 `# 题名` 或 `【主题】` 开头。
    存量的"标题"经常是一整段话（最长到 500 字），按标点截到能读的长度。"""
    for line in (text or "").split("\n")[:5]:
        s = line.strip().lstrip("#").strip()
        for ch in "【】[]":
            s = s.replace(ch, "")
        s = s.strip()
        if len(s) >= 4:
            if len(s) > maxlen:
                cut = s[:maxlen]
                for p in ("：", "。", "，", "；", " "):
                    k = cut.rfind(p)
                    if k >= maxlen // 2:
                        cut = cut[:k]
                        break
                s = cut.rstrip("：。，；、 ") + "…"
            return s
    return (text or "").strip()[:maxlen]


def _one_line(text, skip_title=None):
    """正文里第一句能独立看的话，用作目录里的一句话摘要。"""
    started = False
    for line in (text or "").split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            started = True
            continue
        if s.startswith(">") or s.startswith("|") or s.startswith("---"):
            continue
        if skip_title and s == skip_title:
            continue
        if len(s) >= 16:
            s = s.strip("*` ")
            return s[:100]
        started = started or True
    return ""


def _common_prefix(titles):
    """一堆书的共同前缀就是这堆的名字（「杰理」「LMEv2」「PyInstaller」）。"""
    if not titles:
        return ""
    cand = [t for t in titles if len(t) >= 3]
    if len(cand) < 2:
        return ""
    p = cand[0][:14]
    for t in cand[1:]:
        i = 0
        while i < len(p) and i < len(t) and p[i] == t[i]:
            i += 1
        p = p[:i]
        if len(p) < 2:
            return ""
    return p.strip()


def _tag_name(row):
    """没有共同前缀时，用这堆里最居中那条的 tags 当名字。
    实测：32 条那堆 tags 是「大眼X系统架构」，11 条那堆是「大眼记忆召回调优」——比「未命名堆」有用得多。"""
    if not row:
        return ""
    best = ""
    for t in (row["tg"] or "").replace("，", ",").split(","):
        t = t.strip()
        if not (2 <= len(t) <= 20):
            continue
        if t.startswith("superseded") or t.startswith("临时"):
            continue
        if not best or len(t) < len(best):
            best = t
    return best


def _load(conn):
    rows = conn.execute("""
        SELECT id, text, embedding, COALESCE(tags,'') tg,
               COALESCE(user_tag,'') ut, COALESCE(link_type,'') lt,
               COALESCE(source,'') src
        FROM memory_fragments
        WHERE layer='knowledge' AND dirty=1 AND COALESCE(superseded_by,'')=''
    """).fetchall()
    return rows


def _note_counts(conn):
    d = {}
    for r in conn.execute("""
        SELECT parent_id pid, count(*) n FROM memory_fragments
        WHERE layer='knowledge' AND dirty=1 AND link_type='note_of'
          AND COALESCE(superseded_by,'')='' AND parent_id IS NOT NULL
        GROUP BY parent_id
    """):
        d[r["pid"]] = r["n"]
    return d


def _vectors(rows):
    """id → 归一化向量。册和散条都走这里，算"这堆有没有对应册"时才有同一套坐标。"""
    try:
        import numpy as np
    except Exception:
        return {}
    out = {}
    for p in rows:
        raw = p["embedding"]
        if not raw:
            continue
        try:
            v = json.loads(raw)
        except Exception:
            continue
        if len(v) < 64:
            continue
        a = np.asarray(v, dtype=np.float32)
        out[p["id"]] = a / (float(np.linalg.norm(a)) + 1e-9)
    return out


def _cluster(ids, vec, sim=PILE_SIM):
    """并查集聚类（只对传进来的 ids）。返回分组列表，按大小降序。"""
    try:
        import numpy as np
    except Exception:
        return []
    ids = [i for i in ids if i in vec]
    if len(ids) < 2:
        return []
    M = np.stack([vec[i] for i in ids])
    n = M.shape[0]
    S = M @ M.T
    idx = np.argwhere(S >= sim)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j in idx:
        if i < j:
            ri, rj = find(int(i)), find(int(j))
            if ri != rj:
                parent[rj] = ri

    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)

    # medoid = 组内与其他成员平均最像的那条，用它来给这堆起名字
    out = []
    for members in groups.values():
        if len(members) == 1:
            out.append({"ids": [ids[members[0]]], "medoid": ids[members[0]]})
            continue
        sub = S[np.ix_(members, members)]
        best = members[int(np.argmax(sub.sum(axis=1)))]
        out.append({"ids": [ids[i] for i in members], "medoid": ids[best]})
    return sorted(out, key=lambda g: -len(g["ids"]))


def _build(limit_piles=20, min_pile=PILE_MIN, sim=PILE_SIM):
    conn = sqlite3.connect("file:%s?mode=ro" % _db_path(), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = _load(conn)
        notes = _note_counts(conn)
    finally:
        conn.close()

    pages = [r for r in rows if r["lt"] != "note_of"]
    by_id = {r["id"]: r for r in pages}
    books = [r for r in pages if len(r["text"] or "") >= BOOK_MIN_CHARS]
    books.sort(key=lambda r: -len(r["text"]))
    scraps = [r for r in pages if len(r["text"] or "") < BOOK_MIN_CHARS]

    # 只对散条聚类：册已经在上面单独列了，让它参与聚类会把「LMEv2 评测册」
    # 并进「记忆注入调参」那堆，然后提示"已有册 #15992" —— 指向错的册。
    vec = _vectors(pages)
    groups = _cluster([r["id"] for r in scraps], vec, sim=sim)

    # 堆和册的关系：先看名字（这堆的名字出现在某本册的标题/标签里），
    # 名字对不上再看向量（要 ≥0.88，因为本语料噪声地板就有 0.79，
    # 实测「记忆注入调参」和「LMEv2 评测册」能到 0.848，靠 0.82 会指错册）。
    try:
        import numpy as np
        book_ids = [b["id"] for b in books if b["id"] in vec]
        book_mat = np.stack([vec[i] for i in book_ids]) if book_ids else None
    except Exception:
        book_ids, book_mat = [], None
    book_blob = {b["id"]: ((b["tg"] or "") + " " + _title_of(b["text"], 60)).lower()
                 for b in books}

    def _match_book(name, ids):
        n = (name or "").lower()
        if len(n) >= 2:
            for b in books:
                if n in book_blob.get(b["id"], ""):
                    return [b["id"]]
        if book_mat is None:
            return []
        import numpy as np
        ms = [vec[i] for i in ids if i in vec]
        if not ms:
            return []
        per_book = (np.stack(ms) @ book_mat.T).max(axis=0)
        k = int(per_book.argmax())
        return [book_ids[k]] if float(per_book[k]) >= BOOK_MATCH_SIM else []

    pile_list = []
    for g in groups:
        if len(g["ids"]) < min_pile:
            continue
        members = [by_id[i] for i in g["ids"] if i in by_id]
        titles = [_title_of(m["text"]) for m in members]
        name = _common_prefix(titles) or _tag_name(by_id.get(g["medoid"])) or ""
        pile_list.append({"ids": [m["id"] for m in members],
                          "members": members,
                          "name": name,
                          "books": _match_book(name, g["ids"]),
                          "medoid": by_id.get(g["medoid"])})
    pile_list.sort(key=lambda p: -len(p["ids"]))
    piles = pile_list

    out = []
    out.append("知识库目录 · %s" % time.strftime("%Y-%m-%d %H:%M"))
    out.append("册 %d 本（≥%d 字）／散条 %d 条／成堆 %d 堆（≥%d 条且 cos≥%.2f）"
               % (len(books), BOOK_MIN_CHARS, len(scraps),
                  len(piles), min_pile, sim))
    out.append("")

    out.append("━━ 册（已成体系的长页：写新东西前先看这里，别重写第 N 遍）━━")
    if not books:
        out.append("（还没有。先把一个主题写成 1500 字以上、带标注的页）")
    for r in books:
        t = _title_of(r["text"])
        n = notes.get(r["id"], 0)
        out.append("#%-6d 《%s》" % (r["id"], t))
        out.append("        %d 字 · %d 条标注 · 标签 %s"
                   % (len(r["text"]), n, (r["tg"] or "")[:46]))
        one = _one_line(r["text"])
        if one:
            out.append("        %s" % one)
    out.append("")

    out.append("━━ 待归档堆（同一主题被写了多条却还没成册 —— 整理就照这张单收）━━")
    if not piles:
        out.append("（没有成堆的散条）")
    for k, p in enumerate(piles[:limit_piles], 1):
        titles = [_title_of(m["text"]) for m in p["members"]]
        name = p["name"] or "（未命名堆）"
        flag = ""
        if len(p["ids"]) > 15:
            flag = "  ⚠ 过宽，先拆再合"
            name = "%s 等（%d 条挤在一堆）" % (name, len(p["ids"]))
        out.append("[%2d] %d 条 · %s%s" % (k, len(p["ids"]), name, flag))
        for m, t in list(zip(p["members"], titles))[:3]:
            out.append("     #%-6d %s" % (m["id"], t[:56]))
        if len(p["ids"]) > 3:
            out.append("     …… 还有 %d 条" % (len(p["ids"]) - 3))
        if p["books"]:
            out.append("     ↑ 已有册 %s —— 补到册里，别再新建"
                       % "、".join("#%d" % b for b in p["books"]))
        else:
            out.append("     ↑ 还没册。合成一册后，把这几条标 superseded_by")
        rest = len(piles) - limit_piles
        if k == limit_piles and rest > 0:
            out.append("…… 另有 %d 堆未列出（用 limit 调大）" % rest)
    out.append("")
    out.append("怎么用：写新知识前调本工具看有没有同名册；整理时按「待归档堆」逐堆成册，"
               "把散条 superseded_by 指向新册，版本链会记住它为什么被合。")
    return "\n".join(out)


@register_tool(
    name="memory_catalog",
    description="看知识库的架子：已有的「册」（成体系的长页）+「待归档堆」"
                "（同一主题被写了 3 条以上却还没成册）。"
                "\n\n写新知识页之前先调这个：如果有同名册，就补到册里（remember_knowledge 用 page_id 补标注，"
                "或整页重写），不要再存第 N 版 —— 实测杰理 OTA 被写了 9 条、LMEv2 被写了 5 条，"
                "召回时同时浮出来看着像自相矛盾。"
                "\n\n整理知识库时也调这个：按「待归档堆」一堆一堆收，比按 tags 翻靠谱"
                "（333 条有 339 个 tags，330 个只用一次）。",
    parameters={
        "type": "object",
        "properties": {
            "scope": {
                "type": "string",
                "enum": ["all", "books", "piles"],
                "description": "all=册+堆（默认）；books=只看已有册；piles=只看待归档堆",
                "default": "all"
            },
            "min_pile": {
                "type": "integer",
                "description": "几条第以上算一堆，默认 3",
                "default": 3
            },
            "limit": {
                "type": "integer",
                "description": "最多列几堆，默认 20",
                "default": 20
            },
            "refresh": {
                "type": "boolean",
                "description": "true=跳过 10 分钟缓存重算",
                "default": False
            }
        },
        "required": []
    }
)
def memory_catalog(scope="all", min_pile=3, limit=20, refresh=False, **_):
    try:
        min_pile = max(2, int(min_pile or 3))
        limit = max(1, min(60, int(limit or 20)))
    except (TypeError, ValueError):
        min_pile, limit = 3, 20

    key = "%s|%s|%s" % (scope, min_pile, limit)
    now = time.time()
    if (not refresh) and _cache["key"] == key and now - _cache["ts"] < CACHE_TTL:
        return _cache["text"]

    try:
        text = _build(limit_piles=limit, min_pile=min_pile, sim=PILE_SIM)
    except Exception as e:
        return "看目录时出错：%s: %s" % (type(e).__name__, e)

    if scope == "books":
        text = text.split("━━ 待归档堆")[0].rstrip()
    elif scope == "piles":
        head = text.split("\n")[0:2]
        body = ("━━ 待归档堆" + text.split("━━ 待归档堆", 1)[1]) if "━━ 待归档堆" in text else text
        text = "\n".join(head) + "\n\n" + body

    _cache.update({"ts": now, "key": key, "text": text})
    return text


@register_tool(
    name="memory_merge",
    description="把几条散条**并入**一册：散条雪藏（superseded_by=册id），不删除，"
                "以后 recall 只出册和它的标注，旧条能用 memory_history 翻出来看。"
                "\n\n用法：先 memory_catalog 看「待归档堆」，合成册之后调这个把那一堆收掉。"
                "不调它的话，散条会一直和册一起被召回 —— 同一件事两个声音，读者不知道信哪个。"
                "\n\n只允许同层合并（版本链只在同层成立）；知识页标注（note_of）不能当散条并。",
    parameters={
        "type": "object",
        "properties": {
            "page_id": {
                "type": "integer",
                "description": "册的 id（要被并入的那条知识页）"
            },
            "source_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "要并入的散条 id 列表，如 [8448, 8459, 8461]"
            }
        },
        "required": ["page_id", "source_ids"]
    }
)
def memory_merge(page_id, source_ids, **_):
    try:
        page_id = int(page_id)
    except (TypeError, ValueError):
        return "page_id 必须是整数。"
    ids = []
    for x in (source_ids or []):
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v != page_id and v not in ids:
            ids.append(v)
    if not ids:
        return "source_ids 为空。"

    from memory.fragment_store import get_store
    store = get_store()
    conn = store._conn()
    try:
        page = conn.execute(
            "SELECT id, layer, length(text) L, substr(text,1,60) t FROM memory_fragments WHERE id=?",
            (page_id,)).fetchone()
        if not page:
            return "找不到 #%d 这条。" % page_id
        if page["layer"] != "knowledge":
            return "#%d 不在 knowledge 层，不能当册。" % page_id
        if (page["L"] or 0) < 800:
            return "#%d 只有 %d 字，太短，不像一册。先把册写出来再合并。" % (page_id, page["L"])

        now = time.time()
        done, skipped = [], []
        for sid in ids:
            row = conn.execute(
                "SELECT id, layer, COALESCE(superseded_by,'') sb, COALESCE(link_type,'') lt"
                " FROM memory_fragments WHERE id=?", (sid,)).fetchone()
            if not row:
                skipped.append("#%d 不存在" % sid)
                continue
            if row["sb"]:
                skipped.append("#%d 已雪藏" % sid)
                continue
            if row["lt"] == "note_of":
                skipped.append("#%d 是标注，不属于散条" % sid)
                continue
            if row["layer"] != page["layer"]:
                skipped.append("#%d 在 %s 层，跨层不合并" % (sid, row["layer"]))
                continue
            conn.execute("UPDATE memory_fragments SET superseded_by=?, superseded_at=? WHERE id=?",
                         (str(page_id), now, sid))
            for a, b, lt in ((page_id, sid, "supersedes"), (sid, page_id, "reverse")):
                conn.execute(
                    "INSERT OR IGNORE INTO memory_links (from_id,to_id,link_type,weight,created_at)"
                    " VALUES (?,?,?,?,?)", (a, b, lt, 0.9, now))
            done.append(sid)
        conn.commit()
    finally:
        conn.close()

    msg = "已并入 #%d：%d 条雪藏（%s）" % (
        page_id, len(done), " ".join("#%d" % i for i in done) if done else "无")
    if skipped:
        msg += "\n跳过 %d 条：%s" % (len(skipped), "；".join(skipped[:6]))
    if done:
        msg += ("\n现在召回只出这册和它的标注；想翻旧账用 memory_history(fragment_id=%d)，"
                "链上能看到它为什么被合。" % done[0])
    return msg
