# -*- coding: utf-8 -*-
"""微信监听：只读本地数据库，不点开会话。

关键修复：msg["username"] 是「会话对象」，不是发送者。
必须用 sender_username 与本机 wxid 比对，只处理对方发来的消息。
"""
import re, time, threading
import core

STATE = {
    "running": False, "api_ok": False, "self_wxid": "", "self_names": [],
    "stats": {"seen": 0, "friend": 0, "self_msg": 0, "unknown_sender": 0,
              "skipped": 0, "echo": 0, "replied": 0, "sent": 0, "errors": 0,
              "group": 0, "group_skip": 0, "no_at": 0},
    "started_at": None,
}
LOCK = threading.Lock()
STOP = threading.Event()
WORKER = None
SELF_WXID = ""
SELF_NAMES = set()
NAMES_TS = 0
SENT_ECHOES = {}
ECHO_WINDOW = 300
ECHO_MAX = 30
POLL_INTERVAL = 1.0
# 每一轮「收到消息 → 思考 → 回复 → 发送」共用一个 rid，前端据此把事件归组
_RID_SEQ = [0]


def stat(k, n=1):
    with LOCK:
        STATE["stats"][k] += n


def ev(**kw):
    core.log_event(kw)


def norm_text(s):
    return re.sub(r"\s+", "", str(s or "")).strip()


def sender_of(db, m):
    s = str((m or {}).get("sender_username") or "")
    if not s:
        try:
            s = db.sender_username(str(m.get("shard") or ""), m.get("sender_id")) or ""
        except Exception:
            s = ""
    return str(s or "")


def incoming_of(db, m, conversation):
    sender = sender_of(db, m)
    if not sender:
        return None
    if SELF_WXID and sender == SELF_WXID:
        return False
    if conversation and sender == conversation:
        return True
    # 群里 sender 是群成员 wxid，不等于群号；非自己即对方
    if conversation and "@chatroom" in str(conversation):
        return True
    try:
        if db.wxid and sender == db.wxid:
            return False
    except Exception:
        pass
    return None


def refresh_self_names(db, force=False):
    """实时读取本机昵称/备注；昵称改了下次监听自动跟上，不用手填。"""
    global SELF_NAMES, NAMES_TS
    now = time.time()
    if not force and SELF_NAMES and now - NAMES_TS < 30:
        return SELF_NAMES
    try:
        info = db.get_self_info() or {}
        names = {str(info.get(k) or "").strip() for k in ("nick_name", "remark")}
        names.discard("")
        if names:
            SELF_NAMES = names
            NAMES_TS = now
    except Exception:
        pass
    return SELF_NAMES


def group_names(db, group_wxid):
    """群里 @ 我时可能用群昵称，合并本机昵称 + 群内我的昵称/备注。"""
    names = set(refresh_self_names(db))
    try:
        for m in (db.get_group_members(str(group_wxid)) or []):
            if str(m.get("username") or "") == SELF_WXID:
                names |= {str(m.get(k) or "").strip() for k in ("nick_name", "remark")}
    except Exception:
        pass
    names.discard("")
    return names


def clean_group_text(text):
    """群里数据库正文常带 `wxid_xxx:\\n` 前缀，喂 AI 前剥掉。"""
    s = str(text or "")
    return re.sub(r"^[A-Za-z0-9_@.\-]+:\s*\n", "", s, count=1).strip()


def at_me(content, names):
    s = clean_group_text(content)
    for n in names:
        if n and ("@" + n) in s:
            return True
    return "@所有人" in s or "@全体成员" in s


def group_allowed(username, content, cfg, db):
    """返回 (是否处理, 原因)。只认白名单：没加进来的群一律不回。"""
    gid = str(username or "")
    white = {str(x) for x in (cfg.get("group_whitelist") or [])}
    if gid not in white:
        return False, "群未加入白名单（未设置的群不回复）"
    if cfg.get("group_at_only"):
        if not at_me(content, group_names(db, gid)):
            return False, "群里没有 @ 我（@才回开关已开）"
    return True, ""


def remember_echo(username, text):
    norm = norm_text(text)
    if not norm:
        return
    now = time.time()
    lst = SENT_ECHOES.setdefault(str(username or ""), [])
    lst[:] = [(t, ts) for t, ts in lst if now - ts < ECHO_WINDOW]
    if norm not in [t for t, _ in lst]:
        lst.append((norm, now))
    del lst[:-ECHO_MAX]


def is_echo(username, text):
    norm = norm_text(text)
    if not norm or len(norm) < 8:
        return False
    now = time.time()
    for t, ts in SENT_ECHOES.get(str(username or ""), []):
        if now - ts < ECHO_WINDOW and (t == norm or (len(t) >= 8 and (norm in t or t in norm))):
            return True
    return False


def quick_send(text, username):
    """自动回复发送。

    必须复用 broadcast 里的全局 WeChatGUI 单例：wechatauto 的便捷函数
    quick_send 每次都会新建 WeChatGUI，而同一进程里出现两个实例时，
    第二次初始化会触发段错误（实测）。群发与自动回复共用同一个实例，
    再由 broadcast.SEND_LOCK 串行化，才不会互相抢窗口或崩进程。
    """
    import broadcast
    with broadcast.SEND_LOCK:
        gui = broadcast._get_gui()
        return gui.send_msg(text, username)


def worker_loop():
    global SELF_WXID
    try:
        from wechatauto import WeChatDB
        from wechatauto.db import Listener
        db = WeChatDB()
        try:
            SELF_WXID = db.wxid or (db.get_self_info() or {}).get("username", "") or ""
        except Exception:
            SELF_WXID = ""
        with LOCK:
            STATE["self_wxid"] = SELF_WXID
            STATE["api_ok"] = True
        ev(type="status", text="微信数据库已连接（本机账号 %s）" % (SELF_WXID or "未知"))

        history = {}

        def on_msg(msg, lst):
            try:
                stat("seen")
                username = str(msg.get("username") or "")
                content = str(msg.get("content") or "")
                nickname = ""
                try:
                    nickname = db.get_nickname(username) or ""
                except Exception:
                    pass
                display = nickname or username
                sender = sender_of(db, msg)
                direction = incoming_of(db, msg, username)
                is_group = "@chatroom" in username
                rid = "%s-%d" % (str(int(time.time() * 1000)), _RID_SEQ[0])
                _RID_SEQ[0] += 1
                ev(type="msg", **{"from": display, "username": username, "sender": sender,
                                  "rid": rid, "group": is_group,
                                  "direction": ("in" if direction is True else ("out" if direction is False else "unknown")),
                                  "content": content[:300], "kind": msg.get("type", "")})

                if direction is False:
                    stat("self_msg")
                    ev(type="skip", **{"from": display, "reason": "我自己发的消息（不是好友消息）"})
                    return
                if direction is None:
                    stat("unknown_sender")
                    ev(type="skip", **{"from": display, "reason": "发送方无法识别，保守跳过"})
                    return

                # 非文本消息（音视频通话、红包、系统提示等）内容是 XML 占位，送 AI 没意义还费额度
                kind = str(msg.get("type") or "")
                if kind and kind != "文本":
                    stat("skipped")
                    ev(type="skip", **{"from": display, "reason": "非文本消息（%s）" % kind})
                    return

                cfg = core.load_config()
                excluded = [str(x) for x in (cfg.get("exclude_names") or [])]
                if is_group:
                    stat("group")
                    ok, why = group_allowed(username, content, cfg, db)
                    if not ok:
                        stat("group_skip")
                        if "没有 @" in why:
                            stat("no_at")
                        ev(type="skip", **{"from": display, "reason": why})
                        return
                else:
                    if username.startswith("gh_") or username in excluded or display in excluded:
                        stat("skipped")
                        ev(type="skip", **{"from": display, "reason": "非好友私聊"})
                        return
                    if core.is_dm_excluded(username, nickname):
                        stat("skipped")
                        ev(type="skip", **{"from": display, "reason": "已从私聊回复名单移除"})
                        return
                    stat("friend")

                # 群消息正文剥掉 wxid 前缀后再送 AI / 回声判断
                content = clean_group_text(content) if is_group else content

                if is_echo(username, content):
                    stat("echo")
                    ev(type="skip", **{"from": display, "reason": "回声防护：与刚发出的内容相同"})
                    return

                try:
                    prev = db.get_messages(username, limit=8)
                    hist = []
                    for m in reversed(prev[:-1]):
                        hm = sender_of(db, m)
                        mine = (hm == SELF_WXID) or (not hm)
                        txt = str(m.get("content", ""))[:300]
                        hist.append({"sender": ("我" if mine else "对方"),
                                     "content": clean_group_text(txt) if is_group else txt})
                    history[username] = hist
                except Exception:
                    history[username] = []

                # 私聊走默认库；群聊走「默认库 + 本群库」，绝不读其他群
                scope = ("g:" + username) if is_group else None
                ev(type="thinking", **{"from": display, "rid": rid, "scope": scope or "默认库"})
                try:
                    reply, trace = core.ai_reply(
                        content, history[username], cfg, scope=scope, want_trace=True)
                except Exception as e:
                    stat("errors")
                    import traceback as _tb
                    core.log_ai_error("listener ai_reply 失败", _tb.format_exc())
                    ev(type="error", text="AI 失败: %s" % str(e)[:250])
                    return
                stat("replied")
                ev(type="thought", **{
                    "from": display,
                    "rid": rid,
                    "scope": scope or "默认库",
                    "reasoning": str(trace.get("reasoning") or "")[:4000],
                    "kb_hits": trace.get("kb_hits", 0),
                    "kb_top": trace.get("kb_top", 0),
                    "kb_questions": trace.get("kb_questions") or [],
                    "model": trace.get("model", ""),
                    "history_n": trace.get("history_n", 0),
                    "ms": trace.get("ms", 0),
                })
                ev(type="reply", **{"from": display, "rid": rid, "content": reply[:600]})

                if cfg.get("auto_send"):
                    try:
                        quick_send(reply, username)
                        remember_echo(username, reply)
                        stat("sent")
                        ev(type="sent", **{"from": display, "rid": rid, "content": reply[:200]})
                    except Exception as e:
                        stat("errors")
                        ev(type="error", text="发送失败: %s" % str(e)[:250])
                else:
                    ev(type="note", text="自动发送未开启，仅生成回复")
            except Exception as e:
                stat("errors")
                ev(type="error", text="处理异常: %s" % str(e)[:250])

        lst = Listener(db, interval=POLL_INTERVAL, watermark_file="")
        lst.add_all(on_msg, discover=True)
        lst.start()
        ev(type="status", text="监听已启动（所有会话增量）")
        while not STOP.is_set():
            time.sleep(0.5)
        lst.stop()
        ev(type="status", text="监听已停止")
    except Exception as e:
        stat("errors")
        ev(type="error", text="监听器启动失败: %s" % str(e)[:300])
    finally:
        with LOCK:
            STATE["running"] = False


def start():
    global WORKER
    if STATE["running"]:
        return
    STOP.clear()
    WORKER = threading.Thread(target=worker_loop, daemon=True)
    WORKER.start()
    with LOCK:
        STATE["running"] = True
        STATE["started_at"] = time.strftime("%H:%M:%S")


def stop():
    STOP.set()
    with LOCK:
        STATE["running"] = False


def state():
    with LOCK:
        s = {k: STATE[k] for k in ("running", "api_ok", "self_wxid", "stats", "started_at")}
    s["auto_send"] = bool(core.load_config().get("auto_send"))
    return s
