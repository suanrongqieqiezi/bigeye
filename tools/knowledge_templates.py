#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
知识页体例模板库 —— 管「知识页长什么样」，不管「存到哪」。

为什么要这层：
    2026-11-13 统计 346 条 knowledge，平均 632 字、有标题的 10.4%、
    53% 是「①②③」并列、只有 8.5% 交代了旧说法。
    也就是说：料是有的，骨架没有。模型每次都是「就这个题目聊一段」，
    聊出来的东西换个人读不懂，也接不上后来的人。

    体例不是排版洁癖，是**读者的检索路径**：
      工程日志 → 我要复现/我要判断是不是同一个坑
      教科书   → 我要理解它为什么这样
      工具书   → 我要马上查到那条命令/那个参数
      论文     → 我要看证据够不够，结论能推到哪
      科技报告 → 我要拿这份东西去做决定
    读者不同，节的顺序和必填项就不同。给一份通用骨架，等于谁都不好用。

设计约束（改之前先读）：
  1. 模板只是**建议入口**，`auto` 打分给推荐，模型可显式覆盖 —— 因为
     判定靠字面特征，模型手里有全文，它更清楚这到底是不是一篇故障记录。
  2. 但**写入必须过硬校验**。允许「选错体例」，不允许「没有体例」：
     校验失败一律不落库，返回缺哪几节 + 骨架，让模型重写。
  3. 所有下限都写成常量，别散落在函数里 —— 调阈值要能一眼看见。
"""

import re

# ── 阈值（调参只改这里）─────────────────────────────
MIN_CHARS = {
    "englog": 1500,
    "textbook": 1500,
    "handbook": 900,
    "paper": 1600,
    "report": 1200,
}
MIN_NUMBERS = 3          # 正文里至少出现的数字个数（防通篇定性）
TITLE_MIN, TITLE_MAX = 6, 64
NOTE_MAX_CHARS = 260     # 单条笔记上限（笔记是索引不是章节）


# ── 五个体例 ────────────────────────────────────────
# sections: [(键, 标题写法, 必须交代什么, 禁止什么, 同义词组)]
#   同义词组用于校验：`##` 标题命中任一写法即算这一节存在。
TEMPLATES = {
    "englog": {
        "name": "工程文档（故障诊断 / 变更记录）",
        "when": "有一件具体的事出了岔子或发生了变更，读者要复现、要判断自己是不是同一个坑",
        "sections": [
            ("meta", "文档标识",
             "编号、版本、日期、适用范围（平台/型号/固件版本）。让人知道这份东西对哪个版本有效",
             "别写「本文介绍了…」这类空转场", ("编号", "文档标识", "版本", "适用范围")),
            ("abstract", "摘要",
             "四句话：出了什么问题、根因是什么、怎么处置、影响面多大。200 字内读完能判断要不要往下看",
             "别在摘要里铺排查过程", ("摘要", "概要")),
            ("background", "背景与复现条件",
             "平台型号、软件/固件版本、环境、触发操作序列。要求：别人照着这几行能复现出同样的现象",
             "别写「最近在调试时发现」，要写具体版本和时间", ("背景", "复现", "环境")),
            ("symptom", "现象（只写观测到的事实）",
             "日志原文、错误码、界面表现、时间点。看到什么写什么，推测一律标注「推测」",
             "禁止把推断混进现象；禁止只说「不生效」而不给可判定的表现", ("现象", "表现", "症状")),
            ("triage", "排查过程",
             "按环节推进：每环写「怀疑什么 → 用什么判据 → 实测结果 → 排除还是坐实」。还要写清为什么下一步不是别的方向",
             "禁止只写结论式罗列（「检查了 A、B、C，都没问题」）；每个排除都要有判据", ("排查", "过程", "定位", "分析")),
            ("rootcause", "根因",
             "一句话结论 + 证据链。已证实与未证实分开写；未证实的写「目前证据支持…但未直接验证」",
             "禁止把「最可能」写成「就是」", ("根因", "原因", "结论")),
            ("fix", "处置与验证",
             "改了哪里、怎么改、验证命令与预期输出、失败怎么回滚",
             "禁止只写「已修复」，要给验证判据", ("处置", "修复", "解决", "验证")),
            ("leftover", "遗留与风险",
             "同类问题会不会再发、要监控什么、哪些验证还没做",
             "别写「后续持续关注」这种没有动作的话", ("遗留", "风险", "未解", "待办")),
        ],
        "appendix_hint": "附录放速查表（现象 → 判据 → 结论）、命令、参数对照",
    },
    "textbook": {
        "name": "教科书（原理 / 机制讲解）",
        "when": "读者要理解一套东西为什么这样工作，将来遇到变体能自己推",
        "sections": [
            ("problem", "这一章解决什么问题",
             "读者在什么场景下会需要它。先给动机和场景，再给定义",
             "禁止一上来就下定义或先讲历史", ("解决什么", "问题", "动机", "为什么需要")),
            ("concepts", "前置概念",
             "每个概念一句话定义 + 为什么需要它。只列后面真正用到的，不要名词表",
             "禁止罗列用不上的术语", ("前置", "概念", "术语", "基础")),
            ("mechanism", "工作原理",
             "分步骤：每步写「输入什么 → 内部发生了什么 → 输出什么」。需要时给状态表或时序",
             "禁止用「系统会自动处理」跳过关键步骤", ("原理", "机制", "工作", "流程")),
            ("params", "参数与取值",
             "表格：参数 / 含义 / 单位 / 典型值 / 调大调小的影响。没有参数就写「影响因素」",
             "禁止只写参数名不给量级", ("参数", "取值", "配置", "影响因素")),
            ("limits", "边界与失效",
             "什么条件下这套机制不成立；失效时外部能观察到什么表现",
             "禁止写成「注意使用」这种免责声明", ("边界", "失效", "限制", "局限")),
            ("misread", "常见误解",
             "至少两条：错误说法 → 为什么错 → 正确理解。要来自真实踩坑，不要编",
             "禁止写「很多人以为…其实不是」但不给理由", ("误解", "误区", "常见错误", "易错")),
            ("recap", "小结与自检",
             "3 个能自测是否读懂的问题（附答案要点），外加一段 5 行以内的收束",
             "禁止把前面内容原样重复一遍", ("小结", "自检", "回顾", "总结")),
        ],
        "appendix_hint": "附录可放符号表、推导、扩展阅读",
    },
    "handbook": {
        "name": "工具书（速查 / 参考）",
        "when": "读者已经知道要干什么，只差那条命令、那个参数、那个判据，需要立刻查到",
        "sections": [
            ("scope", "用途与适用边界",
             "能解决什么问题、不能解决什么、对哪个版本有效",
             "禁止写背景故事", ("用途", "适用", "范围")),
            ("index", "索引",
             "表格：我要… → 看哪一节 / 用哪条命令。必须覆盖正文所有条目",
             "禁止索引与正文对不上", ("索引", "目录", "速查", "查找")),
            ("entries", "条目",
             "每条统一结构：名称 / 何时用 / 语法或路径 / 参数 / 输出怎么读 / 常见错误",
             "禁止条目之间格式不一致（有的给命令有的只给描述）", ("条目", "用法", "命令", "操作")),
            ("table", "参数与错误对照",
             "表格：名称 / 含义 / 默认值 / 备注。错误码要给「出现它说明什么」而不是只给码",
             "禁止只贴表格不解释取值含义", ("参数", "对照", "错误码", "状态码")),
            ("related", "相关条目",
             "容易一起用错的相邻条目，写清区别",
             "", ("相关", "参见", "延伸")),
        ],
        "appendix_hint": "整篇都可以是表格，但每条要有「什么时候用它」",
    },
    "paper": {
        "name": "论文（研究 / 对比论证）",
        "when": "有假设、有对照、有量化结果，结论的强度需要被检验",
        "sections": [
            ("abstract", "摘要",
             "问题、方法、关键数字结论。200 字内，数字必须是正文出现过的",
             "禁止摘要里出现正文没有的数字", ("摘要", "概要")),
            ("motivation", "问题与动机",
             "要回答的具体问题是什么，为什么现有做法不够",
             "禁止把综述写成背景介绍", ("问题", "动机", "背景", "引言")),
            ("related", "既有做法与不足",
             "别人/以前的方案是什么，在什么条件下失效。要具体到做法，不是「有研究表明」",
             "", ("既有", "相关", "现状", "先前")),
            ("method", "方法（可复现）",
             "样本量、口径、参数、对照组怎么设。要求：换个人照这几段能重跑一遍",
             "禁止只写「进行了实验」而不给样本与口径", ("方法", "实验", "设置", "数据")),
            ("result", "结果",
             "表格 + 定量。每个数字标样本量；差异要给出量级而不是「明显更好」",
             "禁止用「大幅提升」代替倍数", ("结果", "数据", "效果")),
            ("discussion", "讨论",
             "为什么会这样、边界条件、什么情况下结论会翻转、这次实验哪里不够硬",
             "禁止只夸不提局限", ("讨论", "分析", "局限", "效度")),
            ("conclusion", "结论",
             "能直接搬去用的那几条，每条都要能追回上面的数字",
             "禁止出现正文没支撑的新结论", ("结论",)),
        ],
        "appendix_hint": "参考文献 / 原始数据表放附录",
    },
    "report": {
        "name": "科技报告（项目级评估 / 结论建议）",
        "when": "要给一个决策提供依据：现状是什么、证据够不够、建议做什么（GB/T 7713.3 体例）",
        "sections": [
            ("meta", "报告标识",
             "题名、编号、日期、编制、版本",
             "禁止缺编号与日期", ("编号", "报告标识", "版本")),
            ("abstract", "摘要",
             "300~600 字：背景一句、做了什么、结论几条、建议一句。附关键词 3~8 个",
             "禁止摘要写成目录", ("摘要", "概要")),
            ("intro", "引言",
             "背景、目标、范围（含「本报告不涉及…」），让读者知道边界在哪",
             "禁止把范围写成愿望清单", ("引言", "背景", "目标", "范围")),
            ("method", "方法与过程",
             "用了什么手段、样本/现场是什么、口径怎么定",
             "", ("方法", "过程", "手段")),
            ("result", "结果与分析",
             "分点给结论，每条后面跟证据（数字、日志、对比）",
             "禁止结论与证据分离到两节", ("结果", "分析", "现状")),
            ("conclusion", "结论",
             "能站住的判断，标明证据强度（已证实/倾向/未验证）",
             "禁止把推测写进结论", ("结论",)),
            ("advice", "建议",
             "每条建议要有：做什么、谁做、做完怎么算成功",
             "禁止「加强」「重视」「持续优化」这类没有动作的词", ("建议", "对策", "下一步")),
        ],
        "appendix_hint": "附录放原始数据、清单、术语表",
    },
}

TEMPLATE_IDS = tuple(TEMPLATES.keys())

# ── auto 判定：字面信号打分 ─────────────────────────
# 只做「推荐」，不锁死。命中词要能被解释（返回给模型看，它才知道该不该覆盖）。
SIGNALS = {
    "englog": {
        "报错": 3, "失败": 2, "不生效": 3, "复现": 3, "错误码": 3, "ERR_": 3,
        "crash": 2, "日志": 2, "排查": 3, "现象": 2, "回滚": 2, "修复": 2,
        "版本": 1, "固件": 2, "坑": 1, "故障": 3, "为什么不行": 3, "没反应": 2,
    },
    "textbook": {
        "原理": 3, "机制": 3, "为什么": 2, "如何工作": 3, "流程": 2, "协议": 2,
        "概念": 2, "本质": 2, "入门": 2, "理解": 1, "怎么实现": 3, "结构": 1,
        "是什么": 2, "区别": 1, "演进": 2, "设计": 1,
    },
    "handbook": {
        "速查": 3, "对照表": 3, "参数": 2, "命令": 2, "语法": 2, "有哪些": 2,
        "怎么用": 2, "手册": 3, "配置项": 2, "接口": 1, "路径": 1, "默认值": 2,
    },
    "paper": {
        "实验": 3, "对比": 3, "评测": 3, "样本": 3, "指标": 2, "显著": 2,
        "假设": 2, "优于": 2, "基线": 2, "命中率": 3, "准确率": 3, "实测": 2,
        "验证了": 2, "数据": 1, "分布": 2,
    },
    "report": {
        "评估": 3, "方案": 2, "立项": 3, "建议": 2, "汇报": 3, "总结": 1,
        "目标": 1, "范围": 1, "决策": 2, "现状": 2, "规划": 2,
    },
}
# 结构信号：错误码/十六进制 → englog；表格 → handbook
_STRUCT = [
    (r"\bERR_[A-Z_]+\b", "englog", 6),
    (r"\b0x[0-9A-Fa-f]{2,}\b", "englog", 4),
    (r"\b(v|V)\d+\.\d+\b", "englog", 2),
    (r"^\|\s*.+\|\s*$", "handbook", 3),
    (r"\b\d{2,}\s*(次|条|个|对|组|%|倍)\b", "paper", 3),
]


def score_template(topic="", text=""):
    """按字面信号给五个体例打分。返回 (推荐id, 全部得分, 命中证据)。

    刻意做得笨：可解释 > 精准。判错了模型一眼能看出该换哪个，
    因为它手上有全文，而这里只有字面。
    """
    blob = f"{topic}\n{text}"
    scores = {tid: 0 for tid in TEMPLATE_IDS}
    hits = {tid: [] for tid in TEMPLATE_IDS}
    for tid, table in SIGNALS.items():
        for kw, w in table.items():
            c = blob.count(kw)
            if c:
                scores[tid] += w * min(c, 3)   # 同一个词刷屏不再加权
                hits[tid].append(f"{kw}×{c}")
    for pat, tid, w in _STRUCT:
        n = len(re.findall(pat, blob, re.MULTILINE))
        if n:
            scores[tid] += w * min(n, 3)
            hits[tid].append(f"{pat}×{n}")
    # 兜底：一句没命中的，按「评估/结论」给 report —— 至少有个骨架
    best = max(scores.items(), key=lambda kv: (kv[1], -TEMPLATE_IDS.index(kv[0])))
    if best[1] == 0:
        return "report", scores, {"report": ["无字面信号，按报告体例兜底"]}
    return best[0], scores, hits


def _semantic_sections(tid):
    """返回 [(同义词组, 标题, must, ban)]，跳过 meta 这种可选节。"""
    out = []
    for key, title, must, ban, syn in TEMPLATES[tid]["sections"]:
        out.append((syn, title, must, ban))
    return out


def render_skeleton(tid, topic="", reason=None):
    """生成给模型看的骨架说明书。这是「写作指令」，不是空模板。"""
    t = TEMPLATES.get(tid)
    if not t:
        return f"未知体例：{tid}，可选 {', '.join(TEMPLATE_IDS)}"
    lines = []
    lines.append(f"## 体例：{t['name']}　（{tid}）")
    lines.append(f"适用：{t['when']}")
    if reason:
        lines.append(f"为什么是它：{reason}")
    lines.append("")
    lines.append(f"# {topic or '（题名：对象 + 这件事的定性，写成名词短语，不要写成一句话）'}")
    lines.append(f"> 编号 / 版本 / 日期 / 适用范围 —— 按 {tid} 要求补全")
    for key, title, must, ban, syn in t["sections"]:
        if key == "meta":
            continue
        lines.append("")
        lines.append(f"## {title}")
        lines.append(f"- 必须：{must}")
        if ban:
            lines.append(f"- 禁止：{ban}")
    lines.append("")
    lines.append(f"附录：{t['appendix_hint']}")
    lines.append("")
    lines.append(
        f"硬约束：正文 ≥ {MIN_CHARS[tid]} 字、含 ≥ {MIN_NUMBERS} 个具体数字；"
        "每一节都要有可被检验的内容（路径/命令/版本/数字/日志原文），"
        "写不出就说明这节该合并——但**不许用套话填**。")
    return "\n".join(lines)


def _headings(text):
    """提取 1~3 级标题：[(level, 标题文本, 起, 止)]。"""
    out = []
    for m in re.finditer(r"^(#{1,3})\s*(.+?)\s*$", text, re.MULTILINE):
        out.append((len(m.group(1)), m.group(2).strip(), m.start(), m.end()))
    return out


def validate(tid, text, topic=""):
    """结构校验。返回 dict：ok / missing / warns / stats。

    这是闸门：不通过就不许落库。宁可让模型重写一次，
    也不要让一条「没骨架的知识」混进检索池 —— 它会被反复召回，污染很久。
    """
    t = TEMPLATES.get(tid)
    if not t:
        return {"ok": False, "missing": [f"未知体例 {tid}"], "warns": [], "stats": {}}

    text = (text or "").strip()
    heads = _headings(text)
    # 正文中间再冒出 H1 的多半是误写（实测：一行 `# 9378 #9449 #9510 …` 的 issue id 列表
    # 被当成一级标题，把紧邻的「附录 C」判成了空节）。只认第一个 H1 作题名。
    if heads and heads[0][0] == 1:
        heads = [heads[0]] + [h for h in heads[1:] if h[0] != 1]
    else:
        heads = [h for h in heads if h[0] != 1]
    head_titles = [h[1] for h in heads]
    missing, warns = [], []

    # 1. 标题
    h1 = [h for h in heads if h[0] == 1]
    title = h1[0][1] if h1 else ""
    if not title:
        missing.append("缺一级标题（`# 题名`）")
    elif not (TITLE_MIN <= len(title) <= TITLE_MAX):
        warns.append(f"题名长度 {len(title)}，建议 {TITLE_MIN}~{TITLE_MAX} 字的正式名词短语")

    # 2. 必备节（同义词组命中任一即可）
    head_blob = "\n".join(head_titles)
    # 题名下方的题名页区（编号/版本/日期写在 `>` 引用行里是正规做法，不强制做成小节）
    front = text[:600]
    for key, sec_title, must, ban, syn in t["sections"]:
        if any(w in head_blob for w in syn):
            continue
        if key == "meta" and any(w in front for w in syn):
            continue
        missing.append(f"缺「{sec_title}」一节（标题里要出现：{'/'.join(syn[:3])}）")

    # 3. 体量
    n = len(text)
    floor = MIN_CHARS[tid]
    if n < floor:
        missing.append(f"正文 {n} 字，低于 {tid} 体例下限 {floor} 字")

    # 4. 数字密度（防通篇定性）
    nums = re.findall(r"\d+(?:[.,]\d+)?", text)
    if len(nums) < MIN_NUMBERS:
        missing.append(f"全篇只有 {len(nums)} 个数字，低于 {MIN_NUMBERS} —— 知识页要有可核对的事实")

    # 5. 复读检测：同一行重复 3 次以上（AI 灌水常见形态）
    lines = [x.strip() for x in text.split("\n") if len(x.strip()) > 12]
    if lines:
        dup = max(lines.count(x) for x in set(lines))
        if dup >= 3:
            warns.append(f"有 {dup} 行完全重复，疑似灌水")

    # 6. 空节检测：某节标题后、到下一个**同级或更高级**标题之前没有任何内容。
    #    （下级标题紧跟上面是正常的章节结构，不能算空节 —— 第一版就这么误报了一整页）
    for i, (lvl, ttl, _s, e) in enumerate(heads):
        nxt = None
        for j in range(i + 1, len(heads)):
            if heads[j][0] <= lvl:
                nxt = heads[j]
                break
        body_end = nxt[2] if nxt else len(text)
        if not text[e:body_end].strip():
            warns.append(f"「{ttl[:20]}」下面没有内容")

    return {
        "ok": not missing,
        "missing": missing,
        "warns": warns,
        "stats": {"chars": n, "sections": len(heads), "numbers": len(nums),
                  "title": title},
    }


def normalize_notes(notes):
    """把 notes 统一成 [{'anchor','text','tags'}]，并做长度裁剪。

    模型可能传字符串数组、也可能传 dict；两种都收。
    """
    out = []
    if not notes:
        return out
    if isinstance(notes, (str, dict)):
        notes = [notes]
    for i, item in enumerate(notes):
        if isinstance(item, str):
            txt, anchor, tags = item.strip(), "", ""
        elif isinstance(item, dict):
            txt = str(item.get("text") or item.get("note") or "").strip()
            anchor = str(item.get("anchor") or item.get("section") or "").strip()
            tags = item.get("tags") or ""
            if isinstance(tags, (list, tuple)):
                tags = ",".join(str(x).strip() for x in tags if str(x).strip())
            else:
                tags = str(tags).strip()
        else:
            continue
        if not txt:
            continue
        if len(txt) > NOTE_MAX_CHARS:
            txt = txt[:NOTE_MAX_CHARS].rstrip() + "…"
        out.append({"anchor": anchor or f"§{i+1}", "text": txt, "tags": tags})
    return out
