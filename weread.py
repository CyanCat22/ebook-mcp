"""WeRead (微信读书) web reader integration for ebook-reader MCP.

Uses the user's own logged-in cookie (stored in
~/.config/ebook-mcp/weread-cookie.txt) to read their shelf, chapter list and
chapter text through the web reader endpoints. It never modifies the shelf and
only reads content the account can already open. Reading progress is kept
locally and, when sync is enabled, pushed to WeRead through the normal web
reader progress endpoint.
"""
import base64
import hashlib
import json
import math
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

import library
import weread_auth
import weread_cache
from library import ToolError
from plain_parsers import html_to_blocks_ex
from book_model import Section, clamp_size, DEFAULT_PAGE_CHARS, paginate_sections
from render_style import (
    STYLE_IMMERSIVE, STYLE_MARKDOWN, STYLE_PLAIN,
    current_style as current_render_style,
    resolve_style as resolve_render_style,
    strip_title_prefix,
)

BASE = "https://weread.qq.com"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
COOKIE_FILE = os.path.expanduser("~/.config/ebook-mcp/weread-cookie.txt")

_SHELF_TTL = 300
_READER_TTL = 600
_SHELF_CACHE = {"ts": 0.0, "books": [], "progress": {}, "groups": [], "book_groups": {}}
_SHELF_HEALTH = {"stale": False, "error": ""}
_READER_CACHE = {}
_CHAPTER_CACHE = OrderedDict()
_CHAPTER_CACHE_MAX = 40
_CHAPTER_CACHE_LOCK = threading.Lock()
_CHAPTER_ORIGIN = {}
_HTTP_LOCK = threading.Lock()
_HTTP_LAST = 0.0
_HTTP_MIN_INTERVAL = float(os.environ.get("EBOOK_MCP_WEREAD_MIN_INTERVAL", "0.12") or 0.12)
_REFRESH_LOCK = threading.Lock()
_LAST_REFRESH_ATTEMPT = {"ts": 0.0}
_COOKIE_LOCK = threading.Lock()
_SYNC_STATUS = {}
_PUSH_LOCK = threading.Lock()
_PUSH_PENDING = {}
_PUSH_EVENT = threading.Event()
_PUSH_THREAD = None
_NOTES_CACHE = {}
_NOTES_TTL = 300
_PREFETCH_QUEUE_LOCK = threading.Lock()
_PREFETCH_PENDING = []
_PREFETCH_EVENT = threading.Event()
_PREFETCH_THREAD = None
_PREFETCH_MAX_PENDING = 16


class WeReadSessionError(ToolError):
    """Cookie expired / WeRead session timeout."""


def _cookie():
    path = os.path.expanduser(COOKIE_FILE)
    if not os.path.isfile(path):
        raise ToolError(
            "未找到微信读书 Cookie 文件 %s。请先在浏览器登录 https://weread.qq.com/ 后运行 "
            "weread_refresh_cookie，或手动保存 Cookie 到该文件（权限 600）。" % path
        )
    try:
        mode = os.stat(path).st_mode & 0o777
        if mode & 0o077:
            os.chmod(path, 0o600)
    except OSError:
        pass
    value = ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = f.read().strip()
    except OSError as exc:
        raise ToolError("读取微信读书 Cookie 文件失败：%s" % exc)
    if not value:
        raise ToolError("微信读书 Cookie 文件为空，请重新登录后写入 Cookie。")
    return value


def _pace():
    global _HTTP_LAST
    with _HTTP_LOCK:
        now = time.time()
        wait = _HTTP_MIN_INTERVAL - (now - _HTTP_LAST)
        if wait > 0:
            time.sleep(wait)
        _HTTP_LAST = time.time()


def _merge_set_cookies(set_cookies):
    if not set_cookies:
        return False
    path = os.path.expanduser(COOKIE_FILE)
    with _COOKIE_LOCK:
        current = {}
        try:
            for part in _cookie().split(";"):
                key, sep, value = part.strip().partition("=")
                if sep and key:
                    current[key] = value
        except Exception:
            pass
        changed = False
        for raw in set_cookies:
            first = raw.split(";", 1)[0].strip()
            key, sep, value = first.partition("=")
            if not sep or not key or not value:
                if key and not value and key in current:
                    current.pop(key, None)
                    changed = True
                continue
            if current.get(key) != value:
                current[key] = value
                changed = True
        if not changed:
            return False
        order = ["wr_vid", "wr_skey", "wr_rt", "wr_ql", "wr_gid", "wr_fp", "wr_pf"]
        keys = [k for k in order if k in current] + [k for k in current if k not in order]
        text = "; ".join("%s=%s" % (k, current[k]) for k in keys)
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception:
            return False
        return True


def _renew_cookie_from_site():
    try:
        before = _cookie()
    except Exception:
        return False
    try:
        _http("GET", "/web/shelf", referer=BASE + "/web/shelf")
    except Exception:
        return False
    try:
        return _cookie() != before
    except Exception:
        return False


def _http(method, path, payload=None, referer=None, timeout=25, attempts=3):
    url = path if path.startswith("http") else BASE + path
    cookie = _cookie()
    headers = {
        "User-Agent": UA,
        "Cookie": cookie,
        "Referer": referer or (BASE + "/web/shelf"),
        "Origin": BASE,
        "Accept": "application/json, text/plain, */*",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json;charset=UTF-8"
    last_error = None
    for attempt in range(max(1, int(attempts))):
        _pace()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
                try:
                    _merge_set_cookies(resp.headers.get_all("Set-Cookie") or [])
                except Exception:
                    pass
                return body
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")[:160]
            except Exception:
                body = ""
            if exc.code == 429 or 500 <= exc.code < 600:
                last_error = ToolError(
                    "微信读书请求失败（HTTP %s）%s" % (exc.code, ("：" + body) if body else "")
                )
                if attempt + 1 < attempts:
                    time.sleep(0.8 * (2 ** attempt))
                    continue
                raise last_error
            raise ToolError("微信读书请求失败（HTTP %s）%s" % (exc.code, ("：" + body) if body else ""))
        except Exception as exc:
            last_error = ToolError("无法连接微信读书：%s" % exc)
            if attempt + 1 < attempts:
                time.sleep(0.8 * (2 ** attempt))
                continue
            raise last_error
    raise last_error or ToolError("微信读书请求失败")


def _maybe_session_error(data):
    if isinstance(data, str):
        text = data.strip()
        if not text.startswith("{"):
            return None
        try:
            data = json.loads(text)
        except Exception:
            return None
    if not isinstance(data, dict):
        return None
    code = data.get("errCode")
    try:
        code_int = int(code) if code is not None else 0
    except (TypeError, ValueError):
        code_int = 0
    if code_int in (-2010, -2012, -2013):
        raise WeReadSessionError(
            "微信读书登录已失效（%s，errCode %s）。请运行 weread_refresh_cookie 从本机 Edge/Chrome "
            "重新提取 Cookie，或重新在浏览器登录后更新 %s。"
            % (data.get("errMsg") or "会话过期", code, COOKIE_FILE)
        )
    return data


def refresh_cookie(auto=False, timeout=None):
    """Re-extract cookie from local Edge/Chrome; returns info dict or False."""
    with _REFRESH_LOCK:
        now = time.time()
        if auto and now - _LAST_REFRESH_ATTEMPT["ts"] < 300:
            return False
        _LAST_REFRESH_ATTEMPT["ts"] = now
        if timeout is None:
            if auto:
                try:
                    timeout = float(os.environ.get("EBOOK_MCP_KEYCHAIN_AUTO_TIMEOUT", "3"))
                except ValueError:
                    timeout = 3.0
            else:
                try:
                    timeout = float(os.environ.get("EBOOK_MCP_KEYCHAIN_TIMEOUT", "20"))
                except ValueError:
                    timeout = 20.0
        try:
            info = weread_auth.refresh_cookie_from_browser(timeout=timeout, allow_prompt=True)
        except Exception as exc:
            if auto:
                return False
            raise ToolError("刷新微信读书 Cookie 失败：%s" % exc)
        return info


def _with_session_retry(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except WeReadSessionError:
        if _renew_cookie_from_site():
            try:
                return fn(*args, **kwargs)
            except WeReadSessionError:
                pass
        if refresh_cookie(auto=True):
            return fn(*args, **kwargs)
        raise


def _parse_state(html, what="页面"):
    marker = "window.__INITIAL_STATE__="
    idx = html.find(marker)
    if idx < 0:
        raise ToolError(
            "微信读书%s结构异常（可能未登录或页面接口已更新），请重新登录后重试。" % what
        )
    try:
        state, _end = json.JSONDecoder().raw_decode(html[idx + len(marker):])
    except Exception as exc:
        raise ToolError("解析微信读书%s失败：%s" % (what, exc))
    return state


def _check_login(state, what="页面"):
    user = state.get("user") or {}
    vid = user.get("vid")
    if not vid:
        raise ToolError(
            "微信读书登录已失效（%s未识别到登录账号）。请重新在浏览器登录 weread.qq.com，"
            "并更新 %s。" % (what, COOKIE_FILE)
        )
    return vid


# ---------------------------------------------------------------------------
# Request signing / content decoding (mirrors the web reader client)
# ---------------------------------------------------------------------------

def _md5hex(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def encode_id(value):
    """Encode a numeric book/chapter id the same way WeRead web URLs do."""
    if isinstance(value, bool):
        value = str(value).lower()
    if isinstance(value, (int, float)):
        value = str(int(value))
    if not isinstance(value, str):
        return value
    h = _md5hex(value)
    if re.match(r"^\d*$", value):
        parts = [format(int(value[i:i + 9]), "x") for i in range(0, len(value), 9)]
        kind = "3"
    else:
        parts = ["".join(format(ord(ch), "x") for ch in value)]
        kind = "4"
    out = h[:3] + kind + "2" + h[-2:]
    for idx, part in enumerate(parts):
        lh = format(len(part), "x")
        if len(lh) == 1:
            lh = "0" + lh
        out += lh + part
        if idx < len(parts) - 1:
            out += "g"
    if len(out) < 20:
        out += h[:20 - len(out)]
    out += _md5hex(out)[:3]
    return out


def _encode_uri_component(value):
    return urllib.parse.quote(str(value), safe="-_.!~*'()")


def _sorted_query(params):
    return "&".join(
        "%s=%s" % (key, _encode_uri_component(params[key]))
        for key in sorted(params.keys())
    )


def _get_hash(text):
    h1 = 0x15051505
    h2 = 0x15051505
    n = len(text)
    i = n - 1
    while i > 0:
        h1 = 0x7FFFFFFF & (h1 ^ (ord(text[i]) << ((n - i) % 0x1E)))
        h2 = 0x7FFFFFFF & (h2 ^ (ord(text[i - 1]) << (i % 0x1E)))
        i -= 2
    return format(h1 + h2, "x").lower()


def _chk(resp):
    """Verify 32-char md5 prefix and return payload without it."""
    if not resp or len(resp) <= 32:
        return ""
    head = resp[:32]
    data = resp[32:]
    if head.upper() == _md5hex(data).upper():
        return data
    return ""


def _decode_content(data):
    """Decode the obfuscated base64 payload returned by chapter endpoints."""
    if not data or len(data) <= 1:
        return ""
    s = data[1:]
    n = len(s)
    if n < 4:
        positions = []
    elif n < 11:
        positions = [0, 2]
    else:
        key_len = min(4, int(math.ceil(n / 10.0)))
        bits = ""
        for i in range(n - 1, n - 1 - key_len, -1):
            code = ord(s[i])
            bits += str(int(bin(code)[2:], 4))
        base = n - key_len - 2
        base_len = len(str(base))
        positions = []
        off = 0
        while len(positions) < 10 and off + base_len < len(bits):
            positions.append(int(bits[off:off + base_len]) % base)
            positions.append(int(bits[off + 1:off + 1 + base_len]) % base)
            off += base_len
    chars = list(s)
    for i in range(len(positions) - 1, 0, -2):
        p1 = positions[i]
        p0 = positions[i - 1]
        for j in (1, 0):
            a = p1 + j
            b = p0 + j
            if 0 <= a < len(chars) and 0 <= b < len(chars):
                chars[a], chars[b] = chars[b], chars[a]
    s = "".join(chars)
    try:
        raw = base64.b64decode(s + "=" * (-len(s) % 4))
    except Exception:
        return ""
    return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Shelf
# ---------------------------------------------------------------------------

def _fetch_shelf_network():
    html = _http("GET", "/web/shelf", referer=BASE + "/web/shelf")
    state = _parse_state(html, "书架页")
    _check_login(state, "书架页")
    sh = state.get("shelf") or {}
    ids = []
    seen = set()

    def add(bid):
        if isinstance(bid, str) and bid and bid not in seen:
            seen.add(bid)
            ids.append(bid)

    for item in sh.get("rawIndexes") or []:
        if isinstance(item, dict) and item.get("role") == "book":
            add(item.get("bookId"))
    for item in sh.get("rawBooks") or []:
        if isinstance(item, dict):
            add(item.get("bookId"))
    for item in sh.get("booksAndArchives") or []:
        if isinstance(item, dict) and item.get("role") == "archive":
            for bid in item.get("allBookIds") or []:
                add(bid)

    books_by_id = {}
    for item in sh.get("rawBooks") or []:
        if isinstance(item, dict) and item.get("bookId"):
            books_by_id[item["bookId"]] = item
    progress = {}
    for k in range(0, len(ids), 100):
        batch = ids[k:k + 100]
        resp = _http(
            "POST", "/web/shelf/syncBook", {"bookIds": batch},
            referer=BASE + "/web/shelf",
        )
        data = _maybe_session_error(resp)
        if not isinstance(data, dict):
            raise ToolError("微信读书书架同步失败：返回内容不是 JSON")
        if data.get("errCode") not in (None, 0):
            raise ToolError("微信读书书架同步失败：%s" % (data.get("errMsg") or data.get("errCode")))
        for item in data.get("books") or []:
            if item.get("bookId"):
                books_by_id[item["bookId"]] = item
        for item in data.get("bookProgress") or []:
            if item.get("bookId"):
                progress[item["bookId"]] = item
    groups = []
    book_groups = {}
    for item in sh.get("booksAndArchives") or []:
        if not isinstance(item, dict) or item.get("role") != "archive":
            continue
        name = (item.get("name") or "未命名分组").strip()
        group_ids = []
        for bid in item.get("allBookIds") or item.get("bookIds") or []:
            if isinstance(bid, str) and bid:
                group_ids.append(bid)
                lst = book_groups.setdefault(bid, [])
                if name not in lst:
                    lst.append(name)
        if group_ids:
            groups.append({"name": name, "bookIds": group_ids})
    books = [books_by_id[bid] for bid in ids if bid in books_by_id]
    return books, progress, groups, book_groups


def _shelf_state(force=False):
    now = time.time()
    if not force and _SHELF_CACHE["books"] and now - _SHELF_CACHE["ts"] < _SHELF_TTL:
        return _SHELF_CACHE
    row = weread_cache.get_shelf()
    if not force and row and row["books"] and now - row["ts"] < _SHELF_TTL:
        _SHELF_CACHE.update({
            "ts": row["ts"], "books": row["books"], "progress": row["progress"],
            "groups": row.get("groups") or [], "book_groups": row.get("book_groups") or {},
        })
        return _SHELF_CACHE
    try:
        books, progress, groups, book_groups = _with_session_retry(_fetch_shelf_network)
    except Exception as exc:
        if row and row["books"]:
            _SHELF_HEALTH.update({"stale": True, "error": str(exc)})
            _SHELF_CACHE.update({
                "ts": now - _SHELF_TTL + 30,
                "books": row["books"], "progress": row["progress"],
                "groups": row.get("groups") or [], "book_groups": row.get("book_groups") or {},
            })
            return _SHELF_CACHE
        raise
    _SHELF_HEALTH.update({"stale": False, "error": ""})
    weread_cache.put_shelf(books, progress, now, groups=groups, book_groups=book_groups)
    _SHELF_CACHE.update({
        "ts": now, "books": books, "progress": progress,
        "groups": groups, "book_groups": book_groups,
    })
    return _SHELF_CACHE


def shelf_warning():
    if _SHELF_HEALTH.get("stale"):
        return _SHELF_HEALTH.get("error") or "微信读书书架使用了本地缓存"
    return ""


def get_shelf(force=False):
    data = _shelf_state(force)
    return data["books"], data["progress"]


def get_shelf_groups(force=False):
    data = _shelf_state(force)
    return data["groups"], data["book_groups"]


def _shelf_match(books, param):
    low = param.lower()
    exact = [
        b for b in books
        if str(b.get("bookId", "")).lower() == low
        or (b.get("title") or "").strip().lower() == low
    ]
    if len(exact) == 1:
        return exact[0]
    hits = [
        b for b in books
        if low in (b.get("title") or "").lower()
        or low in (b.get("author") or "").lower()
        or low in str(b.get("bookId", "")).lower()
    ]
    if len(hits) == 1:
        return hits[0]
    return exact, hits


def resolve_book(param):
    param = (param or "").strip().strip('"').strip("'")
    if not param:
        raise ToolError("请提供 book 参数（微信读书书架里的书名关键词或 bookId）")
    books, _progress = get_shelf()
    match = _shelf_match(books, param)
    if isinstance(match, dict):
        return match
    exact, hits = match
    if len(exact) > 1:
        exact = [b for b in exact if (b.get("title") or "").strip().lower() == param.lower()]
        if len(exact) == 1:
            return exact[0]
    if len(hits) > 1:
        cands = "；".join(
            "[%s] 《%s》" % (b.get("bookId"), b.get("title") or "") for b in hits[:8]
        )
        raise ToolError("“%s”匹配到多本书：%s。请写更完整的书名或 bookId。" % (param, cands))
    if not books:
        raise ToolError("微信读书书架为空（或同步失败），请先用 weread_books 查看。")
    sample = "；".join(
        "[%s] 《%s》" % (b.get("bookId"), b.get("title") or "") for b in books[:8]
    )
    raise ToolError("微信读书书架里没找到《%s》。示例：%s……可用 weread_books 查看书架。" % (param, sample))


def _reader_path(book):
    link = book.get("readerLink") or ""
    if "/web/reader/" in link:
        path = link.rstrip("/").split("/web/reader/")[-1]
        return path.split("?")[0]
    bid = str(book.get("bookId") or "")
    return encode_id(bid)


def _fetch_reader_network(book, path, now):
    html = _http("GET", "/web/reader/" + path, referer=BASE + "/web/reader/" + path)
    state = _parse_state(html, "阅读页")
    _check_login(state, "阅读页")
    r = state.get("reader") or {}
    chapters = r.get("chapterInfos") or []
    if not chapters:
        raise ToolError("没有拿到《%s》的章节目录，可能该书不支持网页阅读或接口已变化。" % (book.get("title") or path))
    info = r.get("bookInfo") or {}
    fmt = (info.get("format") or book.get("format") or "").lower()
    return {
        "ts": now,
        "book": book,
        "bookInfo": info,
        "chapters": chapters,
        "progress": r.get("progress") or {},
        "currentChapter": r.get("currentChapter") or {},
        "token": r.get("token") or "",
        "path": path,
        "format": fmt,
    }


def get_reader(book, force=False):
    bid = str(book.get("bookId") or "")
    cached = _READER_CACHE.get(bid)
    now = time.time()
    if not force and cached and now - cached["ts"] < _READER_TTL:
        cached["book"] = book
        return cached
    row = weread_cache.get_reader(bid)
    if not force and row and row.get("data") and row["data"].get("chapters") and now - row["ts"] < _READER_TTL:
        data = row["data"]
        data["ts"] = row["ts"]
        data["book"] = book
        _READER_CACHE[bid] = data
        return data
    path = _reader_path(book)
    try:
        data = _with_session_retry(lambda: _fetch_reader_network(book, path, now))
    except Exception:
        if row and row.get("data") and row["data"].get("chapters"):
            data = row["data"]
            data["ts"] = row["ts"]
            data["book"] = book
            _READER_CACHE[bid] = data
            return data
        raise
    payload = {k: v for k, v in data.items() if k != "ts"}
    weread_cache.put_reader(bid, payload, now)
    _READER_CACHE[bid] = data
    return data


# ---------------------------------------------------------------------------
# Chapter content
# ---------------------------------------------------------------------------

def _chapter_cache_key(book_id, chapter_uid):
    return "%s:%s" % (book_id, chapter_uid)


def _cache_put(key, blocks):
    with _CHAPTER_CACHE_LOCK:
        _CHAPTER_CACHE[key] = blocks
        _CHAPTER_CACHE.move_to_end(key)
        while len(_CHAPTER_CACHE) > _CHAPTER_CACHE_MAX:
            _CHAPTER_CACHE.popitem(last=False)


def _chapter_error_text(text):
    text = (text or "").strip()
    if not text:
        return "返回内容为空"
    if text.startswith("{"):
        try:
            data = json.loads(text)
            msg = data.get("errMsg") or data.get("message") or ""
            code = data.get("errCode")
            if msg or code is not None:
                return "%s%s" % (msg, ("（errCode %s）" % code) if code is not None else "")
        except Exception:
            pass
    return "返回内容无法通过校验"


def _fetch_chapter_blocks_network(book, reader, chapter):
    uid = chapter.get("chapterUid")
    fmt = reader.get("format") or ""
    if fmt in ("pdf",):
        raise ToolError("微信读书的 PDF 书籍暂不支持提取文字（当前只支持 EPUB/TXT 书）。")
    ref = BASE + "/web/reader/" + reader["path"]
    ct = int(time.time())
    base = {
        "b": reader["path"],
        "c": encode_id(str(uid)),
        "st": 0,
        "ct": ct,
        "ps": encode_id(str(ct - 1)),
        "pc": encode_id(str(ct)),
        "sc": 0,
    }

    def post_part(suffix):
        payload = dict(base)
        payload["r"] = int(10000 * random.random()) ** 2
        payload["s"] = _get_hash(_sorted_query(payload))
        text = _http("POST", "/web/book/chapter/" + suffix, payload, referer=ref)
        try:
            _maybe_session_error(text)
        except WeReadSessionError:
            raise
        data = _chk(text)
        if not data:
            raise ToolError(
                "微信读书章节内容读取失败：%s（可能是需要付费/会员的章节、书籍类型不支持，或 Cookie 已失效）"
                % _chapter_error_text(text)
            )
        return data

    if fmt == "txt":
        combined = post_part("t_0") + post_part("t_1")
        decoded = _decode_content(combined)
        if not decoded:
            raise ToolError("章节内容解码失败")
        decoded = decoded.replace("\r\n", "\n").replace("\r", "\n")
        blocks = [line.strip() for line in decoded.split("\n") if line.strip()]
        title = (chapter.get("title") or "").strip()
        if blocks and title and blocks[0].strip() == title:
            blocks = blocks[1:]
    elif fmt in ("epub", "epub3", "epub2"):
        combined = post_part("e_0") + post_part("e_1") + post_part("e_3")
        decoded = _decode_content(combined)
        if not decoded:
            raise ToolError("章节内容解码失败")
        res = html_to_blocks_ex(decoded)
        blocks = res["blocks"]
        title = (chapter.get("title") or "").strip()
        if blocks and title and blocks[0].strip() == title:
            blocks = blocks[1:]
    else:
        raise ToolError("暂不支持这种微信读书书籍格式：%s" % (fmt or "未知"))
    if not blocks:
        blocks = ["（本章没有可显示的文本内容）"]
    return blocks


def fetch_chapter_blocks(book, reader, chapter):
    bid = str(book.get("bookId") or "")
    uid = chapter.get("chapterUid")
    key = _chapter_cache_key(bid, uid)
    with _CHAPTER_CACHE_LOCK:
        if key in _CHAPTER_CACHE:
            _CHAPTER_CACHE.move_to_end(key)
            _CHAPTER_ORIGIN[key] = "cache"
            return _CHAPTER_CACHE[key]
    cached = weread_cache.get_chapter(bid, uid)
    if cached is not None:
        _cache_put(key, cached)
        _CHAPTER_ORIGIN[key] = "cache"
        return cached
    blocks = _with_session_retry(
        lambda: _fetch_chapter_blocks_network(book, reader, chapter)
    )
    weread_cache.put_chapter(bid, uid, blocks)
    _cache_put(key, blocks)
    _CHAPTER_ORIGIN[key] = "network"
    return blocks


def chapter_is_cached(book_id, chapter_uid):
    key = _chapter_cache_key(book_id, chapter_uid)
    origin = _CHAPTER_ORIGIN.get(key)
    if origin in ("memory", "cache"):
        return True
    if origin == "network":
        return False
    return weread_cache.chapter_exists(book_id, chapter_uid)


def _chapter_is_cached(book_id, chapter_uid):
    key = _chapter_cache_key(book_id, chapter_uid)
    with _CHAPTER_CACHE_LOCK:
        if key in _CHAPTER_CACHE:
            return True
    return weread_cache.chapter_exists(book_id, chapter_uid)


def chapter_pages(book, reader, chapter, page_size):
    pages, _starts = paginate_sections([Section(chapter.get("title") or "", fetch_chapter_blocks(book, reader, chapter))], page_size)
    return pages


def _chapter_index_by_uid(chapters, uid):
    uid_s = str(uid)
    for i, c in enumerate(chapters):
        if str(c.get("chapterUid")) == uid_s:
            return i
    return None


def _first_content_chapter(chapters):
    skip = {"封面", "版权信息", "版权页", "目录"}
    for i, c in enumerate(chapters):
        title = (c.get("title") or "").strip()
        if title in skip:
            continue
        if c.get("wordCount") and int(c.get("wordCount") or 0) > 0:
            return i
    return 0


def _resolve_chapter(chapters, value):
    s = str(value).strip()
    if not s:
        raise ToolError("请提供 chapter（目录序号或章节标题关键词）")
    if s.isdigit():
        n = int(s)
        if 1 <= n <= len(chapters):
            return n - 1
        raise ToolError("目录序号超出范围（1–%d）" % len(chapters))
    low = s.lower()
    exact = [i for i, c in enumerate(chapters) if (c.get("title") or "").strip().lower() == low]
    if len(exact) == 1:
        return exact[0]
    hits = [i for i, c in enumerate(chapters) if low in (c.get("title") or "").lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        sample = "；".join("%d. %s" % (i + 1, (chapters[i].get("title") or "")) for i in range(min(8, len(chapters))))
        raise ToolError("没找到章“%s”。可用目录示例：%s……完整目录用 weread_toc。" % (value, sample))
    cands = "；".join("%d. %s" % (i + 1, chapters[i].get("title") or "") for i in hits[:8])
    raise ToolError("“%s”匹配到多章：%s。请用目录序号或更完整的标题。" % (value, cands))


def _default_chapter_index(reader):
    chapters = reader["chapters"]
    prog = reader.get("progress") or {}
    bookp = prog.get("book") if isinstance(prog, dict) else {}
    if isinstance(bookp, dict) and bookp.get("chapterUid") is not None:
        pos = _chapter_index_by_uid(chapters, bookp.get("chapterUid"))
        if pos is not None:
            return pos
    return _first_content_chapter(chapters)


def _save_progress(book, reader, idx, page, page_size, updated_at=None, we_updated_at=None):
    chapters = reader["chapters"]
    chapter = chapters[idx]
    prog = library.STORE.data.setdefault("weread_progress", {})
    existing = prog.get(str(book.get("bookId"))) or {}
    prog[str(book.get("bookId"))] = {
        "chapterUid": chapter.get("chapterUid"),
        "chapterIdx": idx,
        "page": int(page),
        "page_size": int(page_size),
        "title": chapter.get("title") or "",
        "bookTitle": reader["bookInfo"].get("title") or book.get("title") or "",
        "updated_at": int(updated_at if updated_at is not None else time.time()),
        "we_updated_at": int(
            we_updated_at if we_updated_at is not None else (existing.get("we_updated_at") or 0)
        ),
    }
    library.STORE.save()


def _load_progress(book):
    prog = library.STORE.data.setdefault("weread_progress", {})
    item = prog.get(str(book.get("bookId")))
    return item if isinstance(item, dict) else None


# ---------------------------------------------------------------------------
# Prefetch worker
# ---------------------------------------------------------------------------

def _prefetch_loop():
    while True:
        _PREFETCH_EVENT.wait()
        with _PREFETCH_QUEUE_LOCK:
            items = list(_PREFETCH_PENDING)
            _PREFETCH_PENDING.clear()
            _PREFETCH_EVENT.clear()
        for book, reader, idx in items:
            try:
                chapters = reader.get("chapters") or []
                if 0 <= idx < len(chapters):
                    ch = chapters[idx]
                    if not _chapter_is_cached(book.get("bookId"), ch.get("chapterUid")):
                        fetch_chapter_blocks(book, reader, ch)
            except Exception:
                pass


def _ensure_prefetch_worker():
    global _PREFETCH_THREAD
    with _PREFETCH_QUEUE_LOCK:
        if _PREFETCH_THREAD is None or not _PREFETCH_THREAD.is_alive():
            _PREFETCH_THREAD = threading.Thread(
                target=_prefetch_loop, daemon=True, name="weread-prefetch"
            )
            _PREFETCH_THREAD.start()


def schedule_prefetch(book, reader, idx):
    chapters = reader.get("chapters") or []
    if not (0 <= idx < len(chapters)):
        return
    uid = chapters[idx].get("chapterUid")
    if _chapter_is_cached(book.get("bookId"), uid):
        return
    _ensure_prefetch_worker()
    with _PREFETCH_QUEUE_LOCK:
        for _b, _r, i in _PREFETCH_PENDING:
            if _b.get("bookId") == book.get("bookId") and i == idx:
                return
        if len(_PREFETCH_PENDING) >= _PREFETCH_MAX_PENDING:
            return
        _PREFETCH_PENDING.append((dict(book), reader, idx))
    _PREFETCH_EVENT.set()


def _prefetch_around(book, reader, idx, page_no):
    try:
        if idx + 1 < len(reader.get("chapters") or []):
            schedule_prefetch(book, reader, idx + 1)
        if page_no <= 1 and idx > 0:
            schedule_prefetch(book, reader, idx - 1)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# WeRead progress sync
# ---------------------------------------------------------------------------

def sync_enabled():
    settings = library.STORE.data.setdefault("settings", {})
    return bool(settings.get("weread_sync", True))


def set_sync_enabled(value):
    settings = library.STORE.data.setdefault("settings", {})
    settings["weread_sync"] = bool(value)
    library.STORE.save()
    return bool(value)


def _app_id(user_agent=None):
    ua = user_agent or UA
    parts = ua.split(" ")[:12]
    digits = "".join(str(len(p) % 10) for p in parts)
    h = 0
    for ch in ua:
        h = (0x83 * h + ord(ch)) & 0x7FFFFFFF
    return "wb" + digits + "h" + str(h)


def _clean_page_text(page_text, chapter_title=""):
    text = page_text or ""
    prefix = "【%s】\n" % (chapter_title or "")
    if chapter_title and text.startswith(prefix):
        text = text[len(prefix):]
    return text


def _summary_text(page_text, chapter_title=""):
    text = _clean_page_text(page_text, chapter_title)
    text = re.sub(r"[\u200b\u3000\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:20]


def _chapter_progress_fraction(pages, page_no, title):
    if not pages:
        return 0.0
    total = sum(len(_clean_page_text(p, title)) for p in pages)
    if total <= 0:
        return 0.0
    before = sum(len(_clean_page_text(p, title)) for p in pages[:page_no - 1])
    return max(0.0, min(1.0, before / float(total)))


def _build_progress_payload(book, reader, idx, page_no, size, pages, duration=None):
    chapters = reader["chapters"]
    chapter = chapters[idx]
    title = chapter.get("title") or ""
    page_text = pages[page_no - 1] if pages else ""
    summary = _summary_text(page_text, title)
    co = 0
    for i in range(max(0, page_no - 1)):
        co += len(_clean_page_text(pages[i], title)) + 2
    total_words = 0
    before_words = 0
    for i, c in enumerate(chapters):
        w = max(1, int(c.get("wordCount") or 0))
        total_words += w
        if i < idx:
            before_words += w
    cw = max(1, int(chapter.get("wordCount") or 0))
    frac = _chapter_progress_fraction(pages, page_no, title)
    pr = int(round((before_words + cw * frac) / float(max(1, total_words)) * 100))
    if idx >= len(chapters) - 1 and page_no >= len(pages):
        pr = 100
    pr = max(0, min(100, pr))
    ct = int(time.time())
    payload = {
        "appId": _app_id(),
        "b": reader["path"],
        "c": encode_id(str(chapter.get("chapterUid"))),
        "ci": int(chapter.get("chapterIdx") or (idx + 1)),
        "co": int(co),
        "sm": summary,
        "pr": pr,
        "ct": ct,
        "ps": encode_id(str(ct - 1)),
        "pc": encode_id(str(ct)),
    }
    if duration is not None:
        try:
            rt = max(0, int(round(float(duration))))
        except (TypeError, ValueError):
            rt = 0
        ts = int(time.time() * 1000)
        rn = random.randint(0, 999)
        token = reader.get("token") or ""
        sg = hashlib.sha256(("%s%s%s" % (ts, rn, token)).encode("utf-8")).hexdigest()
        payload.update({"rt": rt, "ts": ts, "rn": rn, "sg": sg})
    payload["s"] = _get_hash(_sorted_query(payload))
    return payload


def _send_progress_payload(payload, referer):
    text = _http("POST", "/web/book/read", payload, referer=referer, timeout=20)
    data = _maybe_session_error(text)
    if not isinstance(data, dict):
        raise ToolError("微信读书进度同步失败：返回内容不是 JSON")
    if data.get("succ") == 1 or data.get("errCode") in (None, 0):
        return data
    raise ToolError(
        "微信读书进度同步失败：%s" % (data.get("errMsg") or data.get("message") or data.get("errCode"))
    )


def _push_worker_loop():
    while True:
        _PUSH_EVENT.wait()
        with _PUSH_LOCK:
            items = list(_PUSH_PENDING.items())
            _PUSH_PENDING.clear()
            _PUSH_EVENT.clear()
        for bid, (payload, referer) in items:
            try:
                _send_progress_payload(payload, referer)
                _SYNC_STATUS[bid] = {
                    "ok": True,
                    "at": int(time.time()),
                    "chapterUid": payload.get("c"),
                    "pr": payload.get("pr"),
                    "error": "",
                }
            except Exception as exc:
                _SYNC_STATUS[bid] = {
                    "ok": False,
                    "at": int(time.time()),
                    "error": str(exc),
                }


def _ensure_push_worker():
    global _PUSH_THREAD
    with _PUSH_LOCK:
        if _PUSH_THREAD is None or not _PUSH_THREAD.is_alive():
            _PUSH_THREAD = threading.Thread(
                target=_push_worker_loop, daemon=True, name="weread-progress-sync"
            )
            _PUSH_THREAD.start()


def _schedule_progress_push(book, reader, idx, page_no, size, pages):
    if not sync_enabled():
        return
    try:
        payload = _build_progress_payload(book, reader, idx, page_no, size, pages)
    except Exception:
        return
    bid = str(book.get("bookId"))
    referer = BASE + "/web/reader/" + reader["path"]
    _ensure_push_worker()
    with _PUSH_LOCK:
        prev = _PUSH_PENDING.get(bid)
        if prev and prev[0] == payload:
            return
        _PUSH_PENDING[bid] = (payload, referer)
    _PUSH_EVENT.set()


def report_reading_time(book, reader, seconds):
    try:
        secs = int(round(float(seconds)))
    except (TypeError, ValueError):
        secs = 0
    if secs <= 0:
        return {"rt": 0, "skipped": True}
    if secs > 300:
        secs = 300
    chapters = reader.get("chapters") or []
    if not chapters:
        raise ToolError("没有章节目录，无法上报阅读时长。")
    saved = _load_progress(book) or {}
    idx = _chapter_index_by_uid(chapters, saved.get("chapterUid"))
    if idx is None:
        idx = _default_chapter_index(reader)
    size = clamp_size(saved.get("page_size") or DEFAULT_PAGE_CHARS)
    pages = chapter_pages(book, reader, chapters[idx], size)
    page = 1
    if saved and _chapter_index_by_uid(chapters, saved.get("chapterUid")) == idx:
        page = int(saved.get("page") or 1)
    page = max(1, min(len(pages), page))
    payload = _build_progress_payload(book, reader, idx, page, size, pages, duration=secs)
    ref = BASE + "/web/reader/" + reader["path"]
    data = _with_session_retry(lambda: _send_progress_payload(payload, ref))
    bid = str(book.get("bookId"))
    _SYNC_STATUS[bid] = {
        "ok": True,
        "at": int(time.time()),
        "chapterUid": payload.get("c"),
        "pr": payload.get("pr"),
        "error": "",
    }
    return {"rt": secs, "data": data}


def push_progress_now(book, reader, idx, page_no, size, pages):
    payload = _build_progress_payload(book, reader, idx, page_no, size, pages)
    referer = BASE + "/web/reader/" + reader["path"]
    data = _with_session_retry(lambda: _send_progress_payload(payload, referer))
    _SYNC_STATUS[str(book.get("bookId"))] = {
        "ok": True,
        "at": int(time.time()),
        "chapterUid": payload.get("c"),
        "pr": payload.get("pr"),
        "error": "",
    }
    return payload, data


def _extract_remote_book(data):
    if not isinstance(data, dict):
        return {}
    if isinstance(data.get("book"), dict):
        return data["book"]
    if isinstance(data.get("progress"), dict):
        p = data["progress"]
        if isinstance(p.get("book"), dict):
            return p["book"]
        if "chapterUid" in p:
            return p
    if isinstance(data.get("data"), dict):
        return _extract_remote_book(data["data"])
    if "chapterUid" in data:
        return data
    return {}


def fetch_remote_progress(book, reader):
    bid = (reader.get("bookInfo") or {}).get("bookId") or book.get("bookId")
    ref = BASE + "/web/reader/" + reader["path"]
    try:
        text = _http(
            "GET",
            "/web/book/getProgress?bookId=" + urllib.parse.quote(str(bid)),
            referer=ref,
        )
        data = _maybe_session_error(text)
        bookp = _extract_remote_book(data)
        if bookp and bookp.get("chapterUid") is not None:
            return {"book": bookp}
    except WeReadSessionError:
        raise
    except Exception:
        pass
    return reader.get("progress") or {}


def _normalize_for_search(text):
    return re.sub(r"[\s\u200b\u3000]+", "", text or "")


def _map_remote_book_to_page(book, reader, idx, pages, remote_book):
    chapter = reader["chapters"][idx]
    title = chapter.get("title") or ""
    summary = _normalize_for_search(remote_book.get("summary") or "")
    pages_norm = [_normalize_for_search(_clean_page_text(p, title)) for p in pages]
    if summary:
        for n in (20, 12, 8):
            needle = summary[:n]
            if len(needle) < 4:
                continue
            for i, pn in enumerate(pages_norm):
                if needle and needle in pn:
                    return i + 1
    co = int(remote_book.get("chapterOffset") or 0)
    total_chars = sum(len(p) for p in pages_norm)
    if co > 0 and total_chars > 0:
        raw_len = int(chapter.get("wordCount") or 0) or total_chars
        ratio = max(0.0, min(1.0, co / float(max(1, raw_len))))
        target = ratio * total_chars
        acc = 0
        for i, pn in enumerate(pages_norm):
            if acc + len(pn) >= target:
                return i + 1
            acc += len(pn)
    return 1


def _format_page(book_title, reader, idx, page_no, total_pages, pages):
    chapters = reader["chapters"]
    chapter = chapters[idx]
    total_ch = len(chapters)
    title = (chapter.get("title") or "").strip()
    body = pages[page_no - 1]
    style = current_render_style(library.STORE)
    if style in (STYLE_MARKDOWN, STYLE_PLAIN, STYLE_IMMERSIVE):
        body = strip_title_prefix(body, title)
    if style == STYLE_MARKDOWN:
        lines = ["### 《%s》" % book_title, ""]
        meta = "> **第 %d/%d 章** · 第 %d/%d 页" % (idx + 1, total_ch, page_no, total_pages)
        if title:
            meta += " · *%s*" % title
        lines += ["", meta, "", "---", "", body, "", "---", "",
                  "*第 %d/%d 页%s*" % (page_no, total_pages, " · 本章末页" if page_no >= total_pages else "")]
        return "\n".join(lines)
    if style == STYLE_PLAIN:
        head = "《%s》 第 %d/%d 章 · 第 %d/%d 页" % (book_title, idx + 1, total_ch, page_no, total_pages)
        if title:
            head += " · " + title
        return "\n".join([
            head, "", body, "", "（第 %d/%d 页%s）" % (
                page_no, total_pages, " · 本章末页" if page_no >= total_pages else ""
            ),
        ])
    if style == STYLE_IMMERSIVE:
        lines = []
        if title:
            lines += [title, ""]
        lines += [body, ""]
        if page_no >= total_pages:
            lines += ["（本章完）", ""]
        lines.append("%d/%d" % (page_no, total_pages))
        return "\n".join(lines)
    head = "《%s》 第 %d/%d 章 · 第 %d/%d 页" % (book_title, idx + 1, total_ch, page_no, total_pages)
    if title:
        head += " · " + title
    sep = "─" * 24
    footer = "──── 第 %d/%d 页%s ────" % (page_no, total_pages, " · 本章末页" if page_no >= total_pages else "")
    return "\n".join([head, sep, pages[page_no - 1], sep, footer])


def _want_whole_chapter(args):
    for key in ("whole_chapter", "full_chapter"):
        value = args.get(key)
        if isinstance(value, bool):
            if value:
                return True
        elif isinstance(value, str) and value.strip().lower() in ("1", "true", "yes", "on", "是", "整章"):
            return True
    return False


def _resolve_style(args):
    try:
        return resolve_render_style(args, library.STORE)
    except ValueError as exc:
        raise ToolError(str(exc))


def _style_sep(style):
    if style == STYLE_MARKDOWN:
        return "---"
    if style == STYLE_PLAIN:
        return ""
    return "─" * 24


def _format_whole_chapter(book, reader, idx, pages):
    chapters = reader["chapters"]
    chapter = chapters[idx]
    title = (chapter.get("title") or "").strip()
    blocks = fetch_chapter_blocks(book, reader, chapter)
    body = "\n\n".join(blocks)
    words = sum(len(b) for b in blocks)
    style = current_render_style(library.STORE)
    if style == STYLE_MARKDOWN:
        lines = ["## 《%s》" % _book_title(reader, book)]
        meta = "> **第 %d/%d 章 · 整章**" % (idx + 1, len(chapters))
        if title:
            meta += " · *%s*" % title
        lines += ["", meta, "", "---", "", body, "", "---", "",
                  "*整章 · 共 %d 页 · 约 %d 字*" % (len(pages), words)]
        return "\n".join(lines)
    if style == STYLE_IMMERSIVE:
        lines = []
        if title:
            lines += [title, ""]
        lines += [body, "", "（整章 · 约 %d 字）" % words]
        return "\n".join(lines)
    if style == STYLE_PLAIN:
        head = "《%s》 第 %d/%d 章 · 整章" % (_book_title(reader, book), idx + 1, len(chapters))
        if title:
            head += " · " + title
        return "\n".join([head, "", body, "", "（整章 · 约 %d 字）" % words])
    if title and not body.startswith("【"):
        body = "【%s】\n%s" % (title, body)
    head = "《%s》 第 %d/%d 章 · 整章" % (_book_title(reader, book), idx + 1, len(chapters))
    if title:
        head += " · " + title
    sep = "─" * 24
    footer = "──── 整章 · 共 %d 页 · 约 %d 字 ────" % (len(pages), words)
    return "\n".join([head, sep, body, sep, footer])


def _book_title(reader, book):
    info = reader.get("bookInfo") or {}
    return (info.get("title") or book.get("title") or "未知书名").strip()


def _clamp_page_size(value, default=None):
    if value in (None, ""):
        return clamp_size(default or DEFAULT_PAGE_CHARS)
    try:
        return clamp_size(int(value))
    except (TypeError, ValueError):
        raise ToolError("page_size 需要是整数")


def _get_json(path, referer):
    text = _http("GET", path, referer=referer)
    data = _maybe_session_error(text)
    if not isinstance(data, dict):
        raise ToolError("微信读书接口返回内容不是 JSON")
    if data.get("errCode") not in (None, 0):
        raise ToolError("微信读书接口失败：%s" % (data.get("errMsg") or data.get("errCode")))
    return data


def _cookie_vid():
    for part in _cookie().split(";"):
        key, _sep, value = part.strip().partition("=")
        if key == "wr_vid" and value:
            return value
    return ""


def search_book(book, query, limit=10, max_idx=0):
    reader = get_reader(book)
    info = reader.get("bookInfo") or {}
    bid = str(info.get("bookId") or book.get("bookId") or "")
    ref = BASE + "/web/reader/" + reader["path"]
    try:
        limit_n = max(1, min(20, int(limit)))
    except (TypeError, ValueError):
        raise ToolError("limit 需要是整数")
    try:
        max_n = max(0, int(max_idx))
    except (TypeError, ValueError):
        raise ToolError("max_idx 需要是整数")
    qs = urllib.parse.urlencode({
        "bookId": bid,
        "keyword": query,
        "maxIdx": max_n,
        "count": limit_n,
        "fragmentSize": 150,
        "onlyCount": 0,
    })
    data = _with_session_retry(lambda: _get_json("/web/book/search?" + qs, ref))
    result = data.get("result") or []
    has_more = bool(data.get("hasMore"))
    chapters = reader.get("chapters") or []
    uid_to_idx = {str(c.get("chapterUid")): i for i, c in enumerate(chapters)}
    hits = []
    for item in result:
        if not isinstance(item, dict):
            continue
        uid = item.get("chapterUid")
        idx = uid_to_idx.get(str(uid))
        title = (chapters[idx].get("title") or "") if idx is not None else ""
        abstract = re.sub(r"\s+", " ", item.get("abstract") or "").strip()
        hits.append({
            "chapterUid": uid,
            "idx": idx,
            "title": title,
            "abstract": abstract,
            "searchIdx": item.get("searchIdx"),
        })
    return reader, hits, has_more


def tool_weread_search(args):
    book = resolve_book(str(args.get("book") or ""))
    query = str(args.get("query") or args.get("keyword") or "").strip()
    if not query:
        raise ToolError("缺少 query 参数（要搜索的关键词）")
    limit = args.get("limit") if args.get("limit") not in (None, "") else 10
    max_idx = args.get("max_idx") if args.get("max_idx") not in (None, "") else 0
    reader, hits, has_more = search_book(book, query, limit, max_idx)
    title = _book_title(reader, book)
    if not hits:
        return "在《%s》中没有找到“%s”。可以换个关键词，或用 weread_toc 按章节标题搜索。" % (title, query)
    lines = ["在《%s》中搜索“%s”（显示 %d 处%s）：" % (title, query, len(hits), "，还有更多" if has_more else "")]
    for i, hit in enumerate(hits, 1):
        if hit["idx"] is not None:
            loc = "第 %d 章 %s" % (hit["idx"] + 1, hit["title"])
        else:
            loc = "chapterUid %s" % hit["chapterUid"]
        lines.append("%d. %s：%s" % (i, loc, hit["abstract"] or "（无摘要）"))
    if has_more:
        last = hits[-1].get("searchIdx")
        next_idx = last if last is not None else int(max_idx or 0) + len(hits)
        lines.append(
            "……还有更多，用 weread_search(book=..., query=..., max_idx=%s) 继续。" % next_idx
        )
    lines.append("用 weread_goto_chapter(book=..., chapter=目录序号) 可跳到对应章节。")
    return "\n".join(lines)


def _normalize_note_text(text):
    text = re.sub(r"[\u200b\u3000\r\n\t]+", " ", text or "")
    return re.sub(r"\s+", " ", text).strip()


def _clip_text(text, limit=200):
    text = _normalize_note_text(text)
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _fetch_notes_data(book, reader):
    bid = str((reader.get("bookInfo") or {}).get("bookId") or book.get("bookId") or "")
    now = time.time()
    cached = _NOTES_CACHE.get(bid)
    if cached and now - cached["ts"] < _NOTES_TTL:
        return cached["data"]
    ref = BASE + "/web/reader/" + reader["path"]
    mark_data = _with_session_retry(
        lambda: _get_json("/web/book/bookmarklist?bookId=" + urllib.parse.quote(bid), ref)
    )
    highlights = []
    bookmarks = []
    for item in mark_data.get("updated") or []:
        if not isinstance(item, dict):
            continue
        rec = {
            "chapterUid": item.get("chapterUid"),
            "chapterIdx": item.get("chapterIdx"),
            "chapterName": item.get("chapterName") or "",
            "text": item.get("markText") or "",
            "context": item.get("contextAbstract") or "",
            "range": item.get("range") or "",
            "createTime": item.get("createTime") or 0,
        }
        if item.get("type") == 0:
            bookmarks.append(rec)
        else:
            highlights.append(rec)
    thoughts = []
    vid = _cookie_vid()
    if vid:
        try:
            qs = urllib.parse.urlencode({
                "bookId": bid,
                "listType": 11,
                "maxIdx": 0,
                "count": 100,
                "listMode": 2,
                "synckey": 0,
                "userVid": vid,
                "mine": 1,
            })
            rv_data = _with_session_retry(
                lambda: _get_json("/web/review/list?" + qs, ref)
            )
            for outer in rv_data.get("reviews") or []:
                rv = outer.get("review") if isinstance(outer, dict) else None
                if not isinstance(rv, dict):
                    continue
                content = (rv.get("content") or rv.get("title") or "").strip()
                pencil = rv.get("pencilNote") or {}
                if not content and isinstance(pencil, dict) and (
                    pencil.get("imageUrl") or pencil.get("drawingUrl") or pencil.get("doddleDrawingUrl")
                ):
                    content = "（手绘/图片想法）"
                if not content:
                    content = "（无文字想法）"
                thoughts.append({
                    "chapterUid": rv.get("chapterUid"),
                    "chapterIdx": rv.get("chapterIdx"),
                    "chapterName": rv.get("chapterName") or rv.get("chapterTitle") or "",
                    "text": content,
                    "context": rv.get("contextAbstract") or rv.get("abstract") or "",
                    "createTime": rv.get("createTime") or 0,
                })
        except Exception:
            thoughts = []
    highlights.sort(key=lambda x: (int(x.get("chapterIdx") or 0), str(x.get("range") or "")))
    bookmarks.sort(key=lambda x: (int(x.get("chapterIdx") or 0), str(x.get("range") or "")))
    thoughts.sort(key=lambda x: -int(x.get("createTime") or 0))
    data = {"highlights": highlights, "bookmarks": bookmarks, "thoughts": thoughts}
    _NOTES_CACHE[bid] = {"ts": now, "data": data}
    return data


def tool_weread_notes(args):
    book = resolve_book(str(args.get("book") or ""))
    reader = get_reader(book)
    data = _fetch_notes_data(book, reader)
    kind = str(args.get("kind") or "all").strip().lower()
    kind_map = {
        "all": "all", "全部": "all",
        "highlights": "highlights", "highlight": "highlights", "划线": "highlights",
        "bookmarks": "bookmarks", "bookmark": "bookmarks", "书签": "bookmarks",
        "thoughts": "thoughts", "thought": "thoughts", "想法": "thoughts",
    }
    if kind not in kind_map:
        raise ToolError("kind 只能是 all / highlights / bookmarks / thoughts")
    kind_key = kind_map[kind]
    query = str(args.get("query") or "").strip().lower()
    try:
        limit = max(1, min(200, int(args.get("limit") or 40)))
    except (TypeError, ValueError):
        raise ToolError("limit 需要是整数")
    title = _book_title(reader, book)
    counts = {
        "highlights": len(data["highlights"]),
        "bookmarks": len(data["bookmarks"]),
        "thoughts": len(data["thoughts"]),
    }
    lines = [
        "《%s》笔记：划线 %d · 书签 %d · 想法 %d"
        % (title, counts["highlights"], counts["bookmarks"], counts["thoughts"])
    ]

    def matches(rec):
        if not query:
            return True
        hay = " ".join([rec.get("text") or "", rec.get("context") or "", rec.get("chapterName") or ""]).lower()
        return query in hay

    sections = []
    if kind_key in ("all", "highlights"):
        sections.append(("划线", "highlights", [x for x in data["highlights"] if matches(x)]))
    if kind_key in ("all", "thoughts"):
        sections.append(("想法", "thoughts", [x for x in data["thoughts"] if matches(x)]))
    if kind_key in ("all", "bookmarks"):
        sections.append(("书签", "bookmarks", [x for x in data["bookmarks"] if matches(x)]))
    total_matched = sum(len(items) for _label, _k, items in sections)
    if total_matched == 0:
        lines.append("没有找到相关笔记%s。" % ("（关键词“%s”）" % args.get("query") if query else ""))
        return "\n".join(lines)
    shown = 0
    for label, key, items in sections:
        if not items:
            continue
        lines.append("")
        lines.append("— %s（%d）—" % (label, len(items)))
        for rec in items:
            if shown >= limit:
                break
            loc = ""
            idx = rec.get("chapterIdx")
            if idx:
                loc = "第 %s 章 %s" % (idx, rec.get("chapterName") or "")
            elif rec.get("chapterName"):
                loc = rec.get("chapterName")
            if key == "highlights":
                text = _clip_text(rec.get("text"), 220)
                lines.append("- %s：%s" % (loc, text) if loc else "- " + text)
            elif key == "bookmarks":
                text = _clip_text(rec.get("text"), 120)
                lines.append("- %s（书签）：%s" % (loc, text) if loc else "- （书签）：" + text)
            else:
                ct = int(rec.get("createTime") or 0)
                date = time.strftime("%Y-%m-%d", time.localtime(ct)) if ct else ""
                text = _clip_text(rec.get("text"), 220)
                context = _clip_text(rec.get("context"), 80)
                line = "- "
                if date:
                    line += "[" + date + "] "
                if loc:
                    line += loc + "："
                line += text
                if context:
                    line += "（出处：%s）" % context
                lines.append(line)
            shown += 1
        if shown >= limit:
            break
    if total_matched > shown:
        lines.append("")
        lines.append("……还有 %d 条未显示，可用 kind / query 筛选或调大 limit。" % (total_matched - shown))
    return "\n".join(lines)


def _fetch_user_profile():
    vid = _cookie_vid()
    if not vid:
        return {}
    ref = BASE + "/web/shelf"
    try:
        data = _with_session_retry(
            lambda: _get_json("/web/user?userVid=" + urllib.parse.quote(vid), ref)
        )
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _fetch_finished_book_count(books):
    if not books:
        return None
    bid = books[0].get("bookId")
    if not bid:
        return None
    path = (
        "/web/book/readInfo?bookId=%s&finishedBookCount=1&finishedBookIndex=1&finishedDate=1"
        % urllib.parse.quote(str(bid))
    )
    try:
        data = _with_session_retry(lambda: _get_json(path, BASE + "/web/shelf"))
        if isinstance(data, dict) and data.get("finishedBookCount") is not None:
            return int(data.get("finishedBookCount"))
    except Exception:
        pass
    return None


def fetch_book_reading_stat(book, reader):
    info = reader.get("bookInfo") or {}
    bid = str(info.get("bookId") or book.get("bookId") or "")
    ref = BASE + "/web/reader/" + reader["path"]
    path = "/web/book/readingStat?bookId=%s&showUserNum=2" % urllib.parse.quote(bid)
    try:
        data = _with_session_retry(lambda: _get_json(path, ref))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        return {"_error": str(exc)}


def tool_weread_stats(args):
    data = _shelf_state()
    books = data["books"]
    progress = data["progress"]
    groups = data.get("groups") or []
    book_groups = data.get("book_groups") or {}
    finished = reading = unread = 0
    formats = {}
    for b in books:
        bid = b.get("bookId")
        pct = (progress.get(bid) or {}).get("progress")
        if pct is not None and pct >= 100:
            finished += 1
        elif pct is not None and pct > 0:
            reading += 1
        else:
            unread += 1
        fmt = (b.get("format") or "未知").upper()
        formats[fmt] = formats.get(fmt, 0) + 1
    lines = ["微信读书阅读统计"]
    user = _fetch_user_profile()
    if user.get("name"):
        medal = (user.get("medalInfo") or {}).get("title") if isinstance(user.get("medalInfo"), dict) else ""
        lines.append("用户：%s%s" % (user.get("name"), ("（%s）" % medal) if medal else ""))
    lines.append(
        "书架：%d 本 · 已读完 %d · 在读 %d · 未读 %d"
        % (len(books), finished, reading, unread)
    )
    total_finished = _fetch_finished_book_count(books)
    if total_finished is not None:
        lines.append("微信读书累计读完：%d 本" % total_finished)
    if formats:
        lines.append("格式：" + " · ".join("%s %d" % (k, v) for k, v in sorted(formats.items())))
    if groups:
        parts = ["%s %d" % (g.get("name") or "", len(g.get("bookIds") or [])) for g in groups]
        ungrouped = sum(1 for b in books if not (book_groups.get(b.get("bookId")) or []))
        lines.append("分组：未分组 %d · %s" % (ungrouped, " · ".join(parts)))
    book_arg = args.get("book")
    if book_arg not in (None, ""):
        book = resolve_book(str(book_arg))
        reader = get_reader(book)
        info = reader.get("bookInfo") or {}
        bid = str(info.get("bookId") or book.get("bookId") or "")
        title = _book_title(reader, book)
        author = info.get("author") or book.get("author") or ""
        p = progress.get(bid) or {}
        pct = p.get("progress")
        lines.append("")
        lines.append("《%s》" % title)
        if author:
            lines.append("作者：%s" % author)
        if pct is not None:
            lines.append("你的阅读进度：%s%%" % int(pct))
        else:
            lines.append("你的阅读进度：暂无")
        if info.get("totalWords"):
            lines.append("全书字数：约 %s 字" % info.get("totalWords"))
        bgs = book_groups.get(bid) or []
        if bgs:
            lines.append("分组：%s" % " / ".join(bgs))
        stat = fetch_book_reading_stat(book, reader)
        if "_error" in stat:
            lines.append("阅读概况：暂不可用（%s）" % stat.get("_error"))
        elif stat:
            rc = int(stat.get("readingCount") or 0)
            fc = int(stat.get("finishReadingCount") or 0)
            rate = ("（%.1f%%）" % (fc * 100.0 / rc)) if rc else ""
            lines.append("阅读人数：%d · 读完人数：%d%s" % (rc, fc, rate))
            lines.append(
                "今日在读：%s · 月均阅读：%s"
                % (stat.get("todayReadingCount", 0), stat.get("readingMonthAvg", 0))
            )
            lines.append(
                "好友在读：%s · 好友读完：%s"
                % (stat.get("friendReadingCount", 0), stat.get("friendFinishReadingCount", 0))
            )
    else:
        lines.append("传 book=\"书名关键词或 bookId\" 可查看单本书的阅读人数、读完人数、今日在读等数据。")
    return "\n".join(lines)


def _export_notes_markdown(book, reader, data, selected):
    title = _book_title(reader, book)
    info = reader.get("bookInfo") or {}
    author = info.get("author") or book.get("author") or ""
    lines = ["# 《%s》微信读书笔记" % title, ""]
    if author:
        lines.append("- 作者：%s" % author)
    lines.append("- 导出时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    lines.append(
        "- 统计：划线 %d · 书签 %d · 想法 %d"
        % (len(selected["highlights"]), len(selected["bookmarks"]), len(selected["thoughts"]))
    )
    lines.append("")

    def chapter_heading(rec):
        idx = rec.get("chapterIdx")
        name = rec.get("chapterName") or ""
        if idx:
            return "第 %s 章 %s" % (idx, name)
        return name or "未分章"

    if selected["highlights"]:
        lines.append("## 划线")
        lines.append("")
        for rec in selected["highlights"]:
            lines.append("### %s" % chapter_heading(rec))
            text = (rec.get("text") or "").strip()
            for para in text.splitlines():
                para = para.strip()
                if para:
                    lines.append("> " + para)
            ct = int(rec.get("createTime") or 0)
            if ct:
                lines.append("")
                lines.append("_%s_" % time.strftime("%Y-%m-%d", time.localtime(ct)))
            lines.append("")
    if selected["thoughts"]:
        lines.append("## 想法")
        lines.append("")
        for rec in selected["thoughts"]:
            lines.append("### %s" % chapter_heading(rec))
            lines.append("")
            content = (rec.get("text") or "").strip()
            for para in content.splitlines():
                lines.append(para)
            context = _normalize_note_text(rec.get("context") or "")
            if context:
                lines.append("")
                lines.append("> 出处：%s" % context)
            ct = int(rec.get("createTime") or 0)
            if ct:
                lines.append("")
                lines.append("_%s_" % time.strftime("%Y-%m-%d", time.localtime(ct)))
            lines.append("")
    if selected["bookmarks"]:
        lines.append("## 书签")
        lines.append("")
        for rec in selected["bookmarks"]:
            lines.append("### %s" % chapter_heading(rec))
            lines.append("")
            lines.append((rec.get("text") or "").strip())
            ct = int(rec.get("createTime") or 0)
            if ct:
                lines.append("")
                lines.append("_%s_" % time.strftime("%Y-%m-%d", time.localtime(ct)))
            lines.append("")
    if not any(selected.values()):
        lines.append("（没有笔记）")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _export_notes_text(book, reader, data, selected):
    title = _book_title(reader, book)
    lines = ["《%s》微信读书笔记" % title, "=" * 24, ""]
    for label, key in (("划线", "highlights"), ("想法", "thoughts"), ("书签", "bookmarks")):
        items = selected.get(key) or []
        if not items:
            continue
        lines.append("【%s】" % label)
        for rec in items:
            idx = rec.get("chapterIdx")
            name = rec.get("chapterName") or ""
            loc = ("第 %s 章 %s" % (idx, name)) if idx else name
            lines.append("- %s：%s" % (loc, _normalize_note_text(rec.get("text") or "")))
            if key == "thoughts":
                ctx = _normalize_note_text(rec.get("context") or "")
                if ctx:
                    lines.append("  出处：%s" % ctx)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def tool_weread_export_notes(args):
    book = resolve_book(str(args.get("book") or ""))
    reader = get_reader(book)
    data = _fetch_notes_data(book, reader)
    kind = str(args.get("kind") or "all").strip().lower()
    kind_map = {
        "all": "all", "全部": "all",
        "highlights": "highlights", "highlight": "highlights", "划线": "highlights",
        "bookmarks": "bookmarks", "bookmark": "bookmarks", "书签": "bookmarks",
        "thoughts": "thoughts", "thought": "thoughts", "想法": "thoughts",
    }
    if kind not in kind_map:
        raise ToolError("kind 只能是 all / highlights / bookmarks / thoughts")
    kind_key = kind_map[kind]
    query = str(args.get("query") or "").strip().lower()

    def matches(rec):
        if not query:
            return True
        hay = " ".join([rec.get("text") or "", rec.get("context") or "", rec.get("chapterName") or ""]).lower()
        return query in hay

    selected = {
        "highlights": [x for x in data["highlights"] if matches(x)] if kind_key in ("all", "highlights") else [],
        "bookmarks": [x for x in data["bookmarks"] if matches(x)] if kind_key in ("all", "bookmarks") else [],
        "thoughts": [x for x in data["thoughts"] if matches(x)] if kind_key in ("all", "thoughts") else [],
    }
    total = sum(len(v) for v in selected.values())
    title = _book_title(reader, book)
    if total == 0:
        return "《%s》没有可导出的笔记%s。" % (title, ("（筛选：%s）" % args.get("query")) if query else "")
    fmt = str(args.get("format") or "md").strip().lower().lstrip(".")
    if fmt in ("markdown", "md"):
        fmt = "md"
    elif fmt not in ("json", "txt"):
        raise ToolError("format 只能是 md / json / txt")
    path_arg = args.get("path")
    if path_arg not in (None, ""):
        out_path = os.path.expanduser(str(path_arg))
        if os.path.isdir(out_path):
            safe_title = re.sub(r'[\\/:*?"<>|]+', "_", title).strip() or "notes"
            out_path = os.path.join(out_path, "%s-微信读书笔记.%s" % (safe_title[:60], fmt))
    else:
        outdir = os.path.expanduser("~/Documents/ebook-notes")
        safe_title = re.sub(r'[\\/:*?"<>|]+', "_", title).strip() or "notes"
        out_path = os.path.join(outdir, "%s-微信读书笔记.%s" % (safe_title[:60], fmt))
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    if fmt == "json":
        info = reader.get("bookInfo") or {}
        payload = {
            "title": title,
            "author": info.get("author") or book.get("author") or "",
            "bookId": info.get("bookId") or book.get("bookId"),
            "exported_at": int(time.time()),
            "highlights": selected["highlights"],
            "bookmarks": selected["bookmarks"],
            "thoughts": selected["thoughts"],
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
    elif fmt == "txt":
        content = _export_notes_text(book, reader, data, selected)
    else:
        content = _export_notes_markdown(book, reader, data, selected)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, out_path)
    return "已导出《%s》微信读书笔记到：%s（划线 %d · 书签 %d · 想法 %d，格式 %s）" % (
        title, out_path, len(selected["highlights"]), len(selected["bookmarks"]),
        len(selected["thoughts"]), fmt,
    )


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def tool_weread_books(args):
    query = str(args.get("query") or "").strip().lower()
    group = str(args.get("group") or "").strip()
    group_low = group.lower()
    ungrouped_request = group_low in ("未分组", "无分组", "ungrouped")
    data = _shelf_state(force=bool(args.get("refresh")))
    books = data["books"]
    progress = data["progress"]
    groups = data.get("groups") or []
    book_groups = data.get("book_groups") or {}
    rows = []
    for b in books:
        title = b.get("title") or ""
        author = b.get("author") or ""
        bid = b.get("bookId")
        bgs = book_groups.get(bid) or []
        if group:
            if ungrouped_request:
                if bgs:
                    continue
            elif not any(group_low in g.lower() for g in bgs):
                continue
        hay = " ".join([title, author, str(bid or "")]).lower()
        if query and query not in hay:
            continue
        p = progress.get(bid) or {}
        pct = p.get("progress")
        if pct is None:
            prog_txt = ""
        elif pct >= 100:
            prog_txt = " · 已读完"
        elif pct > 0:
            prog_txt = " · 已读 %d%%" % int(pct)
        else:
            prog_txt = " · 未读"
        fmt = (b.get("format") or "").upper()
        author_txt = " · %s" % author if author else ""
        group_txt = " · 分组：%s" % " / ".join(bgs) if bgs else ""
        rows.append(
            "[%s] 《%s》%s · %s%s%s"
            % (bid, title, author_txt, fmt, group_txt, prog_txt)
        )
    header = "微信读书书架：共 %d 本" % len(rows)
    if query:
        header += "（筛选关键词“%s”）" % args.get("query")
    if group:
        header += "（分组：%s）" % group
    if groups and not group:
        parts = ["%s(%d)" % (g.get("name") or "", len(g.get("bookIds") or [])) for g in groups[:12]]
        if len(groups) > 12:
            parts.append("…共 %d 个分组" % len(groups))
        header += "\n分组：" + "、".join(parts)
    if not rows:
        return header + "\n没有匹配的书籍。可以不带 query/group 调 weread_books 看全部。"
    lines = rows[:200]
    if len(rows) > 200:
        lines.append("……还有 %d 本未显示，可用 query/group 筛选。" % (len(rows) - 200))
    return header + "\n\n" + "\n".join(lines) + "\n\n用 weread_open_book(book=\"书名或 bookId\") 开始阅读。"


def tool_weread_toc(args):
    book = resolve_book(str(args.get("book") or ""))
    reader = get_reader(book)
    chapters = reader["chapters"]
    query = str(args.get("query") or "").strip().lower()
    indices = [i for i, c in enumerate(chapters) if not query or query in (c.get("title") or "").lower()]
    if not indices:
        return "《%s》里没有标题包含“%s”的章节。" % (_book_title(reader, book), args.get("query"))
    try:
        page = int(args.get("page") or 1)
    except (TypeError, ValueError):
        raise ToolError("page 需要是整数")
    page = max(1, page)
    per_page = 200
    start = (page - 1) * per_page
    chunk = indices[start:start + per_page]
    saved = _load_progress(book) or {}
    cur_uid = str(saved.get("chapterUid")) if saved else ""
    header = "《%s》目录（共 %d 章%s）第 %d–%d 项" % (
        _book_title(reader, book), len(chapters),
        ("，含“%s”的 %d 项" % (args.get("query"), len(indices))) if query else "",
        start + 1 if chunk else 0, start + len(chunk),
    )
    lines = [header]
    for i in chunk:
        c = chapters[i]
        mark = "▶ " if cur_uid and str(c.get("chapterUid")) == cur_uid else ""
        lines.append("%s%d. %s" % (mark, i + 1, c.get("title") or ""))
    if start + per_page < len(indices):
        lines.append("……下一页用 weread_toc(book=..., page=%d)" % (page + 1))
    lines.append("用 weread_goto_chapter(book=..., chapter=序号或标题关键词) 跳转。")
    return "\n".join(lines)


def tool_weread_open_book(args):
    book = resolve_book(str(args.get("book") or ""))
    style = _resolve_style(args)
    reader = get_reader(book)
    chapters = reader["chapters"]
    saved = _load_progress(book)
    page_size_arg = args.get("page_size")
    saved_size = clamp_size((saved or {}).get("page_size") or DEFAULT_PAGE_CHARS)
    size = _clamp_page_size(page_size_arg, saved_size)
    chapter_arg = args.get("chapter")
    page_arg = args.get("page")
    try:
        page_arg_int = int(page_arg) if page_arg not in (None, "") else None
    except (TypeError, ValueError):
        raise ToolError("page 需要是整数")
    if chapter_arg not in (None, ""):
        idx = _resolve_chapter(chapters, chapter_arg)
        cur_page = page_arg_int if page_arg_int is not None else 1
        mapped = False
        adopt_remote = False
        remote_book = {}
    else:
        adopt_remote = False
        remote_book = {}
        if sync_enabled() and (
            not saved or time.time() - int(saved.get("updated_at") or 0) > 10
        ):
            try:
                remote = _with_session_retry(lambda: fetch_remote_progress(book, reader))
                remote_book = _extract_remote_book(remote)
            except Exception:
                remote_book = _extract_remote_book(reader.get("progress") or {})
            if not remote_book:
                remote_book = _extract_remote_book(reader.get("progress") or {})
            remote_uid = remote_book.get("chapterUid") if isinstance(remote_book, dict) else None
            remote_ut = int(remote_book.get("updateTime") or 0) if isinstance(remote_book, dict) else 0
            local_ut = int((saved or {}).get("updated_at") or 0)
            if (
                remote_uid is not None
                and _chapter_index_by_uid(chapters, remote_uid) is not None
                and ((not saved) or remote_ut > local_ut + 5)
            ):
                adopt_remote = True
        if adopt_remote:
            idx = _chapter_index_by_uid(chapters, remote_book.get("chapterUid"))
            cur_page = 1
            mapped = False
        else:
            saved_idx = _chapter_index_by_uid(chapters, saved.get("chapterUid")) if saved else None
            if saved_idx is not None:
                idx = saved_idx
            else:
                idx = _default_chapter_index(reader)
            cur_page = page_arg_int if page_arg_int is not None else (int(saved.get("page") or 1) if saved else 1)
            mapped = bool(saved and saved_idx == idx and page_arg_int is None)
    chapter = chapters[idx]
    pages = chapter_pages(book, reader, chapter, size)
    total = len(pages)
    if adopt_remote:
        cur_page = _map_remote_book_to_page(book, reader, idx, pages, remote_book)
        mapped = False
    elif mapped and int(saved.get("page_size") or DEFAULT_PAGE_CHARS) != size:
        old_size = clamp_size(saved.get("page_size") or DEFAULT_PAGE_CHARS)
        old_pages = chapter_pages(book, reader, chapter, old_size)
        if old_pages:
            cur_page = int(round((cur_page - 1) / float(len(old_pages)) * total)) + 1
    note = ""
    if adopt_remote:
        note = "（已同步微信读书的最新进度）"
    if cur_page < 1:
        cur_page = 1
        note = "（已经是当前章第一页）"
    if cur_page > total:
        cur_page = total
        note = "（已经是当前章最后一页）"
    if adopt_remote:
        _save_progress(
            book, reader, idx, cur_page, size,
            updated_at=int(time.time()),
            we_updated_at=int(remote_book.get("updateTime") or 0),
        )
    else:
        _save_progress(book, reader, idx, cur_page, size)
    _prefetch_around(book, reader, idx, cur_page)
    if not adopt_remote:
        _schedule_progress_push(book, reader, idx, cur_page, size, pages)
    book_title = _book_title(reader, book)
    info = reader["bookInfo"]
    author = info.get("author") or book.get("author") or ""
    whole = _want_whole_chapter(args)
    if style == STYLE_IMMERSIVE:
        if whole:
            out = _format_whole_chapter(book, reader, idx, pages)
        else:
            out = _format_page(book_title, reader, idx, cur_page, total, pages)
        if note:
            out += "\n" + note
        return out
    if style == STYLE_MARKDOWN:
        lines = ["# 《%s》" % book_title, ""]
        if author:
            lines.append("> 作者：%s" % author)
        lines.append(
            "> 微信读书 · 共 %d 章 · 当前第 %d 章（本地记录）· %s"
            % (len(chapters), idx + 1, "整章模式" if whole else "每页 %d 字" % size)
        )
        lines.append("> 章节：%s" % (chapter.get("title") or ""))
        lines.append("")
        lo = max(0, idx - 3)
        hi = min(len(chapters), idx + 4)
        lines.append("## 目录（第 %d–%d 项，共 %d 章）" % (lo + 1, hi, len(chapters)))
        for i in range(lo, hi):
            mark = "▶ " if i == idx else "  "
            lines.append("- %s%d. %s" % (mark, i + 1, chapters[i].get("title") or ""))
        lines += ["", "---", ""]
        if whole:
            lines.append(_format_whole_chapter(book, reader, idx, pages))
        else:
            lines.append(_format_page(book_title, reader, idx, cur_page, total, pages))
        if note:
            lines.append("")
            lines.append(note)
        return "\n".join(lines)
    lines = ["《%s》" % book_title]
    if author:
        lines.append("作者：%s" % author)
    lines.append(
        "来源：微信读书 · 共 %d 章 · 当前第 %d 章（本地记录）· %s"
        % (len(chapters), idx + 1, "整章模式" if whole else "每页 %d 字" % size)
    )
    lines.append("章节：%s" % (chapter.get("title") or ""))
    lines.append(_style_sep(style))
    lo = max(0, idx - 3)
    hi = min(len(chapters), idx + 4)
    lines.append("目录（第 %d–%d 项，共 %d 章）" % (lo + 1, hi, len(chapters)))
    for i in range(lo, hi):
        mark = "▶ " if i == idx else "  "
        lines.append("%s%d. %s" % (mark, i + 1, chapters[i].get("title") or ""))
    lines.append(_style_sep(style))
    if whole:
        lines.append(_format_whole_chapter(book, reader, idx, pages))
    else:
        lines.append(_format_page(book_title, reader, idx, cur_page, total, pages))
    if note:
        lines.append(note)
    return "\n".join(lines)


def tool_weread_goto_chapter(args):
    book = resolve_book(str(args.get("book") or ""))
    style = _resolve_style(args)
    chapter = args.get("chapter")
    if chapter in (None, ""):
        raise ToolError("缺少 chapter 参数（目录序号或章节标题关键词）")
    reader = get_reader(book)
    chapters = reader["chapters"]
    idx = _resolve_chapter(chapters, chapter)
    saved = _load_progress(book)
    size = _clamp_page_size(args.get("page_size"), (saved or {}).get("page_size") or DEFAULT_PAGE_CHARS)
    pages = chapter_pages(book, reader, chapters[idx], size)
    page_no = 1
    _save_progress(book, reader, idx, page_no, size)
    _prefetch_around(book, reader, idx, page_no)
    _schedule_progress_push(book, reader, idx, page_no, size, pages)
    if _want_whole_chapter(args):
        return _format_whole_chapter(book, reader, idx, pages)
    return _format_page(_book_title(reader, book), reader, idx, page_no, len(pages), pages)


def tool_weread_read_page(args):
    book = resolve_book(str(args.get("book") or ""))
    style = _resolve_style(args)
    reader = get_reader(book)
    chapters = reader["chapters"]
    saved = _load_progress(book)
    saved_size = clamp_size((saved or {}).get("page_size") or DEFAULT_PAGE_CHARS)
    size = _clamp_page_size(args.get("page_size"), saved_size)
    if saved and _chapter_index_by_uid(chapters, saved.get("chapterUid")) is not None:
        idx = _chapter_index_by_uid(chapters, saved.get("chapterUid"))
        cur_page = int(saved.get("page") or 1)
        cur_size = saved_size
    else:
        idx = _default_chapter_index(reader)
        cur_page = 1
        cur_size = size
    pages = chapter_pages(book, reader, chapters[idx], size)
    if saved and cur_size != size and _chapter_index_by_uid(chapters, saved.get("chapterUid")) == idx:
        old_pages = chapter_pages(book, reader, chapters[idx], cur_size)
        if old_pages:
            cur_page = int(round((cur_page - 1) / float(len(old_pages)) * len(pages))) + 1
    total = len(pages)
    if cur_page < 1:
        cur_page = 1
    if cur_page > total:
        cur_page = total
    direction = str(args.get("direction") or "current").strip().lower()
    if direction in ("下一页", "下页", "next", "forward"):
        direction = "next"
    elif direction in ("上一页", "上页", "prev", "previous", "back"):
        direction = "prev"
    elif direction in ("当前", "current", ""):
        direction = "current"
    else:
        raise ToolError("direction 只能是 current / next / prev")
    whole = _want_whole_chapter(args)
    if whole:
        note = ""
        if direction == "next":
            if idx + 1 < len(chapters):
                idx += 1
                pages = chapter_pages(book, reader, chapters[idx], size)
                total = len(pages)
                cur_page = 1
            else:
                note = "（已经是最后一章）"
        elif direction == "prev":
            if idx > 0:
                idx -= 1
                pages = chapter_pages(book, reader, chapters[idx], size)
                total = len(pages)
                cur_page = 1
            else:
                note = "（已经是第一章）"
        _save_progress(book, reader, idx, cur_page, size)
        _prefetch_around(book, reader, idx, cur_page)
        _schedule_progress_push(book, reader, idx, cur_page, size, pages)
        out = _format_whole_chapter(book, reader, idx, pages)
        if note:
            out += "\n" + note
        return out
    page_arg = args.get("page")
    try:
        page_arg_int = int(page_arg) if page_arg not in (None, "") else None
    except (TypeError, ValueError):
        raise ToolError("page 需要是整数")
    note = ""
    if page_arg_int is not None:
        cur_page = page_arg_int
        if direction == "next":
            cur_page += 1
        elif direction == "prev":
            cur_page -= 1
        if cur_page < 1:
            cur_page = 1
        if cur_page > total:
            cur_page = total
    elif direction == "current":
        pass
    elif direction == "next":
        if cur_page < total:
            cur_page += 1
        elif idx + 1 < len(chapters):
            idx += 1
            pages = chapter_pages(book, reader, chapters[idx], size)
            total = len(pages)
            cur_page = 1
        else:
            note = "（已经是最后一页）"
    else:  # prev
        if cur_page > 1:
            cur_page -= 1
        elif idx > 0:
            idx -= 1
            pages = chapter_pages(book, reader, chapters[idx], size)
            total = len(pages)
            cur_page = total
        else:
            note = "（已经是第一页）"
    _save_progress(book, reader, idx, cur_page, size)
    _prefetch_around(book, reader, idx, cur_page)
    _schedule_progress_push(book, reader, idx, cur_page, size, pages)
    out = _format_page(_book_title(reader, book), reader, idx, cur_page, total, pages)
    if note:
        out += "\n" + note
    return out


def tool_weread_sync(args):
    action = str(args.get("action") or "status").strip().lower()
    if action in ("on", "off"):
        enabled = set_sync_enabled(action == "on")
        return "微信读书进度双向同步已%s。" % ("开启" if enabled else "关闭")
    if action == "status":
        lines = ["微信读书进度双向同步：%s" % ("已开启" if sync_enabled() else "已关闭")]
        book_arg = args.get("book")
        if book_arg:
            book = resolve_book(str(book_arg))
            saved = _load_progress(book)
            title = (saved or {}).get("bookTitle") or book.get("title") or ""
            if saved:
                lines.append(
                    "《%s》本地：第 %d 章 第 %d 页（每页 %s 字，本地更新 %s）"
                    % (
                        title, int(saved.get("chapterIdx") or 0) + 1, int(saved.get("page") or 1),
                        saved.get("page_size") or "", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(saved.get("updated_at") or 0))),
                    )
                )
            else:
                lines.append("本地还没有这本书的阅读记录")
            st = _SYNC_STATUS.get(str(book.get("bookId")))
            if st:
                if st.get("ok"):
                    lines.append("最近推送：成功（%s）" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.get("at") or 0)))
                else:
                    lines.append("最近推送：失败（%s）" % (st.get("error") or "未知错误"))
            try:
                reader = get_reader(book)
                remote = _extract_remote_book(
                    _with_session_retry(lambda: fetch_remote_progress(book, reader))
                )
                if remote and remote.get("chapterUid") is not None:
                    ut = int(remote.get("updateTime") or 0)
                    lines.append(
                        "微信读书进度：chapterUid=%s，chapterOffset=%s，进度 %s%%%s"
                        % (
                            remote.get("chapterUid"), remote.get("chapterOffset"),
                            remote.get("progress"), ("，更新于 %s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ut))) if ut else "",
                        )
                    )
                else:
                    lines.append("微信读书进度：未取到")
            except Exception as exc:
                lines.append("微信读书进度：读取失败（%s）" % exc)
        return "\n".join(lines)
    if action == "push":
        book = resolve_book(str(args.get("book") or ""))
        reader = get_reader(book)
        chapters = reader["chapters"]
        saved = _load_progress(book) or {}
        idx = _chapter_index_by_uid(chapters, saved.get("chapterUid")) if saved else None
        if idx is None:
            idx = _default_chapter_index(reader)
        size = _clamp_page_size(args.get("page_size"), saved.get("page_size") or DEFAULT_PAGE_CHARS)
        pages = chapter_pages(book, reader, chapters[idx], size)
        page_no = int(saved.get("page") or 1) if saved and _chapter_index_by_uid(chapters, saved.get("chapterUid")) == idx else 1
        page_no = max(1, min(len(pages), page_no))
        payload, _data = push_progress_now(book, reader, idx, page_no, size, pages)
        _save_progress(book, reader, idx, page_no, size)
        return "已同步到微信读书：第 %d/%d 章 · 第 %d/%d 页 · 进度 %s%%。" % (
            idx + 1, len(chapters), page_no, len(pages), payload.get("pr")
        )
    if action == "pull":
        book = resolve_book(str(args.get("book") or ""))
        reader = get_reader(book, force=True)
        chapters = reader["chapters"]
        saved = _load_progress(book)
        size = _clamp_page_size(args.get("page_size"), (saved or {}).get("page_size") or DEFAULT_PAGE_CHARS)
        remote = _extract_remote_book(
            _with_session_retry(lambda: fetch_remote_progress(book, reader))
        )
        if not remote or remote.get("chapterUid") is None:
            raise ToolError("没有从微信读书拿到进度信息。")
        idx = _chapter_index_by_uid(chapters, remote.get("chapterUid"))
        if idx is None:
            raise ToolError("微信读书进度里的章节不在当前目录中。")
        pages = chapter_pages(book, reader, chapters[idx], size)
        page_no = _map_remote_book_to_page(book, reader, idx, pages, remote)
        page_no = max(1, min(len(pages), page_no))
        _save_progress(
            book, reader, idx, page_no, size,
            updated_at=int(time.time()),
            we_updated_at=int(remote.get("updateTime") or 0),
        )
        _prefetch_around(book, reader, idx, page_no)
        out = _format_page(_book_title(reader, book), reader, idx, page_no, len(pages), pages)
        return "已从微信读书同步进度：第 %d/%d 章 · 第 %d/%d 页。\n%s" % (
            idx + 1, len(chapters), page_no, len(pages), out
        )
    raise ToolError("action 只能是 status / pull / push / on / off")


def tool_weread_refresh_cookie(args):
    info = refresh_cookie(auto=False, timeout=None)
    try:
        books, _progress = get_shelf(force=True)
    except Exception as exc:
        raise ToolError(
            "已从 %s 提取并保存 Cookie，但验证失败：%s" % (info.get("browser"), exc)
        )
    return (
        "已从 %s 重新提取并验证微信读书 Cookie（%d 项：%s），已保存到 %s（权限 600）。书架同步正常，共 %d 本。"
        % (
            info.get("browser"), len(info.get("names") or []),
            "、".join(info.get("names") or []), COOKIE_FILE, len(books),
        )
    )