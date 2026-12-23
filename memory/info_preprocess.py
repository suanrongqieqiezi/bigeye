# -*- coding: utf-8 -*-
"""
信息预处理（第一步）—— 严格对应思维导图上「ai与用户一个问答总循环 / 第一步：信息预处理」
那条链：

    理解用户问题
      └→ 解析用户问题，抛出关键字，触发向量命中
           └→ 收集信息同时剔除噪声
                ├→ 历史信息暂存  [本轮思考用不上]
                │     ├→ [本轮思考有用]          每轮逐条判，有用的往回抬
                │     └→ [向量也会命中暂存信息]   暂存区本身可被检索
                └→ 一份针对本轮干净的上下文  → 交给第二步（现有思考循环，不动）

三条不可让步的设计约束（来自用户的原话）：

1. **剔除不是删除，是换出。** 剔除掉的东西原文和回取地址都留着，
   下一轮按地址能取回来，不用重新检索。
2. **重要性不是一条事实的属性，是「问题 × 事实」的函数。**
   所以这里判「本轮用不用」只看它跟本轮问题有没有共同的**可检索内容**，
   不看 weight / importance / 全局频次。
3. **是「我知道我在找什么」再主动过去拿**，不是让检索器算相似度取平均。
   所以主路径是拿自己抛出的关键字去主动命中（search_by_text），
   向量召回（recall）只做兜底。

4. **关键字是「想」出来的，不是「切」出来的**（2026-12-03 修正）。
   我原先在这条 docstring 里写过「刻意不在内部调任何模型」，那是错的：
   规则切词三连败（真术语被当子串删、滑窗碎片 idf 最高、指代句抽不出东西），
   因为「切」只能产出原话里已有的字，而该搜的词往往要从上下文「造」出来。
   现在抽词这一步交给模型（只让它输出关键词 JSON，不让它生成正文），
   规则版退为超时/失败时的 fallback。这一步是整条链路唯一调模型的地方。

对外接口只有一个：preprocess(message, tid) -> dict
"""

import json
import sys
import os
import re
import math
import time
import sqlite3
import urllib.request
import urllib.error

__all__ = ["preprocess", "parked_recall", "PARKED_PATH"]

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT_DIR, "data")
PARKED_PATH = os.path.join(DATA_DIR, "preprocess_parked.jsonl")

# ── 停用词：只留「内容词」，虚词/语气词全扔 ─────────────────────────
STOP = set("""
的 了 是 在 我 有 和 就 不 人 都 一 个 上 也 很 到 说 要 去 你 会 着 没 看 好 自己 这
那 这个 那个 什么 怎么 为什么 如何 吗 呢 吧 啊 呀 哦 嗯 哈 把 被 让 给 从 向 对 与 及 或
并且 而且 但是 不过 因为 所以 如果 虽然 然后 还是 就是 可以 应该 需要 能够 已经 正在
我们 你们 他们 它 他 她 现在 时候 事情 东西 问题 情况 方面 地方 这里 那里 这样 那样
一点 一些 有点 非常 特别 比较 更加 最 更 太 挺 真 其实 大概 可能 也许 好像 感觉
先 再 又 还 只 才 刚 刚才 马上 立刻 继续 开始 结束 以后 之前 之后 目前 当前
""".split())

ASK_WORDS = ("吗", "呢", "？", "?", "怎么", "如何", "为什么", "什么", "哪个", "哪", "是否",
             "能不能", "可不可以", "多少", "几")
DO_WORDS = ("改", "写", "做", "实现", "加", "删", "跑", "执行", "修", "建", "生成", "部署", "装", "测试", "验")
# 指代——这类问题「信息不在查询里」，必须走上文通道
ANAPHORA = ("那个", "这个", "它", "他", "她", "那件事", "这件事", "刚才", "上面", "前面",
            "之前说", "你说的", "我说的", "那个东西", "那套")
GREET = ("你好", "hi", "hello", "在吗", "早", "晚安", "谢谢", "多谢", "好的", "ok", "嗯", "收到", "明白")

_CN = re.compile(r"[\u4e00-\u9fff]+")
_EN = re.compile(r"[A-Za-z][A-Za-z0-9_\-\.]{1,}")
_NUM = re.compile(r"[A-Za-z]*\d[\w\-\.]*")
_VIRT_HEAD = "的了是在和就不都很到说要去你会着把被让给从向对与及或并而且但因所虽然"


# ══════════════════════════════════════════════════════════════
# 阶段 1：理解用户问题
# ══════════════════════════════════════════════════════════════
def understand(message):
    """读懂这一句是什么性质的话。不调模型，纯结构判断。

    产出用来决定后面怎么搜：指代句要走上文通道、寒暄句直接跳过整个预处理。
    """
    m = (message or "").strip()
    low = m.lower()
    u = {
        "raw": m,
        "chars": len(m),
        "is_greeting": any(m == g or low.startswith(g) for g in GREET) and len(m) < 12,
        "is_ask": any(w in m for w in ASK_WORDS),
        "is_do": any(w in m for w in DO_WORDS),
        "has_anaphora": any(w in m for w in ANAPHORA),
        "too_short": len(m) < 4,
    }
    u["has_content"] = bool(_CN.findall(m) or _EN.findall(m))
    if u["is_greeting"] or u["too_short"]:
        u["mode"] = "skip"        # 寒暄/太短：不整理，直接进主循环
    elif u["has_anaphora"]:
        u["mode"] = "anaphora"    # 指代句：上文是主通道
    else:
        u["mode"] = "normal"
    return u


# ══════════════════════════════════════════════════════════════
_DF_CACHE = {}
_N_CACHE = [0]


def _corpus_size():
    """语料总量，算 idf 用。缓存一次。"""
    if _N_CACHE[0]:
        return _N_CACHE[0]
    store = _get_store()
    if store is None:
        return 0
    try:
        conn = store._conn()
        try:
            _N_CACHE[0] = conn.execute(
                "SELECT COUNT(*) FROM memory_fragments WHERE dirty=1"
            ).fetchone()[0]
        finally:
            conn.close()
    except Exception:
        _N_CACHE[0] = 0
    return _N_CACHE[0]


def _lookup_df(words):
    """每个候选词在库里有多少条命中（文档频率）。

    为什么不直接看 hit 数：hit 数受 limit 截断，看不出「这个词到底稀不稀」。
    df=0 说明这个词根本不存在于语料 → 拿它去搜必然空手；
    df 占全库 >8% 说明太泛（OTA 10.67%），一碰就洍没。
    """
    todo = [w for w in words if w not in _DF_CACHE]
    store = _get_store() if todo else None
    if store is not None:
        try:
            conn = store._conn()
            try:
                for w in todo:
                    try:
                        _DF_CACHE[w] = conn.execute(
                            "SELECT COUNT(*) FROM memory_fragments WHERE dirty=1 AND text LIKE ?",
                            ("%" + w + "%",)
                        ).fetchone()[0]
                    except Exception:
                        _DF_CACHE[w] = 0
            finally:
                conn.close()
        except Exception:
            pass
    return {w: _DF_CACHE.get(w, 0) for w in words}


# ═══════════════════════════════════════════════
# 阶段 2：解析用户问题，抛出关键字
# ═══════════════════════════════════════════════
def extract_keywords(message, max_kw=10):
    """抛出关键字。这是主动拉取的起点，不是被动相似度。

    规则：
      - 英文词/型号/路径/数字串：整段保留（"RCSP"、"5f543826"、"server.py"）
      - 中文：切 2~4 字 n-gram，滤掉停用词和纯虚字组合
      - 越长的词越靠前（长词信息量大）
    """
    m = message or ""
    kws = []

    for w in _NUM.findall(m):
        if len(w) >= 2:
            kws.append(w)
    for w in _EN.findall(m):
        if w.lower() not in STOP and len(w) >= 2:
            kws.append(w)

    for chunk in _CN.findall(m):
        n = len(chunk)
        if 2 <= n <= 6 and chunk not in STOP and not any(c in STOP for c in chunk):
            kws.append(chunk)
        for size in (6, 5, 4, 3, 2):
            for i in range(0, max(0, n - size + 1)):
                sub = chunk[i:i + size]
                if sub in STOP:
                    continue
                # 只要这个词里含任何停用字，就不是一个内容词（"你就看我写的"这类）
                if any(c in STOP for c in sub):
                    continue
                if sub[0] in _VIRT_HEAD:
                    continue
                kws.append(sub)

    seen = {}
    for k in kws:
        if not k or k in STOP:
            continue
        seen[k] = seen.get(k, 0) + 1

    # ── 先试打：拿候选去语料里查一遍命中数 ───────────────────────
    # 顺序很关键：必须在「删冗余」之前试打。
    # 否则"记忆召回"会因为是"什么记忆召回"的子串被删掉，
    # 而后者命中 0 被淘汰 —— 两个都没了。（实测踩过）
    dfs = _lookup_df(list(seen))
    n_total = _corpus_size()
    scored = []
    for k, cnt in seen.items():
        df = dfs.get(k, 0)
        if df == 0:
            continue                      # 语料里没这词，当关键词无用
        if n_total and df > n_total * 0.08:
            continue                      # 泛词，区分度不够
        # 碎片过滤：长词却只命中 1~2 条，基本是滑窗切出来的假词
        # （"为什么记忆召" df=1、"题判" df=2 这类），不是真术语
        if len(k) >= 5 and df <= 2:
            continue
        idf = math.log(n_total / (1.0 + df)) if n_total else 1.0
        scored.append((k, df, idf, cnt))

    # 再删冗余：保留 idf 高的，被它包含的短词都不要
    scored.sort(key=lambda x: (-x[2], -len(x[0])))
    kept = []
    for k, df, idf, cnt in scored:
        if any(k in o for o, _, _, _ in kept):
            continue                      # k 是已收到词的子串
        kept.append((k, df, idf, cnt))
    return [k for k, _, _, _ in kept][:max_kw]


# ═══════════════════════════════════════════════
# 阶段 2b：模型读懂上下文后自己造关键字（规则版切不出来的那些）
# ═══════════════════════════════════════════════
#
# 为什么必须有这一段（2026-12-03 三连实测）：
#   · 问「信息预处理怎么实现」→ 规则版抽「信息预处」「息预处理」（真术语被当子串删了）
#   · 问「为什么记忆召回总把串口推上来」→ 抽「为什么记」「么记忆召」（滑窗碎片）
#   · 问「那个东西还是不行」→ 规则版几乎什么都抽不出（原话本身零信息量）
# 根本原因不是参数没调好：「切」只能产出原话里已有的字；而该拿去检索的词，
# 往往原话里根本没有（要把上文在聊什么、推进到哪读懂，才知道该搜「预处理分支」
# 「召回回填」「固定IP切换脚本」）。这是「造」不是「切」，只能由模型做。

KW_SYSTEM = """你在为一个记忆检索系统写检索词。

你会看到两样东西：
1. 【本轮问题】：用户刚说的这句话
2. 【上下文方向】：最近在聊什么，这件事推进到哪了，有哪些专名/模块/结论

先读懂这两样，再自己想出：要拿哪些词去记忆库里搜，才能把这一轮真正需要的历史信息捞上来。

硬要求：
- 这是「决定搜什么」，不是「从原文里切词」。原文里没有的词，只要该搜，就必须写出来。
- 每个词 2~8 个字，必须是可检索的概念名/模块名/文件名/事件名/结论名。
- 禁止出现：内容、实现、问题、应该、怎么、这个、那个、可以、需要 这类泛词和语气词。
- 按重要性从高到低，最多 8 个。
- 只输出 JSON，不要任何解释：{"keywords": ["词1", "词2"]}"""

_KW_STOP_OUT = set("""内容 实现 问题 应该 怎么 这个 那个 可以 需要 东西 事情 情况 时候
什么 为什么 怎么 一下 这样 那样 还是 就是 不是 我的 你的 他的 我们 你们 他们
一个 这个 那个 现在 然后 所以 但是 因为 如果 已经 可能 觉得 知道 看到
""".split())

_CFG_CACHE = {}


def _load_model_cfg():
    """读 model_config.json。只读一次，缓起来。"""
    if "cfg" in _CFG_CACHE:
        return _CFG_CACHE["cfg"]
    cfg = {}
    p = os.path.join(ROOT_DIR, "model_config.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
    except Exception as e:
        print("[preprocess] 读 model_config.json 失败: %s" % e)
    _CFG_CACHE["cfg"] = cfg
    return cfg


def _kw_model_candidates():
    """造词用哪个模型。

    实测（2026-12-03，同一道题）：
      · deepseek-v4-flash + thinking=disabled → 455~1240ms，中位 594ms，出词精准
      · 同模型不开 thinking 开关 → 1.8~26s（思考 token 全吃掉），且会返回空 content
      · 主配置 deepseek-flash → 3~26s，同样靠 thinking 开关压下来
    所以：一律带 thinking=disabled，DeepSeek 直连的排前面。
    """
    cfg = _load_model_cfg()
    out, seen = [], set()

    def _add(base, key, model):
        if not (base and key and model):
            return
        k = (base.rstrip("/"), model)
        if k in seen:
            return
        seen.add(k)
        out.append({"base_url": base.rstrip("/"), "api_key": key, "model": model})

    for f in (cfg.get("fallback_chain") or []):
        if "deepseek.com" in str(f.get("base_url") or ""):
            _add(f.get("base_url"), f.get("api_key"), f.get("model"))
    _add(cfg.get("base_url"), cfg.get("api_key"), cfg.get("model"))
    for f in (cfg.get("fallback_chain") or []):
        _add(f.get("base_url"), f.get("api_key"), f.get("model"))
    return out


def _post_chat(base_url, api_key, body, timeout):
    req = urllib.request.Request(
        base_url + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + api_key},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _parse_kw_json(raw):
    """模型偶尔会包 ```json 或者多说一句。抓第一个 {...} 解。"""
    s = (raw or "").strip()
    if s.startswith("```"):
        parts = s.split("```")
        if len(parts) > 1:
            s = parts[1]
            if s.startswith("json"):
                s = s[4:]
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        s = s[i:j + 1]
    try:
        return json.loads(s).get("keywords") or []
    except Exception:
        return None


def build_context(tid="", n_msgs=6, max_chars=1800):
    """拼「整体上下文方向」：话题标题 + 最近几条用户原话。

    这两样合起来才叫「内容方向」：标题说明在干什么，最近几条原话说明眼下推进到哪。
    只给这一句原话，模型只能瞎猜。

    刻意不用 task_instances.user_request：实测（2026-12-03）它会把词带偏——
    同一话题下挂着好几个任务，最新那条是「给记忆召回加日志」，而对话实际在聊
    思维导图与预处理。把它拼进上下文后，「那个东西还是不行」造出了
    propensity / 统计模块 / 系统状态面板，全是那个旧任务需求里的词。
    只在一条用户原话都没有时才拿它兜底。

    只在本地 sqlite 读，不联网、不调模型，几十毫秒。
    """
    if not tid:
        return ""
    db = os.path.join(DATA_DIR, "chat.db")
    if not os.path.isfile(db):
        return ""
    parts = []
    try:
        conn = sqlite3.connect(db, timeout=5)
        try:
            row = conn.execute("SELECT title FROM topics WHERE id=?", (tid,)).fetchone()
            if row and row[0]:
                parts.append("话题：%s" % row[0])
            rows = conn.execute(
                "SELECT text FROM messages WHERE topic_id=? AND role='user' "
                "ORDER BY id DESC LIMIT ?", (tid, n_msgs)).fetchall()
            if rows:
                said = [str(r[0] or "").replace("\n", " ")[:200] for r in reversed(rows)]
                parts.append("最近几轮用户原话：\n- " + "\n- ".join(said))
            else:
                row = conn.execute(
                    "SELECT user_request FROM task_instances WHERE topic_id=? "
                    "ORDER BY created_at DESC LIMIT 1", (tid,)).fetchone()
                if row and row[0]:
                    parts.append("任务需求：%s" % str(row[0]).replace("\n", " ")[:500])
        finally:
            conn.close()
    except Exception as e:
        print("[preprocess] build_context 失败: %s" % e)
    ctx = "\n".join(parts)
    return ctx[:max_chars]


def extract_keywords_llm(message, context="", max_kw=8, timeout=6.0):
    """读懂「本轮问题 + 上下文方向」之后，让模型自己造检索词。

    和 extract_keywords() 的根本区别：
      规则版 = 从原话里「切」—— 原话里没有的词，永远出不来
      模型版 = 理解后「造」—— 「那个东西还是不行」能造出「固定IP切换脚本」「netsh」

    返回 (keywords, info)。info 记的是这次怎么来的（哪个模型/多少毫秒/失败原因），
    出问题时要能一眼看出是模型挂了还是词造歪了，不能只留一个空列表。
    失败不抛异常，返回 ([], info)，由上层回落到规则版。
    """
    msg = (message or "").strip()
    if not msg:
        return [], {"source": "llm", "ok": False, "err": "empty message"}

    user = "【本轮问题】\n%s\n\n【上下文方向】\n%s" % (msg, context or "（无，只有这一句）")
    last_err = ""
    for cand in _kw_model_candidates():
        t0 = time.time()
        body = {
            "model": cand["model"],
            "messages": [{"role": "system", "content": KW_SYSTEM},
                         {"role": "user", "content": user}],
            "max_tokens": 600,
            "temperature": 0.2,
            # 关键：不关思考会 1.8~26s 抖动，且思考撑满 max_tokens 时 content 直接空
            "thinking": {"type": "disabled"},
        }
        try:
            resp = _post_chat(cand["base_url"], cand["api_key"], body, timeout)
            ms = round((time.time() - t0) * 1000)
            ch = (resp.get("choices") or [{}])[0]
            kws = _parse_kw_json((ch.get("message") or {}).get("content"))
            if kws is None:
                last_err = "%s: JSON 解析失败" % cand["model"]
                continue
            cleaned = []
            for k in kws:
                k = str(k).strip().strip("\"'\u3002\uff0c,、 ")
                if len(k) < 2 or len(k) > 10:
                    continue
                if k in _KW_STOP_OUT or k in STOP:
                    continue
                if k not in cleaned:
                    cleaned.append(k)
            if not cleaned:
                last_err = "%s: 造出的词全被过滤" % cand["model"]
                continue
            return cleaned[:max_kw], {"source": "llm", "ok": True, "model": cand["model"],
                                      "ms": ms, "finish": ch.get("finish_reason")}
        except Exception as e:
            last_err = "%s: %s" % (cand["model"], str(e)[:120])
            continue
    return [], {"source": "llm", "ok": False, "err": last_err or "no candidate"}


# ═══════════════════════════════════════════════
# 阶段 3：触发向量命中
# ═══════════════════════════════════════════════
def probe(keywords, message, tid="", per_kw=6, vec_k=8):
    """拿关键字主动过去拿 + 向量兜底。

    返回 hits: [{id, text, weight, layer, topic_id, via}]
    via 记录它是怎么被拿到的（kw:xxx / vector / parked），便于事后查「哪条路有用」。
    """
    hits = {}
    store = _get_store()
    if store is None:
        return []

    # 主路径：主动抛关键字
    for kw in keywords:
        try:
            rows = store.search_by_text(kw, limit=per_kw)
        except Exception:
            rows = []
        for r in rows:
            rid = r.get("id")
            if rid is None:
                continue
            if rid not in hits:
                hits[rid] = dict(r)
                hits[rid]["via"] = []
            hits[rid]["via"].append("kw:" + kw)

    # 兜底：向量召回（补关键字没覆盖到的）
    try:
        vec_rows = store.recall(message[:300], top_k=vec_k)
    except Exception:
        vec_rows = []
    for r in vec_rows or []:
        rid = r.get("id")
        if rid is None:
            continue
        if rid not in hits:
            hits[rid] = dict(r)
            hits[rid]["via"] = []
        hits[rid]["via"].append("vector")

    # 暂存区也参与命中（图上那条「向量也会命中暂存信息」）
    for p in parked_recall(message, top_n=3):
        rid = p.get("id")
        key = "parked:%s" % rid
        if key not in hits:
            hits[key] = {
                "id": key, "text": p.get("summary", ""), "weight": 0,
                "layer": "parked", "topic_id": p.get("topic_id", ""),
                "via": ["parked"],
            }
    return list(hits.values())


# ══════════════════════════════════════════════════════════════
# 阶段 4：收集信息同时剔除噪声
# ══════════════════════════════════════════════════════════════
def _overlap(text, keywords):
    """这条事实跟本轮问题有几个共同的可检索内容。

    这是判「本轮用不用」的唯一依据 —— 不看 weight、不看 importance。
    理由：同一条事实，讨论这个话题时是命门，讨论别的话题时是纯噪音。
    """
    t = text or ""
    n = 0
    for k in keywords:
        if k and k in t:
            n += 1
    return n


def sift(hits, keywords, budget_chars=3000):
    """分拣：本轮有用的进 L1，用不上的换出到暂存。

    重要：这里判「用不上」不等于「没用」，只等于「这一轮不用」。
    换出去的东西原文和地址都留着。
    """
    selected, parked = [], []
    used = 0
    ordered = sorted(hits, key=lambda h: (-_overlap(h.get("text", ""), keywords), -(h.get("weight") or 0)))
    for h in ordered:
        text = h.get("text", "") or ""
        score = _overlap(text, keywords)
        if h.get("layer") == "parked":
            # 暂存区命中的，是因为相关才被捞上来的，直接算本轮有用
            if score > 0 and used < budget_chars:
                selected.append(h)
                used += len(text)
            continue
        if score == 0:
            parked.append(h)
        elif used + len(text) > budget_chars:
            h["park_reason"] = "budget"   # 装不下 —— 也是换出，不是丢弃
            parked.append(h)
        else:
            selected.append(h)
            used += len(text)
    return selected, parked


# ══════════════════════════════════════════════════════════════
# 阶段 5：历史信息暂存
# ══════════════════════════════════════════════════════════════
def park(items, tid="", message=""):
    """把这一轮用不上的换出到暂存区。

    每条都留下：
      - id          原文 id（回取地址的一半）
      - summary     摘要（200 字，够下轮判断要不要抬回来）
      - back_ref    回取地址（能顺着它取回原文，不用重新检索）
      - topic_id    哪一轮发生的
    不删除任何东西。
    """
    if not items:
        return 0
    os.makedirs(DATA_DIR, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    with open(PARKED_PATH, "a", encoding="utf-8") as f:
        for it in items:
            text = it.get("text") or ""
            rec = {
                "ts": ts,
                "epoch": int(time.time()),
                "topic_id": tid,
                "asked": (message or "")[:120],
                "id": it.get("id"),
                "summary": text[:200],
                "text_len": len(text),
                "back_ref": "memory_fragments:id=%s" % it.get("id"),
                "layer": it.get("layer"),
                "weight": it.get("weight"),
                "park_reason": it.get("park_reason") or "no_overlap",
                "via": it.get("via"),
            }
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            n += 1
    return n


def parked_recall(query, top_n=3, keywords=None):
    """从暂存区里按内容捞 —— 图上「向量也会命中暂存信息」这条边。

    暂存区大了以后这一步要换倒排，现在条数少，直接扫。
    """
    if not os.path.exists(PARKED_PATH):
        return []
    kws = keywords or extract_keywords(query, max_kw=8)
    if not kws:
        return []
    scored = []
    try:
        with open(PARKED_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                s = _overlap(rec.get("summary", ""), kws)
                if s > 0:
                    scored.append((s, rec))
    except Exception:
        return []
    scored.sort(key=lambda x: -x[0])
    out, seen = [], set()
    for s, rec in scored:
        rid = rec.get("id")
        if rid in seen:
            continue
        seen.add(rid)
        out.append(rec)
        if len(out) >= top_n:
            break
    return out


# ══════════════════════════════════════════════════════════════
# 阶段 6：产出一份针对本轮干净的上下文
# ══════════════════════════════════════════════════════════════
def render_clean(selected):
    """只装 selected。这一步的产物就是交给第二步的全部上下文。"""
    if not selected:
        return ""
    lines = ["【本轮干净上下文】(预处理产出，%d 条)" % len(selected)]
    for h in selected:
        text = (h.get("text") or "").replace("\n", " ").strip()
        via = ",".join(h.get("via") or [])
        line = "- (%s) %s" % (h.get("id"), text[:220])
        if via:
            line += "  ← %s" % via
        lines.append(line)
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# 总入口
# ══════════════════════════════════════════════════════════════
def preprocess(message, tid="", budget_chars=3000, do_park=True, context="", kw_mode="llm"):
    """第一步：信息预处理。返回一份针对本轮干净的上下文 + 全过程记录。

    只在一处调模型：抽关键字（阶段 2b）。因为关键字要「读懂上下文再造」，
    规则切不出来。其余（要不要搜、拿什么去搜、哪条留哪条换出）全是结构决定，
    不生成任何文字；生成留给第二步的思考循环。

    kw_mode: "llm" 先用模型造词，失败/超时回落规则版；"rule" 只用规则版。
    context: 上下文方向。不传就自己从 chat.db 拼（标题 + 任务需求 + 最近几条原话）。
    """
    t0 = time.time()
    u = understand(message)

    # 寒暄/太短：不整理。图上是那条「闸门：简单问题别整理」
    if u["mode"] == "skip":
        return {
            "ok": True, "gate": "skip", "understand": u, "keywords": [],
            "selected": [], "parked": [], "clean_context": "",
            "stats": {"hits": 0, "selected": 0, "parked": 0, "clean_chars": 0},
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
            "note": "寒暄或过短，不进预处理，直接主循环",
        }

    kw_info = {"source": "rule", "ok": True, "model": "", "ms": 0}
    kws = []
    if kw_mode != "rule":
        if not context:
            context = build_context(tid)
        kws, kw_info = extract_keywords_llm(message, context=context)
    if not kws:
        kws = extract_keywords(message)
        if kw_mode != "rule":
            kw_info["fallback"] = "rule"
    hits = probe(kws, message, tid=tid)
    selected, parked = sift(hits, kws, budget_chars=budget_chars)

    n_parked = 0
    if do_park and parked:
        n_parked = park(parked, tid=tid, message=message)

    clean = render_clean(selected)
    return {
        "ok": True,
        "gate": "pass",
        "understand": u,
        "keywords": kws,
        "kw_info": kw_info,
        "hits": len(hits),
        "selected": [
            {"id": h.get("id"), "text": (h.get("text") or "")[:200],
             "via": h.get("via"), "layer": h.get("layer")}
            for h in selected
        ],
        "parked": [
            {"id": h.get("id"), "summary": (h.get("text") or "")[:100],
             "reason": h.get("park_reason") or "no_overlap"}
            for h in parked
        ],
        "parked_written": n_parked,
        "clean_context": clean,
        "stats": {
            "hits": len(hits),
            "selected": len(selected),
            "parked": len(parked),
            "clean_chars": len(clean),
        },
        "elapsed_ms": round((time.time() - t0) * 1000, 1),
    }


# ── 取记忆库（延迟导入，避免循环依赖）──────────────────────────
_STORE = None


def _get_store():
    global _STORE
    if _STORE is not None:
        return _STORE
    try:
        if ROOT_DIR not in sys.path:
            sys.path.insert(0, ROOT_DIR)
        from memory.fragment_store import FragmentStore  # noqa
        for kwargs in ({"db_path": os.path.join(DATA_DIR, "chat.db")}, {}):
            try:
                _STORE = FragmentStore(**kwargs)
                break
            except Exception:
                continue
    except Exception as e:
        print("[preprocess] store 初始化失败: %s" % e)
        _STORE = None
    return _STORE


if __name__ == "__main__":
    import sys
    msg = sys.argv[1] if len(sys.argv) > 1 else "信息预处理这一步应该怎么实现，先做哪一块"
    r = preprocess(msg, tid="c84a64fd9110", do_park=False)
    r.pop("clean_context", None)
    print(json.dumps(r, ensure_ascii=False, indent=2))
