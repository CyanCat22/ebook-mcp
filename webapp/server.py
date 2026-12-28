#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local web reading UI for WeRead, reusing ebook-mcp backend.

No AI/LLM calls. Only serves a local chat-style frontend and command API on
127.0.0.1, using the existing ~/.config/ebook-mcp cookie/cache/progress.
"""
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
sys.path.insert(0, str(PROJECT_ROOT))

import library
import weread
from library import ToolError
from render_style import StyleError, current_style, normalize_style, resolve_style

library.init_store()

HOST = os.environ.get("EBOOK_READER_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("EBOOK_READER_WEB_PORT", "8765"))
STATIC_DIR = ROOT / "static"

HELP_TEXT = """可用文字命令：
- 书架 [关键词]：列出微信读书书架
- 打开 书名 / 读 书名：打开一本书（也可以点左侧书架）
- 下一页 / 继续 / 上一页
- 第N页：当前章第 N 页
- 第N章 / 下一章 / 上一章（下一章、上一章返回整章内容）
- 整章 / 当前页
- 目录 [关键词]
- 搜索 关键词 / 搜 关键词
- 笔记 [划线|书签|想法] [关键词]
- 统计 [全部]
- 同步 / 同步 拉取 / 同步 推送 / 拉取进度 / 推送进度 / 同步 开启|关闭
- 换风格 classic | markdown | immersive | plain
- 状态 / 清空 / 帮助

说明：本界面不接 AI，只读取你微信读书账号已有权限的章节；阅读进度会与微信读书双向同步。"""

WELCOME_TEXT = """欢迎使用微信读书阅读窗口。这里不接 AI，只负责把你的微信读书书架和正文按聊天消息流的方式展示出来。

先点左侧书架，或输入：
打开 书名

输入“帮助”查看全部文字命令。"""


def current_style_value():
    try:
        return current_style(library.STORE)
    except Exception:
        return "classic"


def get_current_book():
    settings = library.STORE.data.setdefault("settings", {})
    saved = settings.get("web_current_book")
    if isinstance(saved, dict) and (saved.get("bookId") or saved.get("title")):
        for key in ("bookId", "title"):
            val = saved.get(key)
            if val:
                try:
                    return weread.resolve_book(str(val))
                except Exception:
                    continue
    # Fallback: latest local WeRead reading progress
    prog = library.STORE.data.get("weread_progress") or {}
    if prog:
        items = sorted(prog.items(), key=lambda kv: int((kv[1] or {}).get("updated_at") or 0), reverse=True)
        for bid, _item in items:
            try:
                return weread.resolve_book(str(bid))
            except Exception:
                continue
    return None


def set_current_book(book):
    settings = library.STORE.data.setdefault("settings", {})
    settings["web_current_book"] = {
        "bookId": book.get("bookId"),
        "title": book.get("title") or "",
    }
    library.STORE.save()


def need_book():
    book = get_current_book()
    if not book:
        raise ToolError("还没有打开书。先输入：打开 书名，或者点左侧书架。")
    return book


def select_book(book_id):
    try:
        book = weread.resolve_book(str(book_id))
        set_current_book(book)
        return {
            "ok": True,
            "currentBook": {"bookId": book.get("bookId"), "title": book.get("title") or ""},
            "renderStyle": current_style_value(),
        }
    except Exception as exc:
        return {
            "ok": False,
            "text": str(exc),
            "errorType": "auth" if _is_auth_error(exc) else "book",
            "renderStyle": current_style_value(),
        }


def _is_auth_error(exc):
    if isinstance(exc, weread.WeReadSessionError):
        return True
    s = str(exc or "")
    return any(h in s for h in ("登录已失效", "登录超时", "Cookie", "errCode -2012", "errCode -2010", "errCode -2013"))


def sync_error_text():
    try:
        failed = []
        for _bid, st in (weread._SYNC_STATUS or {}).items():
            if isinstance(st, dict) and not st.get("ok"):
                failed.append(st)
        if failed:
            failed.sort(key=lambda st: int(st.get("at") or 0), reverse=True)
            return failed[0].get("error") or "微信读书进度同步失败"
    except Exception:
        pass
    return ""


def shelf_payload():
    try:
        books, progress = weread.get_shelf()
        _groups, book_groups = weread.get_shelf_groups()
        warning = weread.shelf_warning()
        warning_type = "auth" if warning and any(h in warning for h in ("登录已失效", "登录超时", "Cookie", "errCode -2012", "errCode -2010", "errCode -2013")) else ("shelf" if warning else "")
        items = []
        for b in books:
            bid = b.get("bookId")
            p = progress.get(bid) or {}
            pct = p.get("progress") or 0
            rt = int(p.get("readUpdateTime") or 0)
            items.append({
                "bookId": bid,
                "title": b.get("title") or "",
                "author": b.get("author") or "",
                "format": (b.get("format") or "").upper(),
                "progress": int(pct) if pct is not None else 0,
                "readUpdateTime": rt,
                "groups": book_groups.get(bid) or [],
            })
        items.sort(key=lambda x: (-x["readUpdateTime"], x["title"]))
        cur = get_current_book()
        return {
            "ok": True,
            "books": items,
            "currentBook": ({"bookId": cur.get("bookId"), "title": cur.get("title") or ""} if cur else None),
            "renderStyle": current_style_value(),
            "warning": warning,
            "warningType": warning_type,
            "syncError": sync_error_text(),
        }
    except Exception as exc:
        auth = _is_auth_error(exc)
        return {
            "ok": False,
            "error": str(exc),
            "errorType": "auth" if auth else "shelf",
            "books": [],
            "currentBook": None,
            "renderStyle": current_style_value(),
            "warning": "",
            "warningType": "",
            "syncError": sync_error_text(),
        }


def _open_book_cmd(name):
    name = (name or "").strip().strip("《》").strip('"').strip("'")
    if not name:
        raise ToolError("请写书名，例如：打开 末日乐园")
    book = weread.resolve_book(name)
    text = weread.tool_weread_open_book({"book": str(book.get("bookId"))})
    set_current_book(book)
    return text


def _notes_cmd(rest):
    kind_map = {
        "划线": "highlights", "highlight": "highlights", "highlights": "highlights",
        "书签": "bookmarks", "bookmark": "bookmarks", "bookmarks": "bookmarks",
        "想法": "thoughts", "thought": "thoughts", "thoughts": "thoughts",
        "全部": "all", "all": "all",
    }
    rest = (rest or "").strip()
    kind = "all"
    query = ""
    if rest:
        parts = rest.split(None, 1)
        if parts[0].lower() in kind_map:
            kind = kind_map[parts[0].lower()]
            query = parts[1] if len(parts) > 1 else ""
        else:
            query = rest
    return weread.tool_weread_notes({
        "book": str(need_book().get("bookId")),
        "kind": kind,
        "query": query,
    })


def _chapter_step_cmd(delta):
    book = need_book()
    reader = weread.get_reader(book)
    chapters = reader.get("chapters") or []
    saved = weread._load_progress(book) or {}
    idx = weread._chapter_index_by_uid(chapters, saved.get("chapterUid")) if saved else None
    if idx is None:
        idx = weread._default_chapter_index(reader)
    target = idx + delta
    if target < 0:
        return "已经是第一章了。"
    if target >= len(chapters):
        return "已经是最后一章了。"
    return weread.tool_weread_goto_chapter({
        "book": str(book.get("bookId")),
        "chapter": str(target + 1),
        "whole_chapter": True,
    })


def _sync_cmd(rest):
    rest = (rest or "").strip().lower()
    book = None
    action = "status"
    if rest in ("拉取", "pull", "拉取进度"):
        action = "pull"
    elif rest in ("推送", "push", "推送进度"):
        action = "push"
    elif rest in ("开启", "on"):
        action = "on"
    elif rest in ("关闭", "off"):
        action = "off"
    elif rest in ("状态", "status", ""):
        action = "status"
    if action in ("pull", "push"):
        book = need_book()
    elif action == "status":
        book = get_current_book()
    args = {"action": action}
    if book:
        args["book"] = str(book.get("bookId"))
    return weread.tool_weread_sync(args)


def _status_cmd():
    lines = []
    book = get_current_book()
    lines.append("当前书：%s" % (book.get("title") if book else "未选择"))
    lines.append("渲染风格：%s" % current_style_value())
    try:
        args = {"action": "status"}
        if book:
            args["book"] = str(book.get("bookId"))
        lines.append(weread.tool_weread_sync(args))
    except Exception as exc:
        lines.append("同步状态：读取失败（%s）" % exc)
    return "\n".join(lines)


def handle_command(raw):
    cmd = re.sub(r"[\u3000]+", " ", (raw or "").strip())
    cmd = re.sub(r"^[/／]+", "", cmd).strip()
    if not cmd:
        raise ToolError("请输入命令。输入“帮助”查看命令。")
    base = {"ok": True, "clear": False}

    if cmd.lower() in ("帮助", "help", "?", "？"):
        return base | {"text": HELP_TEXT}

    if cmd in ("清空", "清空消息", "清空对话"):
        return base | {"text": "", "clear": True}

    if cmd in ("状态", "status"):
        return base | {"text": _status_cmd()}

    m = re.match(r"^(?:书架|我的书架)(?:\s+(.*))?$", cmd)
    if m:
        query = (m.group(1) or "").strip()
        return base | {"text": weread.tool_weread_books({"query": query}) if query else weread.tool_weread_books({})}

    m = re.match(r"^(?:打开|读)\s*(.+)$", cmd)
    if m:
        return base | {"text": _open_book_cmd(m.group(1))}

    if cmd in ("下一页", "下页", "继续", "next"):
        book = need_book()
        return base | {"text": weread.tool_weread_read_page({"book": str(book.get("bookId")), "direction": "next"})}

    if cmd in ("上一页", "上页", "prev"):
        book = need_book()
        return base | {"text": weread.tool_weread_read_page({"book": str(book.get("bookId")), "direction": "prev"})}

    if cmd in ("当前页", "刷新"):
        book = need_book()
        return base | {"text": weread.tool_weread_read_page({"book": str(book.get("bookId")), "direction": "current"})}

    m = re.match(r"^第\s*(\d+)\s*页$", cmd)
    if m:
        book = need_book()
        return base | {"text": weread.tool_weread_read_page({
            "book": str(book.get("bookId")), "page": int(m.group(1)), "direction": "current"
        })}

    m = re.match(r"^(?:跳到\s*)?第\s*(\d+)\s*章$", cmd)
    if m:
        book = need_book()
        return base | {"text": weread.tool_weread_goto_chapter({
            "book": str(book.get("bookId")), "chapter": m.group(1)
        })}

    if cmd == "下一章":
        return base | {"text": _chapter_step_cmd(1)}
    if cmd == "上一章":
        return base | {"text": _chapter_step_cmd(-1)}

    if cmd in ("整章", "整章模式"):
        book = need_book()
        return base | {"text": weread.tool_weread_read_page({
            "book": str(book.get("bookId")), "direction": "current", "whole_chapter": True
        })}

    m = re.match(r"^目录(?:\s+(.*))?$", cmd)
    if m:
        book = need_book()
        args = {"book": str(book.get("bookId"))}
        query = (m.group(1) or "").strip()
        if query:
            args["query"] = query
        return base | {"text": weread.tool_weread_toc(args)}

    m = re.match(r"^(?:搜索|搜|找)\s*(.*)$", cmd)
    if m:
        query = (m.group(1) or "").strip()
        if not query:
            raise ToolError("请在“搜索”后面加上关键词，例如：搜索 林三酒")
        book = need_book()
        return base | {"text": weread.tool_weread_search({
            "book": str(book.get("bookId")), "query": query
        })}

    m = re.match(r"^(笔记|划线|书签|想法)(?:\s+(.*))?$", cmd)
    if m:
        label = m.group(1)
        rest = (m.group(2) or "").strip()
        if label in ("划线", "书签", "想法"):
            rest = label + (" " + rest if rest else "")
        return base | {"text": _notes_cmd(rest)}

    m = re.match(r"^统计(?:\s+(.*))?$", cmd)
    if m:
        arg = (m.group(1) or "").strip()
        if arg in ("全部", "书架", "all"):
            return base | {"text": weread.tool_weread_stats({})}
        book = get_current_book()
        return base | {"text": weread.tool_weread_stats({"book": str(book.get("bookId"))} if book else {})}

    if cmd in ("拉取进度", "拉取"):
        return base | {"text": _sync_cmd("拉取")}
    if cmd in ("推送进度", "推送"):
        return base | {"text": _sync_cmd("推送")}
    m = re.match(r"^同步(?:\s+(.*))?$", cmd)
    if m:
        return base | {"text": _sync_cmd(m.group(1) or "")}

    m = re.match(r"^(?:换风格|风格|渲染风格)\s*(.*)$", cmd)
    if m:
        value = (m.group(1) or "").strip()
        if not value:
            return base | {"text": "当前渲染风格：%s。可用：classic / markdown / immersive / plain" % current_style_value()}
        try:
            style = resolve_style({"render_style": value}, library.STORE)
        except StyleError as exc:
            raise ToolError(str(exc))
        return base | {"text": "已切换渲染风格为：%s（下一页生效；输入“当前页”可立即重新显示当前页）" % style}

    raise ToolError("没听懂这个命令：“%s”。输入“帮助”查看可用命令。" % cmd)


def _strip_book_title(text, title):
    if not text or not title:
        return text
    t = title.strip()
    if not t:
        return text
    esc = re.escape(t)
    s = text
    s = s.replace("在《%s》中搜索" % t, "搜索")
    s = s.replace("《%s》笔记：" % t, "笔记：")
    s = re.sub(r"(?m)^#{1,6}\s*《%s》\s*$" % esc, "", s)
    s = re.sub(r"(?m)^《%s》\s*$" % esc, "", s)
    s = s.replace("《%s》 " % t, "")
    s = s.replace("《%s》" % t, "")
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s


def heartbeat_response(data):
    book = None
    book_id = data.get("bookId")
    try:
        seconds = float(data.get("seconds", 0))
        if book_id:
            book = weread.resolve_book(str(book_id))
        else:
            book = get_current_book()
        if not book:
            raise ToolError("当前没有打开的书")
        reader = weread.get_reader(book)
        if not reader.get("token"):
            reader = weread.get_reader(book, force=True)
        result = weread.report_reading_time(book, reader, seconds)
        return {"ok": True, "rt": result.get("rt", 0), "syncError": sync_error_text()}
    except Exception as exc:
        err_type = "auth" if _is_auth_error(exc) else "sync"
        try:
            bid = str(book.get("bookId")) if book else (str(book_id) if book_id else "")
            if bid:
                weread._SYNC_STATUS[bid] = {"ok": False, "at": int(time.time()), "error": str(exc)}
        except Exception:
            pass
        return {
            "ok": False,
            "error": str(exc),
            "errorType": err_type,
            "syncError": sync_error_text(),
        }


def command_response(raw):
    try:
        result = handle_command(raw)
        book = get_current_book()
        if result.get("text") and book:
            result["text"] = _strip_book_title(result["text"], book.get("title") or "")
        result["renderStyle"] = current_style_value()
        result["currentBook"] = ({"bookId": book.get("bookId"), "title": book.get("title") or ""} if book else None)
        result.setdefault("syncError", sync_error_text())
        return result
    except ToolError as exc:
        book = get_current_book()
        err_text = str(exc)
        if book:
            err_text = _strip_book_title(err_text, book.get("title") or "")
        if _is_auth_error(exc):
            err_type = "auth"
        elif re.search(r"(同步|拉取|推送)", str(raw or "")) or re.search(r"(进度同步|同步失败|推送失败|拉取失败)", err_text):
            err_type = "sync"
        else:
            err_type = "command"
        return {
            "ok": False,
            "text": err_text,
            "errorType": err_type,
            "clear": False,
            "renderStyle": current_style_value(),
            "currentBook": ({"bookId": book.get("bookId"), "title": book.get("title") or ""} if book else None),
            "syncError": sync_error_text(),
        }
    except Exception as exc:
        book = get_current_book()
        err_type = "auth" if _is_auth_error(exc) else ("sync" if re.search(r"(同步|拉取|推送)", str(raw or "")) else "command")
        return {
            "ok": False,
            "text": "执行命令时出错：%s" % exc,
            "errorType": err_type,
            "clear": False,
            "renderStyle": current_style_value(),
            "currentBook": ({"bookId": book.get("bookId"), "title": book.get("title") or ""} if book else None),
            "syncError": sync_error_text(),
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "WeReadLocalReader/1.0"

    def log_message(self, fmt, *args):
        # Keep startup logs quiet; errors still go to stderr via send_error paths.
        pass

    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, content_type):
        try:
            data = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/shelf":
            self._send_json(shelf_payload())
            return
        if path in ("/", "/index.html"):
            self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            return
        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            target = (STATIC_DIR / rel).resolve()
            if STATIC_DIR.resolve() not in target.parents:
                self.send_error(403)
                return
            ctype = {
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
                ".html": "text/html; charset=utf-8",
            }.get(target.suffix.lower(), "application/octet-stream")
            self._send_file(target, ctype)
            return
        self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/api/command", "/api/select", "/api/heartbeat"):
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json({"ok": False, "text": "请求格式错误：%s" % exc, "clear": False})
            return
        if parsed.path == "/api/select":
            self._send_json(select_book(data.get("bookId", "")))
            return
        if parsed.path == "/api/heartbeat":
            self._send_json(heartbeat_response(data))
            return
        self._send_json(command_response(data.get("command", "")))


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("WeRead reader web listening on http://%s:%d" % (HOST, PORT), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()