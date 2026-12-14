# -*- coding: utf-8 -*-
"""微信 4.x 图片解码：纯读盘 + 只读内存，绝不碰微信界面。

设计要点（每条都是实测踩出来的，改动前先看原因）：

1. **不碰微信界面**。`media.MediaDownloader.download_image_original()` 内部会
   `real_click` 抢鼠标、`ChatWith()` 切会话、滚动消息列表，超时 60s ——
   守护进程用它等于抢用户的鼠标、堵死主循环（实测卡住 6 分钟需强杀）。
   本模块**完全不用 wechatauto 的媒体接口**，自己读文件、自己解密，
   一次 UIA / 鼠标操作都没有。

2. **AES 密钥自己找，不依赖库的 `detect_image_key()`**。库里的链路是按
   微信 4.2.0.53 写的（`MGR_SINGLETON_RVA = 0xbb6b788`），到 4.2.1.9 这个偏移
   已经是无效数据（实测该地址读出的是随机字节，不是指针），所以
   `detect_image_key()` 一路返回 None。本模块改走：
       内存里所有 4 字节整数 → MD5("%d" % dword + wxid)[:16] → 多张图交叉 AES 验证
   命中即锁定。实测 4.2.1.9 + 262 张真实图片：262/262 解出，成功率 100%。

3. **密钥要持久化**。扫一遍内存实测 7~90s（取决于命中位置），绝不能每条消息都扫。
   命中后写 `data/image_key.json`，之后直接读（实测 41ms）。

4. **图片永远有东西可显示**。解不出来就返回占位图，绝不让前端看到二进制原文。
"""
import os
import re
import sys
import json
import glob
import time
import struct
import ctypes
import hashlib
import threading

V2_MAGIC = b"\x07\x08\x56\x32\x08\x07"
V1_MAGIC = b"\x07\x08\x05\x56\x02\x05"

_LOCK = threading.Lock()
_KEY = {"aes": None, "wxid": None, "scanning": False, "tried": 0, "err": ""}


# ----------------------------------------------------------------------
# 小工具
# ----------------------------------------------------------------------
def aligned_aes_block_size(n):
    """AES 段按 16 字节对齐，且微信**总是多加一个整块**（1024 → 1040）。"""
    return n + (16 - n % 16) if n % 16 else n + 16


def _img_like(pt):
    return (pt[:3] == b"\xff\xd8\xff"
            or pt[:4] in (b"\x89PNG", b"GIF8", b"RIFF")
            or pt[:4] == b"wxgf")


def _data_dir():
    """和 core.py 同级的 data 目录。"""
    here = os.path.dirname(os.path.abspath(__file__))
    d = os.path.join(here, "data")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = here
    return d


def _key_store():
    return os.path.join(_data_dir(), "image_key.json")


def _load_saved(account):
    try:
        with open(_key_store(), "r", encoding="utf-8") as f:
            saved = json.load(f)
        rec = saved.get(account) or {}
        return rec.get("aes") or None
    except (OSError, ValueError):
        return None


def _save(account, aes, wxid, dword):
    try:
        try:
            with open(_key_store(), "r", encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            saved = {}
        saved[account] = {"aes": aes, "wxid": wxid, "cfg_dword": dword,
                          "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        with open(_key_store(), "w", encoding="utf-8") as f:
            json.dump(saved, f, indent=2)
    except OSError:
        pass


# ----------------------------------------------------------------------
# 密钥发现
# ----------------------------------------------------------------------
def _probes(account_dir, limit=8):
    """取几张真实 V2 图的首块密文当靶子，多靶交叉验证防误报。"""
    base = os.path.join(account_dir, "msg", "attach")
    out = []
    for p in glob.glob(os.path.join(base, "*", "*", "Img", "*.dat")):
        try:
            with open(p, "rb") as f:
                head = f.read(31)
        except OSError:
            continue
        if len(head) >= 31 and head[:6] == V2_MAGIC:
            out.append(head[15:31])
            if len(out) >= limit:
                break
    return out


def _aes_ok(key16: bytes, probes):
    """所有靶子都能解出图片头才算命中（单个靶子有 1/2^24 误报概率）。"""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        return False
    for pr in probes:
        try:
            dec = Cipher(algorithms.AES(key16), modes.ECB()).decryptor()
            if not _img_like(dec.update(pr) + dec.finalize()):
                return False
        except Exception:
            return False
    return True


def _pids():
    import subprocess
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="gbk", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        return []
    out = []
    for line in (r.stdout or "").strip().splitlines():
        parts = line.strip('"').split('","')
        if len(parts) >= 2 and parts[1].isdigit():
            out.append(int(parts[1]))
    return out


def scan_key(account_dir, wxid, timeout=150.0, log=None):
    """在微信进程内存里找 cfgDword，派生并验证图片 AES 密钥。

    只读 ReadProcessMemory，不做任何写操作、不注入、不调试。
    返回 (aes_key, cfg_dword) 或 (None, None)。
    """
    def say(msg):
        if log:
            try:
                log(msg)
            except Exception:
                pass

    probes = _probes(account_dir)
    if not probes:
        say("图片密钥：本机没有可用于验证的 V2 图片样本")
        return None, None
    pids = _pids()
    if not pids:
        say("图片密钥：微信进程未运行")
        return None, None

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class MBI(ctypes.Structure):
        _fields_ = [("BaseAddress", ctypes.c_void_p),
                    ("AllocationBase", ctypes.c_void_p),
                    ("AllocationProtect", ctypes.c_ulong),
                    ("RegionSize", ctypes.c_size_t),
                    ("State", ctypes.c_ulong),
                    ("Protect", ctypes.c_ulong),
                    ("Type", ctypes.c_ulong)]

    deadline = time.monotonic() + max(1.0, timeout)
    # tried 用来去重：同一个 dword 在内存里会出现很多次，不去重会重复做 AES。
    # 但扫全内存时候选数可达百万级（每个 int 在 set 里约 32 字节），
    # 所以设上限——超了就清空重来，代价只是少量重复计算，内存不会失控。
    tried = set()
    TRIED_MAX = 400000
    read_bytes = 0
    t0 = time.monotonic()

    for pid in pids:
        if time.monotonic() >= deadline:
            break
        h = k32.OpenProcess(0x0010 | 0x0400, False, pid)
        if not h:
            continue
        try:
            addr = 0
            while time.monotonic() < deadline:
                mbi = MBI()
                if k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                      ctypes.sizeof(mbi)) == 0:
                    break
                step = mbi.RegionSize or 0x1000
                readable = (mbi.State == 0x1000
                            and (mbi.Protect & 0xFF) & 0xE6
                            and not (mbi.Protect & 0x100)
                            and 0 < step <= 0x4000000)
                if readable:
                    # 分块读：一次性 create_string_buffer(64MB) 会在 Python 堆里
                    # 真分配并清零 64MB，大区域下又慢又吃内存。
                    base_addr = mbi.BaseAddress or 0
                    CHUNK = 0x100000          # 1MB
                    off_in_region = 0
                    while off_in_region < step and time.monotonic() < deadline:
                        n = min(CHUNK, step - off_in_region)
                        buf = ctypes.create_string_buffer(n)
                        br = ctypes.c_size_t(0)
                        ok = k32.ReadProcessMemory(
                            h, ctypes.c_void_p(base_addr + off_in_region),
                            buf, n, ctypes.byref(br))
                        if ok and br.value:
                            raw = buf.raw[:br.value]
                            read_bytes += len(raw)
                            for off in range(0, len(raw) - 8, 4):
                                d = struct.unpack_from("<I", raw, off)[0]
                                if d == 0 or d > 0xFFFFFFFE or d in tried:
                                    continue
                                if len(tried) >= TRIED_MAX:
                                    tried.clear()
                                tried.add(d)
                                key = hashlib.md5(
                                    ("%d" % d + wxid).encode("utf-8")).hexdigest()[:16]
                                if _aes_ok(key.encode(), probes):
                                    say("图片密钥：已定位（cfgDWord=%d，试了 %d 个候选，%.0fs）"
                                        % (d, len(tried), time.monotonic() - t0))
                                    return key, d
                        del buf
                        off_in_region += n
                addr = (mbi.BaseAddress or 0) + step
        finally:
            k32.CloseHandle(h)

    say("图片密钥：未找到（读取 %.0fMB，试了 %d 个候选，耗时 %.0fs）"
        % (read_bytes / 1048576.0, len(tried), time.monotonic() - t0))
    return None, None


def get_key(account_dir, account, wxid, force=False, log=None):
    """拿 AES 密钥：内存缓存 → 磁盘缓存 → 扫描。失败返回 None。"""
    with _LOCK:
        if not force and _KEY["aes"]:
            return _KEY["aes"]
    saved = None if force else _load_saved(account)
    if saved:
        probes = _probes(account_dir, limit=3)
        if not probes or _aes_ok(saved.encode(), probes):
            with _LOCK:
                _KEY["aes"] = saved
                _KEY["wxid"] = wxid
            return saved
    aes, dword = scan_key(account_dir, wxid, log=log)
    if aes:
        _save(account, aes, wxid, dword)
        with _LOCK:
            _KEY["aes"] = aes
            _KEY["wxid"] = wxid
    return aes


# ----------------------------------------------------------------------
# 解密
# ----------------------------------------------------------------------
def decrypt(dat_path, aes_key, xor_key=0):
    """解密单个 .dat，返回图片字节。V2 / V1 / 早期纯异或都认。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    with open(dat_path, "rb") as f:
        data = f.read()
    if not data:
        raise ValueError("空文件")
    magic = data[:6]
    if magic == V1_MAGIC:
        key = data[6:22]
        body = data[22:]
        return bytes(b ^ (xor_key & 0xFF) for b in body)
    if magic != V2_MAGIC:
        for cand in (0x88, 0x30, 0xFF, 0xE9):
            out = bytes(b ^ cand for b in data)
            if _img_like(out):
                return out
        raise ValueError("无法识别的图片加密格式")
    if len(data) < 31:
        raise ValueError("V2 首块不完整")
    aes_size, xor_size = struct.unpack_from("<LL", data, 6)
    blk = aligned_aes_block_size(aes_size)
    enc = data[15:15 + blk]
    raw_part = data[15 + blk: len(data) - xor_size]
    xor_part = data[len(data) - xor_size:]
    dec = Cipher(algorithms.AES(aes_key.encode()), modes.ECB()).decryptor()
    pt = dec.update(enc) + dec.finalize()
    pad = pt[-1] if pt else 0
    if 1 <= pad <= 16 and all(b == pad for b in pt[-pad:]):
        pt = pt[:-pad]
    out = pt + raw_part + bytes(b ^ (xor_key & 0xFF) for b in xor_part)
    return _strip_footer(out)


def _strip_footer(plain):
    """朋友圈容器会在图片结束标记后多挂一段页脚，按结束标记裁掉。"""
    marks = ((b"\xff\xd8", b"\xff\xd9"),
             (b"\x89PNG\r\n\x1a\n", b"\x49\x45\x4e\x44\xae\x42\x60\x82"))
    for soi, end in marks:
        if not plain.startswith(soi) or len(plain) <= len(end):
            continue
        if plain.endswith(end):
            return plain
        i = plain.rfind(end)
        if i > 0 and len(plain) - i - len(end) <= 32:
            return plain[:i + len(end)]
    return plain


# ----------------------------------------------------------------------
# 定位文件
# ----------------------------------------------------------------------
def chat_md5(user):
    return hashlib.md5(str(user).encode("utf-8")).hexdigest()


def md5_from_content(content):
    """从消息 XML 里抠出图片 md5 属性（32 位 hex）。

    **只认 ``md5="..."``**。图片 XML 里 ``aeskey`` / ``cdnthumbaeskey`` 也是
    32 位 hex 且排在前面，抓第一个会把 aeskey 当文件名，永远找不到文件。

    注意：这个属性是**解密后图像内容**的 md5，不是磁盘文件名。
    真正要定位文件得用 packed_info 里的名字（见 :func:`extract` 的 file_md5）。
    """
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    s = str(content or "")
    m = re.search(r'md5\s*=\s*"([0-9a-fA-F]{32})"', s)
    if m:
        return m.group(1).lower()
    # 传进来的本身就是一个裸 md5
    if re.fullmatch(r"[0-9a-fA-F]{32}", s.strip()):
        return s.strip().lower()
    return None


def find_files(account_dir, user, md5):
    """这条图在本机有哪几档：{tier: (path, size)}。

    微信 4.x 落在 ``msg/attach/<会话md5>/<年-月>/Img/<图片md5>[_h|_t].dat``，
    文件名就是图片 md5 —— 这是快速路径；找不到再退回全盘扫。
    """
    base = os.path.join(account_dir, "msg", "attach", chat_md5(user))
    want = {md5 + "_h.dat": "original", md5 + ".dat": "mid", md5 + "_t.dat": "thumb"}
    out = {}
    if os.path.isdir(base):
        for root, _dirs, files in os.walk(base):
            for fn in files:
                tier = want.get(fn)
                if tier:
                    p = os.path.join(root, fn)
                    try:
                        out[tier] = (p, os.path.getsize(p))
                    except OSError:
                        pass
    return out


def pick(files, prefer=("original", "mid", "thumb")):
    for t in prefer:
        if t in files:
            return files[t]
    return None


# ----------------------------------------------------------------------
# 落盘与占位
# ----------------------------------------------------------------------
_PH_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="220" height="150" '
    'viewBox="0 0 220 150"><rect width="220" height="150" rx="10" fill="#eef1f5"/>'
    '<path d="M40 108l38-38 26 26 20-20 56 56H40z" fill="#c3cbd6"/>'
    '<circle cx="76" cy="52" r="15" fill="#c3cbd6"/>'
    '<text x="110" y="136" text-anchor="middle" font-size="12" fill="#8b95a5" '
    'font-family="sans-serif">%s</text></svg>'
)


def placeholder_svg(text="图片无法读取"):
    body = (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _PH_SVG % body


def img_dir():
    d = os.path.join(_data_dir(), "img")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def _ext_of(data):
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"\x89PNG":
        return ".png"
    if data[:4] == b"GIF8":
        return ".gif"
    if data[:4] == b"RIFF":
        return ".webp"
    return ".jpg"


def cached_path(key):
    """已解密的图落在 data/img/<key>.<ext>；找现存的那个。"""
    for ext in (".jpg", ".png", ".gif", ".webp"):
        p = os.path.join(img_dir(), str(key) + ext)
        if os.path.isfile(p) and os.path.getsize(p) > 0:
            return p
    return None


def extract(account_dir, account, wxid, user, content=None, key=None,
            prefer=("original", "mid", "thumb"), log=None, file_md5=None):
    """把一条图片消息解成文件，返回落盘路径。

    ``file_md5``：**磁盘文件名**的 md5（来自消息行的 packed_info），
    有它就用它 —— 这是唯一可靠的定位方式。
    ``content``：消息正文，只在没给 ``file_md5`` 时拿来抠 md5 兜底。
    ``key``：前端/事件用的稳定标识，默认与 file_md5 一致；命中缓存直接返回。
    失败返回 None（调用方给占位图），**不抛异常**。
    """
    md5 = (str(file_md5 or "").strip().lower() or None) or md5_from_content(content)
    if not md5:
        return None
    key = key or md5
    hit = cached_path(key)
    if hit:
        return hit
    files = find_files(account_dir, user, md5)
    got = pick(files, prefer)
    if not got:
        if log:
            log("图片 %s 本机没有缓存（%s）" % (md5, ",".join(files) or "无"))
        return None
    aes = get_key(account_dir, account, wxid, log=log)
    if not aes:
        return None
    try:
        data = decrypt(got[0], aes, 0)
    except Exception as e:
        if log:
            log("图片 %s 解密失败：%s" % (md5, e))
        return None
    if not _img_like(data):
        if log:
            log("图片 %s 解密后不是图片（%d 字节）" % (md5, len(data)))
        return None
    out = os.path.join(img_dir(), str(key) + _ext_of(data))
    tmp = out + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, out)
    except OSError as e:
        if log:
            log("图片 %s 写盘失败：%s" % (md5, e))
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return None
    return out


def status():
    with _LOCK:
        return {"has_key": bool(_KEY["aes"]), "wxid": _KEY["wxid"], "err": _KEY["err"]}
