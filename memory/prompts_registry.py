# -*- coding: utf-8 -*-
"""固定系统提示词 —— 一张可编辑的总表。

为什么要有它：
    我身上散着一堆硬编码的固定提示词（召回答卷、系统注入声明、行为纪律、
    截断续写指令…）。想调「怎么问效果更好」就得改 .py、重启进程、等你重开
    大眼，一轮迭代要几分钟，而且改错了还得改回来。这里把它们统一登记成
    一张表：页面上直接改，改完下一轮就生效，不用重启、不用碰代码。

两条设计决定，都是为了不出事：

1. **默认值不搬家。**
   各模块自己 register(getter=...)，getter 返回代码里那个真常量。
   好处是「默认值」永远等于代码的实际行为，不会出现两份文本慢慢漂移、
   改了一处忘了另一处（这个坑我踩过，静态文案常有两份）。

2. **覆盖值单独存 data/prompts.json。**
   覆盖值只在「用户真的改过」时存在。等于默认、或者被清空 → 删键，
   恢复成代码里的原样。所以任何时候都能一键还原，删掉这个 json 也等于全还原。

get() 读的是进程内缓存（save 时刷新），所以改完当前进程下一轮就生效。
"""
import json
import os
import threading

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(_ROOT, "data", "prompts.json")

_lock = threading.RLock()
_entries = {}      # key -> {title, group, desc, note, getter}
_overrides = {}    # key -> str
_loaded = False


def _load():
    """懒加载覆盖层。文件不存在 / 坏了都当空，绝不因为提示词文件拖垮主链。"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        with open(STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k, v in (data.get("items") or {}).items() if "items" in data else data.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    _overrides[k] = v
    except FileNotFoundError:
        pass
    except Exception:
        pass


def _save():
    """整份重写。表很小（十几条），不做增量。"""
    try:
        os.makedirs(os.path.dirname(STORE_PATH), exist_ok=True)
        tmp = STORE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"items": _overrides}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STORE_PATH)
        return True
    except Exception:
        return False


def register(key, getter, title, group="其他", desc="", note=""):
    """登记一条固定提示词。getter 必须返回代码里的真实默认值。

    note：生效时机 / 影响面之类的提醒，会显示在看板上。
    """
    with _lock:
        _load()
        _entries[key] = {
            "key": key,
            "title": title,
            "group": group,
            "desc": desc,
            "note": note,
            "getter": getter,
        }


def _default_of(key):
    ent = _entries.get(key)
    if not ent:
        return ""
    try:
        v = ent["getter"]()
        return v if isinstance(v, str) else ""
    except Exception:
        return ""


def get(key, fallback=None):
    """取当前生效的提示词：有覆盖用覆盖，没有就用代码默认值。"""
    with _lock:
        _load()
        if key in _overrides:
            return _overrides[key]
    if key in _entries:
        d = _default_of(key)
        if d or fallback is None:
            return d
    return fallback if fallback is not None else ""


def t(key, fallback):
    """取值，任何异常都退回 fallback —— 调用点不用写 try/except。

    为什么单独开一个：这些提示词用在实体抽取、任务规划、记忆沉淀等主链路上，
    那边如果包一层 try 会把真正的 bug 也吃成「用旧值」，更难查。只包取值的异常。
    """
    try:
        v = get(key, fallback)
        return v if v else fallback
    except Exception:
        return fallback


def is_custom(key):
    with _lock:
        _load()
        return key in _overrides


def save(key, text):
    """保存覆盖值。空白或与默认相同时视为还原。返回 (ok, msg)。"""
    with _lock:
        _load()
        if key not in _entries:
            return False, "没有这个提示词：%s" % key
        text = (text or "").replace("\r\n", "\n")
        default = _default_of(key)
        if not text.strip() or text.strip() == (default or "").strip():
            _overrides.pop(key, None)
            ok = _save()
            return ok, ("已还原为代码默认值" if ok else "还原失败：写文件出错")
        _overrides[key] = text
        ok = _save()
        return ok, ("已保存（%d 字）" % len(text) if ok else "保存失败：写文件出错")


def reset(key):
    with _lock:
        _load()
        if key not in _entries:
            return False, "没有这个提示词：%s" % key
        _overrides.pop(key, None)
        ok = _save()
        return ok, ("已还原为代码默认值" if ok else "还原失败：写文件出错")


def all_prompts():
    """给看板用：每条带上当前生效值、默认值、是否被改过。"""
    with _lock:
        _load()
        keys = list(_entries.keys())
    out = []
    for k in keys:
        ent = _entries[k]
        default = _default_of(k)
        cur = _overrides.get(k, default)
        out.append({
            "key": k,
            "title": ent["title"],
            "group": ent["group"],
            "desc": ent["desc"],
            "note": ent["note"],
            "text": cur,
            "default": default,
            "is_custom": k in _overrides,
            "chars": len(cur or ""),
            "default_chars": len(default or ""),
        })
    # 排序：按「对模型行为影响多大」排，不按拼音 —— 用户打开这一页是要调问法，
    # 最该先看到的是行为纪律和召回答卷，"工具使用"这类事实清单排最后。
    # 不在表里的分组按名字排在后面，新增分组不会打架。
    _GROUP_ORDER = {"行为纪律": 0, "召回答卷": 1, "记忆提炼": 2,
                    "系统注入": 3, "续写": 4, "交互": 5, "工具使用": 6,
                    "任务规划": 7, "任务沉淀": 8}
    out.sort(key=lambda x: (_GROUP_ORDER.get(x["group"], 90), x["group"], x["key"]))
    return out
