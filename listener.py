# -*- coding: utf-8 -*-
"""微信监听：只读本地数据库，不点开会话。

关键修复：msg["username"] 是「会话对象」，不是发送者。
必须用 sender_username 与本机 wxid 比对，只处理对方发来的消息。
"""
import os, re, time, threading
import core

STATE = {
    "running": False, "api_ok": False, "self_wxid": "", "self_names": [],
    "stats": {"seen": 0, "friend": 0, "self_msg": 0, "unknown_sender": 0,
              "skipped": 0, "echo": 0, "replied": 0, "sent": 0, "errors": 0,
              "group": 0, "group_skip": 0, "no_at": 0, "image": 0},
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


# 解释生成是后台线程，写事件要串行，避免多线程写同一行 json 交错
_EV_LOCK = threading.Lock()


def _ev_safe(**kw):
    with _EV_LOCK:
        core.log_event(kw)


# 图片解码是纯读盘 + 一次性的只读内存扫描，但仍然要放后台：
# 首次找密钥要扫内存（实测 7~90s，取决于命中位置），绝不能卡在消息主循环里。
def _spawn_image(db, display, rid, username, md5, kind):
    """后台把图片解出来，完成后补一条 image 事件。

    ``db`` 由调用方显式传入（不回读全局）：消息主循环和图片线程是两条线程，
    全局变量在这里只会带来竞态，没有任何好处。

    md5 来自消息行的 packed_info（**不是** content —— 图片的 content 是 zstd
    压缩的二进制块，里面没有可用的 32 位 hex）。
    """
    def run():
        try:
            import media_img
            if db is None:
                _ev_safe(type="image", **{"from": display, "rid": rid, "md5": md5,
                                          "error": "微信数据库未就绪"})
                return
            account = getattr(db, "account", "") or ""
            acc_dir = getattr(db, "account_dir", "") or ""
            wxid = getattr(db, "wxid", "") or ""
            path = media_img.extract(
                acc_dir, account, wxid, username, key=md5, file_md5=md5,
                log=lambda m: core.log_ai_error("图片", str(m)[:300]))
            if path:
                _ev_safe(type="image", **{"from": display, "rid": rid, "md5": md5})
            else:
                _ev_safe(type="image", **{"from": display, "rid": rid, "md5": md5,
                                          "error": "本机没有这张图的缓存或无法解密"})
        except Exception as e:
            try:
                core.log_ai_error("图片解码失败", str(e)[:300])
                _ev_safe(type="image", **{"from": display, "rid": rid, "md5": md5,
                                          "error": str(e)[:120]})
            except Exception:
                pass

    t = threading.Thread(target=run, daemon=True, name="img-" + str(md5)[:8])
    t.start()
    return t


def _msg_md5(db, msg):
    """从一条图片消息里抠出**磁盘文件名**的 md5。

    这里有个很容易搞错的地方（实测踩过两次）：

    - ``packed_info`` 里那个 32 位 hex 是**磁盘文件名**，
      落盘路径 ``msg/attach/<会话md5>/<月>/Img/<这个md5>.dat`` 用它。
    - XML 里的 ``md5="..."`` 属性是**解密后图像内容**的 md5，
      **不是文件名**，拿它去拼路径永远找不到文件。
      实测：``66424f1e...dat`` 解出来的图像，其 md5 正好等于 XML 里写的
      ``f0859a54...`` —— 两者是不同的值。
    - 而且 XML 里 ``aeskey`` / ``cdnthumbaeskey`` 也是 32 位 hex，还排在前面，
      瞎抓第一个会拿到 aeskey。

    所以顺序是：packed_info（要文件名）→ 回查原始行 → 最后才用 XML 属性兜底。
    """
    import re as _re
    HEX32 = _re.compile(rb"([0-9a-fA-F]{32})")

    def first_hex(blob):
        if isinstance(blob, str):
            blob = blob.encode("utf-8", "replace")
        if not isinstance(blob, (bytes, bytearray)):
            return None
        m = HEX32.search(bytes(blob))
        return m.group(1).decode().lower() if m else None

    # 1) 回调带的 packed_info：就是文件名，最可靠
    got = first_hex(msg.get("packed_info") or msg.get("packed_info_data") or b"")
    if got:
        return got
    # 2) 回查原始行再取 packed_info（回调常不带这个字段）
    try:
        row = db.get_message_row(msg.get("username"), msg.get("local_id"),
                                 local_type=3, shard=msg.get("shard") or None)
        if row:
            got = first_hex(row.get("packed_info"))
            if got:
                return got
    except Exception:
        pass
    # 3) 兜底：XML 的 md5 属性（是内容 md5，多数情况对不上文件名，
    #    但比什么都没有强，能命中就说明这张图恰好同名）
    ct = msg.get("content") or b""
    if isinstance(ct, str):
        ct = ct.encode("utf-8", "replace")
    if isinstance(ct, (bytes, bytearray)):
        m = _re.search(rb'md5\s*=\s*"([0-9a-fA-F]{32})"', bytes(ct))
        if m:
            return m.group(1).decode().lower()
    return None


def _spawn_explain(question, hist, reply, cfg, scope, display, rid, trace):
    """后台生成「AI 为什么这么回」，完成后补一条 explain 事件。

    独立线程，不阻塞消息主循环；失败只记日志，不影响回复与发送。

    **默认不生成**：解释要额外调一次模型（每条 600~800 token），纯展示用途、
    跟回复质量无关，所以由 ``explain_enabled`` 开关控制，默认 False。
    关掉时这里直接返回，线程都不起，一次 API 都不发。
    """
    if not cfg.get("explain_enabled"):
        return None

    def run():
        try:
            ex = core.explain_reply(
                question, hist, reply, cfg, scope=scope,
                kb_questions=trace.get("kb_questions") or [],
                kb_top=trace.get("kb_top", 0))
            if ex and (ex.get("basis") or ex.get("judge") or ex.get("full")):
                with _EV_LOCK:
                    ev(type="explain", **{"from": display, "rid": rid, "explain": ex})
        except Exception as e:
            try:
                core.log_ai_error("解释生成失败", str(e)[:300])
            except Exception:
                pass

    t = threading.Thread(target=run, daemon=True, name="explain-" + str(rid))
    t.start()
    return t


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


def quick_send(text, username, nickname=""):
    """自动回复发送。

    必须复用 broadcast 里的全局 WeChatGUI 单例：wechatauto 的便捷函数
    quick_send 每次都会新建 WeChatGUI，而同一进程里出现两个实例时，
    第二次初始化会触发段错误（实测）。群发与自动回复共用同一个实例，
    再由 broadcast.SEND_LOCK 串行化，才不会互相抢窗口或崩进程。

    注意 nickname：GUI 层是靠「点侧栏 / 往搜索框打字」找会话的，
    而微信搜索框按 **wxid 搜不到任何会话** —— 传 wxid 进去会命中搜索
    兜底路径：光标自己跳到搜索框、把 wxid 粘进去、再 OCR 截图识别，
    什么都搜不到就重试 3 轮，整个过程要好几秒，界面上看就是
    「搜索框先出现 wxid_xxx，过一会才变成昵称」。
    所以这里优先传昵称/备注，找不到会话时再退回 username。
    """
    import broadcast
    who = str(nickname or "").strip()
    with broadcast.SEND_LOCK:
        gui = broadcast._get_gui()
        if who:
            r = gui.send_msg(text, who)
            # 判断成功必须看 status —— WxResponse 是 dict 子类，**没有 .ok 属性**，
            # 之前写成 getattr(r,'ok',False) 永远拿到 False，于是昵称明明发成功了
            # 也被当成失败、又退回 wxid 重发一遍 → 对方收到两条一模一样的消息。
            ok = isinstance(r, dict) and r.get("status") == "成功"
            if not ok:
                # 只记日志，**绝不重发**：重发的风险（对方收到两条）远大于收益
                core.log_ai_error("发送失败", "会话 %r：%s"
                                  % (who, (r.get("message") if isinstance(r, dict) else r)))
            return r
        # 没有昵称才用 wxid。注意：wxid 在微信搜索框里搜不到会话，这条路
        # 基本必然失败，所以绝不能用它「补发」——那只会让光标再乱跳一遍。
        return gui.send_msg(text, username)


def worker_loop():
    global SELF_WXID
    try:
        from wechatauto import WeChatDB
        from wechatauto.db import Listener
        db = WeChatDB()
        # 把实例交给 server 共享：设置页查通讯录/群列表时直接复用，
        # 不用再 new 一个（构造一次 2.7 秒，全花在重复解密钥上）。
        try:
            import server
            server.set_db(db)
        except Exception:
            pass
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
                # 非文本消息的 content 是整段 XML/二进制，写进事件流既没用又占地方；
                # 前端只显示「［图片］」这类标签，所以事件里也存可读标签。
                _kind = str(msg.get("type") or "")
                _shown = content[:2000] if _kind in ("", "文本") else ("[%s]" % _kind)
                ev(type="msg", **{"from": display, "username": username, "sender": sender,
                                  "rid": rid, "group": is_group,
                                  "direction": ("in" if direction is True else ("out" if direction is False else "unknown")),
                                  "content": _shown, "kind": _kind})

                if direction is False:
                    stat("self_msg")
                    ev(type="skip", **{"from": display, "reason": "我自己发的消息（不是好友消息）"})
                    return
                if direction is None:
                    stat("unknown_sender")
                    ev(type="skip", **{"from": display, "reason": "发送方无法识别，保守跳过"})
                    return

                # 非文本消息：不再一刀切丢掉。
                # - 图片：要展示（后台解码补 image 事件），**并且要继续走 AI 回复**
                #   —— 对方发图也是消息，不回复等于失联（实测用户投诉过）。
                #   送去 AI 的正文换成一句可读描述，不把 XML 糊给模型。
                # - 其余类型（语音/红包/系统提示等）仍是 XML 占位，送 AI 没意义还费额度。
                kind = str(msg.get("type") or "")
                img_path = None          # 解出来的原图路径（能看懂图时要用）
                img_note = ""            # 图里是什么；看不懂时为空
                if kind and kind != "文本":
                    if kind == "图片":
                        md5 = _msg_md5(db, msg)
                        if md5:
                            ev(type="image_pending", **{"from": display, "rid": rid, "md5": md5})
                            _spawn_image(db, display, rid, username, md5, kind)
                            stat("image")
                            # 先同步解一次（命中缓存的图 0ms，未命中也只是本地解密，
                            # 不联网），拿到真实路径才能决定要不要给 AI 看图。
                            try:
                                import media_img
                                img_path = media_img.extract(
                                    db.account_dir, db.account, db.wxid, username,
                                    key=md5, file_md5=md5)
                            except Exception as _e:
                                core.log_ai_error("listener 图片预解码失败", repr(_e))
                            content = "[图片]"
                        else:
                            content = "[图片]"
                            ev(type="note", text="图片消息取不到 md5，无法显示原图")
                    else:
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

                # ---- 图片理解：按当前模型能力自动分流 ----
                # 支持看图 → 描述塞进正文，AI 真的知道图里是什么（B）
                # 不支持   → 明确告诉 AI 自己看不到，让它礼貌请对方打字（C）
                # 两条路都不报错，也不假装看得见。
                if kind == "图片":
                    if img_path and os.path.exists(img_path):
                        ok, vmodel, why = core.vision_ready(cfg)
                        if ok:
                            desc = core.describe_image(img_path, cfg, "")
                            if desc:
                                img_note = desc
                                content = "[图片] " + desc
                                ev(type="note", text="已看图：%s" % desc[:80])
                            else:
                                ev(type="note", text="看图没返回内容（%s）" % why[:60])
                        else:
                            ev(type="note", text="当前模型看不了图：%s" % why[:60])

                ev(type="thinking", **{"from": display, "rid": rid, "scope": scope or "默认库"})
                try:
                    # 图片没被理解（模型不支持 / 关掉了 / 解密失败）时告诉 AI 它看不到，
                    # 否则模型会顺着「[图片]」这三个字编造图里有什么。
                    blind = (kind == "图片" and not img_note)
                    reply, trace = core.ai_reply(
                        content, history[username], cfg, scope=scope, want_trace=True,
                        img_blind=blind)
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

                # 解释层：放后台线程，绝不阻塞消息处理主循环
                # （解释要再调一次模型，约 10~20s；同步跑会把后续消息全堵住）
                _spawn_explain(content, list(history[username]), reply, cfg, scope,
                               display, rid, trace)

                if cfg.get("auto_send"):
                    try:
                        # 先登记回声再发：发送过程中微信会立刻产生一条「自己发的消息」
                        # 回调，若不提前登记，那条回调可能被当成新消息再回复一遍。
                        remember_echo(username, reply)
                        # 传 display（昵称/备注）而不是 username：GUI 层要拿它
                        # 去搜会话，wxid 在微信搜索框里搜不到任何东西。
                        quick_send(reply, username, nickname or display)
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
