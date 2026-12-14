# -*- coding: utf-8 -*-
"""消息助手 · 桌面窗口版

用 pywebview（WebView2 内核）承载设置界面，双击图标直接弹出原生窗口，
不再调用系统浏览器。

设计要点
--------
1. 复用 server.py：端口探测、单实例锁、HTTP 服务全部沿用，不重写。
2. 窗口关闭 = 退出程序：先问一句，确认后停监听、关服务、退出。
3. 重复启动：检测到已有实例只把它的窗口调到前台，不起第二份（否则双监听
   会重复回复微信消息）。
4. 窗口尺寸/位置记忆：存 data/window.json，下次按上次的大小打开。
5. 前端主题（浅色/深色）由页面自己管理并存 localStorage。
"""
import io
import json
import os
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

# 无控制台运行时，stdout/stderr 是 None，任何 print 都会抛异常。
# 统一兜底成 devnull，避免因为一行日志把整个窗口搞崩。
if sys.stdout is None:
    sys.stdout = io.open(os.devnull, "w", encoding="utf-8", errors="replace")
if sys.stderr is None:
    sys.stderr = io.open(os.devnull, "w", encoding="utf-8", errors="replace")

import server  # noqa: E402  复用端口探测 / 单实例锁 / HTTP 服务

WINDOW_CONF = os.path.join(server.BASE, "data", "window.json")

DEFAULT_W, DEFAULT_H = 1200, 800
MIN_W, MIN_H = 960, 660

ICON = os.path.join(BASE, "app.ico")


# ---------------------------------------------------------------- 窗口尺寸记忆

def _load_window_conf():
    try:
        with io.open(WINDOW_CONF, "r", encoding="utf-8") as f:
            d = json.load(f)
        w = int(d.get("w") or DEFAULT_W)
        h = int(d.get("h") or DEFAULT_H)
        x, y = d.get("x"), d.get("y")
        return {"w": max(MIN_W, w), "h": max(MIN_H, h), "x": x, "y": y}
    except Exception:
        return {"w": DEFAULT_W, "h": DEFAULT_H, "x": None, "y": None}


def _save_window_conf(win):
    try:
        os.makedirs(os.path.dirname(WINDOW_CONF), exist_ok=True)
        # pywebview 的 width/height 在最大化时仍是旧值，这里只存合理范围
        w = int(getattr(win, "width", 0) or 0)
        h = int(getattr(win, "height", 0) or 0)
        if w < MIN_W or h < MIN_H:
            return
        x = getattr(win, "x", None)
        y = getattr(win, "y", None)
        with io.open(WINDOW_CONF, "w", encoding="utf-8") as f:
            json.dump({"w": w, "h": h, "x": x, "y": y}, f)
    except Exception:
        pass


# ---------------------------------------------------------------- 退出

def _shutdown_backend():
    """停监听 + 关 HTTP 服务。失败不阻塞退出。"""
    try:
        server.listener.stop()
    except Exception:
        pass
    try:
        if server.SRV is not None:
            server.SRV.shutdown()
            server.SRV.server_close()
    except Exception:
        pass


def _ask_close(win):
    """关闭窗口前的确认。返回 True 表示真的关闭。

    注意：这个函数在 pywebview 的 GUI 线程里被调用，
    弹确认框必须用系统的原生框，否则会卡住消息循环。
    """
    try:
        import ctypes
        MB_YESNO = 0x04
        MB_ICONQUESTION = 0x20
        IDYES = 6
        r = ctypes.windll.user32.MessageBoxW(
            None,
            "关闭窗口将停止消息监听与自动回复。\n\n确定要退出消息助手吗？",
            "消息助手",
            MB_YESNO | MB_ICONQUESTION,
        )
        return r == IDYES
    except Exception:
        return True


# ---------------------------------------------------------------- 主流程

def run():
    # ---- 单实例：已有实例就把它的窗口叫到前面 ----
    if not server._acquire_instance_lock():
        p = server._find_running_instance_port()
        if p:
            _activate_existing(p)
        else:
            _msg("消息助手已经在运行了。")
        return

    # ---- 起 HTTP 服务（不走浏览器）----
    try:
        server.SRV = server.bind_server()
    except Exception as e:
        _msg("服务启动失败：%s" % e)
        return

    th = threading.Thread(target=server.SRV.serve_forever, daemon=True)
    th.start()

    url = "http://127.0.0.1:%d/" % server.ACTIVE_PORT

    import webview

    conf = _load_window_conf()
    win = webview.create_window(
        "消息助手",
        url,
        width=conf["w"],
        height=conf["h"],
        x=conf["x"],
        y=conf["y"],
        min_size=(MIN_W, MIN_H),
        text_select=True,
        confirm_close=False,   # 自己接管关闭确认，弹原生框
    )

    def on_closing():
        # 返回 False 阻止关闭
        if _ask_close(win):
            _save_window_conf(win)
            _shutdown_backend()
            return True
        return False

    # 交给 /api/focus 用：重复启动时把自己调到前台
    server.WINDOW = win

    def on_shown():
        # 窗口出来后再做一次尺寸修正（部分机器首次会忽略 x/y）
        try:
            if conf["w"] and conf["h"]:
                win.resize(conf["w"], conf["h"])
        except Exception:
            pass

    try:
        win.events.closing += on_closing
    except Exception:
        pass

    try:
        webview.start(
            debug=False,
            private_mode=False,   # 保留 localStorage，主题与页面状态才记得住
            storage_path=os.path.join(server.BASE, "data", "webview"),
        )
    finally:
        _shutdown_backend()

    # 主循环退出 = 窗口已关，进程跟着结束，避免残留后台监听
    try:
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(0)


def _msg(text):
    """无控制台时的提示框。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "消息助手", 0x40)
    except Exception:
        print(text)


def _activate_existing(port):
    """把已在运行的实例界面带到前台。

    不新开窗口：直接请已有实例把自己的窗口置顶（/api/focus）。
    老版本没有这个接口，就退回提示语，不硬闯。
    """
    import urllib.request
    try:
        urllib.request.urlopen(
            "http://127.0.0.1:%d/api/focus" % port, data=b"{}", timeout=3
        ).read()
        return
    except Exception:
        pass
    _msg("消息助手已经在运行了（端口 %d）。\n请在任务栏找到它的窗口。" % port)


if __name__ == "__main__":
    run()
