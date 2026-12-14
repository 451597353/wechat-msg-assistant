# -*- coding: utf-8 -*-
"""消息助手 · 本机设置服务

启动：python server.py  →  浏览器打开 http://127.0.0.1:8792
只监听 127.0.0.1，不对外暴露。
"""
import io, json, msvcrt, os, socket, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, parse_qs
import core, listener, broadcast, media_img

BASE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(BASE, "page.html")
PORT = 8792          # 起始端口；被占用时自动向后找
PORT_TRIES = 20      # 最多向后试 20 个端口
ACTIVE_PORT = None   # 实际绑定的端口
SRV = None           # 服务实例，供退出接口关闭
WINDOW = None        # 桌面窗口对象（desktop.py 注入），供 /api/focus 置顶
LOCK_FILE = os.path.join(BASE, "data", ".instance.lock")
_LOCK_FH = None      # 单实例锁文件句柄（进程退出时自动释放）

# pythonw.exe（无控制台）下 sys.stdout/stderr 是 None，
# 任何 print 都会抛异常导致启动失败。重定向到日志文件，便于排错。
if sys.stdout is None or sys.stderr is None:
    try:
        _log = open(os.path.join(BASE, "data", "server.log"), "a", encoding="utf-8")
        sys.stdout = sys.stderr = _log
    except Exception:
        sys.stdout = sys.stderr = open(os.devnull, "w")


def _shutdown():
    """异步关闭：不能在 HTTP handler 线程里直接 shutdown（会自锁）。"""
    try:
        listener.stop()
    except Exception:
        pass
    time.sleep(0.5)
    try:
        if SRV:
            SRV.shutdown()
            SRV.server_close()
    except Exception:
        pass
    os._exit(0)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            try:
                b = io.open(PAGE, "rb").read()
            except Exception as e:
                b = ("页面缺失: %s" % e).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)
        elif p == "/api/config":
            self._json(core.public_config())
        elif p == "/api/vision":
            # 设置页用来显示「现在到底能不能看图」。探测结果内部缓存 1 小时，
            # 这个接口可以随便刷，不会每次都打网关。
            try:
                ok, model, why = core.vision_ready()
            except Exception as e:
                ok, model, why = False, "", "探测失败：%s" % str(e)[:120]
            self._json({"ok": ok, "model": model, "why": why})
        elif p == "/api/knowledge":
            q = urlparse(self.path).query
            scope = q.split("scope=", 1)[1].split("&", 1)[0] if "scope=" in q else ""
            self._json(core.kb_list(unquote(scope)))
        elif p == "/api/knowledge/scopes":
            groups = list_groups()
            entries = [{"key": "", "label": "默认库（私聊 / 通用）"}]
            seen = {""}
            for g in groups:                       # 本机所有群都可直接建库
                k = core.norm_scope(g.get("id"))
                if k not in seen:
                    seen.add(k)
                    entries.append({"key": k, "label": str(g.get("name") or k)})
            for s in core.all_scopes():            # 群里已删但还有数据的库，保留入口
                if s and s not in seen:
                    seen.add(s)
                    entries.append({"key": s, "label": core.scope_label(s)})
            wl = [core.norm_scope(x) for x in (core.load_config().get("group_whitelist") or [])]
            self._json({"scopes": entries, "groups": groups, "whitelist": wl})
        elif p == "/api/contacts":
            self._json({"ok": True, "contacts": list_contacts()})
        elif p == "/api/state":
            self._json({"state": listener.state(), "events": core.read_events(100)})
        elif p == "/api/img":
            self._serve_img(urlparse(self.path).query)
        elif p == "/api/health":
            self._json({"ok": True, "port": ACTIVE_PORT, "preferred": PORT})
        elif p == "/api/groups":
            self._json({"ok": True, "groups": list_groups()})
        elif p == "/api/broadcast/targets":
            # 默认走 30s 缓存；带 ?fresh=1 强制重读微信数据库
            qs = parse_qs(urlparse(self.path).query)
            want_fresh = str((qs.get("fresh") or [""])[0]).lower() in ("1", "true", "yes")
            self._json(broadcast.list_targets_cached(0 if want_fresh else 30))
        elif p == "/api/broadcast/state":
            st, logs = broadcast.state_snapshot()
            self._json({"ok": True, "state": st, "logs": logs})
        else:
            self._json({"error": "not found"}, 404)

    def _serve_img(self, query):
        """按 md5 返回本地已解密的图片；没有就给占位 SVG。

        只服务 data/img 下已落盘的文件，key 必须严格是 32 位 hex，
        不做任意路径拼接——避免被构造成目录穿越。
        """
        import re as _re
        qs = parse_qs(query)
        key = str((qs.get("k") or [""])[0]).lower()
        if not _re.fullmatch(r"[0-9a-f]{32}", key):
            b, ctype = media_img.placeholder_svg("无效的图片标识").encode("utf-8"), "image/svg+xml"
        else:
            path = media_img.cached_path(key)
            if path:
                try:
                    b = io.open(path, "rb").read()
                    ctype = {".jpg": "image/jpeg", ".png": "image/png",
                             ".gif": "image/gif", ".webp": "image/webp"}.get(
                        os.path.splitext(path)[1].lower(), "image/jpeg")
                except OSError:
                    b, ctype = media_img.placeholder_svg("读取失败").encode("utf-8"), "image/svg+xml"
            else:
                # 还没解出来：返回占位并让前端别长缓存，解好后刷新即可见
                b, ctype = media_img.placeholder_svg("图片读取中").encode("utf-8"), "image/svg+xml"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-cache" if ctype == "image/svg+xml" else "max-age=86400")
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        p = urlparse(self.path).path
        d = self._body()
        try:
            if p == "/api/config":
                core.save_config(d)
                self._json({"ok": True})
            elif p == "/api/test":
                self._json(core.test_connection())
            elif p == "/api/knowledge":
                core.kb_add({"id": d.get("id"), "question": d.get("question"),
                             "answer": d.get("answer"), "aliases": d.get("aliases"),
                             "scope": d.get("scope")})
                self._json({"ok": True, "items": len(core.kb_list(d.get("scope")))})
            elif p == "/api/knowledge/delete":
                self._json({"ok": True, "remaining": core.kb_delete(d.get("id"))})
            elif p == "/api/knowledge/import":
                import base64
                raw = base64.b64decode(d.get("data") or "")
                items, report = core.parse_kb_file(d.get("name"), raw)
                result = core.kb_import(items, bool(d.get("replace")), scope=d.get("scope"))
                result["report"] = report
                self._json({"ok": True, **result})
            elif p == "/api/knowledge/clear":
                core.kb_clear(d.get("scope"))
                self._json({"ok": True})
            elif p == "/api/start":
                listener.start()
                self._json({"ok": True})
            elif p == "/api/stop":
                listener.stop()
                self._json({"ok": True})
            elif p == "/api/quit":
                self._json({"ok": True})
                threading.Thread(target=_shutdown, daemon=True).start()
            elif p == "/api/focus":
                # 桌面窗口版：重复启动时把已有窗口拉到前台
                ok = False
                try:
                    if WINDOW is not None:
                        WINDOW.show()
                        WINDOW.restore()
                        ok = True
                except Exception:
                    ok = False
                self._json({"ok": ok})
            elif p == "/api/open-page":
                try:
                    webbrowser.open("http://127.0.0.1:%d/" % ACTIVE_PORT)
                    self._json({"ok": True})
                except Exception as e:
                    self._json({"ok": False, "error": str(e)})
            elif p == "/api/autosend":
                core.save_config({"auto_send": bool(d.get("on"))})
                self._json({"ok": True})
            elif p == "/api/group/add":
                ok, gid = core.group_list_add(d.get("group"))
                self._json({"ok": ok, "group": gid, "whitelist": core.load_config().get("group_whitelist")})
            elif p == "/api/group/remove":
                ok, gid = core.group_list_remove(d.get("group"))
                self._json({"ok": ok, "group": gid, "whitelist": core.load_config().get("group_whitelist")})
            elif p == "/api/dm/exclude":
                ok, who = core.dm_exclude_add(d.get("who"))
                self._json({"ok": ok, "who": who,
                            "excluded": core.load_config().get("dm_excluded")})
            elif p == "/api/dm/include":
                ok, who = core.dm_exclude_remove(d.get("who"))
                self._json({"ok": ok, "who": who,
                            "excluded": core.load_config().get("dm_excluded")})
            elif p == "/api/clear":
                try:
                    io.open(core.EVENT_FILE, "w", encoding="utf-8").close()
                except Exception:
                    pass
                self._json({"ok": True})
            elif p == "/api/broadcast/upload":
                self._json(broadcast.save_upload(d.get("name"), d.get("data")))
            elif p == "/api/broadcast/start":
                self._json(broadcast.start(
                    d.get("targets") or [], d.get("text") or "",
                    d.get("files") or [], d.get("interval") or 5, d.get("retry") or 0,
                ))
            elif p == "/api/broadcast/stop":
                self._json(broadcast.stop())
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "error": str(e)[:300]}, 400)


def _port_in_use(p):
    """主动探测：有程序正在监听即返回 True。

    Windows 下 SO_REUSEADDR 会让 bind 强行抢到已被占用的端口，
    不能只靠 bind 是否抛错来判断占用，必须先探测。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.2)
    try:
        return s.connect_ex(("127.0.0.1", p)) == 0
    finally:
        s.close()


def _acquire_instance_lock():
    """单实例保护：抢不到锁说明已有实例在跑，返回 False。

    用 msvcrt 字节锁而不是"文件存在即占用"：进程被强杀后锁由系统自动
    释放，不会像 pid 文件那样留下死锁把程序锁死。
    连点两次桌面图标时，第二个实例直接退出并打开已有实例的设置页，
    否则会出现两个监听器同时收发微信消息、造成重复回复。
    """
    global _LOCK_FH
    try:
        os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
        fh = open(LOCK_FILE, "a+b")
    except Exception:
        return True          # 建不了锁文件时不拦截启动
    try:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        return False         # 锁被占用 = 已有实例
    _LOCK_FH = fh            # 句柄常驻，进程存活期间锁一直有效
    return True


def _find_running_instance_port():
    """在候选端口里找一个已经在提供本服务的端口（用于跳到已有实例）。"""
    import urllib.request
    for p in range(PORT, PORT + PORT_TRIES):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % p, timeout=0.5) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            if d.get("ok"):
                return p
        except Exception:
            continue
    return None


# ---------- 共享 WeChatDB 实例 ----------
# WeChatDB() 构造一次约 2.7 秒，几乎全花在 _load_or_extract_keys：
# 21 个库逐个读页1做 HMAC 校验，必要时还要扫微信进程内存。
# 之前 list_contacts() / list_groups() 每次都新建一个，导致 /api/contacts
# 固定慢 2.7 秒 —— 前端要等它返回才能建立「wxid → 昵称」映射，
# 这 2.7 秒里消息只能显示 wxid，然后就出现「先 wxid 后 Agga」。
#
# 修法：全进程共用一个实例。监听器启动时建好就传进来，
# 设置页查询直接复用，不再重复解密钥。
_DB = [None]
_DB_LOCK = threading.Lock()


def get_db():
    """拿共享的 WeChatDB；没有就建一个并留住。失败返回 None。

    只建一次：同时来多个请求时，第一个建，其余在锁外等它建完直接复用，
    不会重复花 2.7 秒。构造放在锁外做，避免阻塞监听器 set_db()。
    """
    db = _DB[0]
    if db is not None:
        return db
    with _DB_LOCK:                 # 只有「还没建」时才抢锁
        db = _DB[0]
        if db is not None:         # 抢到锁时别人已经建好了
            return db
        try:
            from wechatauto import WeChatDB
            _DB[0] = WeChatDB()
        except Exception as e:
            try:
                core.log_ai_error("get_db 失败", repr(e))
            except Exception:
                pass
            return None
        return _DB[0]


def set_db(db):
    """监听器造好 db 后调这个，后续查询直接复用，省掉 2.7 秒。"""
    with _DB_LOCK:
        if db is not None:
            _DB[0] = db


def list_groups():
    """只读本机微信库，返回群列表；读不到返回空列表，不让设置页崩。"""
    try:
        db = get_db()
        if db is None:
            return []
        out = []
        for g in (db.get_groups() or []):
            gid = str(g.get("username") or "")
            if gid:
                out.append({"id": gid, "name": str(g.get("name") or gid),
                            "members": int(g.get("member_count") or 0)})
        return out
    except Exception:
        return []


# 微信内置账号/服务号，不是通讯录里的好友
_SYS_CONTACTS = {"filehelper", "floatbottle", "medianote", "tmessage", "qqmail",
                 "fmessage", "qmessage", "qqsafe", "weixin", "weixinguanhaozhushou",
                 "exmail_tool", "notifymessage", "weixinhelper", "qqconnect", "WeChatTeam"}


def list_contacts():
    """只读本机微信通讯录，返回全部好友（含从未聊过的），备注优先显示。"""
    try:
        db = get_db()
        if db is None:
            return []
        conn = db._contact_conn()          # 通讯录表，非会话表
        if not conn:
            return []
        rows = conn.execute(
            "SELECT username, nick_name, remark FROM contact "
            "WHERE local_type=1 AND delete_flag=0"
        ).fetchall()
        conn.close()
        cfg = core.load_config()
        bad = {str(x) for x in (cfg.get("exclude_names") or [])}
        out = []
        for r in rows:
            u = str(r["username"] or "").strip()
            if not u or u in _SYS_CONTACTS or "@chatroom" in u or "@openim" in u \
                    or u.startswith("gh_") or u.endswith("@weclaw"):
                continue
            nick = str(r["remark"] or "").strip() or str(r["nick_name"] or "").strip()
            if u in bad or (nick and nick in bad):
                continue
            out.append({"id": u, "name": nick or u, "has_name": bool(nick),
                        "display": (nick + "（" + u + "）") if nick else u})
        out.sort(key=lambda x: x["name"])
        return out
    except Exception:
        return []


def bind_server():
    """从首选端口起逐个尝试；被占用则自动后移，全占用才报错。"""
    global ACTIVE_PORT
    last = None
    for p in range(PORT, PORT + PORT_TRIES):
        if _port_in_use(p):
            continue
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            ACTIVE_PORT = p
            return srv
        except OSError as e:
            last = e
            continue
    raise RuntimeError("端口 %d~%d 全部被占用：%s" % (PORT, PORT + PORT_TRIES - 1, last))


def main():
    global SRV
    # 单实例：已有实例在跑就只打开它的设置页，不要再起第二个监听器
    if not _acquire_instance_lock():
        p = _find_running_instance_port()
        print("消息助手已在运行" + ("（端口 %d）" % p if p else ""))
        try:
            webbrowser.open("http://127.0.0.1:%d/" % (p or PORT))
        except Exception:
            pass
        return
    SRV = bind_server()
    print("=" * 54)
    print("消息助手 · 独立版")
    print("设置页 http://127.0.0.1:%d" % ACTIVE_PORT)
    if ACTIVE_PORT != PORT:
        print("（首选端口 %d 被占用，已自动切换到 %d）" % (PORT, ACTIVE_PORT))
    print("在设置页点「退出程序」即可停止服务")
    print("=" * 54)
    try:
        webbrowser.open("http://127.0.0.1:%d/" % ACTIVE_PORT)
    except Exception:
        pass
    try:
        SRV.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            listener.stop()
            SRV.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
