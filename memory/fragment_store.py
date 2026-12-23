#!/usr/bin/env python3
"""
Fragment memory store — autobiographical memory fragments with:

  v4.0 L3 enhanced features:
  - 5-factor recall: recency × relevance × importance × weight × entity_match
  - MMR deduplication (λ=0.7)
  - Core ↔ archival bidirectional management (no hard cap)
  - importance ≥ 7 fragments are pinned (never decay)
  - Causal neighbor propagation (one hop, confidence ≥ 0.8)
  - Epistemic classification (experience / world / opinion)
  - Entity tagging for filtered recall
  - sqlite-vec KNN acceleration if available

Design matches: 自传体记忆系统完整实现计划.md §3.1, §5.1, §5.4
"""
import json
import math
import os
import re
import sys
import sqlite3
import time

from .embedder import embed, cosine_sim, EMBEDDING_DIM
from .vec_index import VecIndex
from .write_ledger import (led_committed, led_short_circuit, led_error,
                           get_ledger, COMMITTED, SHORT_CIRCUIT, ERROR)

# ── Constants ──────────────────────────────────────
WEIGHT_DEFAULT = 1.0
WEIGHT_REINFORCE = 0.5    # sim > 0.85
WEIGHT_BOOST = 0.2        # sim > 0.70
WEIGHT_CAP = 3.0
DECAY_HALF_LIFE_DAYS = 30
DECAY_FLOOR = 0.3

# 中文 3 字片段里含这些字就丢：它们把「你自己/我之前/说的是」这类噪声片段
# 带进词面通道。🔴 刻意**不含** 上下里能会对要，那些字常出现在实词里
# （上限/下限/能力/对手/重要），滤掉会把真记号一起杀了。
_CN_STOP_CHARS = set("的了是我你他她它们这那有在就都也还很吗呢吧啊呀个把被给让"
                     "什么怎样时候说想好又再才只过着得之地")

RECALL_TOP_K = 5
RECALL_THRESHOLD = 0.5

# 跨话题约束的"字面相关"门控：这些 2-gram 太泛，命中它们不算相关
_SCOPE_STOP_GRAMS = {
    "这个", "那个", "什么", "怎么", "可以", "一个", "我们", "你们", "他们",
    "就是", "不是", "没有", "现在", "这样", "那样", "时候", "因为", "所以",
    "但是", "如果", "已经", "还是", "知道", "觉得", "需要", "应该", "不要",
    "必须", "一律", "别的", "怎么", "为什", "么说", "说什",
}

# relevance 硬门槛：cosine 相似度低于此值直接淘汰，不被 importance/weight 救回
RELEVANCE_HARD_FLOOR = 0.30

# ── 自适应相关性门控（2026-11-10 立）──────────────────────────────
# 背景：RELEVANCE_HARD_FLOOR=0.30 从来没起过作用。实测 BGE-small-zh 上
#   「设备连不上怎么办」对「爬虫技能没想起来用」「公司防火墙封 443」的相似度
#   是 0.62/0.60 —— 完全不相关也能到 0.6，任何绝对阈值都分不开 0.60 与 0.75。
# 办法：拿本查询自己最好的那批当参照系，要求候选比它高出一个身位。
#   有真命中的查询 max-med = 0.128~0.187；全噪声的查询 0.063~0.101（6 条查询全分开）。
#   ABS_GATE 是兜底：本查询最好的一批都只有 0.59（明显没有相关知识），那就一条都别给。
RELEVANCE_ABS_GATE = 0.60
RELEVANCE_MEDIAN_MARGIN = 0.115

# 路标（breadcrumb）：只告诉模型"这里有东西可挖"，不塞正文、不占名额。
# 🔴 判据是主题词的 IDF 加权和，不是余弦 —— 实测余弦判据 12 条真实查询命中 0 条。
# 阈值含义：单命中一个高信息量词（如「杰理」「OTA」）就够；只共享「代码」「设备」
# 这类泛词则达不到 —— 见 breadcrumb() 的实现注释。
CRUMB_MIN_IDF = 1.2
# 2026-10-15 调参实验：0.70 → 0.90
#   实验：同一候选池、只换 MMR λ、153 正样本 + 228 负样本，生产口径
#   (top_k=15, th=0.35, 同topic≤2, 取前5)
#     λ=0.70 → 注入命中 68.6%   重复对 0.7%
#     λ=0.85 → 75.8%            0.8%
#     λ=0.90 → 77.1% (118/153)  1.1%   ← 取这个（+8.5pt，重复仍可忽略）
#     λ=1.00 → 77.1%            1.8%   （同分但更易推重复内容）
#   负样本误召全程 0.00%（0/228），调高 λ 不引入误推
#   平均注入字数 681 → 819（+20%），换来的是命中率 +8.5pt
# MMR 的多样性惩罚从 0.30 降到 0.10：语义准度远重于门户去重，
# 但保留 0.10 而非归零，避免 5 条名额被互近重复内容吃掉。
MMR_LAMBDA = 0.90

# 稀有词（_rare）每命中一个的综合分加成。见 recall() 里那处注释：
# 2026-11-24 之前排序用裸 cosine，这个系数只影响"过不过门"，名次上等于没生效。
LEX_BONUS_STEP = 0.06

# ── 上文通道（2026-11-24）────────────────────────────────────────
# recall(context_hint=…) 时，候选的相关性取 max(本句余弦, HINT_WEIGHT × 上文余弦)。
# 为什么要乘系数而不是直接取 max：上文是"同一话题的上一轮"，它与目标条目的
# 相似度天然比本句更泛。0.93 的含义是"上文可以替本句赢，但要明显更强才算"。
# 只影响 relevance，不影响门槛口径（门槛仍按本句分布算 med）。
# 上文通道的启用条件（见 recall() 里 _use_hint 的注释）。
# 0.635 的依据：BGE-small-zh 中文的噪声地板 0.55~0.62，真命中 0.72+；
# 实测病例五句里，「你忘了」0.588 / 「只训练1B」0.628 属前者，
# 「蜂群的源码」（本句自己能查到，第 1 名）0.640 —— 卡在 0.635 上方。
HINT_TRIGGER_SIM = 0.635

# "没落地的指代"：句子在指一样它自己没说出来的东西。
# 🔴 只收**指事**的说法，别把裸的「这个/那个」收进来 ——
#    「我这个系统根本就没记起来」里的「这个」是有指代对象的。
_UNRESOLVED_REF = re.compile(
    r"那件事|这件事|那个事|这个事|那事儿|这事儿"
    r"|那个方案|这个方案|那个思路|这个思路|那个方向|这个方向"
    r"|跟你吵的|跟你说(过)?的|我之前说|我上次说|你忘了|还记得"
    r"|不是说(过)?吗|前面的结论")

HINT_WEIGHT = 0.93

# ── 版本链（supersede）──────────────────────────────────────────
# 相似度 > SUPERSEDE_SIM 且**文本不同** ⇒ 不是重复，是同一事实的新版本：
# 旧条标 superseded_by=<新条 id> 后雪藏（不删、不改正文、不动向量），新条入库。
# 文本完全相同才是真重复，仍走 reinforce 加权重。
#
# 为什么 0.85 是对的（2026-11-10 在 323 条 knowledge 上实测）：
#   同一教训的 5 个改写版 → 0.878 / 0.915 / 0.936 / 0.936 / 0.942  ✅ 全部抓到
#   同类但不同的病（edit_file 四种坑）→ 0.553 / 0.567 / 0.573 / 0.617  ✅ 不误合
# 间隔很干净，不需要调。注意它抓不住"结论被推翻"（「推 ota.bin」vs「推 ufw」
# 只有 0.5~0.7）—— 那类必须靠 retract() 显式作废。
SUPERSEDE_SIM = 0.85

# v4.0 enhanced constants
IMPORTANCE_PIN_THRESHOLD = 7.0
ACTIVE_RECENCY_DAYS = 30
ENTITY_BONUS = 1.5
TOPIC_BONUS_SAME = 1.2   # 碎片归属当前任务：轻度提升
TOPIC_BONUS_OTHER = 0.85 # 碎片归属其他任务：降权，防跨任务碎片涌入（2026-09-04 串台修复）
RECALL_ARCHIVE_TOP_K = 5
RECALL_ARCHIVE_THRESHOLD = 0.4
CAUSAL_PROPAGATION_MIN_CONFIDENCE = 0.8
# 一跳扩散限额：注入 5 条里最多 1 条来自扩散。
# 链长误差 0.9^n（3 跳 73%、5 跳 59%），不允许放开。
CAUSAL_PROPAGATION_MAX = 1

# ── 顺藤摸瓜（图扩展，2026-11-13）───────────────────────────────
# 只走 note_of 这种结构确定的关系，不走 similar。
# 限额 3：笔记的定位是"这一页里的那一段"，端出三四段还不够回答一个问题；
# 再多就说明这个问法该直接读整页。少而准 > 多而糊。
GRAPH_EXPAND_MAX = 3
# 非同节兄弟的余弦下限。BGE 中文噪声地板 0.55~0.62，
# 同一本书里的不同节天然不像（实测 §4.2 体积 ↔ §4.2 子包 0.62），
# 所以同节走结构判据（+2.0），其余要到 0.66 才端。
NOTE_SIBLING_MIN_SIM = 0.66

# ── 归档碎片召回（2026-10-14 修复，源自克隆体门卫任务）──────────
# 被 story 吸收的 core 碎片会置 dirty=0 归档。但这类碎片是"事件之后的反思叙事"，
# 恰恰是用户抱怨"你又忘了"时最该被推的那一类。原实现全链路硬筛 dirty=1，
# 导致它们结构不可达（离线回放实测占失命中因的 57.5%）。
# 改为：dirty=1，或 dirty=0 但父 story 仍活着（内容已被上层晶体吸收，非真删除）。
INCLUDE_ARCHIVED = True
ARCHIVED_ALIVE_PARENT_SQL = (
    "{a}.dirty=0 AND {a}.crystal_parent_id IS NOT NULL "
    "AND EXISTS (SELECT 1 FROM memory_fragments p "
    "            WHERE p.id = CAST({a}.crystal_parent_id AS INTEGER) "
    "            AND p.dirty=1)"
)


def _reachable_pred(alias="f"):
    """召回域谓词：默认含"被活 story 吸收的归档碎片"，但**永不含已作废的**。

    🔴 2026-10-28 加 refuted 过滤（蓝牙控制器任务的脑雾根因）：
    用户 10-26 明确「没有物理串口」后，模型把那条记忆的正文改写成
    「【已作废…】这条是错的：…」。改正文 = 连 embedding 一起改，
    于是 add() 的近重复保护（sim>0.85 → 不新增）失去了比对面 ——
    10-28 压缩管线把同一段原始对话又沉淀了一次，存成 id=13260 的
    555 字「串口 PA00 / 1000000 波特率 / CH340 接线」原稿。
    作废声明（118 字）和原始内容（555 字）并存，后者与"怎么观察设备"
    这类问题更相似，赢下召回 → 模型又一次去问串口。

    所以作废必须是**状态**（epistemic='refuted'，正文与向量都不动），
    由这个谓词统一从三条召回路径（候选池 / vec 索引重建 / 因果邻居）摘掉。
    """
    base = ("({a}.dirty=1 OR ({ap}))".format(
                a=alias, ap=ARCHIVED_ALIVE_PARENT_SQL.format(a=alias))
            if INCLUDE_ARCHIVED else "{a}.dirty=1".format(a=alias))
    return ("({base} AND COALESCE({a}.epistemic,'') <> 'refuted'"
            " AND COALESCE({a}.superseded_by,'') = '')").format(
        base=base, a=alias)


# 候选池：KNN 预筛条数 = max(top_k × MULT, MIN)。
# 原为 top_k*4（top_k=15 → 60），实测目标碎片仅 29.6% 落在池内。
CANDIDATE_POOL_MULT = 20
CANDIDATE_POOL_MIN = 400

# ── 打分公式（2026-10-14 修复，源自克隆体门卫任务）──────────────
# 原为六项乘性乘积 + 绝对阈值。实测：recency 有地板 0.3、importance 默认 0.5，
# 两者都是"恒久下跌因子"（大多数碎片就是 importance=5、就会变老），一律 <1，
# 把乘积天然压到远低于 1 的量纲，而阈值却是绝对数 0.35。
# 结果：152/381 条样本 relevance 中位 0.681（高度相关）却算得综合分 0.115，差 5.9 倍。
# → "越老越忘"不是权重没调好，是数学必然。
#
# 改为几何平均 + relevance 主导：rel/rec/imp/wt 都是 <=1 的量，几何平均保持
# relevance 的量纲，不会因项数多而天然变小。recency/importance 降为微调项。
# 回退开关：SCORING_MODE = "product"。
SCORING_MODE = "geo_rel_dominant"   # "product"(旧) | "geo_rel_dominant"(新)
SCORE_W_RELEVANCE = 0.70
SCORE_W_RECENCY = 0.10
SCORE_W_IMPORTANCE = 0.10
SCORE_W_WEIGHT = 0.10
SCORE_RECALL_THRESHOLD = 0.50       # geo 模式下的推荐阈值（与 RECALL_THRESHOLD 同为 0.5）

FRAGMENT_MIN_CHARS = 1


def _get_db_path():
    MEMORY_DIR = os.path.dirname(os.path.abspath(__file__))
    ROOT_DIR = os.path.dirname(MEMORY_DIR)
    if getattr(sys, 'frozen', False):
        return os.path.join(os.path.dirname(sys.executable), "data", "chat.db")
    return os.path.join(ROOT_DIR, "data", "chat.db")


SCHEMA_FRAGMENTS = """
CREATE TABLE IF NOT EXISTS memory_fragments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    text            TEXT NOT NULL,
    ts              TEXT NOT NULL,
    embedding       TEXT NOT NULL DEFAULT '[]',
    weight          REAL NOT NULL DEFAULT 1.0,
    recall_count    INTEGER NOT NULL DEFAULT 0,
    last_recalled   REAL,
    created_at      REAL NOT NULL,
    source          TEXT DEFAULT 'reflection',
    topic_id        TEXT DEFAULT NULL,
    user_tag        TEXT DEFAULT NULL,
    parent_id       INTEGER DEFAULT NULL,
    link_type       TEXT DEFAULT NULL,
    tags            TEXT DEFAULT '',
    dirty           INTEGER NOT NULL DEFAULT 1,
    -- v4.0 L3 enhanced fields
    importance      REAL NOT NULL DEFAULT 5.0,
    layer           TEXT NOT NULL DEFAULT 'core',
    entity_ids      TEXT DEFAULT NULL,
    summary_hash    TEXT DEFAULT NULL,
    raw_count       INTEGER NOT NULL DEFAULT 1,
    epistemic       TEXT NOT NULL DEFAULT 'experience',
    -- CMN fields (P0): crystal memory network support
    crystal_parent_id   TEXT DEFAULT NULL,      -- 派生它的上层晶体 id（思维血统）
    raw_source_id       TEXT DEFAULT NULL,      -- 原始素材 id（文件切片/工具输出原文）
    authority_level     INTEGER NOT NULL DEFAULT 0,  -- 0=普通, 1=权威
    confidence_decay    REAL NOT NULL DEFAULT 1.0,  -- 置信度衰减信号 0.0~1.0
    last_hash_verified_at REAL DEFAULT NULL,    -- 最后一次 hash 验证时间戳
    node_type           TEXT NOT NULL DEFAULT 'self',  -- 'self'=自传晶体, 'file'=文件晶体
    -- 版本链（supersede）：本条的"新版本"是谁。NULL=我是链尾（活行）。
    -- 旧条永不删除、不改正文，只标这里；召回谓词一律要求 superseded_by 为空。
    superseded_by       TEXT DEFAULT NULL,
    superseded_at       REAL DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_fragments_weight ON memory_fragments(weight DESC);
CREATE INDEX IF NOT EXISTS idx_fragments_recalled ON memory_fragments(last_recalled);
CREATE INDEX IF NOT EXISTS idx_fragments_dirty ON memory_fragments(dirty);
CREATE INDEX IF NOT EXISTS idx_fragments_layer ON memory_fragments(layer);
CREATE INDEX IF NOT EXISTS idx_fragments_importance ON memory_fragments(importance DESC);
CREATE INDEX IF NOT EXISTS idx_fragments_epistemic ON memory_fragments(epistemic);
CREATE INDEX IF NOT EXISTS idx_fragments_node_type ON memory_fragments(node_type);
CREATE INDEX IF NOT EXISTS idx_fragments_authority ON memory_fragments(authority_level);
CREATE INDEX IF NOT EXISTS idx_fragments_crystal_parent ON memory_fragments(crystal_parent_id);
CREATE INDEX IF NOT EXISTS idx_fragments_superseded ON memory_fragments(superseded_by);
"""

SCHEMA_ARCHIVE = """
CREATE TABLE IF NOT EXISTS memory_archive (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fragment_id     INTEGER NOT NULL,
    text            TEXT NOT NULL,
    ts              TEXT NOT NULL,
    embedding       TEXT NOT NULL DEFAULT '[]',
    importance      REAL NOT NULL DEFAULT 5.0,
    entity_ids      TEXT DEFAULT NULL,
    archived_at     REAL NOT NULL,
    source          TEXT DEFAULT 'decay'
);
CREATE INDEX IF NOT EXISTS idx_archive_entity ON memory_archive(entity_ids);
CREATE INDEX IF NOT EXISTS idx_archive_ts ON memory_archive(ts);
CREATE INDEX IF NOT EXISTS idx_archive_importance ON memory_archive(importance DESC);
CREATE INDEX IF NOT EXISTS idx_archive_fragment ON memory_archive(fragment_id);
"""

SCHEMA_LINKS = """
CREATE TABLE IF NOT EXISTS memory_links (
    from_id     INTEGER NOT NULL,
    to_id       INTEGER NOT NULL,
    link_type   TEXT NOT NULL DEFAULT 'similar',
    weight      REAL NOT NULL DEFAULT 1.0,
    created_at  REAL NOT NULL,
    PRIMARY KEY (from_id, to_id),
    FOREIGN KEY (from_id) REFERENCES memory_fragments(id),
    FOREIGN KEY (to_id) REFERENCES memory_fragments(id)
);
CREATE INDEX IF NOT EXISTS idx_links_from ON memory_links(from_id);
CREATE INDEX IF NOT EXISTS idx_links_to ON memory_links(to_id);
"""

SCHEMA_REFLECTION_LOG = """
CREATE TABLE IF NOT EXISTS memory_reflection_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at    REAL NOT NULL,
    topic_ids       TEXT,
    input_chars     INTEGER DEFAULT 0,
    output_fragments INTEGER DEFAULT 0,
    cost_usd        REAL DEFAULT 0.0
);
"""

FULL_SCHEMA = SCHEMA_FRAGMENTS + SCHEMA_ARCHIVE + SCHEMA_LINKS + SCHEMA_REFLECTION_LOG


# ── FragmentStore ──────────────────────────────────

# ── 归属判据：字面证据（2026-11-14 实测后新增） ──────────────────
# 为什么要有这个：中文 embedding 在本语料上噪声地板极高（无关内容余弦
# p50=0.791），单靠阈值分不开「真相关」和「都在说技术」。而真正同主题
# 的两段话几乎一定共享标识符（16387 / VM_LEN / ERR_CRCCMP / 908K），
# 或用同样的四个字以上说法（"版本号不生效"）。所以判据改成
# 「字面证据 + 相似度」双条件，宁可少连，也不错连。
_ASCII_TOKEN_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]{2,}')
_CJK_RUN_RE = re.compile(r'[\u4e00-\u9fff]{3,}')
_EN_STOP = frozenset("""
the and for with from that this these those not are was were been being
can could should would will shall may might must have has had does did done
true false none null self cls args kwargs print return import class def
int str list dict set len range type object value key name text file path
""".split())
# 含这些字的汉字三元组一律丢弃：它们是句法胶水，不是内容
_CJK_GLUE = set("的了是在和与也就都而及其这那什么怎样为可你他她它们有没有不会要把被给对从到过还又很太最更再")


def _evidence_tokens(text):
    """抽出字面证据，返回 (strong, weak)。

    strong：罕见 ASCII 标识符（含数字 / 含下划线 / 长度 ≥ 7）
            —— 16387、VM_LEN、ERR_CRCCMP、908K、pack_ota
            「含数字」是关键：自然语言里几乎不会凭空出现 16387。
    weak  ：汉字三元组，剔除含虚词字的（"版本号" 留，"号为什" 丢）。
    """
    text = text or ""
    strong = set()
    for m in _ASCII_TOKEN_RE.findall(text):
        low = m.lower()
        if low in _EN_STOP:
            continue
        if any(ch.isdigit() for ch in m) or "_" in m or len(m) >= 7:
            strong.add(low)
    weak = set()
    for run in _CJK_RUN_RE.findall(text):
        for i in range(len(run) - 2):
            tri = run[i:i + 3]
            if any(ch in _CJK_GLUE for ch in tri):
                continue
            weak.add(tri)
    return strong, weak


class FragmentStore:
    def __init__(self, db_path=None):
        self.db_path = db_path or _get_db_path()
        # 已解析向量的记忆表：id → 归一化后的 np.float32 向量。
        # 16k 条 × 512 维 float32 ≈ 32MB；不缓存则是每条查询 400 次 json.loads
        # （实测单次 recall 2.2s，几乎全花在这里）。
        self._emb_memo = {}
        self._ensure_schema()
        # v4.0: sqlite-vec KNN acceleration (graceful fallback to brute-force scan)
        self.vec_index = VecIndex(self.db_path)
        self._vec_table = "idx_fragments"
        self.vec_index.ensure_table(self._vec_table, EMBEDDING_DIM)

    def _ensure_schema(self):
        conn = sqlite3.connect(self.db_path)
        try:
            # Step 1: Create tables (IF NOT EXISTS so existing tables are left alone)
            # Separate table creation from index creation, because old tables may
            # not have v4.0 columns that indexes reference.
            _table_schemas = [
                "CREATE TABLE IF NOT EXISTS memory_fragments ("
                "    id              INTEGER PRIMARY KEY AUTOINCREMENT,"
                "    text            TEXT NOT NULL,"
                "    ts              TEXT NOT NULL,"
                "    embedding       TEXT NOT NULL DEFAULT '[]',"
                "    weight          REAL NOT NULL DEFAULT 1.0,"
                "    recall_count    INTEGER NOT NULL DEFAULT 0,"
                "    last_recalled   REAL,"
                "    created_at      REAL NOT NULL,"
                "    source          TEXT DEFAULT 'reflection',"
                "    topic_id        TEXT DEFAULT NULL,"
                "    user_tag        TEXT DEFAULT NULL,"
                "    parent_id       INTEGER DEFAULT NULL,"
                "    link_type       TEXT DEFAULT NULL,"
                "    tags            TEXT DEFAULT '',"
                "    dirty           INTEGER NOT NULL DEFAULT 1,"

                "    importance      REAL NOT NULL DEFAULT 5.0,"
                "    layer           TEXT NOT NULL DEFAULT 'core',"
                "    entity_ids      TEXT DEFAULT NULL,"
                "    summary_hash    TEXT DEFAULT NULL,"
                "    raw_count       INTEGER NOT NULL DEFAULT 1,"
                "    epistemic       TEXT NOT NULL DEFAULT 'experience',"

                "    crystal_parent_id   TEXT DEFAULT NULL,"
                "    raw_source_id       TEXT DEFAULT NULL,"
                "    authority_level     INTEGER NOT NULL DEFAULT 0,"
                "    confidence_decay    REAL NOT NULL DEFAULT 1.0,"
                "    last_hash_verified_at REAL DEFAULT NULL,"
                "    node_type           TEXT NOT NULL DEFAULT 'self',"
                "    superseded_by       TEXT DEFAULT NULL,"
                "    superseded_at       REAL DEFAULT NULL"
                ");",
            ]
            for tbl_sql in _table_schemas:
                try:
                    conn.execute(tbl_sql)
                except sqlite3.OperationalError as e:
                    print(f"[memory] Table creation warning (may be harmless): {e}")

            # Step 2: Create archive/links/reflection_log tables the same way
            for tbl_sql in SCHEMA_ARCHIVE.split(";"), SCHEMA_LINKS.split(";"), SCHEMA_REFLECTION_LOG.split(";"):
                for stmt in tbl_sql:
                    stmt = stmt.strip()
                    if stmt and stmt.upper().startswith("CREATE"):
                        try:
                            conn.execute(stmt)
                        except sqlite3.OperationalError as e:
                            print(f"[memory] Table/index creation warning: {e}")

            # Step 3: Migration — add v4.0 columns if missing (old table)
            _add_col_if_missing(conn, "memory_fragments", "importance", "REAL NOT NULL DEFAULT 5.0")
            _add_col_if_missing(conn, "memory_fragments", "layer", "TEXT NOT NULL DEFAULT 'core'")
            _add_col_if_missing(conn, "memory_fragments", "entity_ids", "TEXT DEFAULT NULL")
            _add_col_if_missing(conn, "memory_fragments", "summary_hash", "TEXT DEFAULT NULL")
            _add_col_if_missing(conn, "memory_fragments", "raw_count", "INTEGER NOT NULL DEFAULT 1")
            _add_col_if_missing(conn, "memory_fragments", "epistemic", "TEXT NOT NULL DEFAULT 'experience'")
            # Migration: old v3 fields (parent_id, link_type, tags)
            try:
                conn.execute("SELECT parent_id FROM memory_fragments LIMIT 1")
            except sqlite3.OperationalError:
                conn.execute("ALTER TABLE memory_fragments ADD COLUMN parent_id INTEGER DEFAULT NULL")
            try:
                conn.execute("SELECT link_type FROM memory_fragments LIMIT 1")
            except sqlite3.OperationalError:
                conn.execute("ALTER TABLE memory_fragments ADD COLUMN link_type TEXT DEFAULT NULL")
            try:
                conn.execute("SELECT tags FROM memory_fragments LIMIT 1")
            except sqlite3.OperationalError:
                conn.execute("ALTER TABLE memory_fragments ADD COLUMN tags TEXT DEFAULT ''")

            # CMN (P0) Migration — add 6 new fields for crystal memory network
            _add_col_if_missing(conn, "memory_fragments", "crystal_parent_id", "TEXT DEFAULT NULL")
            _add_col_if_missing(conn, "memory_fragments", "raw_source_id", "TEXT DEFAULT NULL")
            _add_col_if_missing(conn, "memory_fragments", "authority_level", "INTEGER NOT NULL DEFAULT 0")
            _add_col_if_missing(conn, "memory_fragments", "confidence_decay", "REAL NOT NULL DEFAULT 1.0")
            _add_col_if_missing(conn, "memory_fragments", "last_hash_verified_at", "REAL DEFAULT NULL")
            _add_col_if_missing(conn, "memory_fragments", "node_type", "TEXT NOT NULL DEFAULT 'self'")

            # CMN (P6) Migration — story 层：叙事记忆的三时间字段 + 素材来源
            _add_col_if_missing(conn, "memory_fragments", "event_time", "TEXT DEFAULT NULL")
            _add_col_if_missing(conn, "memory_fragments", "event_span", "TEXT DEFAULT NULL")
            _add_col_if_missing(conn, "memory_fragments", "source_ids", "TEXT DEFAULT NULL")

            # 版本链 Migration（2026-11-10）：supersede 状态更新链。
            # 旧条不删不覆盖，只标 superseded_by=<新条 id>；召回一律排除。
            # 原始实现见 data/missions/1f4587df6156/workspace/dayeye_mem/fragment_store.py
            # （2026-09-27 的插件版实验，从未合并入本文件 —— 所以生产库一直没有这两列）。
            _add_col_if_missing(conn, "memory_fragments", "superseded_by", "TEXT DEFAULT NULL")
            _add_col_if_missing(conn, "memory_fragments", "superseded_at", "REAL DEFAULT NULL")

            # Step 4: Create indexes (after migration ensures columns exist)
            _index_schemas = [
                "CREATE INDEX IF NOT EXISTS idx_fragments_weight ON memory_fragments(weight DESC)",
                "CREATE INDEX IF NOT EXISTS idx_fragments_recalled ON memory_fragments(last_recalled)",
                "CREATE INDEX IF NOT EXISTS idx_fragments_dirty ON memory_fragments(dirty)",
                "CREATE INDEX IF NOT EXISTS idx_fragments_layer ON memory_fragments(layer)",
                "CREATE INDEX IF NOT EXISTS idx_fragments_importance ON memory_fragments(importance DESC)",
                "CREATE INDEX IF NOT EXISTS idx_fragments_epistemic ON memory_fragments(epistemic)",
                # CMN (P0) indexes
                "CREATE INDEX IF NOT EXISTS idx_fragments_node_type ON memory_fragments(node_type)",
                "CREATE INDEX IF NOT EXISTS idx_fragments_authority ON memory_fragments(authority_level)",
                "CREATE INDEX IF NOT EXISTS idx_fragments_crystal_parent ON memory_fragments(crystal_parent_id)",
                # 版本链：召回谓词每句都带 COALESCE(superseded_by,'')=''，走索引
                "CREATE INDEX IF NOT EXISTS idx_fragments_superseded ON memory_fragments(superseded_by)",
            ]
            for idx_sql in _index_schemas:
                try:
                    conn.execute(idx_sql)
                except sqlite3.OperationalError as e:
                    print(f"[memory] Index creation warning: {e}")

            conn.commit()
        finally:
            conn.close()

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn
    def add(self, text, ts=None, source="reflection", topic_id=None, user_tag=None, tags="",
            parent_id=None, link_type=None,
            importance=5.0, epistemic="experience", entity_ids=None,
            crystal_parent_id=None, raw_source_id=None,
            authority_level=0, confidence_decay=1.0,
            last_hash_verified_at=None, node_type="self", layer="core",
            event_time=None, event_span=None, source_ids=None):
        """Add a fragment. Returns fragment id.

        v4.0: supports importance, epistemic, entity_ids.
        CMN P3: supports crystal_parent_id, raw_source_id, authority_level, confidence_decay,
                last_hash_verified_at, node_type.
        CMN P5: supports layer="knowledge" — 成体系知识晶体（AI 主动存的整体理解）。
                knowledge 层默认 importance≥7.0，算 summary_hash 供查重。
        CMN P6: supports layer="story" — 叙事记忆（情景记忆，带时间+因果）。
                story 层默认 importance≥6.5，支持 event_time/event_span/source_ids 三字段。
        Dedup: exact text → reinforce weight; near-duplicate (sim>0.85) → reinforce.
        """
        text = text.strip()
        if len(text) < FRAGMENT_MIN_CHARS:
            led_short_circuit(
                "fragment_store.add", "memory_fragments:-",
                reason="text_too_short(%d<%d)" % (len(text), FRAGMENT_MIN_CHARS))
            return None
        if ts is None:
            ts = time.strftime("%Y%m%d%H%M%S")
        now = time.time()

        # knowledge 层：默认 importance 提到 7.0（成体系知识比碎片重要）
        # story 层：默认 importance 提到 6.5（情景叙事比碎片重要，比 knowledge 略低）
        # 调用方显式传更高值时尊重调用方
        if layer == "knowledge" and importance < 7.0:
            importance = 7.0
        if layer == "story" and importance < 6.5:
            importance = 6.5

        new_emb = embed(text)
        emb_json = json.dumps(new_emb)
        entity_ids_str = json.dumps(entity_ids or [])

        conn = self._conn()
        # 版本链状态（仅 core 层可能置位）：被取代的旧条 id / 本次算不算"新版本"
        is_new_state = False
        supersede_target = None
        # 建边权重：只有 parent_id 非空时才用到（见下方 INSERT memory_links）。
        # 🔴 2026-11-13 修：原来 best_sim 只在 `if layer == "core"` 分支里赋值，
        #    knowledge/story 层带 parent_id 落库时走到建边那行 → UnboundLocalError
        #    → 整条写入失败。表现：知识页的段落标注（link_type='note_of'）一条都存不进去，
        #    而正文写入正常，所以看起来像「笔记功能没做」而不是「报了错」。
        #    core 层会在下面被真实相似度覆盖，不受影响。
        best_sim = 1.0
        try:
            # ── Dedup 仅对 core 层生效 ──
            # knowledge/story 层是成体系记忆，文本天然含素材内容，
            # 不应被碎片 dedup 拦截（否则 story 会被误判为"相似碎片"而 reinforce 旧记录）
            if layer == "core":
                # ── Exact text dedup ──
                # 🔴 2026-11-13：所有 dedup 候选都必须**限定同层**。
                #    原来这里是全表匹配，于是 core 层写一条碎片，只要跟某篇知识页
                #    或它的段落标注撞上 0.85，就能把对方 superseded_by 掉 ——
                #    实测已发生一次：一条 core 实测记录把 #15979（知识页标注）雪藏，
                #    整篇标注从此不再被召回。碎片的价值远低于成页知识，
                #    「碎片推翻知识页」这个方向本身就是语义反的。
                exact = conn.execute(
                    "SELECT id, weight, importance, raw_count FROM memory_fragments "
                    "WHERE dirty=1 AND layer='core' AND text=?",
                    (text,)
                ).fetchone()
                if exact:
                    new_weight = min(exact["weight"] + 0.15, WEIGHT_CAP)
                    new_importance = max(exact["importance"], importance)
                    new_raw = exact["raw_count"] + 1
                    conn.execute(
                        "UPDATE memory_fragments SET weight=?, importance=?, raw_count=?, last_recalled=? WHERE id=?",
                        (new_weight, new_importance, new_raw, now, exact["id"])
                    )
                    conn.commit()
                    led_short_circuit(
                        "fragment_store.add", "memory_fragments:%s" % exact["id"],
                        reason="exact_dup", extra={"action": "reinforce"})
                    return exact["id"]

                # Check for near-duplicates（同层限定，理由见上面 exact 那段注释）
                existing = conn.execute(
                    "SELECT id, text, embedding, weight, importance, entity_ids FROM memory_fragments"
                    " WHERE layer='core' AND (dirty=1 OR (dirty=0 AND created_at > ?))",
                    (now - 3600,)
                ).fetchall()

                best_id, best_sim = None, 0.0
                for row in existing:
                    old_emb = json.loads(row["embedding"])
                    if not old_emb or len(old_emb) == 0:
                        continue
                    sim = cosine_sim(new_emb, old_emb)
                    if sim > best_sim:
                        best_sim = sim
                        best_id = row["id"]

                if best_sim > SUPERSEDE_SIM:
                    best_row = conn.execute(
                        "SELECT text, weight, importance, raw_count FROM memory_fragments WHERE id=?",
                        (best_id,)
                    ).fetchone()
                    supersede_on = os.environ.get("DAYEYE_SUPERSEDE", "1") != "0"
                    # 同一条原话再来一次 = 真重复；相似度这么高却换了文本 = 同一事实的新版本。
                    # 🔴 原实现不区分这两种，一律 reinforce 后 return ——> 0.85 以上的
                    #    "更新"被当成重复直接丢掉：旧文本留下，新文本根本没进库。
                    is_new_state = bool(
                        supersede_on and best_row is not None
                        and (best_row["text"] or "").strip() != text)
                    if best_row and not is_new_state:
                        new_weight = min(best_row["weight"] + WEIGHT_REINFORCE, WEIGHT_CAP)
                        new_importance = max(best_row["importance"], importance)
                        new_raw = best_row["raw_count"] + 1
                        conn.execute(
                            "UPDATE memory_fragments SET weight=?, importance=?, raw_count=?, last_recalled=? WHERE id=?",
                            (new_weight, new_importance, new_raw, now, best_id)
                        )
                        conn.commit()
                        led_short_circuit(
                            "fragment_store.add", "memory_fragments:%s" % best_id,
                            reason="near_dup(sim=%.3f)" % best_sim,
                            extra={"action": "reinforce"})
                        return best_id
                    if is_new_state:
                        # 先占位（同事务），等新条拿到真实 id 再回填 —— 中途失败不会留半截链
                        conn.execute(
                            "UPDATE memory_fragments SET superseded_by='pending', superseded_at=? "
                            "WHERE id=? AND superseded_by IS NULL",
                            (now, best_id))
                        supersede_target = best_id

            # parent_id / link_type（core 层才走相似关联，knowledge/story 层直接 INSERT）
            if parent_id is None and layer == "core":
                if is_new_state:
                    # 版本链：新条指向被它取代的旧条，且**不给已雪藏的旧条加 boost**
                    parent_id = supersede_target
                    link_type = "supersedes"
                elif best_sim > 0.70:
                    row = conn.execute("SELECT weight FROM memory_fragments WHERE id=?", (best_id,)).fetchone()
                    if row:
                        new_w = min(row["weight"] + WEIGHT_BOOST, WEIGHT_CAP)
                        conn.execute("UPDATE memory_fragments SET weight=? WHERE id=?", (new_w, best_id))
                    parent_id = best_id
                    link_type = "causal" if source == "causal" else "similar"

            # ── knowledge 层去重（2026-11-10 新增）──
            # 原来 dedup 只对 core 生效（注释：knowledge 是成体系记忆，天然含素材）。
            # 实测代价：320 条 ai_knowledge 里 18 簇 cos>=0.85（同一主题写了「初版/
            # 最终版/最终版含数字」），2261 条知识里 646 条有孪生。知识重复比碎片
            # 重复更毒——它会同时占掉召回 top-k 的多个名额，看起来"记了很多"其实一句。
            if layer == "knowledge":
                exact = conn.execute(
                    "SELECT id, weight, importance FROM memory_fragments "
                    "WHERE dirty=1 AND layer='knowledge' AND text=?", (text,)
                ).fetchone()
                if exact:
                    conn.execute(
                        "UPDATE memory_fragments SET weight=?, importance=?, last_recalled=? "
                        "WHERE id=?",
                        (min(exact["weight"] + 0.15, WEIGHT_CAP),
                         max(exact["importance"], importance), now, exact["id"]))
                    conn.commit()
                    return exact["id"]

                cand = conn.execute(
                    "SELECT id, text, embedding, weight, importance FROM memory_fragments "
                    "WHERE dirty=1 AND layer='knowledge' AND source=? "
                    "ORDER BY created_at DESC LIMIT 600", (source,)).fetchall()
                kid, ksim, klen = None, 0.0, 0
                for row in cand:
                    old = json.loads(row["embedding"] or "[]")
                    if not old:
                        continue
                    s = cosine_sim(new_emb, old)
                    if s > ksim:
                        ksim, kid, klen = s, row["id"], len(row["text"] or "")
                if kid and ksim >= 0.90:
                    # 同一条知识的「初版/最终版」：保留信息量更大的那份文本，不新增行。
                    # 命中即返回旧 id，调用方照常 link，语义上等于"这次是把旧知识说全了"。
                    import hashlib
                    if len(text) > klen:
                        # 🔴 2026-11-13：覆盖前必须把旧文本归档。
                        #    原来直接 UPDATE text，旧版本永久消失 —— 知识页每改一次就丢一版，
                        #    等于没有履历。这和 superseded_by 那条链是两回事：
                        #    那条链管「结论被推翻」，这里管「同一页被写得更全」。
                        try:
                            _old = conn.execute(
                                "SELECT text, ts, importance FROM memory_fragments WHERE id=?",
                                (kid,)).fetchone()
                            if _old and (_old["text"] or "").strip():
                                conn.execute(
                                    "INSERT INTO memory_archive "
                                    "(fragment_id, text, ts, embedding, importance, "
                                    " entity_ids, archived_at, source) "
                                    "VALUES (?,?,?,?,?,?,?,?)",
                                    (kid, _old["text"], _old["ts"], "[]",
                                     _old["importance"], None, now,
                                     "knowledge_revise"))
                        except Exception as e:
                            print(f"[memory] archive before revise skipped: {e}")
                        conn.execute(
                            "UPDATE memory_fragments SET text=?, embedding=?, summary_hash=?, "
                            "weight=?, importance=?, last_recalled=? WHERE id=?",
                            (text, emb_json,
                             hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
                             min(WEIGHT_CAP, WEIGHT_REINFORCE + 1.0),
                             max(importance, 7.0), now, kid))
                        self._invalidate_emb()
                        conn.commit()
                        try:
                            if new_emb:
                                self.vec_index.insert(self._vec_table, kid, new_emb)
                        except Exception as e:
                            print(f"[memory] knowledge reindex skipped: {e}")
                    else:
                        row = conn.execute(
                            "SELECT weight, importance FROM memory_fragments WHERE id=?",
                            (kid,)).fetchone()
                        conn.execute(
                            "UPDATE memory_fragments SET weight=?, importance=?, last_recalled=? "
                            "WHERE id=?",
                            (min((row["weight"] if row else 1.0) + WEIGHT_REINFORCE, WEIGHT_CAP),
                             max(row["importance"] if row else importance, importance),
                             now, kid))
                        conn.commit()
                    return kid

            # Insert
            # knowledge 层算 summary_hash 供查重（hash 寻址，AI 无感）
            summary_hash = None
            if layer == "knowledge":
                import hashlib
                summary_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

            # story 层：source_ids 序列化为 JSON
            source_ids_str = json.dumps(source_ids) if source_ids else None

            cur = conn.execute(
                """INSERT INTO memory_fragments
                   (text, ts, embedding, weight, recall_count, last_recalled, created_at,
                    source, topic_id, user_tag, parent_id, link_type, tags,
                    importance, layer, entity_ids, summary_hash, raw_count, epistemic,
                    crystal_parent_id, raw_source_id, authority_level, confidence_decay,
                    last_hash_verified_at, node_type,
                    event_time, event_span, source_ids,
                    superseded_by, superseded_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (text, ts, emb_json, WEIGHT_DEFAULT, 0, None, now,
                 source, topic_id, user_tag, parent_id, link_type, tags,
                 importance, layer, entity_ids_str, summary_hash, 1, epistemic,
                 crystal_parent_id, raw_source_id, authority_level, confidence_decay,
                 last_hash_verified_at, node_type,
                 event_time, event_span, source_ids_str,
                 None, None)   # 新条自己就是链尾（活行）
            )
            new_id = cur.lastrowid

            # 版本链回填：旧条的 'pending' 换成新条真实 id。与 INSERT 同事务，
            # 只回填本条目标行（WHERE 里限定了 id + 'pending'），不会误改别的链。
            if supersede_target is not None and new_id:
                conn.execute(
                    "UPDATE memory_fragments SET superseded_by=? "
                    "WHERE id=? AND superseded_by='pending'",
                    (str(new_id), supersede_target)
                )

            # Create link in graph table
            if parent_id and new_id:
                conn.execute(
                    """INSERT OR IGNORE INTO memory_links (from_id, to_id, link_type, weight, created_at)
                       VALUES (?,?,?,?,?)""",
                    (parent_id, new_id, link_type, best_sim, now)
                )
                conn.execute(
                    """INSERT OR IGNORE INTO memory_links (from_id, to_id, link_type, weight, created_at)
                       VALUES (?,?,?,?,?)""",
                    (new_id, parent_id, "reverse", best_sim, now)
                )
            conn.commit()

            # v4.0: sync to vec_index for KNN acceleration
            # 注意：必须在 conn.commit() 之后写 vec 索引！vec_index 内部用独立连接，
            # 若在主事务未提交时写入 idx_fragments，两连接互相等锁 → database is locked 死锁。
            # vec 索引可随时 rebuild，失败只影响 KNN 加速，不影响主数据写入。
            if new_emb and len(new_emb) > 0:
                try:
                    self.vec_index.insert(self._vec_table, new_id, new_emb)
                except Exception as e:
                    # 原实现只 print 一句 —— 索引静默失效，账本把它记成独立事件
                    print(f"[memory] vec_index sync skipped: {e}")
                    led_error(
                        "fragment_store.add", "idx_%s:%s" % (self._vec_table, new_id),
                        reason="vec_index_sync_failed: %s" % e,
                        extra={"main_write": "ok", "impact": "KNN-only"})

            # ── 主写入 committed：写后读回验证，不靠"看起来成功了"──
            verify = "unverified"
            try:
                chk = conn.execute(
                    "SELECT id, length(text) AS n FROM memory_fragments WHERE id=?", (new_id,)
                ).fetchone()
                if chk and chk["id"] == new_id and chk["n"] and chk["n"] > 0:
                    verify = "read_back:ok(len=%d)" % chk["n"]
                else:
                    verify = "read_back:MISMATCH"
            except Exception as e:
                verify = "read_back:err(%s)" % e
            led_committed(
                "fragment_store.add", "memory_fragments:%s" % new_id,
                verify=verify, extra={"layer": layer, "source": source})

            return new_id
        except Exception as _e:
            # v2：主写入链路的任何失败都必须留痕（原来 INSERT/UPDATE 失败完全静默）
            led_error(
                "fragment_store.add", "memory_fragments:-",
                reason="main_write_failed: %s: %s" % (type(_e).__name__, _e),
                extra={"layer": layer, "source": source})
            raise
        finally:
            conn.close()

    def _note_hits(self, conn, query, limit=2):
        """笔记的「标注命中」：tags 是"会被问到的说法"，字面命中 ≥2 个就端出来。

        为什么另开一条通道：笔记只有 150~200 字，跟一整段话抢向量名次必输
        （整段话跟任何查询的余弦天然更高）。但笔记的价值是"问到这一点，就有这一段"，
        判据应当是**字面命中**而不是相似度 —— 这正是"标注/索引"与"向量相似"的分工。
        要求命中 ≥2 个标签，是为了挡住"下一步""判据"这类单词巧合造成的误触发。
        """
        q = (query or "").lower()
        if len(q) < 4:
            return []
        now = time.time()
        cache = getattr(self, "_note_cache", None)
        if cache and now - cache[0] < 60:
            rows = cache[1]
        else:
            try:
                rows = conn.execute(
                    "SELECT * FROM memory_fragments WHERE link_type='note_of' "
                    "AND dirty=1 AND COALESCE(superseded_by,'')=''").fetchall()
            except Exception:
                return []
            self._note_cache = (now, rows)
        scored = []
        for r in rows:
            tags = [t.strip().lower()
                    for t in (r["tags"] or "").replace("，", ",").split(",") if t.strip()]
            hit = [t for t in tags if len(t) >= 2 and t in q]
            # 必须有一个「够长」的标签命中：像「压缩」「算法」这种两字通用词，
            # 在无关问题里成对出现就会误触发（实测「图片压缩算法」命中了本文的压缩笔记）。
            #
            # 🔴 2026-11-13 补：只认「≥2 个命中」会把**写成问句的长标签**全部废掉。
            #    实测某页 tags 写了「长文档为什么搜不到」，用户原样问这八个字，
            #    仍只算 1 个命中 → 不触发。而 ≥6 字的标签本身就够具体
            #    （「压缩」「算法」这类误触发源都是 2 字），单条命中可信度已经足够。
            #
            # 🔴 2026-11-13 再补（阈值 6→4）：6 字门槛把「跑新固件」「没搞清楚」
            #    「升级成功」「遗留问题」这类 4 字精准说法全挡在门外。
            #    实测用户问「怎么判断设备到底有没有在跑新固件」，tags 里明明有
            #    「跑新固件」且是原串子串，仍不触发 —— 判据把好标签当噪声。
            #    2 字才是危险区（压缩/算法/判据），4 字已经很难在无关问句里成对出现。
            strong_hit = [t for t in hit if len(t) >= 4]
            ok = (len(hit) >= 2 and any(len(t) >= 3 for t in hit)) or strong_hit
            if ok:
                scored.append((sum(len(t) for t in hit), r["id"], r))
        if not scored:
            return []
        scored.sort(key=lambda x: (-x[0], -x[1]))
        return [r for _, _, r in scored[:limit]]

    def _topic_card(self, conn, hit_tags, query=""):
        """取与本次查询对得上的「当前结论卡」，没有就返回 None。

        判据：layer='knowledge' + authority_level>=1 + user_tag 带「当前结论」标记。
        两种匹配任一成立即命中：
          ① 卡上的标签与 _topic_stats 命中的主题词相交（原有路子）；
          ② 卡上的标签**字面出现在查询里**。
             2026-11-13 加：只靠 ① 会漏 —— 「ufw 包体积怎么定」「为什么刷完版本没变」
             这类查询不带主题名，只有具体词，_topic_stats 里没有对应 tag 就永远不出卡。
             而卡片自己写着这些词，等于自带一份索引。
        """
        try:
            # 60 秒 TTL 缓存：这条件没走索引（user_tag LIKE 全表扫），
            # 实测每次 recall 多花 ~500ms（1.1s→1.6s）。结论卡极少变，缓存安全。
            _now = time.time()
            _cache = getattr(self, "_card_cache", None)
            if _cache and _now - _cache[0] < 60:
                rows = _cache[1]
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_fragments "
                    "WHERE layer='knowledge' AND dirty=1 AND authority_level>=1 "
                    "AND COALESCE(superseded_by,'')='' "
                    "AND COALESCE(user_tag,'') LIKE '%当前结论%' "
                    "ORDER BY authority_level DESC, ts DESC LIMIT 8").fetchall()
                self._card_cache = (_now, rows)
        except Exception:
            return None
        q = (query or "").lower()
        best, best_score = None, 0
        for r in rows:
            tags = [x.strip().lower()
                    for x in (r["tags"] or "").replace("，", ",").split(",") if x.strip()]
            hit = sum(1 for h in hit_tags for x in tags if h in x or x in h)
            lit = sum(1 for x in tags if len(x) >= 2 and x in q)
            score = hit + lit
            if score > best_score:
                best, best_score = r, score
        return best

    def _row_emb_np(self, row):
        """取一条碎片的**归一化**向量（np.float32），按 id 缓存在内存里。

        recall 的热点是 400 次 json.loads(512 维)，不是 cosine 本身。
        缓存后单次 recall 从 2.2s 降到 0.1s 级；上限 32MB（16k 条 × 2KB）。
        """
        import numpy as _np
        rid = row["id"]
        v = self._emb_memo.get(rid)
        if v is None:
            try:
                raw = json.loads(row["embedding"] or "[]")
            except Exception:
                raw = []
            if raw:
                a = _np.asarray(raw, dtype=_np.float32)
                n = float(_np.linalg.norm(a))
                v = (a / n) if n > 0 else _np.zeros(len(raw), dtype=_np.float32)
            else:
                v = _np.zeros(0, dtype=_np.float32)
            self._emb_memo[rid] = v
        return v

    def recent_user_hint(self, topic_id, exclude_text=None, limit=3, max_chars=300):
        """同一话题最近几轮**用户原话**，拼成一段"上文"，给指代式提问当锚。

        为什么只取用户的、不取 AI 的：AI 的话本来就是被检索喂出来的，
        拿它当检索锚 = 拿召回结果当因，会把上一次的偏差一路放大
        （与「训练样本不能从召回结果挖」是同一条道理）。
        """
        if not topic_id:
            return ""
        try:
            conn = self._conn()
        except Exception:
            return ""
        try:
            rows = conn.execute(
                "SELECT text FROM messages WHERE topic_id=? AND role='user' "
                "ORDER BY ts DESC LIMIT ?", (topic_id, limit + 2)).fetchall()
        except Exception:
            return ""
        finally:
            conn.close()
        ex = (exclude_text or "").strip()
        out = []
        for r in rows:
            t = " ".join((r["text"] or "").split())
            if not t or (ex and t == ex):
                continue
            out.append(t)
            if len(out) >= limit:
                break
        return "\n".join(out)[:max_chars]

    def recall(self, context_text, top_k=RECALL_TOP_K, threshold=RECALL_THRESHOLD,
               query_entities=None, layer="core", topic_id=None, current_topic=None,
               exclude_layers=None, adaptive=True, context_hint=None):
        """v4.0: 5-factor recall with entity match bonus.

        Factors: recency × relevance × importance × weight × entity_match.
        MMR dedup (λ=0.7).
        When entity_ids hit, also propagates causal edges one hop (confidence ≥ 0.8).
        Returns list of fragment dicts.

        exclude_layers: 不进候选池的层。注入端 Block5b 只用 core+knowledge，
            story 有独立的常驻槽（Block5a），传 ("story",) 免得故事白占 top_k 名额。
        adaptive: 相关性自适应门控（见 RELEVANCE_MEDIAN_MARGIN 的注释）。
        context_hint: 上文摘要（同一话题最近几轮用户原话）。见下方 HINT_WEIGHT。
        """
        if not context_text or not context_text.strip():
            return self._anchors(3, layer=layer)

        ctx_emb = embed(context_text)
        if not ctx_emb or all(v == 0 for v in ctx_emb):
            return self._anchors(top_k, layer=layer)

        # ── 上文通道（2026-11-24）───────────────────────────────────
        # 病根证据：病例里「你忘了，我是说DG不行」「只要专主记忆通了，这不就是
        # 印证了我之前跟你吵的那件事吗」这两句，一个可检索内容词都没有 ——
        # 正确答案 #16172 分别排第 1400 / 614 名。问题不在检索器好坏，
        # 而在**信息不在查询里**。任何改进排序的努力在这两句上都是白费。
        #
        # 🔴 但上文通道**不能常开**。实测「之前那个蜂群的源码到底找到了没有」：
        #   上一轮在谈记忆架构，常开时 #16167 从第 1 名被挤到第 3 名，
        #   最终注入里全是记忆条目 —— 用一个更响的上下文压掉了本句自己的答案。
        #   所以只在"本句自己查不动"时才启用（见 HINT_TRIGGER_SIM）。
        hint_emb = None
        if context_hint and context_hint.strip():
            try:
                _he = embed(context_hint)
                if _he and any(v != 0 for v in _he):
                    hint_emb = _he
            except Exception as _e:
                print(f"[memory] hint embed failed: {_e}")

        conn = self._conn()
        try:
            now = time.time()
            rows = self._fetch_candidates(conn, ctx_emb, top_k, layer, topic_id,
                                          exclude_layers=exclude_layers)
            # 候选池 = 向量 ∪ 词面。词面那路专门捞"含精确记号"的条目，
            # 它们往往被向量的均值稀释挡在 KNN 之外（见 _lex_candidates 注释）。
            _rare, _rare_cn = set(), set()
            try:
                _seen0 = {r["id"] for r in rows}
                _lex_rows, _rare, _rare_cn = self._lex_candidates(conn, context_text)
                _add = [r for r in _lex_rows if r["id"] not in _seen0]
                if _add:
                    rows = list(rows) + _add
            except Exception as _e:
                print(f"[memory] lex candidates failed: {_e}")

            # ── 先算全池 relevance，再做自适应门控 ──
            # 2026-11-10 实测（6 条真实查询 × top8 人工标注）：
            #   BGE 中文长句的"噪声地板"就在 0.55~0.62 —— 完全无关的记忆也能到 0.60。
            #   真相关与不相关的分界**不在绝对值上**，而在"比本查询的中位水平高多少"：
            #     有真命中：max-med = 0.128 / 0.169 / 0.187
            #     全是噪声：max-med = 0.063 / 0.065 / 0.101
            #   所以固定阈值（原 RELEVANCE_HARD_FLOOR=0.30）形同虚设，
            #   任何绝对阈值都分不开 0.60 与 0.75。改成按查询自身分布定门槛。
            pre = []
            import numpy as _np

            def _unit(v):
                a = _np.asarray(v, dtype=_np.float32)
                n = float(_np.linalg.norm(a))
                return (a / n) if n > 0 else _np.zeros(len(a), dtype=_np.float32)

            def _sim(qn, emb):
                if emb.size == 0 or emb.size != qn.size:
                    return None
                return float(qn @ emb)

            _qn = _unit(ctx_emb)
            _hn = _unit(hint_emb) if hint_emb else None

            # 第一遍：只用本句。同时用它判断"本句自己查不查得动"。
            for row in rows:
                s = _sim(_qn, self._row_emb_np(row))
                if s is None or s < RELEVANCE_HARD_FLOOR:
                    continue
                pre.append((s, row))
            _best_q = max((s for s, _ in pre), default=0.0)

            # 什么时候才让上文接管：
            #   ① 本句最好的一条都只有噪声地板（0.55~0.62）⇒ 明显没有相关知识；
            #   ② 本句几乎没捞到东西（<2 条）；
            #   ③ 句子里有**没落地的指代**（"那件事""我之前跟你吵的"）——
            #      这类问句本身可能像某个具体话题（Q3 最高余弦 0.678），
            #      单看余弦判不出来，必须看句式。
            _use_hint = bool(_hn is not None) and (
                _best_q < HINT_TRIGGER_SIM
                or len(pre) < 2
                or bool(_UNRESOLVED_REF.search(context_text or "")))
            if _use_hint:
                _seen_h = {r["id"] for r in rows}
                for _r in self._fetch_candidates(conn, hint_emb, top_k, layer,
                                                 topic_id, exclude_layers=exclude_layers):
                    if _r["id"] in _seen_h:
                        continue
                    _seen_h.add(_r["id"])
                    rows.append(_r)
                pre = []
                for row in rows:
                    emb = self._row_emb_np(row)
                    s = _sim(_qn, emb)
                    h = _sim(_hn, emb)
                    if s is None:
                        continue
                    rel = s if h is None else max(s, HINT_WEIGHT * h)
                    if rel < RELEVANCE_HARD_FLOOR:
                        continue
                    pre.append((rel, row))

            gate = 0.0
            # 🔴 必须在 if 之外初始化：adaptive=False（显式检索）或 pre 为空时，
            #    下面的主题一致性过滤仍会读这两个变量 —— 只在 if 内赋值会 UnboundLocalError。
            _tag_hit = False
            _hit_tags = set()
            if adaptive and pre:
                rels = sorted((r for r, _ in pre), reverse=True)
                # 参照系 = 全池中位数（候选池本身就是 KNN 选出的"最相似的一批"，
                # 它的中位水平代表"本查询的噪声地板"）。
                # 🔴 别改成 top20 中位数：那批本来就都相似，中位数贴到 max，
                # 门槛反而高过 max —— 实测把 6 条查询全掐成 0 条。
                n = len(rels)
                med = (rels[n // 2] if n % 2 else (rels[n // 2 - 1] + rels[n // 2]) / 2.0)
                # 🔴 2026-11-10 修正：中位数门槛在"用户点名已知主题"时会误杀。
                #   实测 9 条正题里 6 条被掐成 0 条：
                #     「BLE OTA 推哪个文件给设备」max=0.653 门槛=0.694 → 0 条
                #     「OTA 包 918KB 和 403KB 的差别」max=0.608 门槛=0.686 → 0 条
                #   原因：同一主题的档案本来就高度相似，池中位数被抬到 0.57~0.63，
                #   max-med 只剩 0.03~0.05 —— 而"该不该给内容"根本不是靠这个差值
                #   判断的，是看用户**有没有点到我们确实有档案的主题**。
                #   memory_map 的 tag 命中恰好把两组分得干干净净：
                #     10 条正题全部命中（OTA/杰理/16399/ufw/记忆召回…）；
                #     「设备连不上怎么办」「你觉得这个方案行吗」零命中。
                #   ⇒ 命中已知主题时只保留绝对地板，不再叠中位数余量。
                _tag_hit = False
                _hit_tags = set()
                try:
                    _st = self._topic_stats(conn)
                    _q = (context_text or "")[:300].lower()
                    for _t, _c in _st["topics"]:
                        if len(_t) >= 2 and _t.lower() in _q:
                            _tag_hit = True
                            _hit_tags.add(_t.lower())
                except Exception:
                    _tag_hit = False
                if _tag_hit:
                    gate = RELEVANCE_ABS_GATE
                else:
                    gate = max(RELEVANCE_ABS_GATE, med + RELEVANCE_MEDIAN_MARGIN)

            scored = []
            # ── 稀有词路：向量分不开同主题的档案，词面能 ──────────────
            # 2026-11-10 实测：杰理 10 条晶体彼此余弦 0.48~0.62（噪声地板同一水位），
            # 「918KB 和 403KB 的差别」把真正的答案（9602，靠 SPECIAL_OPT 宏）
            # 排在第 3，把误导性的 VM 那条（10357）排在第 2 —— 分块平均也只抬 0.03。
            # 能分开它们的是 `918` / `403` / `VM_LEN` / `16399` 这类稀有词：
            # 在本池里只出现 1~2 次，命中即强证据。故给含稀有词的候选加一道加成，
            # 并允许它绕过中位数门槛（否则 0.554 < 0.686 直接淘汰）。
            # _rare 已由 _lex_candidates 一并返回（省一遍全表扫描）
            def _score_with(_gate):
                _out = []
                for relevance, row in pre:
                    _t = (row["text"] or "").lower()
                    _h = sum(1 for _tok in _rare if _tok in _t)
                    _c = sum(1 for _tok in _rare_cn if _tok in _t)
                    _lex = _h + _c
                    # 🔴 2026-11-24：中文 3 字片段**不能单独当过门证据**。
                    #   实测「你忘了，我是说DG不行，DAG这种方式已经摸到上限了」：
                    #   片段「种方式」让「…提出两种方式…」这类完全无关的自我反思
                    #   绕过了相关性门槛，5 个名额被旧碎片占满，正确答案反而掉出去。
                    #   ASCII 记号（918 / VM_LEN / pybot）稀有度高，命中即算；
                    #   中文片段至少要命中 2 个（"外部检"+"天花板"）才算证据。
                    if relevance < _gate and _h == 0 and _c < 2:
                        continue
                    # 5-factor scoring
                    score = self._five_factor_score(
                        row, relevance, now, query_entities=query_entities,
                        current_topic=current_topic
                    )
                    if _lex:
                        # 词面命中是硬证据，权重必须压过"与已选条目相似"的惩罚。
                        # 🔴 2026-11-24：这个系数以前是 0.32，但当时 `_mmr_select` 按裸
                        #   余弦排序，这行**只影响"能不能过 threshold"，完全不影响名次**
                        #   （0.22→0.32 那次"调参有效"其实是噪声）。
                        #   排序改用综合分之后它才真正生效，故按"每命中一个稀有词 +6%"
                        #   重新定档：三个词 ≈ ×1.18，足以把同主题里的正确条目顶上来，
                        #   又不会让一个偶然撞上的数字把整条记忆抬成名次第一。
                        score *= (1.0 + LEX_BONUS_STEP * min(_lex, 3))
                    if score >= threshold:
                        frag = dict(row)
                        frag["_relevance"] = relevance  # 存真 cosine，供 MMR 和下游用
                        frag["_gate"] = _gate
                        frag["_lex"] = _lex
                        _out.append((frag, score))
                return _out

            scored = _score_with(gate)

            # 🔴 2026-11-24：门开得太高 ⇒ 整块静默变空，用户看到的就是"你没记住"。
            #   实测「你还记得我之前说过外部检索有天花板吗」（新话题里问，没有
            #   话题词可命中 ⇒ 走中位数门槛）注入 **0 条**，而池子里明明有 3 条
            #   0.6+ 的相关条目。宁可给一条 0.60 的，也不能给一片空白：
            #   空白没有任何线索，而 0.60 的条目至少让模型知道"库里谈过这件事"。
            #   只放宽到绝对地板（0.60 = BGE 中文噪声地板），不放宽 threshold，
            #   所以不会把噪声一起放进来。
            if not scored and adaptive and gate > RELEVANCE_ABS_GATE:
                scored = _score_with(RELEVANCE_ABS_GATE)

            scored.sort(key=lambda x: x[1], reverse=True)

            # ── 主题一致性过滤 ─────────────────────────────────────
            # 用户点名了已知主题时，只保留"身上带这个主题标签"的条目。
            # 2026-11-10 实测必要性：`VM_LEN 设多少`（命中标签「打包」）放宽门槛后，
            # 前五混进 `OMP_ 设置`、`NInfer 只支持 64-bit Linux`、`nvcc 12.8 配 MSVC`
            # —— 余弦 0.65 只说明"同为技术文本"，与问题毫无关系。
            # 词面命中（_lex>0）豁免：那是硬证据，不该被标签缺失连坐。
            if _tag_hit and _hit_tags and len(scored) >= 3:
                _keep = []
                for _frag, _sc in scored:
                    if _frag.get("_lex"):
                        _keep.append((_frag, _sc))
                        continue
                    _tg = [x.strip().lower()
                           for x in (_frag.get("tags") or "").replace("，", ",").split(",")
                           if x.strip()]
                    if any(_h in _x or _x in _h for _h in _hit_tags for _x in _tg):
                        _keep.append((_frag, _sc))
                if len(_keep) >= 3:
                    scored = _keep

            # MMR selection
            selected = self._mmr_select(scored, top_k, conn, now)

            # ── 笔记的标注命中：问到这个说法，就把这一段端出来（2026-11-13）──
            # 放在 MMR 之后、限量之前：向量选出来的和标注选出来的走同一套限额，
            # 否则宽泛问法会把一页的十几条笔记一起灌进上下文。
            try:
                for _n in self._note_hits(conn, context_text):
                    # 已经在候选里的，也要补上标注命中标记 ——
                    # 否则它会被下面那条 0.66 的向量下限判掉（实测 VM_LEN / 403KB
                    # 两问就是「向量 0.62 选中 + 标注也命中，却被下限一起杀掉」）。
                    _exist = next((f for f in selected if f["id"] == _n["id"]), None)
                    if _exist is not None:
                        _exist["_note_hit"] = True
                        continue
                    _nf = dict(_n)
                    _nf["_note_hit"] = True
                    _nf.setdefault("_relevance", 0.0)
                    selected.append(_nf)
            except Exception as _e:
                print(f"[memory] note hits skipped: {_e}")

            # 笔记走向量通道时的下限：0.66 以上才算真命中（BGE 中文噪声地板 0.55~0.62）。
            # 实测「图片压缩算法」以 0.622 命中固件压缩那条笔记 —— 这类近词必须挡住。
            # 标注命中（_note_hit）不受此限，它本来就是字面判据，不是相似度。
            selected = [
                f for f in selected
                if f.get("link_type") != "note_of" or f.get("_note_hit")
                or float(f.get("relevance") or f.get("_relevance") or 0) >= 0.66
            ]

            # ── 同一页的笔记最多取 2 条（2026-11-13）────────────────────
            # 一页拆成十几条笔记后，宽泛问法会把它们一起捞上来，把别的主题挤掉。
            # 笔记的定位是"这一页里的那一段"，两段够回答一个问题；
            # 再多就说明这个问法该直接读整页，而不是靠注入。
            if selected:
                _np, _kept = {}, []
                for f in selected:
                    if f.get("link_type") == "note_of" and f.get("parent_id"):
                        _pid = f["parent_id"]
                        if _np.get(_pid, 0) >= 2:
                            continue
                        _np[_pid] = _np.get(_pid, 0) + 1
                    _kept.append(f)
                selected = _kept

            # ── 主题命中 ⇒ 当前结论卡必出（2026-11-13）──────────────────
            # 为什么不靠相似度：一张五千字的结论页，向量是全文均值，跟任何短句
            # 的余弦都被稀释到 0.50~0.60，而单条精确句能到 0.70+。
            # 实测同一内容压成 575 字卡片也只从 0.542 抬到 0.554 —— 换写法救不了，
            # 这是"整页一个向量"的固有损失（文章里那层 Wiki 之所以要配分块检索）。
            # 所以判据换成主题命中：库里有这个主题的卡片，就该把卡片端出来，
            # 而不是让它在 top-k 里跟几十条碎片抢名次。
            try:
                _card = self._topic_card(conn, _hit_tags, context_text)
                if _card:
                    # 命中就置顶：卡片的定位是"目录"，不是"候选之一"。
                    # 原来只在它没被选进来时才 insert(0)，导致它被向量选到第 8~10 位
                    # 时反而沉在末尾（实测「16399 是什么原因」排第 10）。
                    selected = [f for f in selected if f["id"] != _card["id"]]
                    _cf = dict(_card)
                    _cf["_relevance"] = 0.0
                    _cf["_card"] = True
                    selected.insert(0, _cf)
            except Exception as _e:
                print(f"[memory] topic card skipped: {_e}")

            # ── Causal propagation: one hop from selected fragments ──
            # 2026-10-15 统一边库：不再要求 query_entities（那是入口进不来的旧锁），
            # 锚点直接用已选碎片 id；限额 CAUSAL_PROPAGATION_MAX 条。
            causal_neighbors = self._fetch_causal_neighbors(
                selected, query_entities, conn, ctx_emb=ctx_emb)
            if causal_neighbors:
                selected.extend(causal_neighbors)
                # Re-dedup by id
                seen_ids = set()
                deduped = []
                for f in selected:
                    if f["id"] not in seen_ids:
                        seen_ids.add(f["id"])
                        deduped.append(f)
                # 🔴 截断时「特殊条目」必须保：结论卡 / 笔记是字面硬证据，
                #    因果邻居是推断（0.9^n），都比第 8 名同分候选有价值。
                #    实测「改完版本号为什么不生效」：MMR 已取满 8 条，再+卡片1+笔记1
                #    +因果1 = 11 条，`[:9]` 一刀下去把**最后进来的笔记和因果全切了**。
                #    本质是"名额被 MMR 提前占满，后加的通道永远进不来" ——
                #    top_k 在这里不是"最多几条"，而是"MMR 能占几条"。
                _cap = top_k + CAUSAL_PROPAGATION_MAX
                _sp_ids = {f["id"] for f in deduped
                           if (f.get("link_type") or "") == "note_of" or f.get("_card")}
                if _sp_ids:
                    _base = [f for f in deduped if f["id"] not in _sp_ids][:_cap]
                    _sp = [f for f in deduped if f["id"] in _sp_ids]
                    deduped = _base + _sp
                selected = deduped[:_cap] if not _sp_ids else deduped

            # ── 顺藤摸瓜：从锚点走结构边（2026-11-13）─────────────────
            # 放在最后：前面所有通道（向量/词面/标注/结论卡/因果）选出来的都是"锚点"，
            # 这里才顺着锚点摸过去。反过来放会被 MMR 的多样性惩罚压掉。
            try:
                _extra = self.expand_from_anchor(selected, conn, ctx_emb=ctx_emb,
                                                 max_add=GRAPH_EXPAND_MAX)
                if _extra:
                    _seen = {f["id"] for f in selected}
                    selected.extend([f for f in _extra if f["id"] not in _seen])
            except Exception as _e:
                print(f"[memory] graph expand skipped: {_e}")

            conn.commit()
            return selected
        finally:
            conn.close()

    def expand_from_anchor(self, selected, conn, ctx_emb=None, max_add=3):
        """从已选中的锚点顺藤摸瓜：笔记 ↔ 册、同节兄弟笔记（2026-11-13）。

        ── 为什么需要它 ──────────────────────────────────────────────
        recall 原来是"一次 KNN 定生死"：向量既当入口又当裁判。
        实测（2026-11-13）：329 条知识正文 knowledge↔knowledge 边 **0 条**，
        185 条完全孤立，三本亲手写的册里两本零边、一本一条。
        于是问「403KB 那个子包怎么回事」能命中 §4.2 体积那条笔记，
        但同一节的「§4.2 子包」那条永远浮不上来 —— 它们之间没有任何可走的路。

        ── 只走结构上确定的关系 ──────────────────────────────────────
          笔记 --同 parent--> 兄弟笔记   （横走：同一本书里的其他页）
          笔记 --同节号----> 同节笔记    （横走：§4.2 体积 ↔ §4.2 子包）
          笔记 --parent----> 册         （上行：把目录端出来）
        绝不走 similar：它权重 0.70~0.85 全压在噪声地板（p50=0.791）上，
        摸过去是"同话题不同事"，不是"这件事的下一步"。

        ── 关系来源取 字段 ∪ 边 ─────────────────────────────────────
        历史数据有 parent_id 却建边时崩掉的（实测 16 条，都是 #15948 的）。
        只读 memory_links 会漏，只读字段会把将来跨页归属的边漏掉，所以取并集。

        max_add 是硬上限。笔记是"这一页里的那一段"，端出三四段还不够回答一个问题，
        再多就说明该直接读整页，而不是靠注入。
        """
        if not selected or max_add <= 0:
            return []

        have = {f["id"] for f in selected if f.get("id") is not None}
        # 起点有两类：
        #   笔记（link_type='note_of'）—— 可以找同节兄弟，也可以上行到册
        #   已归属某本册的 core    —— 只能上行到册（2026-11-14 新增）
        notes = [f for f in selected
                 if (f.get("link_type") or "") == "note_of" and f.get("parent_id")]

        note_parents = set()
        for f in notes:
            try:
                note_parents.add(int(f["parent_id"]))
            except (TypeError, ValueError):
                continue
        # 🔴 别在这里 note_parents -= have。册已经在上下文里，只说明"不用再端册"，
        #    不代表"不用找兄弟"——实测「403KB 那个子包」时结论卡 #15948 已置顶，
        #    这一减把同册兄弟一起减没了，整个扩展恒返回 0 条。
        #    两个判断分开：找兄弟看 note_parents，端册看上行的 `pid in have`。

        # ── 第二类起点：core → 册（2026-11-14）──────────────────────────
        # 旧注释写「碎片没有册可上」，那是因为当时 core→册 的 cpid 是
        # entity 重叠 / tags LIKE 焊出来的（人工判读一半是错的），不敢当结构边走。
        # 现在 cpid 必须过 cos≥0.72、且能在 memory_cpid_ledger 里复核。
        # 它只用来端册，不参与找同节兄弟：core 没有章节语境。
        core_hubs = set()
        _cids = [f["id"] for f in selected
                 if (f.get("link_type") or "") != "note_of" and f.get("id") is not None]
        if _cids:
            _ph = ",".join("?" for _ in _cids)
            for r in conn.execute(
                    "SELECT crystal_parent_id FROM memory_fragments "
                    "WHERE layer='core' AND id IN (%s) "
                    "  AND COALESCE(crystal_parent_id,'')<>''" % _ph, _cids):
                try:
                    core_hubs.add(int(r["crystal_parent_id"]))
                except (TypeError, ValueError):
                    continue

        hub_ids = note_parents | core_hubs
        if not hub_ids:
            return []

        paren_ph = ",".join("?" for _ in hub_ids)
        rows = conn.execute(
            """SELECT id, parent_id, user_tag, tags, text, layer, source,
                      importance, created_at, ts, weight, epistemic, authority_level,
                      embedding
               FROM memory_fragments
               WHERE link_type='note_of' AND dirty=1
                 AND COALESCE(superseded_by,'')=''
                 AND parent_id IN (%s)""" % paren_ph,
            list(hub_ids)).fetchall()

        def _sec(tag):
            """§4.2 体积 → 4.2；附录A → 附录A。同节判据靠它，不靠 vector。"""
            import re as _re
            t = tag or ""
            m = _re.search(r"[§$]\s*([0-9]+(?:\.[0-9]+)*)", t)
            if m:
                return m.group(1)
            m = _re.search(r"(附录\s*[A-Za-z])", t)
            return m.group(1) if m else ""

        anchor_secs = set()
        for f in notes:
            s = _sec(f.get("user_tag"))
            if s:
                anchor_secs.add(s)

        # 打分：同节 +1.0（结构确定），其余按与查询的余弦（只用来在兄弟里排先后）
        import json as _json
        cand = []
        for r in rows:
            if r["id"] in have:
                continue
            # core 的册只用来端目录，不拿来当同节兄弟：core 没有章节语境，
            # 把它那本册的章节全端出来会把注入冲垮
            try:
                if int(r["parent_id"]) not in note_parents:
                    continue
            except (TypeError, ValueError):
                continue
            try:
                emb = _json.loads(r["embedding"] or "[]")
            except Exception:
                emb = []
            sim = cosine_sim(ctx_emb, emb) if (ctx_emb and emb) else 0.0
            same_sec = 1.0 if (_sec(r["user_tag"]) and _sec(r["user_tag"]) in anchor_secs) else 0.0
            cand.append((same_sec * 2.0 + float(sim or 0.0), same_sec, r))

        cand.sort(key=lambda x: (-x[0], x[2]["id"]))
        out = []
        for score, same_sec, r in cand:
            if len(out) >= max_add:
                break
            # 既不同节、余弦又低于噪声地板 —— 那就是同一本书里碰巧的一段，不端
            if not same_sec and float(score) < NOTE_SIBLING_MIN_SIM:
                continue
            d = dict(r)
            d["_relevance"] = round(float(score), 3)
            d["_expand"] = "同节" if same_sec else "同册"
            out.append(d)

        # 上行：册的"目录条目"（标题 + 摘要头 + 本册章节清单），只在还有名额时给
        if len(out) < max_add:
            n_core_up = 0
            for pid in sorted(hub_ids):
                if len(out) >= max_add:
                    break
                # core 摸上来的册最多端 1 本：实测「16387 报错」会同时命中
                # #9510/#10454/#10705 三本册，max_add=3 全被占满，
                # 真正该看的碎片被挤掉。笔记的册不受此限（那是同一本书）。
                if pid in core_hubs and n_core_up >= 1:
                    continue
                hub = conn.execute(
                    "SELECT * FROM memory_fragments WHERE id=? AND dirty=1"
                    " AND COALESCE(superseded_by,'')=''", (pid,)).fetchone()
                if not hub:
                    continue
                secs = []
                for r in rows:
                    if int(r["parent_id"]) == pid and r["user_tag"]:
                        if r["user_tag"] not in secs:
                            secs.append(r["user_tag"])
                body = (hub["text"] or "").strip()
                # 🔴 目录必须排在标题之后、摘要之前。注入端对 knowledge 只留 200 字，
                #    清单放末尾等于没放 —— 而"这册里还有哪几节可翻"正是上册的唯一价值。
                _bl = body.split("\n")
                _title = _bl[0].strip() if _bl else ""
                _rest = "\n".join(_bl[1:]).strip()
                d = dict(hub)
                # 没有标注的册（大多数老页）不印空括号
                _idx = ("（本册共 %d 条标注：%s%s）" % (len(secs), " / ".join(secs[:12]),
                                                       " …" if len(secs) > 12 else "")
                        if secs else "")
                d["text"] = ("%s\n\n%s%s" % (_title, _idx + "\n\n" if _idx else "", _rest[:300]))
                d["_relevance"] = 0.0
                d["_expand"] = "上册"
                if pid in core_hubs:
                    n_core_up += 1
                out.append(d)
        return out[:max_add]

    @staticmethod
    def _scope_ngrams(text):
        """用于判断"这条约束和眼下的事有没有关系"的字面重合。

        中文短句没有词边界，用 2-gram 足够：实测「OTA 烧录」↔「USB 联机烧录」
        命中 "烧录"，「设备连不上」↔「本设备没有物理串口」命中 "设备"+"调试"。
        纯功能词剔掉，否则什么都能对上。

        🔴 2026-11-10 踩坑：一开始把 ASCII 也切 2-gram，结果 B 站链接
        `https://b23.tv/...` 和约束里的 `isd_download` 共享 "sb"/"tt"/"nl"/"ow"
        这些垃圾二元组，14 条查询里 4 条被误判成"相关"。ASCII 必须按整词取。
        """
        import re as _re
        t = (text or "").lower()
        t = _re.sub(r"https?://\S+|www\.\S+", " ", t)
        grams = set()
        for seg in _re.findall(r"[\u4e00-\u9fff]+", t):
            for i in range(len(seg) - 1):
                grams.add(seg[i:i + 2])
        words = set(_re.findall(r"[a-z][a-z0-9_]{2,}", t))
        return (grams - _SCOPE_STOP_GRAMS) | words

    @staticmethod
    def _query_tokens(query):
        """查询里的字面记号：ASCII 词（≥3 字符）+ 3 位以上数字/带单位数值。"""
        q = (query or "").lower()
        return {m.group(0) for m in re.finditer(
            r"[a-z][a-z0-9_.\-]{2,}|\d{3,}|\d+\.\d+|\d+(?:kb|mb)", q)}

    @staticmethod
    def _cn_terms(query, limit=8):
        """查询里的中文实词片段：连续汉字的 **3 字**滑窗，先滤掉含虚字的。

        🔴 2026-11-24：原来 `_query_tokens` 只收 ASCII 和数字，**中文一个都不收**
           ⇒ 纯中文提问（用户绝大多数提问）根本没有词面通道，全靠向量。
           实测「你还记得我之前说过外部检索有天花板吗」：全库最高余弦 0.574
           （低于噪声地板），而它的 3 字片段「外部检」「部检索」「天花板」在
           正确条目里都有 —— 词面本来是能救的，只是从来没被用上。

        🔴 为什么是 3 字不是 2 字：库里已验过的教训（见 shelf_tools 那一轮）——
           汉字 2-gram 靠巧合就能撞上（「行，那你先用 go 做吧」命中「你先告诉我…」），
           必须"连续命中 ≥2"才成立。3 字片段大量天然只出现一两次，精度够。

        🔴 必须先滤虚字再截断：这个词库里的关键片段几乎都在句尾
           （「…外部检索有天花板吗」的首 6 个片段是 你还记/还记得/记得我/…，
            真正的「外部检」「部检索」「天花板」全被截掉 —— 实测第一次加这个
            通道后那句查询依然是 0 条，就是栽在这里）。
        """
        out = []
        for run in re.findall(r"[\u4e00-\u9fff]{3,}", query or ""):
            for i in range(len(run) - 2):
                t = run[i:i + 3]
                if any(c in t for c in _CN_STOP_CHARS):
                    continue
                if t not in out:
                    out.append(t)
        return out[:limit]

    def _rare_tokens_global(self, conn, query, df_ratio=0.01):
        """查询里的稀有记号（按**全库** df 判定）。

        🔴 2026-11-10 踩坑：一开始按"候选池内 df ≤2"判稀有。可词面召回补进来的
           条目**全都含这个记号**，一合并就把池内 df 抬到 8，导致 `918` 反被判成
           不稀有、加成落空。稀有度是语料属性，不是池属性，必须查全库。
        """
        toks = self._query_tokens(query)
        if not toks:
            return set()
        try:
            total = conn.execute(
                "SELECT count(*) FROM memory_fragments WHERE dirty=1 "
                "AND layer IN ('core','knowledge')").fetchone()[0] or 1
        except Exception:
            return set()
        df_max = max(6, int(total * df_ratio))
        out = set()
        for t in toks:
            try:
                n = conn.execute(
                    "SELECT count(*) FROM memory_fragments WHERE dirty=1 "
                    "AND layer IN ('core','knowledge') AND text LIKE ?",
                    ("%" + t + "%",)).fetchone()[0]
            except Exception:
                continue
            if 0 < n <= df_max:
                out.add(t)
        return out

    def _lex_candidates(self, conn, query, limit=8):
        """词面召回：返回 (含稀有记号的条目, 硬记号集合, 中文软记号集合)。

        🔴 2026-11-10 必须做这一步：`OTA 包 918KB 和 403KB 的差别` 这条查询，
           正确答案 9602（靠 SPECIAL_OPT 宏解释 515KB 差）**根本不在 KNN 的
           27 条候选池里** —— 向量是 500 多字的均值，`918/403` 这点信息被完全
           稀释。所以候选池必须是 **向量 ∪ 词面** 的混合召回。

        🔴 硬 vs 软（2026-11-24）：ASCII/数字记号（918、VM_LEN、pybot）稀有度
           高，命中 1 个就能当"过门"的证据；中文 3 字片段不行 —— 实测
           「…DAG这种方式已经摸到上限了」的片段「种方式」把「…提出两种方式…」
           这类无关反思放进了注入，5 个名额被旧碎片占满。中文必须命中 ≥2 个。

        🔴 性能：别先 SELECT count(*) 再 SELECT rows —— 两遍全表 LIKE，
           实测 1.1s/次。这里只查一遍，用"返回行数是否达到 df_max+1"反推稀有度：
           达到 = 太常见，丢弃；没达到 = 稀有，行已经在手。
        """
        toks = self._query_tokens(query)
        cn = self._cn_terms(query) if len(re.findall(r"[\u4e00-\u9fff]", query or "")) >= 4 else []
        if not toks and not cn:
            return [], set(), set()
        try:
            total = self._topic_stats(conn)["total"] or 1
        except Exception:
            total = 4000
        df_max = max(6, int(total * 0.01))
        # 中文 3 字片段要求更严：它们数量多，df 门槛收到 0.3%（约 35 条）。
        df_max_cn = max(3, int(total * 0.003))
        # 硬记号（ASCII/数字）命中即强证据；软记号（中文 3 字片段）要命中 ≥2 个
        # 才算。理由见 _cn_terms 与 recall() 里那处 _lex_ok 的注释。
        rare, rare_cn, bags = set(), set(), []
        # 🔴 顺序必须确定：`list(set)[:4]` 受 PYTHONHASHSEED 影响，
        #   同一个问题两次跑会取到不同的记号子集 ⇒ 召回结果不稳定（实测 Q1 一次
        #   5 条、一次 3 条）。按"长记号优先、同长按字典序"固定。
        #   ASCII 记号精度最高，先取；中文片段补位。
        for t, cap in ([(x, df_max) for x in sorted(toks, key=lambda x: (-len(x), x))[:4]]
                       + [(x, df_max_cn) for x in cn[:4]]):
            try:
                rs = conn.execute(
                    "SELECT * FROM memory_fragments WHERE dirty=1 "
                    "AND layer IN ('core','knowledge') "
                    # 🔴 2026-11-13：这两条必须和 _reachable_pred() 一致。
                    #    漏了它，被雪藏的旧版本会从词面这条侧门回到上下文
                    #    （实测：知识页改版后，旧版靠 LIKE 命中进来，还因为 _lex>0
                    #     豁免了门槛，等于"作废"没生效）。
                    "AND COALESCE(superseded_by,'')='' "
                    "AND COALESCE(epistemic,'')<>'refuted' "
                    "AND text LIKE ? "
                    "ORDER BY ts DESC LIMIT ?",
                    ("%" + t + "%", cap + 1)).fetchall()
            except Exception:
                continue
            if not rs or len(rs) > cap:
                continue
            (rare_cn if t in cn else rare).add(t)
            bags.append(rs)
        if not rare and not rare_cn:
            return [], set(), set()
        # 纯中文查询没有硬记号 ⇒ need 置 99，只靠 hit_cn>=2 这一条判据。
        need = min(2, len(rare)) if rare else 99
        best = {}
        for rs in bags:
            for r in rs:
                txt = (r["text"] or "").lower()
                hit = sum(1 for tok in rare if tok in txt)
                hit_cn = sum(1 for tok in rare_cn if tok in txt)
                if hit < need and hit_cn < 2:
                    continue
                key = (hit + hit_cn)
                if r["id"] not in best or key > best[r["id"]][0]:
                    best[r["id"]] = (key, r)
        return ([v[1] for v in sorted(best.values(), key=lambda x: -x[0])[:limit]],
                rare, rare_cn)

    @staticmethod
    def _rare_query_tokens(query, rows, df_max=2):
        """查询里的"稀有词"——在本候选池里只出现 1~2 次的字面记号。

        为什么需要它：同一主题的档案（杰理 10 条晶体）彼此余弦都落在
        0.48~0.62 的噪声地板内，向量**排序能力为零**；但 `918`、`403`、
        `VM_LEN`、`16399` 这类记号在全池里只出现一两次，命中就是强证据。

        🔴 只收 ASCII 词（≥3 字符）和 3 位以上数字/带单位数值。
           中文 2-gram 不放进来：实测在 313 条同域语料上，2-gram 靠巧合
           就能撞上（「行，那你先用 go 做吧」命中「你先告诉我…」）。
        """
        q = (query or "").lower()
        toks = {m.group(0) for m in re.finditer(
            r"[a-z][a-z0-9_.\-]{2,}|\d{3,}|\d+\.\d+|\d+(?:kb|mb)", q)}
        toks = {t for t in toks if len(t) >= 2}
        if not toks:
            return set()
        df = {t: 0 for t in toks}
        for r in rows:
            txt = (r["text"] or "").lower()
            for t in toks:
                if t in txt:
                    df[t] += 1
        # df=0 的记号不是候选证据（条目不在池里，加了也没用）
        return {t for t, c in df.items() if 1 <= c <= df_max}

    def _constraint_in_scope(self, text, emb, query, query_emb):
        """跨话题约束的在场门控：字面重合 ≥2 个 2-gram，或语义相似度 ≥0.55。

        🔴 2026-11-10 实测：全库唯一一条 constraint 是「本设备没有物理串口」
        （蓝牙板的），过去不分话题全量在场 —— 8 个话题（含记忆调优、前端布局）
        每一轮都被强塞这一条。反向也测过：纯靠向量不区分（无关话题 0.50，
        真相关 0.53~0.65），所以必须字面 + 向量双通道。
        """
        if not query:
            return True                      # 拿不到当下话题时保持旧行为（宁可多在场）
        if query_emb and emb:
            try:
                if cosine_sim(query_emb, emb) >= 0.55:
                    return True
            except Exception:
                pass
        q = self._scope_ngrams(query)
        if not q:
            return False
        shared = q & self._scope_ngrams(text)
        return len(shared) >= 2

    def recall_guaranteed(self, exclude_ids=None, cap=2, topic_id=None, query=None):
        """常驻约束召回：**只有 source='constraint' 有资格"永远在场"**。

        2026-11-10 改造（实测驱动）：
        - 原来取 layer=knowledge 且 authority>=1，按 weight*importance 排序。
          结果 219/232 条是 8 月的 reflection_observation（自我批评小作文），
          weight 被合并到 3.0（cap）、importance 8.3 ⇒ 8 个不同话题**每一轮
          都注入同一批两条**，真正的 320 条知识晶体一条也进不来。
          观察句不是"必须遵守的准则"，它们的归宿是 core 语义召回。
        - 行为纪律另有专门通道（tools/self_memo 的行事备忘，常驻 672 字），
          不在这里重复占位。
        - 约束仍跨话题生效（2026-10-28 的教训：另开话题继续同一件事时不能失忆），
          但加相关性门控：同话题全进；跨话题要字面重合或语义够近。
        """
        if exclude_ids is None:
            exclude_ids = set()
        query_emb = None
        if query:
            try:
                query_emb = embed(query)
            except Exception:
                query_emb = None
        conn = self._conn()
        try:
            same = []
            if topic_id:
                same = conn.execute(
                    "SELECT * FROM memory_fragments "
                    "WHERE source='constraint' AND dirty=1 AND topic_id=? "
                    "AND COALESCE(epistemic,'')<>'refuted' "
                    "ORDER BY (weight * importance) DESC, id DESC LIMIT 8",
                    (topic_id,)).fetchall()
            cons = conn.execute(
                "SELECT * FROM memory_fragments "
                "WHERE source='constraint' AND dirty=1 "
                "  AND COALESCE(epistemic,'')<>'refuted' "
                "ORDER BY (weight * importance) DESC, id DESC LIMIT 24"
            ).fetchall()
            out, out_embs = [], []
            n_global = 0
            same_ids = {r["id"] for r in same}
            for row in list(same) + list(cons):
                d = dict(row)
                emb = None
                try:
                    emb = json.loads(d.get("embedding") or "[]")
                except Exception:
                    pass
                d.pop("embedding", None)
                if d.get("id") in exclude_ids:
                    continue
                is_cons = d.get("source") == "constraint"
                same_topic = bool(topic_id) and d.get("topic_id") == topic_id
                # 与已选条目近似去重（cos>0.70 视为同一教训家族：
                # 实测验证家族内部 0.72-0.87，跨主题 0.60-0.65）
                if emb and any(cosine_sim(emb, e) > 0.70 for e in out_embs):
                    continue
                # 跨话题约束要过相关性门控；同话题的照旧不限名额
                if not same_topic and not self._constraint_in_scope(
                        d.get("text") or "", emb, query, query_emb):
                    continue
                if not same_topic and n_global >= cap:
                    continue
                out.append(d)
                if emb:
                    out_embs.append(emb)
                if not same_topic:
                    n_global += 1
            return out
        finally:
            conn.close()


    # ── 路标（breadcrumb）────────────────────────────────────────────
    # 2026-11-10：用户原话「可以打一个 B，但不要打很多具体的事情，AI 自己可以去挖」。
    # 记忆块的高门槛保住了精度，代价是多数轮次整块为空 —— 但"空"和"没有"
    # 不是一回事。空帧应该仍然告诉模型「这里某个地方有东西，要挖你自己挖」，
    # 否则模型只能凭本次对话硬答。
    # 所以这里只产出**短标签 + 条数**，绝不返回正文：一条 40~60 字，
    # 与塞 5 条 300 字正文是 30 倍的 token 差，且不可能造成"答非所问"。
    _CRUMB_STOP = re.compile(r"^[\s　·•\-—–:：,，.。、\"'“”‘’【】\[\]()（）]+")

    @classmethod
    def _crumb_label(cls, text, limit=16):
        """从碎片正文里抽一个**短主题标签**（不返回内容）。

        只认行首【标题】或首句；正文中间出现的【如【MM:SS】】一律不看 ——
        曾经的诊断脚本用 re.search 全文找括号，抽出一堆格式标签，
        差点把 314 条好数据误判成垃圾。
        """
        t = " ".join((text or "").split())
        if not t:
            return ""
        m = re.match(r"^[【\[]([^】\]]{2,32})[】\]]", t)
        if m:
            return m.group(1).strip()
        # 去掉行首日期戳（2026-08-02 / 10-24 / 12:46）
        t = re.sub(r"^\d{4}-\d{2}-\d{2}\s*", "", t)
        t = re.sub(r"^\d{2}-\d{2}\s*", "", t)
        t = cls._CRUMB_STOP.sub("", t)
        # 取首个分句
        seg = re.split(r"[。；;！!？?\n]", t, 1)[0]
        seg = seg.strip()
        if not seg:
            seg = t
        return seg[:limit]

    # ── 记忆地图（memory map）─────────────────────────────────────
    # 用户原话（2026-11-10）：「记忆网络不可以顺着去吗？你可以打一个 B，
    # 但是不要打很多具体的事情，AI 自己可以去挖就行。」
    #
    # 🔴 走的弯路，别再走一遍：
    #   ① 用 `max cos >= 0.66` 当判据 → 12 条真实查询命中 **0** 条。BGE 中文
    #      噪声地板 0.58~0.62、真命中 0.72+，中间没有可用间隔。
    #   ② 改成 2-gram 重合 + IDF → 12/12 全触发，但标签全是噪声：
    #      「行，那你先用 go 做吧」命中「你先告诉我…」。400 条短标签 × 15 个
    #      2-gram，靠巧合就能撞上，小语料上 IDF 反而奖励这种巧合。
    #   ③ 正解 = 用库里**已有的 tags**（2951/4258 条带 tags）。它们是人为/半自动
    #      打的主题词，精确子串匹配即可，零巧合。谱系实测很干净：
    #      杰理67 / OTA93 / 大眼108 / 前端50 / 图居41 / 蓝牙遥控器25 / RCSP33 …
    #
    # 产出只有「主题词 + 条数」，**不含正文**：一行 60~100 字，与塞 5 条 300 字
    # 正文差 15 倍 token，且不可能造成答非所问。
    _map_cache = {"sig": None, "topics": [], "total": 0, "know": 0}

    # 这些是"内容类型"标签，不是主题：查询里出现它们不代表话题相关
    _TAG_TYPE_STOP = frozenset("""
        任务经验 教训 死路 错误 踩坑 经验 坑 验证 根因 实测 重要事项 血统
        方法论 技巧 工具经验 纠错 误判 排查方法 验证方法 反思沉淀 压缩 诊断
        判据 验收 修复 排查 bug 工具 工具坑 环境 路径 编码 下载 网络 缓存
        重启 超时 性能 协议 排序 调研 测试 部署 调试 搜索 修复 纠错
        task_result task_end narrative file_thought crystal meta_crystal
        auto_generated emerged task_template 任务重要信息 行为规则
    """.split())

    def _topic_stats(self, conn):
        """从 tags 里统计主题词谱系（带缓存，签名 = 条数+最大 id）。"""
        sig = tuple(conn.execute(
            "SELECT count(*), max(id) FROM memory_fragments f WHERE "
            + _reachable_pred("f") + " AND f.layer IN ('knowledge','core')"
            " AND COALESCE(f.link_type,'')<>'note_of'"
        ).fetchone())
        if self._map_cache["sig"] == sig:
            return self._map_cache
        rows = conn.execute(
            "SELECT f.tags FROM memory_fragments f WHERE " + _reachable_pred("f")
            + " AND f.layer IN ('knowledge','core') AND f.tags IS NOT NULL "
              "AND f.tags <> '' AND COALESCE(f.link_type,'')<>'note_of'"
        ).fetchall()
        cnt = {}
        for r in rows:
            for t in (r["tags"] or "").replace("，", ",").split(","):
                t = t.strip()
                if len(t) < 2 or t in self._TAG_TYPE_STOP:
                    continue
                cnt[t] = cnt.get(t, 0) + 1
        # 上限放宽到 400：原先截 80 名，`烧录`(7 条) 就掉出去了，
        # 查询「烧录还是失败」打不出路标。语料只有几百个主题词，全留不占内存。
        topics = [(t, c) for t, c in sorted(cnt.items(), key=lambda x: -x[1])
                  if c >= 3][:400]
        total = conn.execute(
            "SELECT count(*) FROM memory_fragments f WHERE " + _reachable_pred("f")
            + " AND f.layer IN ('knowledge','core')").fetchone()[0]
        know = conn.execute(
            "SELECT count(*) FROM memory_fragments f WHERE " + _reachable_pred("f")
            + " AND f.layer='knowledge'").fetchone()[0]
        self._map_cache = {"sig": sig, "topics": topics, "total": total, "know": know}
        return self._map_cache

    def memory_map(self, query=None, n_topics=5, n_hits=3):
        """返回记忆地图：{total, know, hits, topics}，全是主题词与条数，无正文。

        hits = 查询里**字面出现**的已知主题词（确定性，无巧合）；
        topics = 库里最厚的几个主题，作为目录兜底。
        """
        conn = self._conn()
        try:
            st = self._topic_stats(conn)
        finally:
            conn.close()
        hits = []
        if query:
            q = query[:300].lower()
            for t, c in st["topics"]:
                if len(t) < 2 or t.lower() not in q:
                    continue
                hits.append((t, c))
        hits.sort(key=lambda x: -x[1])
        picked = []
        for t, c in hits:
            # 长短主题词互相包含时只留一个（「记忆」与「记忆系统」不重复报）
            if any(t in p or p in t for p, _ in picked):
                continue
            picked.append((t, c))
            if len(picked) >= n_hits:
                break
        return {"total": st["total"], "know": st["know"],
                "hits": picked, "topics": st["topics"][:n_topics]}

    def _invalidate_emb(self):
        """向量被就地改写后必须丢缓存。

        🔴 2026-11-24：`_emb_memo` 按 id 缓存归一化向量，而本类有 4 处
           `UPDATE ... SET embedding=?`（改写知识页、合并、再总结、改编辑）。
           忘了失效 = 改完之后召回还在按**旧向量**找人，而且不报错、查不出来
           —— 典型的"同一语义两处各写一遍"。这几处都是低频路径（合并在
           夜里跑），全清一遍的代价（下一次 recall 重新解析 ~400 条）可接受。
        """
        if self._emb_memo:
            self._emb_memo.clear()

    def _fetch_candidates(self, conn, ctx_emb, top_k, layer, topic_id,
                          exclude_layers=None):
        """用 vec_index KNN 预筛候选碎片；不可用时回退全表扫描。

        候选池 = max(top_k × CANDIDATE_POOL_MULT, CANDIDATE_POOL_MIN)
        （原为 top_k*4=60，实测目标碎片仅 29.6% 在池内，是失命中首要瓶颈）。
        再从 memory_fragments 拉详情。五因子打分仍用 Python 端 cosine_sim
        重算 relevance，保证评分一致性。

        召回域 = dirty=1，或 dirty=0 但被活 story 吸收（INCLUDE_ARCHIVED，2026-10-14）。

        layer='core' 时自动包含 knowledge 层（成体系知识自然浮出，AI 无感）。
        exclude_layers: 从候选池里排除的层。注入端 Block5b 要 ("story",) ——
            故事有独立的常驻槽（Block5a），混进 top15 只会白占名额：
            实测 6 条查询里有 3 条的 top8 被 reflection_story 占据，
            而 server 在那之后又把 story 全部丢掉，等于名额被掏空。
        """
        # core 层查询自动带上 knowledge + story 层（成体系知识和叙事自然浮出，AI 无感）
        layers = ("core", "knowledge", "story") if layer == "core" else (layer,)
        if exclude_layers:
            layers = tuple(x for x in layers if x not in exclude_layers) or tuple(layers)
        layer_ph = ",".join("?" for _ in layers)
        reach = _reachable_pred("f")
        pool = max(top_k * CANDIDATE_POOL_MULT, CANDIDATE_POOL_MIN)

        if self.vec_index.is_available():
            # 🔴 2026-11-24：KNN 必须先多取，再按层过滤，最后截到 pool。
            #    原实现是"取满 pool 再过滤、过滤掉的名额不补"——
            #    实测 4 条真实提问（memory 专题），前 400 条里 archival 占
            #    215 / 248 / 165 / 255 条，过滤后有效候选只剩 185~235 条，
            #    等于池子被砍掉 41%~64%，边缘条目（如 #16172 活跃层内第 20~44 名）
            #    就这样被挤出 top_k，看着像"没记住"。
            #    取 3 倍再截断：KNN 顺序即相似度顺序，out 保序，
            #    语义等价于"过滤后仍取前 pool 条"，只是名额不再被别的层吃掉。
            knn = self.vec_index.query(self._vec_table, ctx_emb, top_k=pool * 3)
            if knn:
                rowids = [r["rowid"] for r in knn]
                # 分块查询：SQLite 变量上限 32766，池子可能上千
                out = []
                for i in range(0, len(rowids), 5000):
                    chunk = rowids[i:i + 5000]
                    placeholders = ",".join("?" for _ in chunk)
                    where = (f"f.id IN ({placeholders}) AND {reach} "
                             f"AND f.layer IN ({layer_ph})")
                    params = chunk + list(layers)
                    if topic_id:
                        where += " AND (f.topic_id=? OR f.topic_id IS NULL)"
                        params.append(topic_id)
                    out.extend(conn.execute(
                        f"SELECT * FROM memory_fragments f WHERE {where}", params
                    ).fetchall())
                if out:
                    # 🔴 SQL 的 IN(...) 不保序，必须按 KNN 的名次重排再截断，
                    #    否则 out[:pool] 切的是 rowid 序，等于随机丢一半。
                    _rank = {rid: i for i, rid in enumerate(rowids)}
                    out.sort(key=lambda r: _rank.get(r["id"], 1 << 30))
                    return out[:pool]
        # 回退：全表扫描
        params = list(layers)
        where_clauses = [reach, f"f.layer IN ({layer_ph})"]
        if topic_id:
            where_clauses.append("(f.topic_id=? OR f.topic_id IS NULL)")
            params.append(topic_id)
        return conn.execute(
            "SELECT * FROM memory_fragments f WHERE " + " AND ".join(where_clauses), params
        ).fetchall()

    def rebuild_index(self):
        """重建 vec_index。用于已有数据迁移或维度变更。返回入库条数。

        🔴 2026-11-10 三条硬教训（都踩过，改之前先读完）：
          ① self._conn() 不带 vec0 扩展 → CREATE VIRTUAL TABLE 报
             "no such module: vec0"，当年被 except 静默吞掉，主表没建成却
             照样往下写，事后既没索引也没报错。必须显式 load_vec_ext。
          ② 别先调 self.vec_index.is_available()：它自己开一条连接加载一次扩展，
             本函数再加载一次 = 同进程加载两遍 vec0，随后建表直接 segfault
             (exit 139，且崩溃前不打印任何东西)。全程只加载一次。
          ③ 插入必须用**同一条 conn**，别再走 vec_index.insert_many()（它会
             另开连接并发写同一个 vec0 表）。
        """
        conn = self._conn()
        try:
            from .vec_index import load_vec_ext
            if not load_vec_ext(conn):
                print("[vec] rebuild_index: vec0 扩展加载失败，放弃重建")
                return 0
            # 不清表也不 DROP：vec0 支持按 rowid delete+insert 覆盖，
            # 已存在的虚表直接复用（DROP 后再建在部分版本上同样会崩）。
            try:
                conn.execute(
                    f"""CREATE VIRTUAL TABLE IF NOT EXISTS {self._vec_table}
                        USING vec0(embedding FLOAT[{EMBEDDING_DIM}] distance_metric=cosine)"""
                )
                conn.commit()
            except sqlite3.OperationalError as e:
                print(f"[vec] rebuild_index: CREATE 失败 {e}")
                return 0
            rows = conn.execute(
                "SELECT f.id, f.embedding FROM memory_fragments f WHERE " + _reachable_pred("f")
            ).fetchall()
            count = 0
            # 🔴 2026-11-10 踩坑：这里必须用**同一条 conn** 写入。
            #   原来调 self.vec_index.insert_many()，那是另开一条连接再写同一个
            #   vec0 表 —— 主连接持着刚 CREATE 的虚表、副连接并发 INSERT，
            #   实测进程直接 segfault (exit 139)，且崩溃前不留任何输出。
            for r in rows:
                try:
                    emb = json.loads(r["embedding"])
                except Exception:
                    continue
                # 维度守卫：库里残留旧代模型向量（256 维），直接入索引会 Dimension mismatch
                if not emb or len(emb) != EMBEDDING_DIM:
                    continue
                try:
                    conn.execute(
                        f"DELETE FROM {self._vec_table} WHERE rowid=?", (r["id"],))
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute(
                        f"INSERT INTO {self._vec_table}(rowid, embedding) VALUES (?, ?)",
                        (r["id"], json.dumps(emb)))
                except sqlite3.OperationalError:
                    continue
                count += 1
                if count % 2000 == 0:
                    conn.commit()
            conn.commit()
            return count
        finally:
            conn.close()

    def _five_factor_score(self, row, relevance, now, query_entities=None,
                           current_topic=None):
        """recency × relevance × importance × weight × entity_bonus × topic_bonus."""
        # 1. Recency
        created_at = row["created_at"]
        age_days = (now - created_at) / 86400.0
        _layer = (row["layer"] if "layer" in row.keys() else "") or ""
        if _layer == "knowledge":
            # 知识晶体是"成体系结论"，不该像情景记忆那样 30 天掉一半。
            # 实测 314 条知识里 80% 是 9~10 月的，按 30 天半衰期只剩 0.36 分，
            # 被隔天的碎片全面压住 —— 知识库等于不在场。
            recency = max(0.5 ** (age_days / 180.0), 0.6)
        else:
            recency = max(0.5 ** (age_days / DECAY_HALF_LIFE_DAYS), DECAY_FLOOR)

        # 2. Relevance (already computed)

        # 3. Importance (1-10 → 0.1-1.0)
        importance = row["importance"] / 10.0

        # 4. Weight (with raw_count correction)
        weight = row["weight"] * (1 + 0.1 * min(row["raw_count"], 10))

        # 5. Entity match bonus
        entity_bonus = 1.0
        if query_entities:
            frag_entities = json.loads(row["entity_ids"] or "[]")
            if frag_entities and any(eid in frag_entities for eid in query_entities):
                entity_bonus = ENTITY_BONUS

        # 6. Topic match（任务感知，2026-09-04 串台修复）
        # 归属当前任务 ×1.2；无归属（老数据）×1.0 不动；其他任务 ×0.85 降权
        # 1.5×0.85=1.275>1.0：实体强证据的跨任务碎片仍高于无实体命中者，不误伤真相关
        if current_topic:
            frag_topic = row["topic_id"] or ""
            if _layer == "knowledge":
                # 知识晶体天生跨任务复用（"杰理 OTA 打包要点"在三个任务里都成立）。
                # 原来它带的是当年那个任务的 id ⇒ 在新任务里按"别的任务"×0.85 降权，
                # 加权利旧之后知识库几乎进不了 top5（实测注入占比 2%）。
                topic_bonus = 1.05
            elif frag_topic == current_topic:
                topic_bonus = TOPIC_BONUS_SAME
            elif frag_topic:
                topic_bonus = TOPIC_BONUS_OTHER
            else:
                topic_bonus = 1.0
        else:
            topic_bonus = 1.0

        if SCORING_MODE == "geo_rel_dominant":
            # 几何平均 + relevance 主导：保持量纲，不让恒久下跌因子把分数压死
            score = ((max(relevance, 1e-9) ** SCORE_W_RELEVANCE)
                     * (max(recency, 1e-9) ** SCORE_W_RECENCY)
                     * (max(importance, 1e-9) ** SCORE_W_IMPORTANCE)
                     * (max(weight, 1e-9) ** SCORE_W_WEIGHT)
                     * entity_bonus * topic_bonus)
            return score

        return recency * relevance * importance * weight * entity_bonus * topic_bonus

    def _mmr_select(self, scored, top_k, conn=None, now=None):
        """MMR (Maximal Marginal Relevance) selection.

        scored: [(fragment_dict, score), ...]  fragment 内含 _relevance（真 cosine）

        性能注记（2026-10-14）：原实现内层对每个候选都重新 json.loads 已选条目与
        候选的 embedding，候选池从 60 拉到 400 后变成 O(top_k × N × 已选) 次解析
        + 纯 Python cosine，实测单次 recall 要 6-12s（rebuild 才 0.3s）。
        改为：预解析所有候选向量成 numpy 数组 + 矩阵运算取 max_dup。
        """
        import numpy as _np

        if not scored:
            return []
        # 预解析：id、relevance、综合分、向量
        ids, rels, ranks, vecs = [], [], [], []
        for f, score in scored:
            v = self._row_emb_np(f)
            ids.append(f["id"])
            rels.append(f.get("_relevance", score))
            # 🔴 2026-11-24：排序用**综合分**，不是裸 cosine。
            #   原来这里写的是 `rels.append(f.get("_relevance", score))`，
            #   于是上面 _five_factor_score 算出来的 recency/importance/weight/
            #   entity/topic 全部只在 `score >= threshold` 那道门上起作用，
            #   一到真正挑条目就被丢掉，排序退化成纯余弦。
            #   实测（40 条真实提问自动标注）：前 20 名的余弦跨度只有 0.063，
            #   第 1 名和第 20 名在那个距离上就是随机排列 —— 用户说的
            #   「该记的记不住、记了也排不到前面」正是这一行造成的。
            #   词面稀有词加成（LEX_BONUS_STEP）也因此从"只用来绕门"变成"能改排名"。
            ranks.append(float(score))
            if v.size:
                vecs.append(v)
            else:
                vecs.append(None)
        rels = _np.asarray(rels, dtype=_np.float32)
        ranks = _np.asarray(ranks, dtype=_np.float32)
        valid = [i for i, v in enumerate(vecs) if v is not None]
        if valid:
            mat = _np.vstack([vecs[i] for i in valid])   # 归一化后 cosine = 点积
        else:
            mat = None
        valid_pos = {vi: k for k, vi in enumerate(valid)}

        selected, sel_mask = [], []
        for _ in range(top_k):
            if mat is not None and sel_mask:
                dup = mat @ mat[sel_mask].T                    # (N, n_sel)
                max_dup = dup.max(axis=1)
            else:
                max_dup = _np.zeros(len(ids), dtype=_np.float32)
            mmr = MMR_LAMBDA * ranks - (1 - MMR_LAMBDA) * max_dup
            if selected:
                mmr[sel_mask] = -1.0                        # 已选的不再选
            k = int(_np.argmax(mmr))
            if mmr[k] < -0.5:
                break
            f = scored[k][0]
            # 字段清晰化：
            # - relevance: 真 cosine 相似度（0~1），下游 0.66 下限判据读的就是它
            # - score: 综合分（recency × relevance × importance × weight × entity）
            # - similarity: 已废弃（曾误导下游以为是 cosine）
            f["relevance"] = float(rels[k])
            f["score"] = float(ranks[k])
            f.pop("similarity", None)  # 清除旧误导字段
            f.pop("_relevance", None)  # 清理临时字段
            selected.append(f)
            ranks[k] = -1e9                       # 排除已选
            rels[k] = -1e9
            if k in valid_pos:
                sel_mask.append(valid_pos[k])
            if conn and now is not None:
                conn.execute(
                    "UPDATE memory_fragments SET recall_count=recall_count+1, last_recalled=? WHERE id=?",
                    (now, f["id"])
                )
        return selected

    def _fetch_causal_neighbors(self, selected, query_entities, conn,
                                limit=None, min_weight=None, ctx_emb=None):
        """Follow causal edges one hop from already-selected fragments.

        ── 2026-10-15 统一边库改造 ──────────────────────────────
        真因果边写在 memory_links（link_type IN ('cause','causal')），
        而旧实现读 memory_relations.edge_type='causal'——那张表实测 0 条，
        函数恒返回 []，而补 query_entities 也救不了（读的表本身就是空的）。

        两处修正：
          ① 数据源改 memory_links（真边在这：cause 228 + causal 128）
          ② 遍历锚点改用"已选碎片的 id"，不再依赖 query_entities 是否被上游传入
             （旧锁：server.py 不传 query_entities，入口根本进不来）

        边按无向处理（写入侧 PRIMARY KEY(from_id,to_id) 只存单向）。
        限额 limit（默认 CAUSAL_PROPAGATION_MAX=1）：链长误差 0.9^n 不允许放开。
        """
        if limit is None:
            limit = CAUSAL_PROPAGATION_MAX
        if min_weight is None:
            min_weight = CAUSAL_PROPAGATION_MIN_CONFIDENCE
        if not selected or limit <= 0:
            return []
        try:
            selected_ids = [f["id"] for f in selected if f.get("id") is not None]
            if not selected_ids:
                return []
            ph = ",".join("?" for _ in selected_ids)
            rows = conn.execute(
                """SELECT from_id, to_id, weight FROM memory_links
                   WHERE link_type IN ('cause','causal')
                       AND weight >= ?
                       AND (from_id IN ({ph}) OR to_id IN ({ph}))
                   ORDER BY weight DESC
                   LIMIT 40""".format(ph=ph),
                [min_weight] + selected_ids + selected_ids
            ).fetchall()
            if not rows:
                return []

            anchors = set(selected_ids)
            best = {}
            for r in rows:
                a, b = r["from_id"], r["to_id"]
                other = b if a in anchors else a
                if other in anchors or other is None:
                    continue
                w = float(r["weight"] or 0.0)
                if w > best.get(other, 0.0):
                    best[other] = w
            if not best:
                return []

            reach = _reachable_pred("f")
            result = []
            seen = set(selected_ids)
            for nid, w in sorted(best.items(), key=lambda kv: kv[1], reverse=True):
                if nid in seen:
                    continue
                row = conn.execute(
                    """SELECT f.* FROM memory_fragments f
                       WHERE f.id = ?
                           AND f.layer IN ('core','knowledge','story')
                           AND """ + reach,
                    (nid,)
                ).fetchone()
                if not row:
                    continue
                d = dict(row)
                d["_causal_score"] = w
                d["_causal_propagation"] = True
                # 补 relevance：注入层 _score 由 rel^0.70 主导，不给的话
                # 扩散出来的邻居会被算成 ~0 分，在最后一步被扔掉（边白修）。
                # 用邻居自己的 embedding 跟原查询算真 cosine，不借用锚点的分数。
                try:
                    _nemb = json.loads(d.get("embedding") or "[]")
                    if ctx_emb and _nemb:
                        d["relevance"] = cosine_sim(ctx_emb, _nemb)
                except Exception:
                    pass
                result.append(d)
                seen.add(nid)
                if len(result) >= limit:
                    break
            return result
        except Exception:
            return []


    def recall_archive(self, context_text, top_k=RECALL_ARCHIVE_TOP_K,
                       threshold=RECALL_ARCHIVE_THRESHOLD):
        """Recall from archive layer. If hit with importance ≥ 7, reactivate to core."""
        if not context_text or not context_text.strip():
            return []

        ctx_emb = embed(context_text)
        if not ctx_emb or all(v == 0 for v in ctx_emb):
            return []

        conn = self._conn()
        try:
            now = time.time()
            rows = conn.execute(
                "SELECT * FROM memory_archive"
            ).fetchall()

            scored = []
            for row in rows:
                emb = json.loads(row["embedding"])
                if not emb or len(emb) == 0:
                    continue
                sim = cosine_sim(ctx_emb, emb)
                score = sim * (row["importance"] / 10.0)
                if score >= threshold:
                    scored.append((dict(row), score))

            scored.sort(key=lambda x: x[1], reverse=True)
            top = scored[:top_k]

            # Activate back to core if importance ≥ pin threshold
            activated = []
            for entry, score in top:
                if entry["importance"] >= IMPORTANCE_PIN_THRESHOLD:
                    # Check not already in core
                    existing = conn.execute(
                        "SELECT id FROM memory_fragments WHERE dirty=1 AND text=? AND layer='core'",
                        (entry["text"],)
                    ).fetchone()
                    if not existing:
                        cur = conn.execute(
                            """INSERT INTO memory_fragments
                               (text, ts, embedding, weight, importance, layer, entity_ids,
                                raw_count, epistemic, created_at, source)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            (entry["text"], entry["ts"], entry["embedding"],
                             WEIGHT_DEFAULT, entry["importance"], "core",
                             entry["entity_ids"], 1, "experience", now, "archive_reactivated")
                        )
                        activated.append(cur.lastrowid)
            conn.commit()
            return [dict(e[0]) for e in top]
        finally:
            conn.close()

    def move_to_archive(self, fragment_id):
        """Move a fragment from core layer to archive layer."""
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM memory_fragments WHERE id=? AND dirty=1",
                (fragment_id,)
            ).fetchone()
            if not row:
                return False
            now = time.time()
            conn.execute(
                """INSERT INTO memory_archive
                   (fragment_id, text, ts, embedding, importance, entity_ids, archived_at, source)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (row["id"], row["text"], row["ts"], row["embedding"],
                 row["importance"], row["entity_ids"], now, "decay")
            )
            # Mark as archival layer (not deleted)
            conn.execute(
                "UPDATE memory_fragments SET layer='archival', last_recalled=? WHERE id=?",
                (now, fragment_id)
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def move_to_core(self, fragment_id):
        """Reactivate an archival fragment back to core."""
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM memory_fragments WHERE id=? AND dirty=1",
                (fragment_id,)
            ).fetchone()
            if not row:
                return False
            conn.execute(
                "UPDATE memory_fragments SET layer='core', weight=? WHERE id=?",
                (WEIGHT_DEFAULT, fragment_id)
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def prune(self):
        """v4.0: No hard cap. Bidirectional core↔archival migration.

        - Core fragments: 30 days no recall + importance < 7 → archive
        - Archive fragments: never deleted
        - Entities: deactivation handled by entity_store separately
        Returns count of migrated fragments.
        """
        conn = self._conn()
        try:
            now = time.time()
            migrated = 0

            # Core → archival: 30 days no recall + importance < pin threshold
            stale_core = conn.execute(
                """SELECT id, importance, last_recalled, created_at
                   FROM memory_fragments
                   WHERE dirty=1 AND layer='core'"""
            ).fetchall()

            for row in stale_core:
                last_touch = max(row["last_recalled"] or 0, row["created_at"])
                age_days = (now - last_touch) / 86400.0
                if age_days > ACTIVE_RECENCY_DAYS and row["importance"] < IMPORTANCE_PIN_THRESHOLD:
                    self.move_to_archive(row["id"])
                    migrated += 1

            conn.commit()
            return migrated
        finally:
            conn.close()

    def _anchors(self, n=3, layer="core"):
        """Get top-n highest-weight fragments (identity anchors)."""
        # core 层包含 knowledge + story 层（同 _fetch_candidates 逻辑）
        layers = ("core", "knowledge", "story") if layer == "core" else (layer,)
        layer_ph = ",".join("?" for _ in layers)
        conn = self._conn()
        try:
            now = time.time()
            cutoff = now - 30 * 86400
            rows = conn.execute(
                f"""SELECT * FROM memory_fragments
                   WHERE dirty=1 AND COALESCE(superseded_by,'')=''
                     AND layer IN ({layer_ph}) AND created_at > ?
                   ORDER BY weight DESC LIMIT ?""",
                list(layers) + [cutoff, n]
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ── Backward compat: v3 methods ─────────────────

    def recall_by_topic(self, topic_id, limit=10):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM memory_fragments WHERE dirty=1 AND topic_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (topic_id, limit)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_latest_fragment_id(self, topic_id):
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT id FROM memory_fragments WHERE dirty=1 AND topic_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (topic_id,)
            ).fetchone()
            return row["id"] if row else None
        finally:
            conn.close()

    def _effective_weight(self, weight, created_at, now):
        age_days = (now - created_at) / 86400.0
        decay = 0.5 ** (age_days / DECAY_HALF_LIFE_DAYS)
        return max(weight * decay, DECAY_FLOOR * weight)

    def reinforce(self, keyword, boost=0.5, cap=5.0):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, text, weight FROM memory_fragments WHERE dirty=1 AND text LIKE ?",
                (f"%{keyword}%",)
            ).fetchall()
            count = 0
            for row in rows:
                new_w = min(row["weight"] + boost, cap)
                conn.execute("UPDATE memory_fragments SET weight=? WHERE id=?", (new_w, row["id"]))
                count += 1
            conn.commit()
            return count
        finally:
            conn.close()

    # ── CMN P3/P4: 晶体字段管理 ───────────────────────

    def update_cmn_fields(self, fragment_id, **kwargs):
        """更新晶体的 CMN 字段。

        供反思回路（P4）提拔权威、衰减置信度等使用。
        支持的字段：authority_level, confidence_decay, last_hash_verified_at,
                   crystal_parent_id, raw_source_id, node_type。

        安全约束：AI 工具不能直接调此方法设 authority_level=1，
        只能通过反思回路（P4）的提拔逻辑间接设。
        """
        allowed = {"authority_level", "confidence_decay", "last_hash_verified_at",
                   "crystal_parent_id", "raw_source_id", "node_type"}
        updates = []
        vals = []
        for k, v in kwargs.items():
            if k in allowed:
                updates.append(f"{k}=?")
                vals.append(v)
        if not updates:
            return False
        vals.append(time.time())  # updated_at
        updates.append("last_recalled=?")
        # last_recalled 不该被这里改，改回 created_at 逻辑——其实用 last_recalled 作"最后访问"也行
        # 修正：只更新 updated_at 风格，加个 updated_at 字段更新
        updates[-1] = "last_recalled=?"
        # 简化：用 last_recalled 兼容（表里没 updated_at）
        vals[-1] = time.time()
        vals.append(fragment_id)
        conn = self._conn()
        try:
            conn.execute(
                f"UPDATE memory_fragments SET {', '.join(updates)} WHERE id=?",
                vals
            )
            conn.commit()
            return True
        except Exception:
            return False
        finally:
            conn.close()

    def promote_to_authority(self, fragment_id) -> bool:
        """将普通晶体提拔为权威晶体（P4 反思回路调用）。"""
        return self.update_cmn_fields(fragment_id, authority_level=1)

    def link_cores_to_knowledge(self, knowledge_id: int, topic_tag: str = None,
                                limit: int = 8, min_sim: float = 0.72,
                                relink: bool = False, dry_run: bool = False) -> int:
        """把同主题的 core 碎片关联到 knowledge 晶体（建立血统）。

        2026-11-14 重写。旧版是三条 OR 旁路：
          1) entity_ids 重叠 —— 全库 1,134 个实体全是代码 token（dag/pending/
             transition），任何两段技术文本都能"重叠"，等于没有判据；
          2) tags LIKE —— remember_knowledge 填主题（长词）、core 填标签（短词），
             语义根本不对齐；
          3) cos ≥ 0.72 —— 低于本语料噪声地板（无关内容 p50=0.791）。
        实测 204 条归属人工抽 12 条只有 5 对，而写入条件是
        `WHERE crystal_parent_id IS NULL` ⇒ 错的钢印写进去永不复核。

        新版判据（2026-11-14 二轮，12 条人工判读标定）：
          只有一个硬门槛 —— **cos ≥ 0.72**，任何字面证据都不能绕过它。
          字面证据只用来排序（决定名额里谁进）。

        为什么最后落在 0.72（就是旧版那个数）：
          第一版让字面证据把门槛降到 0.60，抽 12 条判读 8 对 4 错；
          错的 4 条 cos 全 ≤ 0.75，且「强证据」全是全项目高频词
          （bigeyezero / self_audit / p90 / remember_knowledge）——
          没有主题区分度，却能凭一个字面词把门槛拉低 0.1。
          0.70 时抽 12 条：6 对 3 半 3 错（三条错的全在 0.700~0.753）。
          0.72 时再抽 12 条：**10 对 2 错**（剩下的两错是「只共享项目名
          bigeye5」和「零共享但 cos 0.749」，属于这套特征的天花板）。
          归属总量 1783 → 795 条 / 280 本册。

        🔴 所以旧版真正的病根不是 0.72 这个阈值，而是三条 OR 旁路：
           实测判错的 204 条里，几条典型错的 cos 是 0.467 / 0.575 / 0.531，
           本来一条都过不了 0.72，是 entity 重叠和 tags LIKE 放进来的。

        可复核：每次归属同时写 memory_links(link_type='part_of') 边（可删）。
        `relink=True` 先解绑本函数写过的再重算；`dry_run=True` 只算不写。
        """
        # 复核：解绑本函数写过的
        # 🔴 不能用 memory_links 认领：那张表的唯一键是 (from_id, to_id)，
        #    与边类型无关。实测重算时大量 core↔册 早已有 similar 边，
        #    再插 part_of 就 UNIQUE 冲突，整本册的事务回滚 —— 778 条里丢 17 条。
        # 所以归属另记一张台账（fid 主键），边只作为图上的藤。
        if relink:
            conn = self._conn()
            try:
                self._ensure_cpid_ledger(conn)
                old = conn.execute(
                    "SELECT fid FROM memory_cpid_ledger WHERE kid=?",
                    (knowledge_id,)).fetchall()
                for r in old:
                    conn.execute(
                        "UPDATE memory_fragments SET crystal_parent_id=NULL "
                        "WHERE id=? AND crystal_parent_id=?",
                        (r["fid"], str(knowledge_id)))
                conn.execute("DELETE FROM memory_cpid_ledger WHERE kid=?",
                             (knowledge_id,))
                conn.commit()
            finally:
                conn.close()
            self._core_pool_cache = None
            self._assigned_ids = set()

        conn = self._conn()
        try:
            krow = conn.execute(
                "SELECT id, text, tags, embedding FROM memory_fragments "
                "WHERE id=? AND layer='knowledge'",
                (knowledge_id,)
            ).fetchone()
        finally:
            conn.close()
        if not krow:
            return 0
        try:
            k_emb = json.loads(krow["embedding"] or "[]")
        except Exception:
            k_emb = []
        if not k_emb:
            return 0

        k_strong, k_weak = _evidence_tokens(krow["text"] or "")
        if not k_strong and not k_weak:
            return 0

        assigned = getattr(self, "_assigned_ids", None)
        if assigned is None:
            assigned = self._assigned_ids = set()

        scored = []
        for c in self._core_pool():
            if c["id"] in assigned or not c["emb"]:
                continue
            sim = cosine_sim(k_emb, c["emb"])
            if sim < min_sim:                 # 硬门槛，字面证据不得绕过
                continue
            s_hit = len(c["strong"] & k_strong)
            w_hit = len(c["weak"] & k_weak)
            # 排序：强证据（罕见标识符）为主，cos 为辅。
            # 不加权的话，Flux 那种共享 15 个标识符的会被一堆"都提到文件"的挤掉。
            score = s_hit * 1.0 + w_hit * 0.05 + sim
            scored.append((score, sim, s_hit, w_hit, c["id"]))

        scored.sort(key=lambda x: -x[0])
        picked = scored[:limit]
        self.last_link_detail = [
            {"id": fid, "sim": round(sim, 3), "strong": sh, "weak": wh,
             "score": round(sc, 3)}
            for sc, sim, sh, wh, fid in picked
        ]
        if dry_run or not picked:
            return len(picked)

        now = time.time()
        conn = self._conn()
        try:
            self._ensure_cpid_ledger(conn)
            for sc, sim, sh, wh, fid in picked:
                conn.execute(
                    "UPDATE memory_fragments SET crystal_parent_id=?, last_recalled=? "
                    "WHERE id=? AND crystal_parent_id IS NULL",
                    (str(knowledge_id), now, fid))
                conn.execute(
                    "INSERT OR REPLACE INTO memory_cpid_ledger(fid, kid, sim, at) "
                    "VALUES(?,?,?,?)",
                    (fid, knowledge_id, round(sim, 4), now))
                # 边是给图看的藤；唯一键 (from,to) 可能已被 similar 占着，
                # 冲突就跳过（台账才是真凭据）
                conn.execute(
                    "INSERT OR IGNORE INTO memory_links(from_id, to_id, link_type, weight, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (fid, knowledge_id, "part_of", round(sim, 4), now))
                assigned.add(fid)
            conn.commit()
        finally:
            conn.close()
        return len(picked)

    def _ensure_cpid_ledger(self, conn):
        """归属台账：fid 主键 ⇒ 一条碎片只归一本册，且天然可复核。

        为什么不用 memory_links 认领：那张表的唯一键是 (from_id, to_id)，
        与 link_type 无关。实测重算时有大量 core↔册 早就存在 similar 边，
        再插一条 part_of 就 UNIQUE 冲突、整本册事务回滚（778 条丢 17 条）。
        """
        conn.execute(
            "CREATE TABLE IF NOT EXISTS memory_cpid_ledger ("
            "  fid INTEGER PRIMARY KEY,"
            "  kid INTEGER NOT NULL,"
            "  sim REAL,"
            "  at  REAL)")

    def _core_pool(self):
        """未归属 core 的候选池（id / embedding / 字面证据），5 分钟缓存。

        旧版每个知识页都对全表 core 重新 SELECT + json.loads(embedding)：
        372 个知识页 × 15k 条 = 数百万次解析，单这一项跑掉 662 秒。
        这里只解析一遍。
        """
        now = time.time()
        cache = getattr(self, "_core_pool_cache", None)
        if cache is not None and cache[0] > now:
            return cache[1]
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, embedding, text FROM memory_fragments "
                "WHERE layer='core' AND dirty=1 AND crystal_parent_id IS NULL"
            ).fetchall()
        finally:
            conn.close()
        pool = []
        for r in rows:
            try:
                emb = json.loads(r["embedding"] or "[]")
            except Exception:
                emb = []
            if not emb:
                continue
            strong, weak = _evidence_tokens(r["text"] or "")
            pool.append({"id": r["id"], "emb": emb, "strong": strong, "weak": weak})
        self._core_pool_cache = (now + 300, pool)
        return pool

    def link_materials(self, story_id: int, source_ids: list) -> int:
        """把素材碎片关联到 story 并归档（P6 叙事沉淀用）。

        更新碎片的 crystal_parent_id 指向 story，同时 dirty=0 归档——
        碎片不再参与常规召回（recall/search_by_text/get_chain 默认 dirty=1），
        但仍保留在 memory_fragments 表里，trace_memory 主动追溯时可调出。
        返回归档条数。
        """
        if not source_ids:
            return 0
        conn = self._conn()
        try:
            now = time.time()
            count = 0
            for fid in source_ids:
                cur = conn.execute(
                    "UPDATE memory_fragments SET crystal_parent_id=?, dirty=0, last_recalled=? "
                    "WHERE id=? AND layer='core' AND dirty=1",
                    (str(story_id), now, fid)
                )
                count += cur.rowcount
            conn.commit()
            return count
        finally:
            conn.close()

    def find_story_by_topic(self, topic: str, topic_id: str = None,
                            topic_emb: list = None,
                            similarity_threshold: float = 0.72) -> dict:
        """找同主题已存在的 story（P6 故事唯一化用）。

        匹配优先级：
        1. topic_id 完全相同（同任务下的故事）
        2. tags 字段完全相同（同主题标签）
        3. embedding 相似度 ≥ threshold（语义同主题）

        threshold 默认 0.72——和碎片聚类阈值（STORY_CONSOLIDATION_THRESHOLD）
        一致：碎片间 0.72 算同主题，story 间也用同标准判断"同主题"。

        topic_emb 参数（推荐）：直接传入碎片组的 embedding 均值。
        比用 topic 文本重新 embed 更准——因为 topic 通常是碎片前20字，
        短文本和 story 长叙事文本的 embedding 相似度天然偏低。
        用碎片组 embedding 均值匹配 story embedding，是同维度对同维度。

        返回最相关的一条 story dict，没有则返回 None。
        """
        conn = self._conn()
        try:
            # 1. topic_id 精确匹配
            if topic_id:
                row = conn.execute(
                    "SELECT * FROM memory_fragments WHERE layer='story' AND dirty=1 "
                    "AND topic_id=? ORDER BY created_at DESC LIMIT 1",
                    (topic_id,)
                ).fetchone()
                if row:
                    return dict(row)

            # 2. tags 精确匹配
            if topic:
                row = conn.execute(
                    "SELECT * FROM memory_fragments WHERE layer='story' AND dirty=1 "
                    "AND tags=? ORDER BY created_at DESC LIMIT 1",
                    (topic,)
                ).fetchone()
                if row:
                    return dict(row)

            # 3. embedding 相似度匹配
            # 优先用传入的 topic_emb（碎片组均值），否则用 topic 文本 embed
            from .embedder import embed, cosine_sim
            query_emb = topic_emb
            if not query_emb and topic:
                query_emb = embed(topic)
            if query_emb:
                rows = conn.execute(
                    "SELECT * FROM memory_fragments WHERE layer='story' AND dirty=1 "
                    "ORDER BY created_at DESC LIMIT 50"
                ).fetchall()
                best, best_sim = None, 0.0
                for r in rows:
                    try:
                        emb = json.loads(r["embedding"])
                        if not emb:
                            continue
                        sim = cosine_sim(query_emb, emb)
                        if sim > best_sim:
                            best_sim, best = sim, dict(r)
                    except Exception:
                        continue
                if best and best_sim >= similarity_threshold:
                    return best
            return None
        finally:
            conn.close()

    def update_story(self, story_id: int, text: str, source_ids: list,
                     event_time: str = None, event_span: str = None,
                     tags: str = None) -> bool:
        """更新已有 story 的内容和素材来源（P6 故事唯一化用）。

        同主题新碎片进来时，重新叙事后用这个方法更新 story：
        - text/event_time/event_span/tags 更新为合并后的新值
        - source_ids 追加新碎片 id（去重）
        - 重新计算 embedding
        - importance 微涨（持续积累的话题更重要）
        """
        from .embedder import embed
        conn = self._conn()
        try:
            # 取现有 source_ids，追加新的
            row = conn.execute(
                "SELECT source_ids, importance FROM memory_fragments WHERE id=? AND layer='story'",
                (story_id,)
            ).fetchone()
            if not row:
                return False

            existing_ids = []
            try:
                existing_ids = json.loads(row["source_ids"]) if row["source_ids"] else []
            except Exception:
                existing_ids = []
            merged_ids = list(dict.fromkeys(existing_ids + source_ids))  # 去重保序

            new_emb = embed(text)
            emb_json = json.dumps(new_emb) if new_emb else "[]"
            new_importance = min(10.0, (row["importance"] or 6.5) + 0.2)

            conn.execute(
                """UPDATE memory_fragments
                   SET text=?, embedding=?, source_ids=?, event_time=?, event_span=?,
                       tags=?, importance=?, last_recalled=?, recall_count=recall_count+1
                   WHERE id=?""",
                (text, emb_json, json.dumps(merged_ids), event_time, event_span,
                 tags, new_importance, time.time(), story_id)
            )
            self._invalidate_emb()
            conn.commit()

            # 同步 vec_index（先删后插）
            if new_emb:
                try:
                    self.vec_index.delete(self._vec_table, story_id)
                except Exception:
                    pass
                try:
                    self.vec_index.insert(self._vec_table, story_id, new_emb)
                except Exception as e:
                    print(f"[memory] vec_index sync skipped on update: {e}")
            return True
        finally:
            conn.close()

    # ── 观察整合（吸取 hindsight consolidation） ────────────────

    def find_similar_knowledge(self, text: str, threshold: float = 0.72,
                               limit: int = 3) -> list:
        """找与文本相似的 observation（knowledge 层）。

        hindsight 的 consolidator 用向量检索候选观察，这里等价实现：
        对 knowledge 层碎片做 cosine 相似度匹配，返回 ≥threshold 的观察。
        """
        from .embedder import embed
        query_emb = embed(text)
        if not query_emb:
            return []
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM memory_fragments WHERE layer='knowledge' AND dirty=1 "
                "AND COALESCE(superseded_by,'')='' "
                "ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
            results = []
            for r in rows:
                try:
                    emb = json.loads(r["embedding"]) if r["embedding"] else []
                    if not emb:
                        continue
                    sim = cosine_sim(query_emb, emb)
                    if sim >= threshold:
                        results.append({
                            "id": r["id"],
                            "text": r["text"],
                            "raw_count": r["raw_count"] or 1,
                            "sim": round(sim, 4),
                        })
                except Exception:
                    continue
            results.sort(key=lambda x: -x["sim"])
            return results[:limit]
        finally:
            conn.close()

    def update_observation(self, obs_id: int, new_text: str,
                           new_source_id: int = None) -> bool:
        """更新观察内容并累加证据数（hindsight update 动作）。

        更新前把旧文本归档到 memory_archive（可逆），
        source_ids 追加新碎片 id，raw_count+1，重新算 embedding。
        """
        from .embedder import embed
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT text, source_ids, raw_count FROM memory_fragments "
                "WHERE id=? AND layer='knowledge'",
                (obs_id,)
            ).fetchone()
            if not row:
                return False

            # 旧文本进 archive（可逆兜底）
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO memory_archive (fragment_id, text, ts, source, archived_at) "
                    "VALUES (?,?,?,?,?)",
                    (obs_id, row["text"], time.strftime("%Y%m%d%H%M%S"),
                     "observation_update", time.time())
                )
            except Exception:
                pass

            existing_ids = []
            try:
                existing_ids = json.loads(row["source_ids"]) if row["source_ids"] else []
            except Exception:
                existing_ids = []
            if new_source_id:
                existing_ids.append(new_source_id)
            merged_ids = list(dict.fromkeys(existing_ids))

            new_emb = embed(new_text)
            emb_json = json.dumps(new_emb) if new_emb else "[]"
            new_raw = (row["raw_count"] or 1) + 1

            conn.execute(
                """UPDATE memory_fragments
                   SET text=?, embedding=?, source_ids=?, raw_count=?,
                       importance=MIN(10.0, importance+0.1), last_recalled=?
                   WHERE id=?""",
                (new_text, emb_json, json.dumps(merged_ids), new_raw,
                 time.time(), obs_id)
            )
            self._invalidate_emb()
            conn.commit()

            # 同步 vec_index
            if new_emb:
                try:
                    self.vec_index.delete(self._vec_table, obs_id)
                except Exception:
                    pass
                try:
                    self.vec_index.insert(self._vec_table, obs_id, new_emb)
                except Exception:
                    pass
            return True
        finally:
            conn.close()

    def bump_observation(self, obs_id: int, new_source_id: int = None) -> bool:
        """观察证据数+1，不改变内容（hindsight merge 动作：重复碎片只加证据）。"""
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT source_ids FROM memory_fragments WHERE id=? AND layer='knowledge'",
                (obs_id,)
            ).fetchone()
            if not row:
                return False
            existing_ids = []
            try:
                existing_ids = json.loads(row["source_ids"]) if row["source_ids"] else []
            except Exception:
                existing_ids = []
            if new_source_id:
                existing_ids.append(new_source_id)
            merged_ids = list(dict.fromkeys(existing_ids))
            conn.execute(
                "UPDATE memory_fragments SET raw_count=raw_count+1, "
                "source_ids=?, last_recalled=? WHERE id=?",
                (json.dumps(merged_ids), time.time(), obs_id)
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def mark_contradiction(self, obs_id: int, fragment_id: int) -> bool:
        """标记观察与碎片矛盾（hindsight contradict 动作）。

        在 memory_links 建双向 contradicts 边：观察 ↔ 碎片都保留，
        矛盾关系显性化，召回时双方都可见（不做删除裁决）。
        """
        conn = self._conn()
        try:
            conn.execute(
                """INSERT OR IGNORE INTO memory_links
                   (from_id, to_id, link_type, weight, created_at)
                   VALUES (?,?,?,?,?)""",
                (obs_id, fragment_id, "contradicts", 0.8, time.time())
            )
            conn.execute(
                """INSERT OR IGNORE INTO memory_links
                   (from_id, to_id, link_type, weight, created_at)
                   VALUES (?,?,?,?,?)""",
                (fragment_id, obs_id, "contradicts", 0.8, time.time())
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def link_stories(self, from_story_id: int, to_story_id: int,
                     link_type: str = "next_in_topic", weight: float = 0.9) -> bool:
        """在两条 story 之间建边（P6 故事网络用）。

        link_type:
        - next_in_topic: 同主题时间先后（前一条 → 后一条）
        - similar_to: 跨主题语义相似
        - cause: 跨主题因果（前一条导致后一条）
        """
        if from_story_id == to_story_id:
            return False
        conn = self._conn()
        try:
            conn.execute(
                """INSERT OR IGNORE INTO memory_links
                   (from_id, to_id, link_type, weight, created_at)
                   VALUES (?,?,?,?,?)""",
                (from_story_id, to_story_id, link_type, weight, time.time())
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def get_story_chain(self, topic_id: str = None, tags: str = None,
                        limit: int = 20) -> list:
        """取一个主题下的故事链（按 event_time 或 created_at 排序）。

        用于 recall_by_topic 时返回同主题的故事序列，
        AI 一次能拿到完整的项目经历线。
        """
        conn = self._conn()
        try:
            if topic_id:
                rows = conn.execute(
                    "SELECT * FROM memory_fragments WHERE layer='story' AND dirty=1 "
                    "AND topic_id=? ORDER BY created_at ASC LIMIT ?",
                    (topic_id, limit)
                ).fetchall()
            elif tags:
                rows = conn.execute(
                    "SELECT * FROM memory_fragments WHERE layer='story' AND dirty=1 "
                    "AND tags=? ORDER BY created_at ASC LIMIT ?",
                    (tags, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_fragments WHERE layer='story' AND dirty=1 "
                    "ORDER BY created_at ASC LIMIT ?",
                    (limit,)
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_unconsolidated_cores(self, min_group_size: int = 3,
                                 limit: int = 100, offset: int = 0) -> list:
        """获取未被 story 整理过的 core 碎片（P6 叙事沉淀用）。

        返回 [{id, text, embedding, created_at, tags}]，按 created_at ASC。

        🔴 2026-11-10 加 offset：原来只有 ORDER BY created_at ASC LIMIT 800，
           一旦最老的 800 条聚不出簇（实测 2026-08-15~09-26 那批 0 个簇），
           每次触发都重读同一段、永远 0 产出，新碎片永远轮不到（backlog 只涨不降）。
           调用方在 0 产出时推进 offset，保证窗口能翻页。
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                """SELECT id, text, embedding, created_at, tags
                   FROM memory_fragments
                   WHERE layer='core' AND dirty=1
                   AND COALESCE(superseded_by,'')=''
                   AND crystal_parent_id IS NULL
                   AND embedding IS NOT NULL AND embedding != '[]'
                   ORDER BY created_at ASC LIMIT ? OFFSET ?""",
                (limit, max(0, int(offset or 0)))
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def count_unconsolidated_cores(self) -> int:
        """待叙事整理的 core 碎片数（轻量触发用，只 COUNT 不取数据，2026-08-30）。"""
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM memory_fragments "
                "WHERE layer='core' AND dirty=1 AND COALESCE(superseded_by,'')='' "
                "AND crystal_parent_id IS NULL "
                "AND embedding IS NOT NULL AND embedding != '[]'"
            ).fetchone()
            return row[0] if row else 0
        finally:
            conn.close()

    def get_by_hash(self, content_hash: str) -> list:
        """按 summary_hash 查自传晶体（hash 寻址，P3）。"""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM memory_fragments WHERE summary_hash=? ORDER BY created_at DESC",
                (content_hash,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def retract(self, keyword=None, ids=None, reason="", topic_id=None,
                dry_run=False):
        """作废一类记忆：标状态，**不改正文、不改向量、不删除**。

        与三个已有动作的区别（都试过，都不行）：

        | 做法 | 后果 |
        |---|---|
        | `edit(text=…)` 改成「已作废…」 | embedding 跟着变 → 近重复保护失效 → 同一段原文**又被沉淀一份** |
        | `delete()`（dirty=0） | 痕迹没了，下次压缩照样重新抽出来，且查不到"我曾经错过" |
        | 什么都不做 | 错事实继续赢召回 |

        正确做法：`epistemic='refuted'`。正文与向量原样保留——去重比对面还在，
        同一内容再来一次只会 reinforce 这一条（仍是 refuted），不会再长出新副本；
        而 `_reachable_pred` 会让它永远进不了召回。

        Args:
            keyword: 关键词（单个或列表，命中任一即作废）。模型脑子里想的是
                     "串口这条线全错"，不是一个 id。
            ids: 精确 id 列表（与 keyword 二选一或并用，取并集）。
            reason: 为什么作废，写进 user_tag 供以后查。
            topic_id: 只在该话题内作废；None = 全局。
            dry_run: 只列清单，不改库。
        Returns:
            {"count": n, "ids": [...], "samples": [(id, 摘要), ...]}
        """
        kws = []
        if isinstance(keyword, str):
            kws = [keyword] if keyword.strip() else []
        elif keyword:
            kws = [k for k in keyword if k and k.strip()]
        ids = [int(i) for i in (ids or [])]

        if not kws and not ids:
            return {"count": 0, "ids": [], "samples": []}

        conn = self._conn()
        try:
            wheres = ["dirty=1", "COALESCE(epistemic,'') <> 'refuted'"]
            params = []
            if kws or ids:
                ors = []
                for k in kws:
                    # 🔴 关键词不碰「约束」本身：约束正文里往往就带着要作废的那个词
                    #    （「任何接 PA00/飞线/CH340 的方案都不可用」用 CH340 去作废，
                    #     第一次就命中了自己），要改约束请显式给 ids。
                    ors.append("(text LIKE ? AND COALESCE(source,'') <> 'constraint')")
                    params.append("%" + k.strip() + "%")
                if ids:
                    ors.append("id IN (%s)" % ",".join("?" for _ in ids))
                    params.extend(ids)
                wheres.append("(" + " OR ".join(ors) + ")")
            if topic_id:
                wheres.append("(topic_id=? OR topic_id IS NULL)")
                params.append(topic_id)

            rows = conn.execute(
                "SELECT id, text FROM memory_fragments WHERE " + " AND ".join(wheres),
                params).fetchall()
            hit_ids = [r["id"] for r in rows]
            samples = [(r["id"], (r["text"] or "").replace("\n", " ")[:70])
                       for r in rows[:6]]
            if dry_run or not hit_ids:
                return {"count": len(hit_ids), "ids": hit_ids, "samples": samples}

            conn.execute(
                "UPDATE memory_fragments SET epistemic='refuted', weight=0,"
                " user_tag=? WHERE id IN (%s)" % ",".join("?" for _ in hit_ids),
                [reason or "已作废"] + hit_ids)
            conn.commit()
            return {"count": len(hit_ids), "ids": hit_ids, "samples": samples}
        finally:
            conn.close()

    def forget(self, fragment_id):
        return self.delete(fragment_id)

    def edit(self, fragment_id, text=None, tags=None):
        conn = self._conn()
        try:
            updates = []
            vals = []
            if text is not None:
                updates.append("text=?")
                vals.append(text)
                new_emb = embed(text)
                if new_emb:
                    updates.append("embedding=?")
                    vals.append(json.dumps(new_emb))
            if tags is not None:
                updates.append("tags=?")
                vals.append(tags)
            if not updates:
                return False
            vals.append(fragment_id)
            conn.execute(
                f"UPDATE memory_fragments SET {', '.join(updates)} WHERE id=?",
                vals
            )
            self._invalidate_emb()
            conn.commit()
            return True
        finally:
            conn.close()

    # ── Stats & listing ─────────────────────────────

    def stats(self):
        conn = self._conn()
        try:
            # 2026-11-10：total_fragments 改「可召回」口径（排除被版本链雪藏的旧条）。
            # 被雪藏的行还在库里、正文与向量都没动，只是不再参与召回 —— 单列 superseeded。
            _live = "dirty=1 AND COALESCE(superseded_by,'')=''"
            total = conn.execute(
                f"SELECT COUNT(*) as c FROM memory_fragments WHERE {_live}").fetchone()["c"]
            superseeded = conn.execute(
                "SELECT COUNT(*) as c FROM memory_fragments "
                "WHERE COALESCE(superseded_by,'')<>''").fetchone()["c"]
            core = conn.execute(
                f"SELECT COUNT(*) as c FROM memory_fragments WHERE {_live} AND layer='core'").fetchone()["c"]
            archival = conn.execute(
                f"SELECT COUNT(*) as c FROM memory_fragments WHERE {_live} AND layer='archival'").fetchone()["c"]
            archive_total = conn.execute("SELECT COUNT(*) as c FROM memory_archive").fetchone()["c"]
            avg_w = conn.execute(
                f"SELECT AVG(weight) as a FROM memory_fragments WHERE {_live} AND layer='core'").fetchone()["a"] or 0
            max_w = conn.execute(
                f"SELECT MAX(weight) as a FROM memory_fragments WHERE {_live} AND layer='core'").fetchone()["a"] or 0
            recent = conn.execute(
                f"SELECT COUNT(*) as c FROM memory_fragments WHERE {_live} AND created_at > ?",
                (time.time() - 86400,)
            ).fetchone()["c"]
            return {
                "total_fragments": total,
                "superseded_old": superseeded,
                "core": core,
                "archival": archival,
                "archive_table": archive_total,
                "avg_weight_core": round(avg_w, 2),
                "max_weight_core": round(max_w, 2),
                "recent_24h": recent,
            }
        finally:
            conn.close()

    def list_all(self, limit=50, offset=0):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM memory_fragments WHERE dirty=1 ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (limit, offset)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def search_by_text(self, keyword, limit=10, include_archived=False):
        conn = self._conn()
        try:
            dirty_clause = "" if include_archived else "dirty=1 AND COALESCE(superseded_by,'')='' AND "
            rows = conn.execute(
                f"SELECT * FROM memory_fragments "
                f"WHERE {dirty_clause}text LIKE ? ORDER BY weight DESC, created_at DESC LIMIT ?",
                (f"%{keyword}%", limit)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def find_by_tag(self, tag, limit=10):
        """按标签片段精确定位（外部对象 ↔ 碎片的映射，如任务重要信息的 mid:<id>）。

        与 search_by_text 的区别：不按权重排序，按 id 倒序取最新；
        供"同一外部条目只维护一条碎片"这类同步逻辑用。
        """
        if not tag:
            return []
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM memory_fragments "
                "WHERE dirty=1 AND tags LIKE ? ORDER BY id DESC LIMIT ?",
                (f"%{tag}%", limit)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_chain(self, fragment_id, include_archived=False):
        conn = self._conn()
        try:
            dirty_clause = "AND dirty=1" if not include_archived else ""
            root_id = fragment_id
            while True:
                row = conn.execute(
                    f"SELECT parent_id FROM memory_fragments WHERE id=? {dirty_clause}", (root_id,)
                ).fetchone()
                if not row or not row["parent_id"]:
                    break
                root_id = row["parent_id"]
            chain = []
            frontier = [root_id]
            seen = set()
            while frontier:
                fid = frontier.pop(0)
                if fid in seen:
                    continue
                seen.add(fid)
                row = conn.execute(
                    f"SELECT * FROM memory_fragments WHERE id=? {dirty_clause}", (fid,)
                ).fetchone()
                if row:
                    chain.append(dict(row))
                    children = conn.execute(
                        f"SELECT id FROM memory_fragments WHERE parent_id=? {dirty_clause}", (fid,)
                    ).fetchall()
                    for c in children:
                        frontier.append(c["id"])
            chain.sort(key=lambda f: f.get("ts", ""))
            return chain
        finally:
            conn.close()

    def history(self, fragment_id=None, keyword=None, max_items=40):
        """翻版本链：一条知识从最初到现在的完整演进 A→B→C。

        与 get_chain 的区别（两者不是一回事）：
        - get_chain 走 parent_id，那里面既有 supersedes 也有 similar / causal，
          是"这条跟谁像/谁导致了它"，会被相似碎片串味。
        - history 只认版本关系：向新走 `superseded_by`，向旧走
          `parent_id` + `link_type='supersedes'`。两端走到尽头。

        为什么要有它：旧版本被雪藏（superseded_by 非空）后对召回不可见，
        模型只看到"现在是什么"，看不到"为什么改成这样、之前错在哪"。
        链路本身是证据 —— 每一次改口都留着当时的日期和原文。

        Returns:
            [[{...}, {...}], ...]  每个元素是一条链，按时间从旧到新。
            [{...}] 长度 1 = 这条没被改过（或改了但没进版本链）。
        """
        conn = self._conn()
        try:
            starts = []
            if fragment_id:
                starts = [int(fragment_id)]
            elif keyword:
                # 关键词按空格/逗号拆成多个词做 AND（每个词单独 LIKE）。
                # 原来整串当一个 LIKE 模式：输入「remember_knowledge notes」
                # 要求文本里连续出现这 30 个字符，永远查不到 —— 调用方看着像「这条没历史」。
                _words = [w for w in re.split(r"[\s,，、]+", keyword.strip()) if w][:5]
                if not _words:
                    _words = [keyword.strip()]
                _where = " AND ".join(["text LIKE ?"] * len(_words))
                rows = conn.execute(
                    "SELECT id FROM memory_fragments WHERE " + _where +
                    " ORDER BY length(text) ASC, id DESC LIMIT 5",
                    tuple("%" + w + "%" for w in _words)).fetchall()
                starts = [r["id"] for r in rows]

            chains, seen_tails = [], set()
            for fid in starts:
                row = conn.execute(
                    "SELECT * FROM memory_fragments WHERE id=?", (fid,)).fetchone()
                if not row:
                    continue

                # ① 先下到链尾（现役那条）：沿 superseded_by 一路走
                tail, guard = row, 0
                while guard < max_items:
                    nxt = tail["superseded_by"]
                    if not nxt or str(nxt) == "pending":
                        break
                    try:
                        nid = int(nxt)
                    except (TypeError, ValueError):
                        break
                    nrow = conn.execute(
                        "SELECT * FROM memory_fragments WHERE id=?", (nid,)).fetchone()
                    if not nrow:
                        break
                    tail = nrow
                    guard += 1

                # ② 从链尾向上收集**所有**祖先 —— 必须能分叉。
                #    一条新版常常同时取代好几条并列的旧版（实测 #3948 有 5 个前驱），
                #    串成单链会只留下最早那一支，另外 4 条永远翻不到。
                members, seen, stack = [], set(), [dict(tail)]
                while stack and len(members) < max_items:
                    cur = stack.pop()
                    if cur["id"] in seen:
                        continue
                    seen.add(cur["id"])
                    members.append(cur)
                    # 前驱之一：写入时建的 parent_id + link_type='supersedes'
                    if cur.get("parent_id") and cur.get("link_type") == "supersedes":
                        p = conn.execute(
                            "SELECT * FROM memory_fragments WHERE id=?",
                            (cur["parent_id"],)).fetchone()
                        if p:
                            stack.append(dict(p))
                    # 前驱之二：superseded_by 指向本条的（多父 / 人工回填走这条）
                    for p in conn.execute(
                            "SELECT * FROM memory_fragments WHERE superseded_by=?",
                            (str(cur["id"]),)).fetchall():
                        stack.append(dict(p))

                # 活行（superseded_by 为空）永远排最后：它是"现在"，不能夹在旧版前面
                members.sort(key=lambda f: (
                    not bool(f.get("superseded_by")),
                    f.get("superseded_at") or f.get("created_at") or 0,
                    f["id"]))
                key = members[-1]["id"] if members else None
                if key in seen_tails:
                    continue
                seen_tails.add(key)
                chains.append(members)
            return chains
        finally:
            conn.close()

    def get_all(self, limit=200):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM memory_fragments WHERE dirty=1 ORDER BY ts DESC LIMIT ?",
                (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_graph(self, limit=100):
        conn = self._conn()
        try:
            nodes = conn.execute(
                "SELECT id, text, ts, weight, source, importance, layer, epistemic "
                "FROM memory_fragments WHERE dirty=1 ORDER BY created_at DESC LIMIT ?",
                (limit,)
            ).fetchall()
            edges = conn.execute(
                """SELECT from_id, to_id, link_type, weight FROM memory_links
                   WHERE from_id IN (SELECT id FROM memory_fragments WHERE dirty=1 ORDER BY created_at DESC LIMIT ?)
                   AND to_id IN (SELECT id FROM memory_fragments WHERE dirty=1 ORDER BY created_at DESC LIMIT ?)""",
                (limit, limit)
            ).fetchall()
            return {
                "nodes": [dict(n) for n in nodes],
                "edges": [dict(e) for e in edges],
            }
        finally:
            conn.close()

    def get_task_roots(self, topic_id, limit=5):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, text, ts, topic_id, source FROM memory_fragments "
                "WHERE topic_id=? AND source='task_root' AND dirty=1 "
                "ORDER BY created_at DESC LIMIT ?",
                (topic_id, limit)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def delete(self, fragment_id):
        conn = self._conn()
        try:
            conn.execute("UPDATE memory_fragments SET dirty=0 WHERE id=?", (fragment_id,))
            conn.commit()
            return True
        finally:
            conn.close()

    def delete_all(self):
        conn = self._conn()
        try:
            conn.execute("UPDATE memory_fragments SET dirty=0")
            conn.commit()
            return True
        finally:
            conn.close()


# ── Helper ──────────────────────────────────────────

def _add_col_if_missing(conn, table, col, col_def):
    """Add a column if it doesn't already exist."""
    try:
        conn.execute(f"SELECT {col} FROM {table} LIMIT 0")
    except sqlite3.OperationalError:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")


# ── Singleton ──────────────────────────────────────
_store = None


def get_store():
    global _store
    if _store is None:
        _store = FragmentStore()
    return _store
