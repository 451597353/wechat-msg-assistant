# -*- coding: utf-8 -*-
"""消息助手 · 群发引擎

独立的群发任务队列：选人 → 逐条发送 → 间隔控速 → 记录进度。
复用的是 wechatauto.guia 里现成的单条发送能力：
    send_msg(text, who)   文本
    send_image(path, who) 图片
    send_file(path, who)  文件（含视频/文档/压缩包，微信按后缀自动识别）

设计要点
--------
1. 单线程串行发送。微信 UIA 自动化本质是「抢前台 + 模拟键鼠」，
   并发发送必然互相踩，所以只允许一个 worker。
2. 每条之间强制 sleep（interval）。这是唯一的风控手段，不能省。
3. 所有状态放模块级 STATE + 锁，HTTP 线程只读，不阻塞在发送上。
4. 停止是「发完当前这条就不再发下一条」，不做强制中断
   （强制中断可能停在输入框里，留下半截消息）。
5. 记录追加写 data/broadcast_history.jsonl，每次任务一个 run_id。
"""
import io
import json
import os
import threading
import time
import uuid

import core

BASE = core.BASE
DATA_DIR = core.DATA_DIR
UPLOAD_DIR = os.path.join(DATA_DIR, "broadcast", "uploads")
HISTORY_FILE = os.path.join(DATA_DIR, "broadcast_history.jsonl")

# 微信能正常发送的附件后缀（走 send_file / send_image 同一条粘贴路线）
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")

LOCK = threading.Lock()
STATE = {
    "running": False,
    "run_id": "",
    "total": 0,
    "done": 0,
    "success": 0,
    "failed": 0,
    "current": "",
    "started_at": None,
    "finished_at": None,
    "message": "",
    "stop_requested": False,
}
LOGS = []            # [{"t":"12:01:02","target":"张三","ok":true,"text":"已发送"}]
_MAX_LOGS = 800

_WORKER = None

# 可选目标缓存：全表 2783 行扫描不便宜，页面反复请求时没必要每次都读库。
# 30 秒足够新（加好友/退群很快可见），又能挡住轮询造成的重复开销。
_TARGETS_LOCK = threading.Lock()
_TARGETS_CACHE = {"data": None, "ts": 0.0}


def _now_ts():
    return time.strftime("%H:%M:%S")


def _log(target, ok, text):
    with LOCK:
        LOGS.append({"t": _now_ts(), "target": str(target), "ok": bool(ok), "text": str(text)})
        if len(LOGS) > _MAX_LOGS:
            del LOGS[0:len(LOGS) - _MAX_LOGS]


def _set(**kw):
    with LOCK:
        STATE.update(kw)


def _bump(field):
    with LOCK:
        STATE[field] = int(STATE.get(field) or 0) + 1


def state_snapshot():
    with LOCK:
        return dict(STATE), list(LOGS)


def reset_if_idle():
    """新一轮开始前清掉上一轮残留（只在非运行态调用）。"""
    with LOCK:
        if STATE["running"]:
            return False
        STATE.update({
            "run_id": "", "total": 0, "done": 0, "success": 0, "failed": 0,
            "current": "", "started_at": None, "finished_at": None,
            "message": "", "stop_requested": False,
        })
        LOGS.clear()
        return True


# ---------------------------------------------------------------- 目标列表

# 微信内置的系统会话（非真人）。这些在 contact 表里也有行，
# 但对它们发群发毫无意义，且 UIA 里搜不到会话名，只会白跑一次失败。
# 注意：不能按 local_type 过滤——设过自定义微信号的真实好友也是 local_type=1。
_SYS_CONTACTS = {
    "floatbottle", "medianote", "tmessage", "qqmail", "fmessage", "qmessage",
    "qqsafe", "qqsync", "weixin", "weixinguanhaozhushou", "weixinhelper",
    "weixinreminder", "wechatsync", "exmail_tool", "notifymessage", "qqconnect",
    "WeChatTeam", "officialaccounts", "newsapp", "mphelper", "appbrandcustomerservicemsg",
    "notification_messages", "ding", "weibo", "voiceprint", "brandsessionholder",
    "shutdown_notice", "openim", "opencustomerservicemsg", "wechatnotifymessage",
}
# filehelper（文件传输助手）单独放开：它等价于「发给自己」，
# 是群发功能唯一安全的自测通道，不该被当成服务号过滤掉。
_SELF_SEND_HELPER = {"filehelper"}


def list_targets():
    """返回全部可选对象：好友（通讯录）+ 群。

    数据来源：**实时**读本机微信 contact 表（每次调用都读库，有 30s 缓存）。
    过滤规则（都是真实踩过的坑）：
      - 排除群成员缓存（local_type=3, flag=4）：微信会把「在共同群里见过的人」
        也写进 contact 表，一次群聊能灌进上千条，但它们**不在你的通讯录里**，
        对它们发消息等于骚扰陌生人，且微信会拦。这是 2000+ 虚高的唯一原因。
      - 排除已删除好友（delete_flag=1）：这些人发不出去，只会产生失败记录。
      - 排除公众号（gh_）与群（@chatroom，群单独走 get_groups）。
      - 排除内置系统号（_SYS_CONTACTS）。
      - 排除既无昵称也无备注的空联系人（UIA 按名称找不到，必然失败）。
    判自己不看 local_type 的具体值，只看「本地是否真的加了好友」：
    local_type=1(正常好友) / 2(公众号) / 0(未知) 保留，3(群成员缓存) 剔除。
    """
    friends, groups = [], []
    skipped_members = 0
    try:
        from wechatauto import WeChatDB
        db = WeChatDB()
    except Exception as e:
        return {"ok": False, "error": "读取微信数据库失败：%s" % e, "targets": []}

    # 好友：通讯录表（含从未聊过的）
    try:
        conn = db._contact_conn()
        if conn:
            rows = conn.execute(
                "SELECT username, nick_name, remark, delete_flag, local_type, flag FROM contact"
            ).fetchall()
            seen = set()
            for r in rows:
                wxid = str(r[0] or "").strip()
                nick = str(r[1] or "").strip()
                remark = str(r[2] or "").strip()
                deleted = r[3]
                ltype = r[4]
                flag = r[5]
                if not wxid or wxid in seen:
                    continue
                if wxid in _SYS_CONTACTS or wxid in _SELF_SEND_HELPER:
                    continue
                if "@chatroom" in wxid or wxid.startswith("gh_"):
                    continue
                # 企业微信 / 客服机器人虚拟账号（拼好饭、罗先生系列…）
                if "@openim" in wxid or "@kefu" in wxid:
                    skipped_members += 1
                    continue
                # 群成员缓存：不是你加的好友，必须排除（数量虚高的根源）
                if ltype == 3:
                    skipped_members += 1
                    continue
                # 已删除好友：发不出去，别让它污染列表
                if deleted:
                    continue
                name = remark or nick
                # 无名字的联系人 UIA 搜不到，必然失败
                if not name:
                    continue
                # 陌生人缓存：聊过一次就被写进 contact（flag=0 且 local_type=0），
                # 没加好友，UIA 搜名字能打开但会提示「添加对方为好友」，不算可选对象。
                if flag == 0 and ltype == 0:
                    skipped_members += 1
                    continue
                seen.add(wxid)
                friends.append({"id": wxid, "name": name, "kind": "friend"})
    except Exception:
        pass

    # 文件传输助手：等价于「发给自己」，群发自测的唯一安全通道。
    # 无论通讯录里有没有，都确保存在并打 self_test 标记（排序时固定第一）。
    _fh = next((f for f in friends if f["id"] == "filehelper"), None)
    if _fh is None:
        friends.append({"id": "filehelper", "name": "文件传输助手（发给自己·自测用）",
                        "kind": "friend", "self_test": True})
    else:
        _fh["self_test"] = True
        _fh["name"] = "文件传输助手（发给自己·自测用）"

    # 群
    try:
        for g in (db.get_groups() or []):
            gid = str(g.get("username") or "")
            if not gid:
                continue
            groups.append({
                "id": gid,
                "name": str(g.get("name") or gid),
                "kind": "group",
                "members": int(g.get("member_count") or 0),
            })
    except Exception:
        pass

    # 排序：自测入口（filehelper）固定第一，其余按名称
    self_items = [f for f in friends if f.get("self_test")]
    rest = [f for f in friends if not f.get("self_test")]
    rest.sort(key=lambda x: x["name"])
    friends = self_items + rest
    groups.sort(key=lambda x: x["name"])
    result = {"ok": True, "targets": friends + groups,
              "friend_count": len([f for f in friends if not f.get("self_test")]),
              "group_count": len(groups),
              "skipped_members": skipped_members,
              "ts": time.time()}
    with _TARGETS_LOCK:
        _TARGETS_CACHE["data"] = result
        _TARGETS_CACHE["ts"] = time.time()
    return result


def list_targets_cached(max_age=30):
    """带缓存的 list_targets。页面轮询/启动群发时用，避免每次全表扫。

    缓存 30 秒：够快，又能保证通讯录变动（加好友/退群）很快反映出来。
    传 max_age=0 强制重新读库。
    """
    now = time.time()
    with _TARGETS_LOCK:
        cached = _TARGETS_CACHE.get("data")
        ts = _TARGETS_CACHE.get("ts") or 0
    if cached and max_age > 0 and (now - ts) < max_age:
        return cached
    return list_targets()


# ---------------------------------------------------------------- 上传

# 上传文件保留时长：超过这个时间的旧上传会在下次群发时清掉。
# 不清理的话，反复发大视频会把 data 目录撑爆（用户机器 C 盘本来就紧张）。
UPLOAD_KEEP_HOURS = 24


def _purge_old_uploads(keep_hours=UPLOAD_KEEP_HOURS):
    """删除过期的上传文件。返回删掉的数量。"""
    cutoff = time.time() - keep_hours * 3600
    removed = 0
    try:
        if not os.path.isdir(UPLOAD_DIR):
            return 0
        for fn in os.listdir(UPLOAD_DIR):
            fp = os.path.join(UPLOAD_DIR, fn)
            try:
                if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
                    removed += 1
            except Exception:
                pass
    except Exception:
        pass
    return removed


def _safe_name(name):
    """只保留文件名部分，剔除路径分隔符与非法字符。"""
    name = str(name or "file")
    name = name.replace("\\", "/").split("/")[-1]
    bad = '<>:"|?*\x00'
    for c in bad:
        name = name.replace(c, "_")
    name = name.strip().strip(".")
    return name[:120] or "file"


# 单个上传文件上限（微信单文件限制 200MB）。
# base64 解码后体积约为原始字符串的 3/4，先按长度粗判，
# 避免先解出上百 MB 的 bytes 才发现超限（用户机器内存/磁盘都紧张）。
MAX_UPLOAD_MB = 200


def save_upload(name, b64data):
    """把前端 base64 内容存成临时文件，返回本机绝对路径。"""
    import base64
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    safe = _safe_name(name)
    s = b64data or ""
    # base64 字符串里可能带 "data:xxx;base64," 前缀，按实际长度粗估
    approx = (len(s) * 3) // 4
    if approx > MAX_UPLOAD_MB * 1024 * 1024:
        return {"ok": False,
                "error": "文件太大（约 %.0f MB），单个上限 %d MB" % (approx / 1048576.0, MAX_UPLOAD_MB)}
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest_name = "%s_%s_%s" % (stamp, uuid.uuid4().hex[:6], safe)
    dest = os.path.join(UPLOAD_DIR, dest_name)
    try:
        raw = base64.b64decode(s.split(",")[-1] if "," in s[:64] else s)
    except Exception as e:
        return {"ok": False, "error": "内容解码失败：%s" % e}
    if not raw:
        return {"ok": False, "error": "文件内容为空"}
    if len(raw) > MAX_UPLOAD_MB * 1024 * 1024:
        return {"ok": False, "error": "文件太大，单个上限 %d MB" % MAX_UPLOAD_MB}
    try:
        with open(dest, "wb") as f:
            f.write(raw)
    except Exception as e:
        return {"ok": False, "error": "写入失败：%s" % e}
    return {"ok": True, "path": dest, "name": safe, "size": len(raw)}


# ---------------------------------------------------------------- 发送

# WeChatGUI 必须全进程复用同一个实例。
# wechatauto 的 quick_send / quick_send_file / quick_send_image 每次都会
# `WeChatGUI()` 新建一个对象，而它持有的 UIA 钩子与窗口资源在 C 层不会随
# 对象回收释放；同一进程里第二次初始化即触发段错误（实测 11:08 崩溃）。
# 所以这里不用 quick_*，改为自己持有唯一实例，逐条调用它的方法。
_GUI = None
_GUI_LOCK = threading.Lock()

# 所有真实发送都必须持有这把锁：
# 微信 UIA 是「抢前台 + 模拟键鼠」，两条线程同时发必然互相踩，
# 轻则消息发错窗口，重则进程崩溃。群发 worker 与 listener 自动回复共用它。
SEND_LOCK = threading.RLock()


def _get_gui():
    global _GUI
    with _GUI_LOCK:
        if _GUI is None:
            from wechatauto.guia import WeChatGUI
            _GUI = WeChatGUI()
        return _GUI


def _stop_wanted():
    with LOCK:
        return bool(STATE.get("stop_requested"))


_STOP_EVT = threading.Event()   # 置位 = 请求停止


def _sleep_interruptible(seconds):
    """可分片唤醒的 sleep：停止请求一到就立刻返回，不再傻等。

    返回 True 表示「被停止请求打断」，False 表示正常睡满。
    """
    seconds = max(0.0, float(seconds or 0))
    if seconds <= 0:
        return _STOP_EVT.is_set()
    # 分 10 片睡，最多 100ms 就能响应一次停止请求
    slice_s = min(0.1, seconds)
    deadline = time.time() + seconds
    while True:
        if _STOP_EVT.is_set():
            return True
        remain = deadline - time.time()
        if remain <= 0:
            return False
        _STOP_EVT.wait(min(slice_s, remain))


def _send_one(target_name, target_id, text, files):
    """向单个目标发一条文本 + 若干附件。返回 (ok, 说明, interrupted)。

    文本只发一次，附件逐个跟着发；任一环节抛错都算这条目标失败，
    但已经发出去的部分不回收（微信里也没有「撤回刚才那条」的通用接口）。

    整段持 SEND_LOCK：保证与 listener 的自动回复不会同时操作微信窗口。

    interrupted=True 表示「发到一半收到停止请求」：已发出去的不追回，
    剩下的不再发，本轮立刻结束。
    """
    with SEND_LOCK:
        return _send_one_locked(target_name, target_id, text, files)


def _send_one_locked(target_name, target_id, text, files):
    try:
        gui = _get_gui()
    except Exception as e:
        return False, "发送模块不可用：%s" % e, False

    # 会话定位依据：优先用名称（UIA 按会话名搜索打开）；
    # 文件传输助手在 UIA 里只认中文名「文件传输助手」，用 wxid 打不开。
    #
    # 同理：**绝对不能拿 wxid 去当会话名**。微信搜索框按 wxid 搜不到任何会话，
    # 只会命中搜索兜底路径（光标跳到搜索框、粘 wxid、OCR 识别、失败重试 3 轮），
    # 界面上就是「搜索框先出现 wxid_xxx，过几秒才变成昵称」。名称缺失时补查一次。
    if target_id == "filehelper":
        who = "文件传输助手"
    else:
        who = str(target_name or "").strip()
        if not who:
            try:
                import server                      # 复用共享实例，不重新解密钥
                db = server.get_db()
                who = (db.get_nickname(target_id) or "") if db else ""
            except Exception:
                who = ""
            if not who or who == target_id:
                who = target_id
    problems = []

    # 进入这条之前若已请求停止，一步都不做
    if _STOP_EVT.is_set():
        return False, "已停止（未发送）", True

    if text and str(text).strip():
        if _STOP_EVT.is_set():
            return False, "已停止（文本未发送）", True
        try:
            r = gui.send_msg(str(text), who)
            if not (isinstance(r, dict) and r.get("status") == "成功"):
                msg = r.get("message") if isinstance(r, dict) else str(r)
                problems.append("文本：%s" % (msg or "未知失败"))
        except Exception as e:
            problems.append("文本异常：%s" % e)

    for fp in (files or []):
        # 每个附件前都检查：停止请求一到就不发下一个附件
        if _STOP_EVT.is_set():
            problems.append("已停止（剩余附件未发送）")
            return False, "；".join(problems), True
        path = fp.get("path") if isinstance(fp, dict) else fp
        if not path:
            continue
        if not os.path.isfile(path):
            problems.append("文件不存在：%s" % path)
            continue
        fname = fp.get("name") if isinstance(fp, dict) else os.path.basename(path)
        try:
            if str(path).lower().endswith(IMAGE_EXTS):
                r = gui.send_image(path, who)
            else:
                r = gui.send_file(path, who)
            if not (isinstance(r, dict) and r.get("status") == "成功"):
                msg = r.get("message") if isinstance(r, dict) else str(r)
                problems.append("%s：%s" % (fname, msg or "未知失败"))
        except Exception as e:
            problems.append("%s 异常：%s" % (fname, e))

    if problems:
        return False, "；".join(problems), False
    return True, "已发送", False


def _worker_loop(run_id, targets, text, files, interval, retry):
    total = len(targets)
    stopped = False
    try:
        for idx, t in enumerate(targets):
            # 每个目标开始前检查：停止请求一到，立刻结束，绝不再开新目标
            if _STOP_EVT.is_set():
                stopped = True
                with LOCK:
                    STATE["message"] = "已立即停止（完成 %d/%d）" % (STATE["done"], total)
                _log("—", True, "已立即停止：还剩 %d 个未发送" % (total - idx))
                break
            with LOCK:
                STATE["current"] = t.get("name") or t.get("id") or ""
            name = t.get("name") or t.get("id") or ""
            tid = t.get("id") or ""
            ok, detail, interrupted = False, "", False
            attempts = max(0, int(retry or 0)) + 1
            for n in range(attempts):
                ok, detail, interrupted = _send_one(name, tid, text, files)
                if interrupted:
                    break
                if ok:
                    break
                if n + 1 < attempts:
                    _log(name, False, "%s → 第 %d 次重试" % (detail, n + 1))
                    if _sleep_interruptible(1.0):
                        interrupted = True
                        break
            if interrupted:
                # 发到一半被叫停：不算成功也不算失败，单独记一条，然后立刻收工
                stopped = True
                with LOCK:
                    STATE["message"] = "已立即停止（完成 %d/%d）" % (STATE["done"], total)
                _log(name, False, "已中断：%s" % (detail or "停止请求"))
                _append_history({
                    "run_id": run_id, "target": name, "target_id": tid,
                    "ok": False, "detail": "已中断：%s" % (detail or ""), "ts": time.time(),
                })
                break
            if ok:
                _bump("success")
                _log(name, True, "已发送")
            else:
                _bump("failed")
                _log(name, False, detail or "发送失败")
            _bump("done")
            # 写一条历史记录
            _append_history({
                "run_id": run_id, "target": name, "target_id": tid,
                "ok": ok, "detail": detail, "ts": time.time(),
            })
            # 最后一条不用等；等待间隔时也响应停止
            if idx + 1 < total:
                if _sleep_interruptible(max(1.0, float(interval or 5))):
                    stopped = True
                    with LOCK:
                        STATE["message"] = "已立即停止（完成 %d/%d）" % (STATE["done"], total)
                    _log("—", True, "已立即停止：间隔等待中取消，不再继续")
                    break
    except Exception as e:
        _log("—", False, "任务异常中断：%s" % e)
    finally:
        with LOCK:
            STATE["running"] = False
            STATE["finished_at"] = time.time()
            STATE["current"] = ""
            if not STATE["message"]:
                STATE["message"] = "结束：成功 %d，失败 %d" % (STATE["success"], STATE["failed"])
        _STOP_EVT.clear()


def _append_history(rec):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with io.open(HISTORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 对外

def start(targets, text, files, interval=5, retry=1):
    """启动群发。返回 {ok, error?}。"""
    global _WORKER
    if not isinstance(targets, list) or not targets:
        return {"ok": False, "error": "没有选择任何发送对象"}
    has_text = bool(str(text or "").strip())
    has_files = bool([f for f in (files or []) if (f.get("path") if isinstance(f, dict) else f)])
    if not has_text and not has_files:
        return {"ok": False, "error": "内容为空：请填文本或选择文件"}

    with LOCK:
        if STATE["running"]:
            return {"ok": False, "error": "已有群发任务在运行，请先等待或停止"}

    # 规整 targets：前端可能只传 id 字符串，这里必须反查出会话名。
    # UIA 发送依靠「会话名」搜索打开聊天，只给 wxid 是打不开的。
    id_to_name = {}
    try:
        for t in (list_targets().get("targets") or []):
            id_to_name[t["id"]] = t.get("name") or t["id"]
    except Exception:
        pass

    clean = []
    for t in targets:
        if isinstance(t, dict):
            tid = str(t.get("id") or "")
            if not tid:
                continue
            name = str(t.get("name") or "").strip() or id_to_name.get(tid, "")
            clean.append({"id": tid, "name": name or tid})
        elif isinstance(t, str) and t:
            clean.append({"id": t, "name": id_to_name.get(t) or t})
    if not clean:
        return {"ok": False, "error": "发送对象无效"}

    norm_files = []
    for f in (files or []):
        if isinstance(f, dict) and f.get("path"):
            norm_files.append({"path": f["path"], "name": f.get("name") or os.path.basename(f["path"])})
        elif isinstance(f, str) and f:
            norm_files.append({"path": f, "name": os.path.basename(f)})

    reset_if_idle()
    # 新一轮必须清掉上一轮残留的停止信号，否则一启动就自杀
    _STOP_EVT.clear()
    # 顺手清掉过期上传，避免 data 目录无限增长。
    # 只删超过 24h 的，本轮刚上传的文件 mtime 是新的，不会被误删。
    _purged = _purge_old_uploads()
    if _purged:
        _log("—", True, "已清理 %d 个过期上传文件（超过 %d 小时）" % (_purged, UPLOAD_KEEP_HOURS))
    run_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
    _set(
        running=True, run_id=run_id, total=len(clean), done=0, success=0, failed=0,
        current="", started_at=time.time(), finished_at=None, message="",
        stop_requested=False,
    )
    _log("—", True, "开始群发：%d 个对象，%d 个附件，间隔 %ss" % (len(clean), len(norm_files), interval))
    _WORKER = threading.Thread(
        target=_worker_loop,
        args=(run_id, clean, text, norm_files, interval, retry),
        daemon=True,
    )
    _WORKER.start()
    return {"ok": True, "run_id": run_id, "total": len(clean)}


def stop():
    """请求停止群发：**立即生效**，不等到当前这条发完。

    行为：
      1. 置位 _STOP_EVT，所有 _sleep_interruptible 立刻返回；
      2. worker 在目标边界、文本前、每个附件前都会看到标记并收工；
      3. 已经投递出去的消息不追回（微信无通用撤回接口），剩下的不再发。
    """
    with LOCK:
        if not STATE["running"]:
            return {"ok": False, "error": "当前没有正在运行的群发任务"}
        STATE["stop_requested"] = True
        STATE["message"] = "正在立即停止…"
    _STOP_EVT.set()
    _log("—", True, "已请求立即停止")
    return {"ok": True, "immediate": True}
