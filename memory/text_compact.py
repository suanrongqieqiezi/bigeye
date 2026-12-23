"""记忆注入的正文压缩：按当前问题挑关键句，替掉「从头截 N 字」。

为什么需要它（2026-11-24 实测）：
    库里 489 条活记忆超过 300 字，其中 **52% 的结论句只出现在第 260 字之后**。
    而注入逻辑是 `text[:300]` —— 从头砍。于是那 52% 的记忆进入上下文的部分
    全是背景铺陈，结论被砍掉；模型读到的是一堆过程，自然答不到点上。

    实测样例 #1502：前 300 字全是「fragment_store 支持 layer=story，带
    event_time…」这种字段清单，真正的结论「我之前把旧工具当成了 P6 成果，
    是认知偏差」在末尾 110 字。

原则：
    1. **首句必留**。中文记忆的首句通常交代主体（「X 的架构是…」），
       丢了它，后面的结论句会因为指代不明而失真。
    2. 其余句子按「与当前问题的字面重合 + 结论性 + 具体性」打分。
    3. 输出保持**原文顺序**，省略处标 `…`，让模型知道中间被剪过。
    4. 至少给 2 句（只要原文有 2 句以上）。只给 1 句会把整条记忆压成一句口号。
    5. 返回的文本始终是原文的**子序列** —— 不新增内容、不改写、不总结，
       所以模型看到的每一句都确实是当时写下的原话。
"""
import re

# 结论/判据词：这些词出现说明该句在给判断，不是在做铺垫
_CONCLUSION_WORDS = (
    "所以", "因此", "结论", "根因", "原因", "判据", "必须", "不要", "不能",
    "只能", "导致", "说明", "实测", "证明", "关键", "本质", "区别", "教训",
    "错在", "正确的是", "应该", "一定", "根本", "上限", "代价", "风险",
)

# 铺垫词：出现说明该句在讲背景/过程，信息密度低
_FILLER_WORDS = (
    "例如", "比如", "首先", "然后", "接着", "一开始",
    "顺便", "另外", "此外",
)

# 查询里不承载信息的虚字（避免用它们做重合判断）
_STOP_CHARS = set("的了是在我你他她它们这那有和就都也很还不一个上下来去说会能要打对给让被把")


def _split_sentences(text):
    """切句。保留标点，丢弃空段。长段（无句号）按逗号软切。"""
    out = []
    for p in re.split(r"(?<=[。！？；!?;\n])", text):
        p = p.strip()
        if not p:
            continue
        if len(p) > 120:            # 一整段没有句号的，按逗号软切
            out.extend(s.strip() for s in re.split(r"(?<=[，,])", p) if s.strip())
        else:
            out.append(p)
    return out


def _query_ngrams(query, limit=120):
    """查询的中文 2-gram 集合（滤掉纯虚字组合）+ ASCII/数字记号。"""
    q = (query or "").lower()
    grams = set()
    for run in re.findall(r"[\u4e00-\u9fff]+", q):
        for i in range(len(run) - 1):
            g = run[i:i + 2]
            if g[0] in _STOP_CHARS and g[1] in _STOP_CHARS:
                continue
            grams.add(g)
            if len(grams) >= limit:
                return grams
    for m in re.finditer(r"[a-z0-9][a-z0-9_.\-]{1,}", q):
        grams.add(m.group(0))
    return grams


def _score(sent, grams):
    """句子得分：字面重合为主，结论性加权，铺垫降权，具体性加分。"""
    s = sent.lower()
    score = float(sum(1 for g in grams if g in s))
    if any(w in sent for w in _CONCLUSION_WORDS):
        score += 2.2
    if any(w in sent for w in _FILLER_WORDS):
        score -= 1.2
    if re.search(r"\d", sent):          # 带数字的通常更具体
        score += 0.8
    if len(sent) < 12:
        score -= 1.5
    elif len(sent) > 110:               # 过长，吃掉预算
        score -= 1.0
    return score


def compact(text, query="", budget=160):
    """把一条记忆压成「首句 + 与问题最相关的几句」，总长接近 budget。

    budget 是软上限：允许最后一句超出，因为切断半句话比多占十几个字更糟。
    """
    text = (text or "").strip()
    if not text or len(text) <= budget:
        return text

    # 🔴 结构化文本（JSON / YAML 片段）不能挑句：切出来的残缺 JSON 比截断更糟，
    #   模型会尝试去解析它，然后沿着缺字段的地方编。原样截断反而清楚。
    head = text[:1]
    if head in ("{", "[") or re.match(r"^[a-z_]+\s*:\s*\n", text):
        return text[:budget] + "…"

    sents = _split_sentences(text)
    if len(sents) <= 1:
        return text[:budget] + "…"

    grams = _query_ngrams(query)
    scores = [_score(s, grams) for s in sents]

    keep = [0]
    used = len(sents[0])
    # 其余句子按分数降序试放；至少放 1 句，之后低于门槛的不凑数
    for i in sorted(range(1, len(sents)), key=lambda i: (-scores[i], i)):
        if len(keep) >= 2 and scores[i] <= 0.5:
            continue
        if len(keep) >= 2 and used + len(sents[i]) > budget:
            continue
        keep.append(i)
        used += len(sents[i])
        if used >= budget:
            break

    # 兜底：如果只保住首句而原文还长，硬塞分数最高的那一句
    if len(keep) == 1:
        best = max(range(1, len(sents)), key=lambda i: scores[i])
        keep.append(best)

    keep.sort()
    pieces, prev = [], None
    for i in keep:
        if prev is not None and i != prev + 1:
            pieces.append("…")
        pieces.append(sents[i])
        prev = i
    out = "".join(pieces)
    return out if out != text else text


def compact_all(frags, query, budget=160):
    """就地压缩一批条目（原文留在 text_full 里便于排查）。返回 frags。"""
    for f in frags:
        t = f.get("text") or ""
        if len(t) <= budget:
            continue
        c = compact(t, query, budget=budget)
        if c and c != t:
            f["text_full"] = t
            f["text"] = c
    return frags
