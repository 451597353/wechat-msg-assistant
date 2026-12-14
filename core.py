# -*- coding: utf-8 -*-
"""消息助手 · 配置 / 知识库 / 大模型直连

不依赖小楚星使主程序，不上传任何数据到我们的服务器。
用户自己填 API 地址 + Key + 模型，配置与知识库全部存本机。
"""
import os, io, json, re, time, threading, urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("WXAI_DATA_DIR") or os.path.join(BASE, "data")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
KB_FILE = os.path.join(DATA_DIR, "knowledge.json")
EVENT_FILE = os.path.join(DATA_DIR, "events.jsonl")
# 事件文件上限：read_events() 每次都读全文件，不设上限会越跑越慢。
# 超过就只保留最后 MAX/2 行（留一半余量，避免每写一条就搬一次文件）。
EVENT_MAX_BYTES = 6 * 1024 * 1024
_EVENT_ROTATE_LOCK = threading.Lock()
os.makedirs(DATA_DIR, exist_ok=True)

DEFAULT_CONFIG = {
    "api_base": "",          # 例 https://api.deepseek.com/v1
    "api_key": "",
    "model": "",
    "temperature": 0.7,
    "max_tokens": 800,
    "persona": "你是一个专业的客服助手。请根据客户的问题，用自然、友好的语气简短回复。",
    "reply_instructions": "只输出要发送的正文，不用 Markdown，不用引号包裹整段回复。",
    "auto_send": False,
    # 决策解释（「我为什么这么回」）要**额外调一次模型**，每条消息 600~800 token。
    # 默认开：这是使用者核对 AI 判断的主要手段（看它推断对方在想什么、为什么这么接）。
    # 想省额度就在顶栏把「决策解释」勾掉，关掉后线程都不起，一次 API 都不发。
    "explain_enabled": True,
    # 解释专用模型（留空 = 跟主模型一样）。填个便宜的小模型能再省一大截。
    "explain_model": "",
    # 图片理解：收到图片时，先探测当前模型是否支持图片输入。
    #   - 支持  → 把图 base64 一起发过去，AI 真能看懂图里是什么（多花约 1000~1500 token）
    #   - 不支持 → 不硬塞图（会被网关 400/忽略），改让 AI 礼貌请对方用文字补充
    # 这个开关只能「关掉看图」，不能「强行打开」——能力是模型给的，探测说了算。
    "image_vision": True,
    # 看图专用模型（留空 = 跟主模型一样）。主模型不支持视觉时可以在这里
    # 填一个支持视觉的模型，图片只走它，文字聊天仍然用主模型（省钱）。
    "vision_model": "",
    "exclude_names": ["公众号", "服务号", "订阅号消息", "腾讯新闻", "文件传输助手",
                      "微信团队", "微信支付", "折叠的聊天"],
    # 群聊：默认关闭；只认白名单，名单为空=任何群都不回复
    "group_enabled": False,
    "group_at_only": True,
    "group_whitelist": [],
    # 私聊：默认全部回复；从名单移除的好友不再回复（存 wxid）
    "dm_excluded": [],
}
LOCK = threading.Lock()


def _read_json(path, default):
    try:
        with io.open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, obj):
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(_read_json(CONFIG_FILE, {}))
    return cfg


def save_config(patch):
    cfg = load_config()
    for k, v in (patch or {}).items():
        if k in DEFAULT_CONFIG:
            cfg[k] = v
    _write_json(CONFIG_FILE, cfg)
    return cfg


def public_config():
    """给页面用：Key 脱敏，不回传完整密钥。"""
    cfg = load_config()
    k = str(cfg.get("api_key") or "")
    cfg["api_key_masked"] = (k[:4] + "*" * max(0, len(k) - 8) + k[-4:]) if len(k) > 8 else ("*" * len(k))
    cfg["api_key_set"] = bool(k)
    cfg.pop("api_key", None)
    return cfg


def load_kb():
    d = _read_json(KB_FILE, [])
    return d if isinstance(d, list) else []


def save_kb(items):
    _write_json(KB_FILE, items)


# ---------- 知识库归属（默认库 / 群专属库） ----------
# scope 约定："" = 默认库（私聊用、也是所有群的通用层）；"g:<群wxid>" = 该群专属库。
def norm_scope(scope):
    s = str(scope or "").strip()
    if not s or s in ("default", "默认", "通用"):
        return ""
    if s.startswith("g:"):
        return s
    if "@chatroom" in s:
        return "g:" + s
    return "g:" + s


def scope_label(scope):
    s = norm_scope(scope)
    if not s:
        return "默认库（私聊 / 通用）"
    gid = s[2:]
    try:
        from wechatauto import WeChatDB
        db = WeChatDB()
        for g in (db.get_groups() or []):
            if str(g.get("username") or "") == gid:
                return str(g.get("name") or gid)
    except Exception:
        pass
    return gid


def all_scopes():
    """页面下拉用：默认库 + 出现在数据里的所有群库。"""
    scopes = [""]
    for it in load_kb():
        s = norm_scope(it.get("scope"))
        if s and s not in scopes:
            scopes.append(s)
    return scopes


def kb_list(scope=""):
    s = norm_scope(scope)
    return [x for x in load_kb() if norm_scope(x.get("scope")) == s]


def kb_add(item):
    items = load_kb()
    it = dict(item or {})
    it["id"] = str(it.get("id") or ("k%010d" % int(time.time() * 1000)))
    it["question"] = str(it.get("question") or "").strip()
    it["answer"] = str(it.get("answer") or "").strip()
    it["aliases"] = [str(x).strip() for x in (it.get("aliases") or []) if str(x).strip()]
    it["scope"] = norm_scope(it.get("scope"))
    if not it["question"] or not it["answer"]:
        raise ValueError("问题和答案不能为空")
    found = False
    for i, old in enumerate(items):
        if old.get("id") == it["id"]:
            items[i] = it
            found = True
            break
    if not found:
        items.append(it)
    save_kb(items)
    return it


def kb_delete(kid):
    items = [x for x in load_kb() if str(x.get("id")) != str(kid)]
    save_kb(items)
    return len(items)


def kb_clear(scope=""):
    """只清空指定库，其他库不受影响。"""
    s = norm_scope(scope)
    items = [x for x in load_kb() if norm_scope(x.get("scope")) != s]
    save_kb(items)
    return len(items)


# ---------- 群聊白名单：没加进来的群一律不回复 ----------
def _norm_group_id(v):
    """群标识统一用 wxid（xxx@chatroom）；传群名时按名字查找。"""
    s = str(v or "").strip()
    if not s:
        return ""
    if s.endswith("@chatroom"):
        return s
    try:
        from wechatauto import WeChatDB
        db = WeChatDB()
        for g in db.get_groups():
            if str(g.get("name") or "").strip() == s:
                return str(g.get("username") or "")
    except Exception:
        pass
    return ""


def group_list_add(value):
    gid = _norm_group_id(value)
    if not gid:
        return False, "找不到这个群（可填群 wxid 或准确群名）"
    with LOCK:
        cfg = load_config()
        a = [str(x) for x in (cfg.get("group_whitelist") or [])]
        if gid not in a:
            a.append(gid)
        cfg["group_whitelist"] = a
        _write_json(CONFIG_FILE, cfg)
    return True, gid


def group_list_remove(value):
    gid = _norm_group_id(value)
    if not gid:
        return False, "找不到这个群"
    with LOCK:
        cfg = load_config()
        cfg["group_whitelist"] = [x for x in (cfg.get("group_whitelist") or [])
                                  if str(x) != gid]
        _write_json(CONFIG_FILE, cfg)
    return True, gid


# ---------- 私聊：默认全部回复，可移除指定好友 ----------
def dm_exclude_add(value):
    """把好友加入「不回复」名单。value 可以是 wxid 或昵称。"""
    s = str(value or "").strip()
    if not s:
        return False, "好友不能为空"
    with LOCK:
        cfg = load_config()
        a = [str(x) for x in (cfg.get("dm_excluded") or [])]
        if s not in a:
            a.append(s)
        cfg["dm_excluded"] = a
        _write_json(CONFIG_FILE, cfg)
    return True, s


def dm_exclude_remove(value):
    s = str(value or "").strip()
    with LOCK:
        cfg = load_config()
        cfg["dm_excluded"] = [x for x in (cfg.get("dm_excluded") or []) if str(x) != s]
        _write_json(CONFIG_FILE, cfg)
    return True, s


def is_dm_excluded(username, nickname=""):
    ex = {str(x) for x in (load_config().get("dm_excluded") or [])}
    return str(username or "") in ex or str(nickname or "") in ex


# ---------- 批量导入：TXT / CSV / DOCX / XLSX（只用标准库，不增加依赖） ----------
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_LINE_SEP = re.compile(r"\t|\s*[|｜]\s*|\s*=>\s*|\s{2,}")


def _decode_text(raw):
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except Exception:
            pass
    return raw.decode("utf-8", "replace")


def _split_aliases(s):
    return [p.strip() for p in re.split(r"[\n\r,，、;；]+", str(s or "")) if p.strip()]


def _docx_lines(raw):
    import zipfile
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    body = root.find(_W + "body")

    def para_text(p):
        return "".join(t.text or "" for t in p.iter(_W + "t")).strip()

    lines = []
    for el in (body if body is not None else root):
        if el.tag == _W + "p":
            t = para_text(el)
            if t:
                lines.append(t)
        elif el.tag == _W + "tbl":
            for tr in el.findall(_W + "tr"):
                cells = [para_text(tc) for tc in tr.findall(_W + "tc")]
                if any(cells):
                    lines.append("\t".join(cells))
    return lines


def _xlsx_rows(raw):
    import zipfile
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            sr = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sr.findall(_S + "si"):
                shared.append("".join(t.text or "" for t in si.iter(_S + "t")))
        sheet = next((n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)), None)
        if not sheet:
            return []
        root = ET.fromstring(z.read(sheet))
        rows = []
        for row in root.iter(_S + "row"):
            cells = {}
            for c in row.findall(_S + "c"):
                m = re.match(r"([A-Z]+)", c.get("r") or "")
                if not m:
                    continue
                col = m.group(1)
                t = c.get("t")
                v = c.find(_S + "v")
                if t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(_S + "t"))
                elif v is None:
                    val = ""
                elif t == "s":
                    try:
                        val = shared[int(v.text or 0)]
                    except Exception:
                        val = v.text or ""
                else:
                    val = v.text or ""
                cells[col] = str(val).strip()
            if cells:
                rows.append(cells)
        return rows


def parse_kb_file(name, raw):
    """解析上传文件 → (条目列表, 报告)。条目: {question, answer, aliases}"""
    ext = os.path.splitext(str(name or "").lower())[1]
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if ext in (".docx", ".dotx"):
        lines, source = _docx_lines(raw), "Word"
    elif ext in (".xlsx", ".xlsm"):
        rows = _xlsx_rows(raw)
        if rows:
            head_a = rows[0].get("A", "").strip()
            head_b = rows[0].get("B", "").strip()
            if head_a in ("问题", "客户问题", "question", "Question", "Q") and \
                    head_b in ("答案", "标准答案", "回答", "answer", "Answer", "A"):
                rows = rows[1:]
        lines = ["\t".join([r.get("A", ""), r.get("B", ""), r.get("C", "")])
                 for r in rows if r.get("B")]
        source = "Excel"
    elif ext in (".txt", ".csv", ".md", ""):
        lines, source = _decode_text(raw).splitlines(), "文本"
    else:
        raise ValueError("不支持 %s 格式，请用 .txt / .csv / .docx / .xlsx" % (ext or "无扩展名"))

    items, errors, pending, loose_q = [], [], None, None

    def drop_loose(idx):
        nonlocal loose_q
        if loose_q is not None:
            errors.append("第%d行：问题未配对答案（%s）" % (idx, loose_q[:30]))
            loose_q = None

    for idx, line in enumerate(lines, 1):
        s = str(line or "").strip()
        if not s:
            continue
        mq = re.match(r"^(?:Q|问)\s*[:：]\s*(.+)$", s, re.I)
        ma = re.match(r"^(?:A|答)\s*[:：]\s*(.+)$", s, re.I)
        if mq:
            drop_loose(idx)
            if pending and pending["answer"]:
                items.append(pending)
            pending = {"question": mq.group(1).strip(), "answer": "", "aliases": []}
            continue
        if ma:
            drop_loose(idx)
            if not pending:
                errors.append("第%d行：答案前面没有问题" % idx)
                continue
            pending["answer"] = ma.group(1).strip()
            if pending["question"] and pending["answer"]:
                items.append(pending)
                pending = None
            continue
        parts = [p.strip() for p in _LINE_SEP.split(s) if p.strip()]
        if len(parts) >= 2:
            drop_loose(idx)
            items.append({"question": parts[0], "answer": parts[1],
                          "aliases": _split_aliases(" ".join(parts[2:]))})
        elif re.search(r"[：:]", s) and re.split(r"[：:]", s, 1)[0].strip():
            drop_loose(idx)
            a, b = re.split(r"[：:]", s, 1)
            items.append({"question": a.strip(), "answer": b.strip(), "aliases": []})
        elif pending and not pending["answer"]:
            drop_loose(idx)
            pending["answer"] = s
            items.append(pending)
            pending = None
        elif loose_q is None:
            loose_q = s            # Word 常见：一段问题、下一段答案
        else:
            items.append({"question": loose_q, "answer": s, "aliases": []})
            loose_q = None
    if pending and pending["question"] and pending["answer"]:
        items.append(pending)
    if loose_q is not None:
        errors.append("末尾有问题未配对答案（%s）" % loose_q[:30])

    valid = []
    for it in items:
        if it.get("question") and it.get("answer"):
            valid.append(it)
        else:
            errors.append("有条目缺少问题或答案")
    return valid, {"source": source, "lines": len(lines), "parsed": len(valid),
                   "errors": errors[:20], "error_count": len(errors)}


def kb_import(items, replace=False, scope=""):
    """批量写入指定库；只在同库内按问题文本去重。返回 {added, duplicates, total, scope_total}"""
    s = norm_scope(scope)
    with LOCK:
        all_items = load_kb()
        if replace:
            all_items = [x for x in all_items if norm_scope(x.get("scope")) != s]
            existing = []
        else:
            existing = [x for x in all_items if norm_scope(x.get("scope")) == s]
        seen = set(re.sub(r"\s+", "", str(x.get("question") or "")) for x in existing)
        out = list(all_items)
        added = dup = 0
        base = int(time.time() * 1000000)
        for it in (items or []):
            q = str(it.get("question") or "").strip()
            a = str(it.get("answer") or "").strip()
            if not q or not a:
                continue
            key = re.sub(r"\s+", "", q)
            if key in seen:
                dup += 1
                continue
            seen.add(key)
            out.append({"id": "k%d_%d" % (base + added, added), "question": q,
                        "answer": a, "aliases": it.get("aliases") or [], "scope": s})
            added += 1
        save_kb(out)
    return {"added": added, "duplicates": dup, "total": len(out),
            "scope_total": len(existing) + added}


def _rotate_events():
    """事件文件超限时裁掉前半部分。

    read_events() 是「读全文件再取尾巴」，文件无限增长会拖慢每次轮询；
    前端也只显示最近 100 条，老事件留着没用。
    """
    try:
        if os.path.getsize(EVENT_FILE) <= EVENT_MAX_BYTES:
            return
    except OSError:
        return
    with _EVENT_ROTATE_LOCK:
        try:
            if os.path.getsize(EVENT_FILE) <= EVENT_MAX_BYTES:
                return
            with io.open(EVENT_FILE, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            keep = lines[len(lines) // 2:]
            tmp = EVENT_FILE + ".tmp"
            with io.open(tmp, "w", encoding="utf-8") as f:
                f.writelines(keep)
            os.replace(tmp, EVENT_FILE)
        except Exception:
            pass


def log_event(ev):
    ev = dict(ev)
    ev.setdefault("ts", time.strftime("%H:%M:%S"))
    try:
        with io.open(EVENT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        _rotate_events()
    except Exception:
        pass
    return ev


def read_events(limit=100):
    try:
        lines = io.open(EVENT_FILE, encoding="utf-8").read().splitlines()
    except Exception:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return list(reversed(out))


# ---------- 知识库检索（纯本地，不联网） ----------
def _bigrams(s):
    s = re.sub(r"[\s\W_]+", "", str(s or "").lower())
    if not s:
        return set()
    return set(s[i:i + 2] for i in range(len(s) - 1)) | {s}


def retrieve(question, scope=None, top_k=3, threshold=0.18):
    """按 2-gram 覆盖率给知识条目打分，返回 [(条目, 分数), ...]。

    scope=None（私聊）：只查默认库。
    scope="g:<群wxid>"（群聊）：查默认库 + 该群专属库，绝不读其他群。
    """
    q = _bigrams(question)
    if not q:
        return []
    if scope is None:
        allowed = {""}
    else:
        allowed = {"", norm_scope(scope)}
    scored = []
    for it in load_kb():
        if norm_scope(it.get("scope")) not in allowed:
            continue
        text = " ".join([it.get("question", "")] + list(it.get("aliases") or []))
        grams = _bigrams(text)
        if not grams:
            continue
        hit = len(q & grams)
        score = hit / max(1, len(q))
        # 整句包含额外加权
        qq = str(question or "").strip()
        if qq and (qq in str(it.get("question", "")) or qq in text):
            score += 0.35
        if score >= threshold:
            scored.append((it, round(score, 3)))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:top_k]


# ---------- 大模型直连（OpenAI 兼容 /chat/completions） ----------
def normalize_base(raw):
    s = str(raw or "").strip().strip('"').strip("'").rstrip("/")
    if not s:
        return ""
    if re.match(r"^https?://", s, re.I):
        return s
    if s.startswith("//"):
        return "https:" + s
    if s.startswith("/"):
        return ""
    host = s.split("/")[0].split(":")[0]
    local = bool(re.match(r"^(localhost|127\.|192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.)", host))
    return ("http://" if local else "https://") + s


AI_ERR_LOG = os.path.join(DATA_DIR, "ai_error.log")

# 网关是否认识「关掉思考」这类字段。第一 400 就置 True，之后不再发这些字段。
# 放在模块级是为了整个进程只试错一次，而不是每条消息都试。
_NO_THINK_FIELDS = False


def log_ai_error(title, detail):
    """把 AI 调用的完整异常落到 data/ai_error.log，超过 512KB 轮转一份。"""
    try:
        if os.path.exists(AI_ERR_LOG) and os.path.getsize(AI_ERR_LOG) > 512 * 1024:
            os.replace(AI_ERR_LOG, AI_ERR_LOG + ".1")
        with io.open(AI_ERR_LOG, "a", encoding="utf-8") as f:
            f.write("\n===== %s %s =====\n%s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), title, detail))
    except Exception:
        pass


def _net_diag(url):
    try:
        proxies = urllib.request.getproxies()
    except Exception as e:
        proxies = "<getproxies failed: %r>" % (e,)
    try:
        cwd = os.getcwd()
    except Exception as e:
        cwd = "<getcwd failed: %r>" % (e,)
    return "url = %s\nproxy = %r\ncwd = %s" % (url, proxies, cwd)


def call_llm(messages, cfg=None, timeout=90, retries=3, want_reasoning=False):
    """调用 OpenAI 兼容 /chat/completions。

    want_reasoning=True 时返回 (文本, 思考过程)，否则只返回文本。
    思考过程取 reasoning_content（推理模型才有），普通模型返回空串。
    """
    cfg = cfg or load_config()
    base = normalize_base(cfg.get("api_base"))
    key = str(cfg.get("api_key") or "").strip()
    model = str(cfg.get("model") or "").strip()
    if not base:
        raise RuntimeError("未填写 API 地址")
    if not key:
        raise RuntimeError("未填写 API Key")
    if not model:
        raise RuntimeError("未填写模型名称")
    url = base + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": float(cfg.get("temperature", 0.7) or 0.7),
        "max_tokens": int(cfg.get("max_tokens", 800) or 800),
        "stream": False,
    }
    if not want_reasoning:
        # 明确要求「不要长思考」：这是唯一真能省 token 的做法。
        # reasoning_content 一旦生成就已经计费，事后不显示并不能退款。
        # 只发网关认的字段（实测 tokenpay 系：认识这两个，不认 enable_thinking，
        # 传了会直接 400）。实测 completion 12 → 2 token。
        payload["reasoning_effort"] = "none"
        payload["thinking"] = {"type": "disabled"}
    body = json.dumps(payload).encode("utf-8")
    data = None
    last_err = None
    # 有的网关对不认识的字段直接 400。第一次撞到 400 就退回最简请求体再试一次，
    # 之后本进程不再加这些字段（记在 _NO_THINK_FIELDS 里）。
    global _NO_THINK_FIELDS
    for attempt in range(1, max(1, retries) + 1):
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            last_err = None
            break
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8")[:300]
            except Exception:
                pass
            log_ai_error("HTTP %s（第 %d/%d 次）" % (e.code, attempt, retries),
                         detail + "\n" + _net_diag(url))
            if e.code == 429 and attempt < retries:
                # 额度/频率限制：按 Retry-After 退避后重试
                wait = 3.0
                try:
                    wait = min(15.0, max(1.0, float(e.headers.get("Retry-After") or 3)))
                except Exception:
                    pass
                last_err = RuntimeError("HTTP 429 频率超限，等待 %.0f 秒重试" % wait)
                time.sleep(wait)
                continue
            if e.code == 429:
                raise RuntimeError("HTTP 429 接口限流/额度不足：%s" % detail[:200])
            if e.code == 400 and not _NO_THINK_FIELDS and not want_reasoning \
                    and ("reasoning_effort" in detail or "thinking" in detail
                         or "unsupported" in detail.lower()):
                # 网关不认识「关思考」字段：去掉它们退回最简请求，本进程记住，
                # 后面不再重复踩这个坑（否则每条消息都要多浪费一次请求）。
                _NO_THINK_FIELDS = True
                payload.pop("reasoning_effort", None)
                payload.pop("thinking", None)
                body = json.dumps(payload).encode("utf-8")
                log_ai_error("网关不支持关思考字段，已退回最简请求体", detail)
                continue
            raise RuntimeError("HTTP %s %s" % (e.code, detail))
        except (urllib.error.URLError, OSError) as e:
            last_err = e
            import traceback as _tb
            log_ai_error("网络异常（第 %d/%d 次）%r" % (attempt, retries, e),
                         _tb.format_exc() + "\n" + _net_diag(url))
            if attempt < retries:
                time.sleep(1.2 * attempt)
                continue
            raise RuntimeError("网络错误 %s（已重试 %d 次）" % (str(e), retries))
    if data is None:
        raise RuntimeError("网络错误 %s（已重试 %d 次）" % (last_err, retries))
    text = ""
    for path in (("choices", 0, "message", "content"), ("message", "content"), ("content",)):
        cur = data
        try:
            for k in path:
                cur = cur[k]
            if isinstance(cur, str) and cur.strip():
                text = cur.strip()
                break
        except Exception:
            continue
    if not text:
        raise RuntimeError("模型返回空内容")
    if want_reasoning:
        return text, _pick_reasoning(data)
    return text


# ---------- 模型能力探测：这个模型能不能看图 ----------
# 结果按「api_base + model」缓存。探测要发一次 /models 请求，
# 每条图片消息都查一次太浪费；能力基本不变，缓存一小时足够。
_VISION_CACHE = {}
_VISION_LOCK = threading.Lock()
VISION_TTL = 3600

# 名字里带这些标记的，绝大多数网关都支持图片输入。
# 只在 /models 查不到能力声明时兜底用——真正说了算的是服务端的 architecture 字段。
_VISION_HINTS = ("vl", "vision", "4o", "4.1", "omni", "gemini", "claude",
                 "glm-4v", "glm-5.3", "glm-5.4", "m3", "m4", "kimi-k2", "kimi-k3",
                 "qwen-3.", "qwen4", "hy4", "step-3", "step-5", "mimo", "deepseek-v4.1")


def _model_supports_image(base, key, model):
    """问网关「这个模型能不能吃图片」。

    返回 (bool, 说明)。判断顺序：
      1. /models 里该模型的 architecture.input_modalities 含 "image"  → 支持
      2. 该字段存在但不含 "image"                                    → 不支持（权威否定）
      3. 字段缺失（老网关）→ 看模型名里的视觉关键字兜底
    """
    cache_key = (base, model)
    now = time.time()
    with _VISION_LOCK:
        hit = _VISION_CACHE.get(cache_key)
        if hit and now - hit[0] < VISION_TTL:
            return hit[1], hit[2]
    try:
        req = urllib.request.Request(base.rstrip("/") + "/models",
                                     headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        # 查不了就别硬说支持，宁可走「请对方打字」的保守分支，也不要发出去报错
        ans = (False, "查不到模型能力（%s），按不支持图片处理" % str(e)[:80])
        with _VISION_LOCK:
            _VISION_CACHE[cache_key] = (now, ans[0], ans[1])
        return ans
    items = data.get("data") or data.get("models") or []
    for it in items:
        if (it.get("id") or "") != model:
            continue
        arch = it.get("architecture") or {}
        mods = arch.get("input_modalities")
        if isinstance(mods, list):
            ok = "image" in [str(x).lower() for x in mods]
            ans = (ok, "模型声明输入模态为 %s" % (",".join(str(x) for x in mods) or "空"))
        else:
            low = model.lower()
            ok = any(h in low for h in _VISION_HINTS)
            ans = (ok, "网关未声明输入模态，按模型名推断%s" % ("支持" if ok else "不支持"))
        with _VISION_LOCK:
            _VISION_CACHE[cache_key] = (now, ans[0], ans[1])
        return ans
    ans = (False, "模型列表里没有 %s，按不支持图片处理" % model)
    with _VISION_LOCK:
        _VISION_CACHE[cache_key] = (now, ans[0], ans[1])
    return ans


def vision_ready(cfg=None):
    """返回 (能不能看图, 用哪个模型, 说明)。

    优先用 vision_model（专供看图的小模型），留空就用主模型。
    主模型不支持但填了 vision_model，也能看图——文字聊天仍走主模型，不多花钱。
    """
    cfg = cfg or load_config()
    if not cfg.get("image_vision"):
        return False, "", "图片理解已关闭"
    base = normalize_base(cfg.get("api_base"))
    key = str(cfg.get("api_key") or "").strip()
    if not base or not key:
        return False, "", "未配置 API 地址或 Key"
    main = str(cfg.get("model") or "").strip()
    vm = str(cfg.get("vision_model") or "").strip()
    target = vm or main
    if not target:
        return False, "", "未填写模型名称"
    ok, why = _model_supports_image(base, key, target)
    return ok, (target if ok else ""), why


def describe_image(path, cfg=None, question="", timeout=90):
    """让视觉模型看一眼图，返回一句客观描述。失败返回空串，绝不抛异常。

    只在「主模型不支持、但配了 vision_model」时用到：
    先用视觉模型把图转成文字，再把文字塞给主模型，这样文字聊天不必换成贵的模型。
    """
    cfg = cfg or load_config()
    try:
        ok, model, why = vision_ready(cfg)
        if not ok:
            return ""
        with open(path, "rb") as f:
            raw = f.read()
        # 太大的图 base64 后能到几 MB，网关会拒；超过 3MB 直接放弃，
        # 界面上原图还能看，只是 AI 不解图，不影响使用。
        if len(raw) > 3 * 1024 * 1024:
            return ""
        import base64
        ext = os.path.splitext(path)[1].lower().lstrip(".") or "jpeg"
        mime = "image/png" if ext == "png" else ("image/gif" if ext == "gif" else "image/jpeg")
        b64 = base64.b64encode(raw).decode()
        call_cfg = dict(cfg)
        call_cfg["model"] = model
        try:
            call_cfg["max_tokens"] = 300
        except Exception:
            pass
        prompt = ("客观描述这张图片里有什么，只写看到的内容：如果是商品就写品类、颜色、文字；"
                  "如果是截图就写关键文字；如果是人物就写在做什麼。控制在 80 字以内，不要客套。")
        if question:
            prompt += "（对方同时问：%s）" % str(question)[:200]
        messages = [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (mime, b64)}},
        ]}]
        return call_llm(messages, call_cfg, timeout=timeout, retries=1).strip()[:500]
    except Exception as e:
        log_ai_error("describe_image 失败", "%r" % (e,))
        return ""


def _pick_reasoning(data):
    """抽取推理模型的思考过程。

    兼容各家字段名：
      - DeepSeek-R1 / Qwen3 / GLM-Z1 → choices[0].message.reasoning_content
      - 部分网关用 reasoning / thinking
      - 也兼容顶层 message.reasoning_content
    """
    cands = []
    try:
        msg = (((data or {}).get("choices") or [{}])[0] or {}).get("message") or {}
    except Exception:
        msg = {}
    for src in (msg, (data or {}).get("message") or {}):
        if not isinstance(src, dict):
            continue
        for k in ("reasoning_content", "reasoning", "thinking"):
            v = src.get(k)
            if isinstance(v, str) and v.strip():
                cands.append(v.strip())
    if not cands:
        return ""
    # 取最长的一段，避免拿到空壳
    best = max(cands, key=len)[:4000]
    # 推理模型（尤其 teleai/step/glm 这些）习惯拿英文打草稿，
    # 中文使用者看到满屏英文只会更困惑。原文里几乎没有中文就判为「不可读」，
    # 直接丢掉——宁可显示「本轮没有」，也不要糊一段看不懂的英文上去。
    zh = sum(1 for ch in best if "\u4e00" <= ch <= "\u9fff")
    if zh < max(6, len(best) // 40):
        return ""
    return best


def build_system(question, cfg=None, scope=None, img_blind=False):
    cfg = cfg or load_config()
    hits = retrieve(question, scope=scope, top_k=3)
    greeting = ("你是真人，正在微信群里和大家聊天。请根据群里的问题与聊天记录，像真人一样自然、简短地回复。"
                if scope is not None else
                "你是真人，正在用微信和对方一对一聊天。请根据对方的问题与聊天记录，像真人一样自然、简短地回复。")
    parts = [
        greeting,
        "人设：\n" + str(cfg.get("persona") or ""),
        "回复要求：\n" + str(cfg.get("reply_instructions") or ""),
    ]
    if img_blind:
        # 关键：绝对不能装作看见了。告诉他「你真看不到」，并给出自然的应对方式，
        # 否则模型会顺着「对方发了图」这个信息编造图片内容。
        parts.append(
            "重要：对方刚刚发来的是一条图片消息，但你现在看不到图里的内容（你这边没有图片识别能力）。\n"
            "所以：绝对不要描述、猜测或假装看见了图片里的任何东西，也不要编造图里有什么。\n"
            "请用一句自然的话请对方用文字说一下，例如「图我这边打不开，你直接说下」「图片没加载出来，你打字跟我说吧」。\n"
            "语气要像真人，别解释技术原因，别说自己是什么模型或AI。"
        )
    if hits:
        kb_text = "\n".join(
            "%d. 客户问：%s\n   标准回答：%s" % (i + 1, h.get("question"), h.get("answer"))
            for i, (h, _) in enumerate(hits)
        )
        parts.append("【参考资料】以下内容供你参考，用自己的话自然表达，不要照抄，不要提及资料或知识库：\n" + kb_text)
    else:
        parts.append("没有匹配的资料。按人设和常识自然聊天，不要编造具体价格、优惠、政策或参数；被问到时用自然的话说需要确认一下。不要提及资料或知识库。")
    return "\n\n".join(parts)


def ai_reply(question, history=None, cfg=None, scope=None, want_trace=False,
             img_blind=False):
    """生成回复。history: [{sender:'对方'|'我', content:...}]
    scope=None 私聊（默认库）；scope="g:<群wxid>" 群聊（默认库+本群库）。

    img_blind=True 表示「这次对方发的是图，但我看不到」，会在系统提示里
    明确禁止编造图片内容，并要求自然地请对方用文字补充。

    want_trace=True 时返回 (回复, trace)；trace 含：
      reasoning  模型真实思考过程（推理模型才有，否则为空）
      kb_hits    本次检索命中的知识条数与最高分
      model      模型名
      ms         耗时毫秒
    """
    cfg = cfg or load_config()
    system = build_system(question, cfg, scope=scope, img_blind=img_blind)
    user_lines = []
    for m in (history or [])[-12:]:
        user_lines.append("%s：%s" % (m.get("sender", "对方"), str(m.get("content", ""))[:300]))
    user_lines.append("对方：%s" % str(question or "")[:1500])
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(user_lines)},
    ]
    if not want_trace:
        return call_llm(messages, cfg)

    t0 = time.time()
    hits = retrieve(question, scope=scope, top_k=3)
    # 不再取 reasoning：模型的内心草稿基本是英文，对使用者没可读性，
    # 「为什么这么回」改由 explain_reply 单独生成中文结论。
    text = call_llm(messages, cfg)
    trace = {
        "kb_hits": len(hits),
        "kb_top": round(max([s for _, s in hits]) * 100) if hits else 0,
        "kb_questions": [str(h.get("question", ""))[:40] for h, _ in hits[:3]],
        "model": str(cfg.get("model") or ""),
        "history_n": len((history or [])[-12:]),
        "ms": int((time.time() - t0) * 1000),
    }
    return text, trace


def explain_reply(question, history=None, reply="", cfg=None, scope=None,
                  kb_questions=None, kb_top=0, timeout=45):
    """生成「AI 为什么这么回」的第一人称解释。

    注意：这不是模型的 reasoning_content（内心草稿），而是回复完成之后，
    让模型复盘自己刚才那一轮决策，输出结构化解释，供用户核对。

    返回 dict：
      basis    依据（一句，我看到/用到了什么）
      judge    判断（一句，我怎么理解对方、为什么这样定调）
      full     完整说明（多段，点开看）
      alt      考虑过但没选的方案（可能为空）
      source   依据来源：kb（知识库）/ persona（人设）/ context（上下文）/ none
    """
    cfg = cfg or load_config()
    kb_questions = list(kb_questions or [])
    hist_lines = []
    for m in (history or [])[-8:]:
        hist_lines.append("%s：%s" % (m.get("sender", "对方"), str(m.get("content", ""))[:200]))

    persona = str(cfg.get("persona") or "").strip()
    rules = str(cfg.get("reply_instructions") or "").strip()

    if kb_questions:
        kb_desc = "命中了知识库 %d 条，最相关的是：「%s」（相似度 %d%%）" % (
            len(kb_questions), kb_questions[0], kb_top)
    else:
        kb_desc = "没有命中任何知识库条目"

    sys_p = (
        "你是这个微信账号背后的 AI。刚刚你回完一条消息，现在要向使用者说明"
        "「我为什么这么回」。\n"
        "\n"
        "【必须用简体中文写，一个英文字母都不要出现（人名/型号除外）。】\n"
        "\n"
        "写法要求：\n"
        "- 用第一人称「我」，像跟同事口头交代一句，不要客气话、不要术语。\n"
        "- 不要复述回复原文，不要说「作为AI」，不要分析自己的语气技巧。\n"
        "- 每句都要有「对方说了什么 → 我据此推断对方怎么想 → 所以我这么回」的逻辑。\n"
        "- 句子短，一句话说完一件事，不要排比、不要分点。\n"
        "\n"
        "严格按 JSON 输出，不要 markdown 代码块，字段如下：\n"
        '{"basis":"一句话：对方这次具体说了什么/发了什么（客观事实，别评价）",'
        '"judge":"一句话：我据此推断对方现在是什么状态、想要什么",'
        '"alt":"一句话：我考虑过但没采用的另一种回法，以及为什么不用（真没有就留空）",'
        '"source":"kb 或 persona 或 context 或 none，这次主要靠什么"}'
    )
    user_p = "\n".join(filter(None, [
        "对方发来：" + str(question or "")[:800],
        ("之前的对话：\n" + "\n".join(hist_lines)) if hist_lines else "",
        "资料情况：" + kb_desc,
        ("我的人设设定：" + persona[:400]) if persona else "",
        ("我的回复要求：" + rules[:400]) if rules else "",
        "我最终回复的是：" + str(reply or "")[:600],
        "",
        "请用中文写。参考这个语气：「对方只回了句好的，我判断他这边事已经办完、"
        "不想再多聊，所以我就回个嗯嗯收尾，不再追问」。",
    ]))

    # 解释允许单独指定模型：填了就 copy 一份 cfg 换模型，不影响主回复。
    # 这是最省额度的一档——用 glm-4-flash 这类小模型写解释，成本能降 80% 以上。
    call_cfg = cfg
    ex_model = str(cfg.get("explain_model") or "").strip()
    if ex_model and ex_model != str(cfg.get("model") or "").strip():
        call_cfg = dict(cfg)
        call_cfg["model"] = ex_model
        # 小模型不需要那么长的输出，砍一半上限
        try:
            call_cfg["max_tokens"] = min(int(cfg.get("max_tokens") or 800), 400)
        except (TypeError, ValueError):
            call_cfg["max_tokens"] = 400

    raw = call_llm([
        {"role": "system", "content": sys_p},
        {"role": "user", "content": user_p},
    ], call_cfg, timeout=timeout, retries=1)

    out = _parse_explain(raw)
    out["kb_desc"] = kb_desc
    return out


def _parse_explain(raw):
    """从模型输出里抠出 JSON，容错处理各种脏格式。"""
    empty = {"basis": "", "judge": "", "full": "", "alt": "", "source": "none"}
    s = str(raw or "").strip()
    if not s:
        return empty
    # 去掉 ```json ``` 包裹
    s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
    s = re.sub(r"\s*```$", "", s).strip()
    # 抠第一个 { 到最后一个 }
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        s = s[i:j + 1]
    try:
        d = json.loads(s)
    except Exception:
        # 解析不出来就把原文塞进 full，至少不丢信息
        return {"basis": "", "judge": "", "full": str(raw)[:800], "alt": "", "source": "none"}
    if not isinstance(d, dict):
        return empty

    def pick(*keys):
        for k in keys:
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    src = pick("source").lower()
    if src not in ("kb", "persona", "context", "none"):
        src = "none"
    return {
        "basis": pick("basis", "依据")[:300],
        "judge": pick("judge", "判断")[:300],
        "full": pick("full", "detail", "说明")[:1500],
        "alt": pick("alt", "alternative", "备选")[:300],
        "source": src,
    }


def test_connection():
    cfg = load_config()
    t0 = time.time()
    text = call_llm([
        {"role": "system", "content": "只回复两个字：正常"},
        {"role": "user", "content": "测试连通"},
    ], cfg, timeout=40)
    return {"ok": True, "reply": text[:100], "ms": int((time.time() - t0) * 1000)}
