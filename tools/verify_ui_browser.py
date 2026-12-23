# -*- coding: utf-8 -*-
"""verify_ui 的浏览器阶段 —— 独立进程跑，父进程硬超时强杀。

【为什么必须有这个文件】
2026-11-29 事故：verify_ui 在 browser.close() 上永久阻塞（同机实测 3/3 复现），
截图 PNG 已经落盘，但函数永不返回 → 那个任务的 agent 循环卡死 8 小时；
用户中途插话「情况如何」也进不来（插话通道要等轮次结束才生效）。
Python 线程杀不掉阻塞中的 C 调用，所以浏览器阶段必须搬进子进程：
subprocess 到点 taskkill /T，父进程一定能拿到结果 —— 哪怕结果是"超时了"。

【约定】
入参 JSON 文件、出参 JSON 文件，都走命令行，不靠 stdout（stdout 会被
playwright / msedge 的杂音污染）。子进程只负责"看到什么"，不发判断：
facts / pixels 的取样点换算在这里做（要在浏览器开着时查 DOM），
看图（vision）仍留在父进程 —— 那是模型侧的事。

本文件的 run_phase() 主体是 tools/verify_ui.py 原第 371~459 行的原样拷贝，
改动请两边同步（改这里不影响父进程，但语义要一致）。
"""
import json
import os
import sys
import time
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tools.verify_ui import (          # noqa: E402
    _ensure_env, _clip, _wrap_js, _resolve_points,
    _SETTLE_JS, _FREEZE_JS,
)


def _emit(out_path, res):
    """原子写结果：先写 .tmp 再 replace，父进程绝不会读到半截 JSON。"""
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, out_path)


def _park():
    """干完活原地待命，等父进程 taskkill /T 把我们连同浏览器子树一起收掉。

    为什么不自己 os._exit：那样 msedge / node driver 会变成孤儿进程，一次调用
    漏一个 headless Edge（~100MB），几天就把机器堆满。待命 + 砍树既干净又不阻塞。
    """
    while True:
        time.sleep(0.5)


def run_phase(p, out_path):
    """p: dict，键见 tools/verify_ui.py 里 _run_browser_phase 的 params。"""
    _ensure_env()
    from playwright.sync_api import sync_playwright   # 放在 _ensure_env 之后：要 APPDATA

    target = p["target"]
    width, height = int(p["width"]), int(p["height"])
    js = p.get("js")
    prep_js = p.get("prep_js")
    theme = p.get("theme")
    selector = p.get("selector")
    full_page = bool(p.get("full_page"))
    wait_ms = p.get("wait_ms")
    settle_ms = p.get("settle_ms")
    wait_for = p.get("wait_for")
    points = p.get("points") or []
    freeze = p.get("freeze", True)
    shot = p["shot"]
    # 注意：下面 p 会被重绑成 playwright 对象，所以先把 CDP 地址取出来
    cdp_url = p["cdp_url"]

    console_errors = []
    facts = None
    settle_info = None
    resolved_points = []
    ok, err, title = False, None, None

    # 分段计时：留着给下次"变慢了"用，别让自己再靠猜
    timing = []
    _t0 = [time.time()]

    def _mk(name):
        now = time.time()
        timing.append([name, round(now - _t0[0], 2)])
        _t0[0] = now

    try:
        # 不用 with sync_playwright()：退出 with 会跑 playwright 的清理，
        # 2026-11-29 实测量到它就是慢/卡的源头（见文件头与 _park 的说明）。
        p = sync_playwright().start()
        try:
                # 连常驻浏览器，而不是自己起一个 —— 见 verify_ui.py 的
                # _ensure_browser_daemon 与文件头的实测记录（这台机器上关不掉浏览器）
                try:
                    browser = p.chromium.connect_over_cdp(cdp_url)
                except Exception as e:
                    raise RuntimeError(
                        f"连不上常驻浏览器 {cdp_url}：{type(e).__name__}: {str(e)[:200]}。"
                        f"常见原因：端口上有别的浏览器、或它带了扩展 service worker"
                        f"（playwright 连这种会崩）。删掉 data/verify_ui_profile 换端口重试。") from e
                _mk("connect_cdp")
                ctx = browser.new_context(
                    viewport={"width": int(width), "height": int(height)},
                    device_scale_factor=1,          # 像素坐标准确性靠它：缩放不为 1 时 points 会偏
                )
                page = ctx.new_page()
                _mk("new_page")
                page.on("console", lambda m: console_errors.append(f"[{m.type}] {_clip(m.text, 300)}")
                        if m.type in ("error", "warning") else None)
                page.on("pageerror", lambda e: console_errors.append(f"[pageerror] {_clip(str(e), 300)}"))
                # 资源 404/500 必须带 URL —— 浏览器的 console 只说「Failed to load resource」，
                # 不说是哪个资源，等于没有信息（实测第一次就被这句卡住）。
                page.on("response", lambda r: console_errors.append(f"[HTTP {r.status}] {_clip(r.url, 200)}")
                        if r.status >= 400 else None)

                page.goto(target, wait_until="domcontentloaded", timeout=45000)
                title = page.title()

                _mk("goto")
                if wait_for:
                    try:
                        page.wait_for_selector(wait_for, timeout=15000)
                    except Exception:
                        console_errors.append(f"[verify] wait_for 超时: {wait_for}")
                if wait_ms:
                    page.wait_for_timeout(int(wait_ms))

                _mk("wait_before_settle")
                settle_info = None
                if settle_ms:
                    try:
                        settle_info = page.evaluate(_SETTLE_JS, int(settle_ms))
                    except Exception as e:
                        settle_info = {"error": f"{type(e).__name__}: {e}"}

                _mk("settle")
                if prep_js:
                    try:
                        page.evaluate(_wrap_js(prep_js))
                        if settle_ms:
                            # 点了按钮/展开了面板之后也得等它动完，否则截到的还是操作前的样子
                            settle_info = page.evaluate(_SETTLE_JS, int(settle_ms))
                    except Exception as e:
                        console_errors.append(f"[prep_js] {type(e).__name__}: {e}")

                if theme:
                    # 项目铁律：切主题走页面自己的 setTheme()，直接改 data-theme 不生效（§96）
                    try:
                        page.evaluate(
                            "t => { if (typeof window.setTheme === 'function') { window.setTheme(t); return 'setTheme'; }"
                            " document.documentElement.setAttribute('data-theme', t); return 'attr'; }",
                            theme)
                        page.wait_for_timeout(400)
                    except Exception as e:
                        console_errors.append(f"[theme] {type(e).__name__}: {e}")

                _mk("prep_theme")
                if freeze:
                    try:
                        page.evaluate(_FREEZE_JS)
                        page.wait_for_timeout(120)   # 冻结后让浏览器重绘一帧，否则截到冻结前的合成层
                    except Exception:
                        pass

                _mk("freeze")
                if js:
                    try:
                        facts = page.evaluate(_wrap_js(js))
                    except Exception as e:
                        facts = {"__error__": f"{type(e).__name__}: {e}"}

                # selector 元素若在视口外，先滚进来 —— 否则截出来是一张空白
                if selector:
                    try:
                        page.locator(selector).first.scroll_into_view_if_needed(timeout=4000)
                        page.wait_for_timeout(150)
                    except Exception:
                        pass
                    page.locator(selector).first.screenshot(path=shot, timeout=15000)
                else:
                    page.screenshot(path=shot, full_page=bool(full_page), timeout=20000)

                # title 放到最后取：domcontentloaded 时前端还没改 <title>，早取会拿到模板里的旧值
                try:
                    title = page.title()
                except Exception:
                    pass
                # 采样点必须在浏览器还开着时换算（要在页面里查 DOM 拿 rect）
                resolved_points = _resolve_points(page, points, selector, full_page)
                _mk("shot_and_points")
                ok = True
                # 只关 context，不关浏览器：browser.close() 在这台机器上必卡。
                # context 用完不关会一直挂在常驻浏览器里，越攒越多。
                try:
                    ctx.close()
                    _mk("ctx.close")
                except Exception as e:
                    console_errors.append(f"[ctx.close] {type(e).__name__}: {e}")
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            console_errors.append(f"[worker] {type(e).__name__}: {e}")

        _mk("done")
        _emit(out_path, {
            "ok": bool(ok),
            "err": err,
            "title": title,
            "facts": facts,
            "settle": settle_info,
            "console_errors": console_errors,
            "resolved_points": resolved_points,
            "shot": shot,
            "timing": timing,
        })
        _park()   # 不返回：绝不进入 playwright 的清理阶段
    except BaseException as e:      # 外层 try 的兜底：任何意外都要留下结果文件
        try:
            _emit(out_path, {"ok": False, "err": f"{type(e).__name__}: {e}",
                             "traceback": traceback.format_exc()[-2000:]})
        except Exception:
            pass
        _park()


def main():
    if len(sys.argv) < 3:
        print("usage: python -m tools.verify_ui_browser <params.json> <out.json>")
        return 2
    params_path, out_path = sys.argv[1], sys.argv[2]
    try:
        with open(params_path, "r", encoding="utf-8") as f:
            params = json.load(f)
        run_phase(params, out_path)      # 正常路径内部 _park()，不会返回
    except BaseException as e:          # 连 SystemExit/KeyboardInterrupt 都收，保证有出参
        try:
            _emit(out_path, {
                "ok": False,
                "err": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc()[-2000:],
            })
        except Exception as e2:
            print(f"[verify_ui_browser] 写出参失败: {e2}", file=sys.stderr)
    _park()                              # 出错了也待命：让父进程统一砍树收尾
    return 0


if __name__ == "__main__":
    sys.exit(main())
