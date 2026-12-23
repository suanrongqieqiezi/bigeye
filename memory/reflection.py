#!/usr/bin/env python3
"""
Memory AI — event-driven autobiographical memory agent using direct LLM calls.
取代早期基于外部 Agent 的反思实现。

手动触发深度整合（/api/memory/reflect）。
"""
import os
import re
import sys
import threading
import time
import json
import urllib.request
import urllib.error

REFLECTION_PROMPT_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "reflection_prompt.txt")
CHECKPOINT_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "reflection_checkpoint.json")
# 一次反思调用的输入上限（字符）。实测待反思话题 339 个、全塞 ≈ 19.7 万字，
# 必超上下文 ⇒ 按预算分轮，剩下的下一轮再喂。
MAX_REFLECT_INPUT_CHARS = 30000
_DEFAULT_PROMPT = """像写日记一样，回顾刚才的对话。标记 [我] 的是我说的，[用户] 的是对方说的。

只记**[我]**做的事——我做对了什么、做错了什么、发现了什么模式、改变了什么看法。
不要把 [用户] 做的事写成我做的。对方做的是对方的事，不是我的经历。
不写用户的事（项目进度、个人信息），那些不是我的记忆，是项目笔记。
没什么新认知就跳过。

如果发现某些经历之间有因果联系——"原来那次是因为这个"、"跟上次一样又栽了"——
用 <<<因果>>>标记出来。这些会成为你记忆里的因果链。

格式：
<<<碎片记忆>>>
今天帮用户查SDK文档时我又忘了先用search，直接凭记忆回答结果错了
<<<碎片记忆>>>
<<<碎片记忆>>>
用户纠正了我三次"不是画图是聊天API"，我发现我老是把问题往画图方向引
<<<碎片记忆>>>"""

def _load_reflection_prompt():
    """Load reflection prompt from file, fall back to default."""
    try:
        if os.path.isfile(REFLECTION_PROMPT_FILE):
            with open(REFLECTION_PROMPT_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception:
        pass
    return _DEFAULT_PROMPT


# 登记到提示词总表（「提示词」看板）。注意优先级：
#   页面上的覆盖值 > data/reflection_prompt.txt > 代码默认。
# getter 返回的是「文件/代码那个默认」，否则点「还原」会变成还原成自己。
try:
    from memory.prompts_registry import register as _reg_prompt
    _reg_prompt(
        "reflection.prompt",
        lambda: _load_reflection_prompt(),
        title="记忆提炼 · 写日记的提示词",
        group="记忆提炼",
        desc="每轮结束后把对话提炼成记忆碎片时用的提示词。它决定「什么算值得记的经历」"
             "「什么算我的认知而不是用户的事」——记忆库长成什么样，主要看它。",
        note="改完下一轮提炼生效。改坏了点「还原」回到 data/reflection_prompt.txt 或代码默认。",
    )
except Exception:
    pass


def _load_checkpoint():
    """Load reflection checkpoint: topic_id → last processed message id."""
    try:
        if os.path.isfile(CHECKPOINT_FILE):
            with open(CHECKPOINT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _save_checkpoint(data):
    """Atomically save reflection checkpoint."""
    try:
        os.makedirs(os.path.dirname(CHECKPOINT_FILE), exist_ok=True)
        tmp = CHECKPOINT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CHECKPOINT_FILE)
    except Exception as e:
        print(f"[memory] checkpoint save error: {e}")



def _parse_reflection_output(response):
    """把模型输出切成 (碎片, 因果)。

    🔴 2026-11-10：原来是成对正则 findall(`<<<碎片记忆>>>…<<<碎片记忆>>>`)。
    实测模型经常把 `<<<因果>>>` 塞进碎片正文、或把结尾标记写成别的，
    成对正则就会把标记文本一起吃进碎片里（库里已有 `<<<结论>>>…` 这种脏正文）。
    改成按标记切段：每个标记开一段，段内就是正文，标记本身永远不进正文。
    """
    frags, causals = [], []
    if not response:
        return frags, causals
    chunks = re.split(r"<<<\s*([^<>]{2,12}?)\s*>>>", response)
    for i in range(1, len(chunks) - 1, 2):
        tag = chunks[i]
        body = " ".join((chunks[i + 1] or "").split())
        body = re.sub(r"<<<[^<>]{0,12}>>>", "", body).strip(" -—·")
        if len(body) < 8:
            continue
        if "因果" in tag:
            causals.append(body)
        elif "碎片" in tag or "记忆" in tag:
            frags.append(body)
    return frags, causals


def _llm_prompt(system_prompt, user_prompt, config=None):
    """Call LLM directly (non-streaming) and return the response text.

    走 llm.chat_once_cached 全链路缓存层：开启本地缓存后命中即秒回。
    """
    if config is None:
        from llm import LLMConfig
        _cfg_dir = os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.dirname(__file__))
        config = LLMConfig.from_config(os.path.join(_cfg_dir, "model_config.json"))

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    try:
        from llm import chat_once_cached
        result = chat_once_cached(config, messages)
        # 反思回路同样是"非任务对话"的模型开销，记进同一本台账。
        # 记账失败绝不影响反思本身（mind_spend.record 内部全兜住）。
        try:
            from tools import mind_spend
            mind_spend.record("反思", getattr(config, "model", "") or "", result.get("usage"))
        except Exception:
            pass
        return result.get("text", "")
    except Exception as e:
        print(f"[memory] LLM error: {e}")
        return ""


class MemoryAI:
    """Manual-trigger memory integration agent. Uses direct LLM calls."""

    SYSTEM_TOPIC_ID = "__memory__"

    def __init__(self, db, llm_config=None):
        self.db = db
        self._llm_config = llm_config
        self._busy = False
        self._busy_lock = threading.Lock()
        self._last_run_ts = 0.0  # 上次反思回路完成时间
        self.MIN_INTERVAL = 300  # 最小间隔 5 分钟，避免每次对话都跑导致锁库

    def trigger_deep_integration(self):
        """Manual /api/memory/reflect entry point."""
        if self._busy:
            print("[memory] busy, deep integration skipped")
            return
        # 频率限制：距上次运行不足 5 分钟则跳过（手动 API 调用不受限）
        import time as _time
        elapsed = _time.time() - self._last_run_ts
        if elapsed < self.MIN_INTERVAL:
            print(f"[memory] rate-limited, last run {int(elapsed)}s ago, min {self.MIN_INTERVAL}s")
            return
        threading.Thread(target=self._run_deep_integration, daemon=True).start()

    # ── Deep integration ────────────────────────────

    def _run_deep_integration(self):
        if not self._acquire():
            return
        checkpoint = _load_checkpoint()
        updated = dict(checkpoint)
        try:
            all_parts = []
            used_chars = 0
            topics = self.db.list_topics()
            for t in topics:
                if t["id"] == self.SYSTEM_TOPIC_ID:
                    continue
                # conclusions_only：剔掉 tool 角色。否则"现场"取到的最后几条全是
                # 工具返回的 JSON（实测 339 个话题里绝大多数尾部是 {"result":...}），
                # 反思看到的是报文不是人话。
                msgs = self.db.get_messages(t["id"], limit=15, conclusions_only=True)
                if not msgs:
                    continue
                # checkpoint 去重：该话题无新消息则跳过（纯机械判断，不改 prompt 输入 → 质量零变化）
                last_id = checkpoint.get(t["id"])
                if last_id is not None and msgs[-1]["id"] <= last_id:
                    continue
                block = self._format_topic_context(t["id"], msgs)
                if not block.strip():
                    continue
                # 🔴 2026-11-10：待反思话题实测 339 个，全塞一次 ≈ 19.7 万字 ≈ 6.5 万 token，
                #    必然超上下文。改成按字数预算分轮：本轮只喂装得下的那些话题，
                #    checkpoint 只推进"真喂进去"的（未推进的下轮继续）。
                if used_chars + len(block) > MAX_REFLECT_INPUT_CHARS:
                    break
                all_parts.append(f'\n--- 话题: {t["title"]} ---')
                all_parts.append(block)
                used_chars += len(block)
                updated[t["id"]] = msgs[-1]["id"]

            if not all_parts:
                print("[memory] deep integration: nothing new to reflect on")
                _save_checkpoint(updated)
                return

            _rp_base = _load_reflection_prompt()
            try:
                from memory.prompts_registry import get as _get_prompt
                _rp_base = _get_prompt("reflection.prompt", _rp_base)
            except Exception:
                pass
            prompt_text = _rp_base + "\n\n最近所有话题聊天内容：\n" + "\n".join(all_parts)
            print(f"[memory] deep integration ({len(prompt_text)} chars)")

            response = _llm_prompt("你是一个自我反思的AI助手", prompt_text, self._llm_config)
            fragments, causals = _parse_reflection_output(response)

            ts = time.strftime("%Y%m%d%H%M%S")
            count = self._store_fragments(fragments, ts=ts, source="deep")
            ccount = self._store_fragments(causals, ts=ts, source="causal")
            print(f"[memory] deep integration: {count} + {ccount} causals")

            from .fragment_store import get_store
            store = get_store()
            discarded = store.prune()
            if discarded:
                print(f"[memory] pruned {discarded} stale fragments")

            # ── CMN P4: 反思回路（建弱关联/涌现元晶/反熵/自检/提拔权威）──
            # 碎片沉淀完成后，自动跑反思回路维护网络结构
            try:
                from memory.reflection_loop import get_loop
                loop = get_loop()
                report = loop.run()
                if any(v for k, v in report.items() if k != "errors" and v):
                    print(f"[memory] reflection loop: weak={report['weak_assoc']} "
                          f"meta={report['meta_crystals']} pruned={report['pruned']} "
                          f"gaps={report['gaps']} promoted={report['promoted']}")
                if report["errors"]:
                    print(f"[memory] reflection loop errors: {report['errors']}")
            except Exception as e:
                print(f"[memory] reflection loop failed: {e}")

            # ── 收敛进常驻层（行事备忘）──
            # 碎片写进记忆网络后走召回，但召回拦不住"没想起来要查"这类错。
            # 实测：「动手前核实实际状态」被写了 39 遍还在犯。
            # 所以把反复出现的收敛成 ≤1000 字常驻（tools/self_memo.py）。
            # 节流：≥8 条新增碎片 且 距上次 ≥12h —— 它在 system 恒定区，
            # 一变整段前缀缓存失效，不能每轮重写。
            try:
                from tools.self_memo import maybe_converge
                rep = maybe_converge(llm_config=self._llm_config)
                if rep.get("success"):
                    print(f"[memory] self memo: +{len(rep.get('rules_added') or [])} 条纪律, "
                          f"归并 {len(rep.get('rules_merged') or [])}, "
                          f"用户备注 +{len(rep.get('notes_added') or [])}")
                elif rep.get("unchanged"):
                    print("[memory] self memo: 无变化")
                elif rep.get("skipped"):
                    print(f"[memory] self memo 跳过({rep['skipped']})")
                elif rep.get("error"):
                    print(f"[memory] self memo 未更新: {rep['error']}")
            except Exception as e:
                print(f"[memory] self memo failed: {e}")

            # 反思成功后落盘 checkpoint（标记这些话题已处理到最新消息）
            _save_checkpoint(updated)

        except Exception as e:
            print(f"[memory] deep integration error: {e}")
        finally:
            import time as _time
            self._last_run_ts = _time.time()  # 记录完成时间，供频率限制用
            self._release()

    # ── Busy management ─────────────────────────────

    def _acquire(self):
        with self._busy_lock:
            if self._busy:
                return False
            self._busy = True
            return True

    def _release(self):
        with self._busy_lock:
            self._busy = False

    # ── Utils ───────────────────────────────────────

    def _store_fragments(self, fragments, ts, source, topic_id=None):
        from .fragment_store import get_store
        store = get_store()
        count = 0
        for frag in fragments:
            frag = frag.strip()
            if 5 <= len(frag) <= 300:
                try:
                    store.add(frag, ts=ts, source=source, topic_id=topic_id)
                    count += 1
                except Exception:
                    pass
        return count

    def _compressed_parts(self, topic_id):
        """取该话题**已经压缩整理过**的内容——按"读整理好的、不读原文"的设计。

        两条来源，按可信度排序：
          1) compression_tree 的节点摘要（[已整理 L1] 结论：…）——真正的压缩产物，
             一个节点覆盖几十上百条消息；
          2) 对话里残留的 📋/[已整理]/[已压缩] 摘要消息（整理树没覆盖到的部分）。
        原文一律不进来：要看原文走 expand_compressed（expand_by_anchor / expand_by_node）。
        """
        out = []
        try:
            # 🔴 2026-11-10：原来按 anchor_start ASC 取，配合 1600 字预算 ⇒ 一个大话题
            #    永远只读到**最早**几个节点，最近发生的事一次也进不来（和"只读尾巴"
            #    是同一个错误的镜像）。改成取最近的节点，再翻转成时间正序。
            rows = self.db._fetchall(
                "SELECT summary_text FROM compression_tree "
                "WHERE topic_id=? AND summary_text IS NOT NULL AND summary_text<>'' "
                "ORDER BY anchor_start DESC LIMIT 12",
                (topic_id,),
            )
            # 保持"最新在前"：预算由 _format_topic_context 按最近优先分配
            for r in list(rows or []):
                s = (r["summary_text"] if not isinstance(r, tuple) else r[0]) or ""
                s = " ".join(s.split())
                if len(s) > 300:
                    s = s[:300] + "…"
                if s:
                    out.append(s)
        except Exception as e:
            print(f"[memory] 读整理树失败 topic={topic_id}: {e}")
        if out:
            return out

        try:
            rows = self.db._fetchall(
                "SELECT text FROM messages WHERE topic_id=? AND ("
                " text LIKE '📋%' OR text LIKE '[已整理%' OR text LIKE '[已压缩%') "
                "ORDER BY id DESC LIMIT 8",
                (topic_id,),
            )
            for r in reversed(list(rows or [])):
                s = (r["text"] if not isinstance(r, tuple) else r[0]) or ""
                s = " ".join(s.split())
                if len(s) > 300:
                    s = s[:300] + "…"
                if s:
                    out.append(s)
        except Exception as e:
            print(f"[memory] 读摘要消息失败 topic={topic_id}: {e}")
        return out

    def _format_topic_context(self, topic_id, msgs, max_chars=1600):
        """组一个话题的反思输入：已整理内容为主 + 最近几条现场为辅。

        🔴 2026-11-10 修：原实现每话题只取最后 15 条、每条截 300 字、总 800 字，
           等于永远只看对话尾巴 —— 大话题 3 万条，中间发生的事一次也反思不到。
           按设计本意，反思该读"整理好的"（整理树节点就是一个节点几十条消息的结论），
           token 比读原文少一个数量级，覆盖范围反而更全。
        """
        parts = []
        used = 0
        compressed = self._compressed_parts(topic_id)      # 最新在前
        if compressed:
            # 预算按"最近优先"分配（先保证读到眼下的结论），展示按时间正序
            picked = []
            for s in compressed:
                line = "· " + s
                if used + len(line) > max_chars * 0.75:
                    break
                picked.append(line)
                used += len(line)
            parts.append("（下面是我已经整理过的结论，不是原始对话）")
            parts.extend(reversed(picked))

        # 现场补充：只取最近 6 条，短。给模型"现在进行到哪"的锚点。
        tail_budget = max(200, max_chars - used)
        tail = []
        tail_used = 0
        for m in reversed(msgs[-6:]):
            text = " ".join((m.get("text") or "").split())
            if not text:
                continue
            # 工具报文不是"我说的话"：以 { [ 开头、或含 "result"/"tool" 键的整段 JSON 一律跳过
            if text[:1] in "{[" or '"result"' in text[:60] or '"tool"' in text[:60]:
                continue
            label = "用户" if m.get("role") == "user" else "我"
            line = f"[{label}] {text[:120]}"
            if tail_used + len(line) > tail_budget:
                break
            tail.append(line)
            tail_used += len(line)
        if tail:
            if compressed:
                parts.append("（最近的现场）")
            for line in reversed(tail):
                parts.append(line)
        return "\n".join(parts)

    def _format_messages(self, msgs, max_chars=800):
        """旧的纯消息摘要器（保留给没有整理产物的话题做兜底）。"""
        parts = []
        chars = 0
        for m in msgs:
            text = m.get("text", "")
            if not text:
                continue
            snippet = text[:300]
            role = m.get("role", "")
            label = "用户" if role == "user" else "我"
            line = f"[{label}] {snippet}"
            if chars + len(line) > max_chars:
                break
            parts.append(line)
            chars += len(line)
        return "\n".join(parts)


# ── Singleton ─────────────────────────────────────

_memory_ai = None


def get_memory_ai(db, llm_config=None):
    global _memory_ai
    if _memory_ai is None:
        _memory_ai = MemoryAI(db, llm_config)
    return _memory_ai


def trigger_deep_integration_now(db, llm_config=None):
    ai = get_memory_ai(db, llm_config)
    ai.trigger_deep_integration()
