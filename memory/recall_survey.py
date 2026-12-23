# -*- coding: utf-8 -*-
"""召回答卷 —— 每轮最终回复落库后，静默让我自己填一份回顾问卷。

为什么要有它：
    推送日志只记了"推了谁"，回填判定只记了"文本像不像"。这两样都是机器判的，
    只能测到词面关联，测不到"我当时到底怎么想的"。
    这份问卷补的是人的那一半判断：这批东西对我有用吗、哪条跑题、哪条把我带歪了、
    系统哪里该改。它会成为以后训练"该怎么看"的原始标注。

为什么做成系统层、不做成工具：
    做成工具，我一填就是拿自己的上下文窗口去写，占掉说正事的空间。
    做成系统层，是另起一次独立调用，用当下的模型配置填，用户全程无感。

为什么允许留空：
    绝大多数轮次真没新毛病。硬填就会变成"本轮未发现明显问题"这种套话，
    几百条套话混进数据集，比没有更糟。所以 prompt 里明说：没有就空着。

写日志的方式：只追加，type="survey"。按 epoch 关联回原 push，
    一条 push 最多配一份答卷（survey 已存在则跳过）。
"""
import json
import os
import re
import threading
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(_ROOT, "data", "memory_push_log.jsonl")

SURVEY_VERSION = 2

# 回复原文太长会灌满问卷的输入；取头尾拼接，中段省掉。
REPLY_HEAD = 1200
REPLY_TAIL = 1500
# 每条碎片摘要给多少字
# 每条碎片给多少字。日志里只存了 60 字截断，所以这里会按 id 回原文取；
# 碎片本身普遍 100-300 字，600 基本等于给全文。
SNIPPET = 600
# 回复正文短于这个字数就不判：整轮都在跑工具、没有可回顾的表述。
# 硬判会把它当负样本，把真实相关的记忆误标成噪音。
MIN_REPLY_CHARS = 80
# 最多问几条（一次推送本来也就 7-8 条，兜底防异常）
MAX_ITEMS = 12
# 同一 topic 两次问卷的最小间隔，防止频繁触发把成本和噪音堆上去
MIN_INTERVAL_SEC = 20.0

_LAST_RUN = {}


# ── 读日志 ────────────────────────────────────────

def _tail_lines(path, max_bytes=4 * 1024 * 1024):
    """读文件尾部若干行，文件大也不全读进来。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            f.readline()  # 丢掉半行
        raw = f.read()
    out = []
    for ln in raw.decode("utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if ln:
            out.append(ln)
    return out


def _load(lines):
    out = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except Exception:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def _key(r):
    """epoch 当关联键。浮点直接做 key 不可靠，round 到毫秒。"""
    try:
        return round(float(r.get("epoch")), 3)
    except (TypeError, ValueError):
        return None


def find_unanswered_push(topic_id=None, path=None, recent=400):
    """找最近一条还没配问卷的 push。返回 (push_dict, answered_epochs)。

    只认"最后一次 push"——一次用户消息产一次 push、一轮回复配一份问卷，
    天然一对一。如果最后一条已经有 survey，说明填过了，返回 None。

    topic_id 允许传前缀：调用方给的常常是 8 位短 id，日志里存的是完整 id。
    """
    lines = _tail_lines(path or LOG_PATH)
    recs = _load(lines)
    if not recs:
        return None, set()

    surveys = set()
    for r in recs:
        if r.get("type") == "survey":
            k = _key(r)
            if k is not None:
                surveys.add(k)

    # 从新往旧找第一条 push（judge/survey 行跳过）
    for r in reversed(recs[-recent:]):
        if r.get("type") in ("judge", "survey"):
            continue
        k = _key(r)
        if k is None:
            continue
        if topic_id:
            pt = (r.get("topic_id") or "")
            # 短 id 与完整 id 互相前缀都算命中（实测日志存 c84a64fd9110，
            # 调用方常只给 c84a64fd，直接 == 会永远匹配不上）
            if not (pt and (pt == topic_id or pt.startswith(topic_id)
                            or topic_id.startswith(pt))):
                # topic 不符：这条不是本轮的，继续往前也没意义（push 是严格顺序的）
                return None, surveys
        if k in surveys:
            return None, surveys
        return r, surveys
    return None, surveys


# ── 构造问卷 ──────────────────────────────────────

_SYSTEM = (
    "你是一个 AI 助理，刚给用户回答完一轮。现在做一件事：回顾这一轮开始时"
    "系统推给你的记忆碎片，判断它们到底有没有起作用。\n"
    "\n"
    "给你的材料：用户问了什么、推了哪几条（原文，不是摘要）、我这轮的回复正文、"
    "我这轮调过的工具链。工具链是硬证据——我读了哪个文件、查了什么、改了什么，"
    "比正文里提没提到某条更可靠。\n"
    "\n"
    "关键判断方式（不要用词面重合）：记忆起作用的常见形态是「因为看到了它，"
    "所以我换了做法」，这时回复正文里反而不提它；而废话往往跟话题字面很像。"
    "所以对每一条都问反事实：假如这一轮没有推这条，我的结论或做法会不一样吗？"
    "会变 = 起作用；不会变 = 背景噪音，哪怕话题完全对得上。\n"
    "\n"
    "诚实第一。这批东西经常确实没用——那时就直说没用，不要为了好看硬找用处。\n"
    "信息不足、或这轮压根没在干活（没调工具、正文极短）→ verdict 填 cant_judge，"
    "不要硬猜。宁可说判不了，也不要给一个假的确定答案。\n"
    "没有新问题就留空字符串，绝对不要写「本轮未发现明显问题」这类套话。\n"
    "\n"
    "只输出一个 JSON 对象，不要代码块，不要解释。字段：\n"
    "{\n"
    '  "verdict": "some_useful" | "background" | "noise" | "not_seen" | "cant_judge",\n'
    '  "useful": [碎片id...],\n'
    '  "changed": [碎片id...],\n'
    '  "offtopic": [碎片id...],\n'
    '  "misleading": [碎片id...],\n'
    '  "system_issue": "一段话，或空字符串",\n'
    '  "my_error": "一段话，或空字符串",\n'
    '  "confidence": "high" | "mid" | "low"\n'
    "}\n"
    "\n"
    "verdict 判整批：some_useful=至少一条真用上了；background=只是铺垫、"
    "没直接用到但也没添乱；noise=基本全无关；not_seen=这轮压根没顾上看推送内容；"
    "cant_judge=信息不足判不了（此时四个数组全部留空）。\n"
    "四个数组填碎片 id，可以空数组，同一个 id 不要重复出现在两栏：\n"
    "  useful     = 真影响了我的判断或输出（含「因为看到它所以换了做法」）\n"
    "  changed    = 上面那个反事实成立：没推它，我的结论/做法会不一样。"
    "changed 是 useful 的子集\n"
    "  offtopic   = 跟这一轮无关\n"
    "  misleading = 不但没用，还把我带偏了（这条最重要，宁缺毋滥）\n"
    "\n"
    "system_issue = 这一轮暴露出系统哪里该改。一段话，字数不限：说清是哪一段"
    "（检索/推送时机/字段缺失/字段含义/工具/界面…）、什么表现、该怎么改，"
    "有具体证据（哪条碎片、哪个数值）就写上。真没问题就留空字符串，不要凑。\n"
    'my_error = 这一轮我自己哪里想错了（判断失误、把范围缩过头、没查就下结论…）。'
    '一段话，没有就 ""。\n'
)

# 登记到提示词总表：页面上能直接改这段问法，改完下一轮生效。
# getter 指向 _SYSTEM 本身 —— 默认值永远等于代码里的真值，不会出现两份文本漂移。
try:
    from memory.prompts_registry import register as _reg_prompt
    _reg_prompt(
        "survey.system",
        lambda: _SYSTEM,
        title="召回答卷 · 系统提示词",
        group="召回答卷",
        desc="每轮最终回复落库后，系统静默起一次独立调用填问卷时用的 system prompt。"
             "它决定「问什么、允许怎么答」，直接决定回流标注的质量。",
        note="改完下一轮回复落库时生效，不用重启。改坏了点「还原」就回到代码默认。",
    )
except Exception:
    pass


def _clip_reply(text):
    t = (text or "").strip()
    if len(t) <= REPLY_HEAD + REPLY_TAIL:
        return t
    return t[:REPLY_HEAD] + "\n…（中段省略）…\n" + t[-REPLY_TAIL:]


def _fetch_fragment_texts(ids, max_chars=SNIPPET):
    """按 id 回查碎片原文。

    日志里只存了 60 字（server.py 写入时 [:60]），拿那个判「有没用」等于拿二手
    摘要判案。这里回原表取 —— 主键查询实测 6ms，一次 5-8 条很便宜。
    查不到（老碎片被清理/表结构变了）返回空，调用方自动退回日志摘要。
    """
    out = {}
    want = []
    for i in ids or []:
        try:
            want.append(int(i))
        except (TypeError, ValueError):
            continue
    if not want:
        return out
    try:
        import sqlite3
        from memory.cmn_retriever import _get_db_path
        conn = sqlite3.connect(_get_db_path(), timeout=10)
        try:
            q = ("SELECT id, text FROM memory_fragments WHERE id IN (%s)"
                 % ",".join("?" * len(want)))
            for row in conn.execute(q, want):
                out[int(row[0])] = (row[1] or "").strip()[:max_chars]
        finally:
            conn.close()
    except Exception as e:
        print(f"[recall_survey] 回查原文失败，退回日志摘要: {e}")
    return out


def _summarize_tools(tools, max_lines=40):
    """把这一轮的工具链压成几行证据：我到底干了什么。"""
    if not tools:
        return []
    rows = []
    for t in tools:
        if isinstance(t, dict):
            name = str(t.get("name") or "?")
            arg = str(t.get("arg") or "")
        else:
            name, arg = str(t), ""
        arg = " ".join(arg.split())[:110]
        rows.append(f"- {name}({arg})" if arg else f"- {name}")
    if len(rows) <= max_lines:
        return rows
    head = max_lines // 3
    tail = max_lines - head
    return (rows[:head] + [f"…（中间省略 {len(rows) - max_lines} 次调用）…"]
            + rows[-tail:])


def build_prompt(push, reply_text, tools=None):
    """把这一轮的现场拼成一份问卷。返回 (system, user)。

    tools: 这一轮调过的工具 [{"name", "arg"}]，作为「用没用」的硬证据。
    """
    query = (push.get("query") or "").strip()
    sel = push.get("selected") or []
    items = []
    for it in sel[:MAX_ITEMS]:
        if not isinstance(it, dict):
            continue
        items.append({
            "id": it.get("id"),
            "layer": it.get("layer"),
            "head": (it.get("text_head") or "").strip(),
        })

    # 日志只存 60 字截断，回原文补全（碎片本身通常 100-300 字）
    full = _fetch_fragment_texts([it["id"] for it in items])
    for it in items:
        got = full.get(it.get("id")) if isinstance(it.get("id"), int) else None
        it["body"] = (got or it["head"])[:SNIPPET]

    lines = []
    lines.append("【用户这一轮问的】")
    lines.append(query or "（空）")
    lines.append("")
    lines.append(f"【系统推给我的记忆碎片，共 {len(items)} 条】")
    for it in items:
        lines.append(f"- id={it['id']} [{it['layer']}] {it['body']}")
    if not items:
        lines.append("（这一轮没有推送任何碎片）")
    lines.append("")
    tl = _summarize_tools(tools)
    lines.append(f"【我这一轮调过的工具，共 {len(tools or [])} 次】")
    lines.extend(tl or ["（没有调工具）"])
    lines.append("")
    lines.append("【我这一轮给用户的回复正文】")
    lines.append(_clip_reply(reply_text) or "（没有产出正文，整轮都在跑工具）")
    lines.append("")
    lines.append("现在对每一条碎片问自己：假如没有它，我这一轮的做法会不一样吗？")
    lines.append("然后填上面的 JSON。")
    # 从提示词总表取当前生效值（页面上可能已被改过）；取不到退回代码默认。
    try:
        from memory.prompts_registry import get as _get_prompt
        _sys = _get_prompt("survey.system", _SYSTEM)
    except Exception:
        _sys = _SYSTEM
    return _sys, "\n".join(lines)


# ── 解析 ──────────────────────────────────────────

def _as_ids(v, allowed):
    if not isinstance(v, list):
        return []
    out = []
    for x in v:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        # 只收这一轮真推过的 id —— 模型可能编出别的编号，必须挡掉
        if i in allowed and i not in out:
            out.append(i)
    return out


def parse_survey(text, allowed_ids):
    """解析模型输出。JSON 抽不出来就返回 None（宁可不填，也不填脏的）。"""
    if not text:
        return None
    s = text.strip()
    # 容忍被包在 ```json ``` 里
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(d, dict):
        return None

    verdict = (d.get("verdict") or "").strip()
    if verdict not in ("some_useful", "background", "noise", "not_seen",
                       "cant_judge"):
        verdict = ""

    allowed = set(allowed_ids)
    useful = _as_ids(d.get("useful"), allowed)
    changed = _as_ids(d.get("changed"), allowed)
    offtopic = _as_ids(d.get("offtopic"), allowed)
    misleading = _as_ids(d.get("misleading"), allowed)
    # 四栏互斥：优先级 misleading > changed > useful > offtopic
    changed = [i for i in changed if i not in misleading]
    useful = [i for i in useful if i not in misleading]
    offtopic = [i for i in offtopic
                if i not in misleading and i not in useful and i not in changed]
    # changed 是 useful 的子集：只填了 changed 没填 useful 时自动补齐
    for i in changed:
        if i not in useful:
            useful.append(i)

    # cant_judge 时四个数组必然是瞎猜的，全清空（宁可没数据，不造假数）
    if verdict == "cant_judge":
        useful, changed, offtopic, misleading = [], [], [], []

    conf = (d.get("confidence") or "").strip()
    if conf not in ("high", "mid", "low"):
        conf = "mid"

    def _s(k):
        v = d.get(k)
        return v.strip() if isinstance(v, str) else ""

    return {
        "verdict": verdict,
        "useful": useful,
        "changed": changed,
        "offtopic": offtopic,
        "misleading": misleading,
        # 一段话，不再压成一行；上限放宽到 2000 字
        "system_issue": _s("system_issue")[:2000],
        "my_error": _s("my_error")[:2000],
        "confidence": conf,
    }


def _append(rec, path=None):
    path = path or LOG_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ── 主流程 ────────────────────────────────────────

def run_survey(topic_id, reply_text, path=None, llm=None, now=None, force=False,
               tools=None):
    """同步跑一次问卷并写日志。返回写入的记录，或 None（本次不该填/填失败）。

    llm:   可注入 (system, user) -> str，测试时用来替掉真实模型调用。
    tools: 这一轮调过的工具 [{"name","arg"}]，作为「用没用」的硬证据。
    """
    now = now if now is not None else time.time()

    if not force:
        last = _LAST_RUN.get(topic_id) or 0
        if now - last < MIN_INTERVAL_SEC:
            return None

    push, _surveys = find_unanswered_push(topic_id=topic_id, path=path)
    if not push:
        return None
    sel = push.get("selected") or []
    if not sel:
        return None  # 这轮没推东西，没什么可回顾的

    reply_chars = len((reply_text or "").strip())
    if reply_chars < MIN_REPLY_CHARS:
        # 整轮都在跑工具（没正文），或只回了几个字：没有可回顾的表述。
        # 硬判会把它当负样本 —— 真实相关的记忆会被误标成噪音。
        # 写一条 no_answer 占位，让统计能区分「判了＝没用」和「压根没判」。
        _append({
            "type": "survey",
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "epoch": _key(push),
            "topic_id": push.get("topic_id") or topic_id,
            "survey_version": SURVEY_VERSION,
            "status": "no_answer",
            "reply_chars": reply_chars,
            "n_tools": len(tools or []),
            "n_pushed": len(sel),
        }, path)
        _LAST_RUN[topic_id] = now
        return None

    allowed = []
    for it in sel:
        if isinstance(it, dict) and it.get("id") is not None:
            allowed.append(it.get("id"))

    system, user = build_prompt(push, reply_text, tools)

    if llm is None:
        from memory.reflection import _llm_prompt
        llm = _llm_prompt
    t0 = time.time()
    try:
        raw = llm(system, user)
    except Exception as e:
        print(f"[recall_survey] LLM 调用失败: {e}")
        return None

    parsed = parse_survey(raw, allowed)
    if not parsed:
        print("[recall_survey] 模型输出解析失败，跳过（不写脏数据）")
        return None

    rec = {
        "type": "survey",
        "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "epoch": _key(push),      # 和 push 同一个 epoch → 天然配对
        "topic_id": push.get("topic_id") or topic_id,
        "survey_version": SURVEY_VERSION,
        "status": "ok",
        "n_pushed": len(allowed),
        "pushed": allowed,
        "reply_chars": reply_chars,
        "n_tools": len(tools or []),
        "elapsed_ms": int((time.time() - t0) * 1000),
        "raw_chars": len(raw or ""),
    }
    rec.update(parsed)
    _append(rec, path)

    _LAST_RUN[topic_id] = now
    try:
        from memory.recall_stats import invalidate_cache
        invalidate_cache()
    except Exception:
        pass
    return rec


def run_survey_async(topic_id, reply_text, path=None, tools=None):
    """在回复落库后调用：起一个 daemon 线程填问卷，主流程立刻返回。

    tools: 这一轮调过的工具，作为「用没用」的硬证据。
    全包 try：问卷出任何问题都不许影响用户已经拿到的回复。
    """
    # 拷贝一份：主流程可能继续追加，跨线程共享可变列表会读到半截数据
    _tools = list(tools or [])

    def _worker():
        try:
            r = run_survey(topic_id, reply_text, path=path, tools=_tools)
            if r:
                print(f"[recall_survey] {topic_id} 已填 "
                      f"verdict={r.get('verdict')} useful={r.get('useful')} "
                      f"{r.get('elapsed_ms')}ms")
        except Exception as e:
            print(f"[recall_survey] 静默失败: {e}")

    try:
        th = threading.Thread(target=_worker, daemon=True,
                              name=f"recall-survey-{topic_id}")
        th.start()
        return th
    except Exception as e:
        print(f"[recall_survey] 线程启动失败: {e}")
        return None


if __name__ == "__main__":
    import sys
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    _tid = sys.argv[1] if len(sys.argv) > 1 else "c84a64fd"
    _reply = sys.argv[2] if len(sys.argv) > 2 else ""
    if not _reply.strip():
        print("提示：没传回复正文 → 会走 no_answer 分支不判。"
              "这是有意的：空正文判出来的结论上次是假的。")
    r = run_survey(_tid, _reply, force=True)
    print(json.dumps(r, ensure_ascii=False, indent=2) if r else "没有可填的问卷")
