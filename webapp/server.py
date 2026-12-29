#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local web reading UI for WeRead, reusing ebook-mcp backend.

No AI/LLM calls. Only serves a local chat-style frontend and command API on
127.0.0.1, using the existing ~/.config/ebook-mcp cookie/cache/progress.
"""
import importlib.util
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
sys.path.insert(0, str(PROJECT_ROOT))

import library
import weread
from library import ToolError
from book_model import DEFAULT_PAGE_CHARS, clamp_size, effective_toc, format_page, section_for_page
from render_style import (
    STYLE_IMMERSIVE, STYLE_MARKDOWN, STYLE_PLAIN,
    StyleError, current_style, normalize_style, resolve_style, strip_title_prefix,
)

library.init_store()

_mcp_spec = importlib.util.spec_from_file_location("ebook_mcp_server", str(PROJECT_ROOT / "server.py"))
MCP = importlib.util.module_from_spec(_mcp_spec)
_mcp_spec.loader.exec_module(MCP)

HOST = os.environ.get("EBOOK_READER_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("EBOOK_READER_WEB_PORT", "8765"))
STATIC_DIR = ROOT / "static"
IMPORT_DIR = os.path.expanduser(os.environ.get("EBOOK_IMPORT_DIR", "~/Books"))
IMPORT_EXTS = {".txt", ".epub", ".md", ".markdown", ".html", ".htm"}

HELP_TEXT = """可用文字命令：
- 书架 [关键词]：列出书架（本地 + 微信读书）
- 打开 书名 / 读 书名：打开一本书（也可用 本地:书名 / 微信:书名 指定来源，或点左侧书架）
- 导入 /路径/到/书.epub：导入本地图书（txt/epub/md/html）到书库
- 下一页 / 继续 / 上一页
- 第N页：当前章第 N 页
- 第N章 / 下一章 / 上一章（下一章、上一章返回整章内容）
- 整章 / 当前页
- 目录 [关键词]
- 搜索 关键词 / 搜 关键词
- 笔记 [划线|书签|想法] [关键词]（仅微信读书）
- 统计 [全部]
- 同步 / 同步 拉取 / 同步 推送 / 拉取进度 / 推送进度 / 同步 开启|关闭（仅微信读书）
- 换风格 classic | markdown | immersive | plain
- 状态 / 清空 / 帮助

说明：本界面不接 AI；微信读书只读取账号已有权限的章节，本地图书只保存在本机。"""

WELCOME_TEXT = """欢迎使用本地阅读窗口。这里不接 AI，只负责把本地图书和微信读书书架按聊天消息流的方式展示出来。

点左侧书架，或输入：
打开 书名
导入 /路径/到/书.epub

输入“帮助”查看全部文字命令。"""


def current_style_value():
    try:
        return current_style(library.STORE)
    except Exception:
        return "classic"


def _tag_book(book, source="weread"):
    out = dict(book or {})
    out["source"] = source
    bid = str(out.get("bookId") or "")
    out["threadKey"] = ("local:" + bid) if source == "local" else bid
    return out


def _local_entry_from_path(path):
    rp = os.path.realpath(os.path.expanduser(str(path)))
    if not os.path.isfile(rp):
        raise ToolError("找不到本地文件：%s" % path)
    book = library.load_book_file(rp)
    return {
        "bookId": book.id,
        "path": rp,
        "title": book.title,
        "author": book.author,
        "format": book.fmt,
    }


def _local_entry_from_scan(entry):
    meta = library.get_meta(entry)
    return {
        "bookId": entry["id"],
        "path": entry["path"],
        "title": meta.get("title") or Path(entry["path"]).stem,
        "author": meta.get("author") or "",
        "format": entry.get("format") or Path(entry["path"]).suffix.lstrip("."),
    }


def _local_entries():
    out = []
    for entry in library.scan_books():
        try:
            out.append(_local_entry_from_scan(entry))
        except Exception:
            continue
    return out


def _find_local_by_id(book_id):
    bid = str(book_id or "").strip()
    if bid.startswith("local:"):
        bid = bid[6:]
    low = bid.lower()
    entries = _local_entries()
    exact = [e for e in entries if e["bookId"].lower() == low]
    if len(exact) == 1:
        return exact[0]
    if len(low) >= 4:
        prefix = [e for e in entries if e["bookId"].lower().startswith(low)]
        if len(prefix) == 1:
            return prefix[0]
    if not low:
        return None
    hits = [e for e in entries if low in e.get("title", "").lower() or low in Path(e["path"]).stem.lower()]
    if len(hits) == 1:
        return hits[0]
    return None


def _local_progress_info(entry):
    bid = entry["bookId"]
    saved = library.STORE.data.get("progress", {}).get(bid) or {}
    pct = 0
    if saved:
        try:
            book = library.load_book_file(entry["path"])
            size = clamp_size(saved.get("page_size") or DEFAULT_PAGE_CHARS)
            pages, _starts = book.paginate(size)
            total = len(pages)
            if total:
                pct = int(round(int(saved.get("page") or 1) / float(total) * 100))
                pct = max(0, min(100, pct))
        except Exception:
            pct = 0
    return pct, int(saved.get("updated_at") or 0)


def _resolve_local_book(param):
    param = (param or "").strip().strip("《》").strip('"').strip("'")
    if not param:
        raise ToolError("请写书名或本地文件路径")
    p = Path(os.path.expanduser(param))
    if p.is_file():
        return _local_entry_from_path(str(p))
    entries = _local_entries()
    low = param.lower()
    exact = []
    hits = []
    for e in entries:
        names = [
            e.get("title", "").lower(),
            (e.get("author") or "").lower(),
            Path(e["path"]).stem.lower(),
            Path(e["path"]).name.lower(),
            e["bookId"].lower(),
        ]
        if low in names:
            exact.append(e)
        elif low in " ".join(names):
            hits.append(e)
    if len(exact) == 1:
        return exact[0]
    if len(hits) == 1:
        return hits[0]
    cands = exact or hits
    if len(cands) > 1:
        raise ToolError(
            "本地书架里“%s”匹配到多本书：%s。请用编号或更完整的书名。"
            % (param, "；".join("[%s] 《%s》" % (e["bookId"], e["title"]) for e in cands[:8]))
        )
    raise ToolError("本地书架里没有找到《%s》。可以用“导入 路径”添加本地图书。" % param)


def _match_weread_candidates(param, books):
    low = (param or "").lower()
    exact = []
    hits = []
    for b in books:
        names = [
            (b.get("title") or "").lower(),
            (b.get("author") or "").lower(),
            str(b.get("bookId") or "").lower(),
        ]
        if low in names:
            exact.append(b)
        elif low in " ".join(names):
            hits.append(b)
    return exact, hits


def _book_label(book):
    src = "本地" if book.get("source") == "local" else "微信"
    return "[%s:%s] 《%s》" % (src, book.get("bookId"), book.get("title") or "")


def resolve_any_book(param):
    param = (param or "").strip().strip("《》").strip('"').strip("'")
    if not param:
        raise ToolError("请写书名，例如：打开 末日乐园")
    source = None
    raw = param
    low = raw.lower()
    for prefix in ("本地:", "本地：", "local:"):
        if low.startswith(prefix):
            source = "local"
            param = raw[len(prefix):].strip()
            break
    if source is None:
        for prefix in ("微信:", "微信：", "微信读书:", "微信读书：", "weread:"):
            if low.startswith(prefix):
                source = "weread"
                param = raw[len(prefix):].strip()
                break
    if source == "local":
        return _tag_book(_resolve_local_book(param), "local")
    if source == "weread":
        return _tag_book(weread.resolve_book(param), "weread")

    p = Path(os.path.expanduser(param))
    if p.is_file():
        return _tag_book(_local_entry_from_path(str(p)), "local")

    local_entries = _local_entries()
    low_p = param.lower()
    local_exact = []
    local_hits = []
    for e in local_entries:
        names = [
            e.get("title", "").lower(),
            (e.get("author") or "").lower(),
            Path(e["path"]).stem.lower(),
            e["bookId"].lower(),
        ]
        if low_p in names:
            local_exact.append(e)
        elif low_p in " ".join(names):
            local_hits.append(e)
    wbooks = []
    weread_error = ""
    try:
        wbooks, _progress = weread.get_shelf()
    except Exception as exc:
        weread_error = str(exc)
    wexact, whits = _match_weread_candidates(param, wbooks)
    exact = [_tag_book(e, "local") for e in local_exact] + [_tag_book(b, "weread") for b in wexact]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ToolError(
            "“%s”匹配到多本书：%s。请用“本地:书名”或“微信:书名”指定来源。"
            % (param, "；".join(_book_label(b) for b in exact[:8]))
        )
    hits = [_tag_book(e, "local") for e in local_hits] + [_tag_book(b, "weread") for b in whits]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise ToolError(
            "“%s”匹配到多本书：%s。请用更完整的书名或指定来源。"
            % (param, "；".join(_book_label(b) for b in hits[:8]))
        )
    if not local_entries and not wbooks:
        if weread_error:
            raise ToolError("没有找到《%s》，微信读书书架暂不可用：%s" % (param, weread_error))
        raise ToolError("没有找到《%s》。可以先用“导入 路径”导入本地图书。" % param)
    sample_parts = []
    for e in local_entries[:4]:
        sample_parts.append("[本地:%s] 《%s》" % (e["bookId"], e["title"]))
    for b in wbooks[:4]:
        sample_parts.append("[微信:%s] 《%s》" % (b.get("bookId"), b.get("title") or ""))
    raise ToolError(
        "没有找到《%s》。当前书架示例：%s……可用“书架”查看全部。"
        % (param, "；".join(sample_parts))
    )


def get_current_book():
    settings = library.STORE.data.setdefault("settings", {})
    saved = settings.get("web_current_book")
    if isinstance(saved, dict) and (saved.get("bookId") or saved.get("title")):
        source = saved.get("source") or "weread"
        if source == "local":
            path = saved.get("path")
            if path and os.path.isfile(path):
                try:
                    return _tag_book(_local_entry_from_path(path), "local")
                except Exception:
                    pass
            bid = saved.get("bookId")
            if bid:
                entry = _find_local_by_id(bid)
                if entry:
                    return _tag_book(entry, "local")
        else:
            for key in ("bookId", "title"):
                val = saved.get(key)
                if val:
                    try:
                        return _tag_book(weread.resolve_book(str(val)), "weread")
                    except Exception:
                        continue
    prog = library.STORE.data.get("weread_progress") or {}
    if prog:
        items = sorted(prog.items(), key=lambda kv: int((kv[1] or {}).get("updated_at") or 0), reverse=True)
        for bid, _item in items:
            try:
                return _tag_book(weread.resolve_book(str(bid)), "weread")
            except Exception:
                continue
    lprog = library.STORE.data.get("progress") or {}
    if lprog:
        items = sorted(lprog.items(), key=lambda kv: int((kv[1] or {}).get("updated_at") or 0), reverse=True)
        for bid, _item in items:
            entry = _find_local_by_id(bid)
            if entry:
                return _tag_book(entry, "local")
    return None


def set_current_book(book):
    settings = library.STORE.data.setdefault("settings", {})
    source = book.get("source") or "weread"
    settings["web_current_book"] = {
        "source": source,
        "bookId": book.get("bookId"),
        "title": book.get("title") or "",
        "path": book.get("path") or "",
        "threadKey": book.get("threadKey") or (("local:" + str(book.get("bookId"))) if source == "local" else str(book.get("bookId"))),
    }
    library.STORE.save()


def need_book():
    book = get_current_book()
    if not book:
        raise ToolError("还没有打开书。先输入：打开 书名，或者点左侧书架。")
    return book


def select_book(book_id, source=None):
    try:
        bid = str(book_id or "").strip()
        src = str(source or "").strip().lower()
        if not src and bid.startswith("local:"):
            src = "local"
            bid = bid[6:]
        if src in ("local", "本地"):
            entry = _find_local_by_id(bid)
            if not entry:
                raise ToolError("本地书架里没有这本书。")
            book = _tag_book(entry, "local")
        else:
            book = _tag_book(weread.resolve_book(bid), "weread")
        set_current_book(book)
        return {
            "ok": True,
            "currentBook": book,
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
    items = []
    local_count = 0
    weread_count = 0
    warning = ""
    warning_type = ""
    local_error = ""
    try:
        for e in _local_entries():
            pct, updated_at = _local_progress_info(e)
            local_count += 1
            items.append({
                "bookId": e["bookId"],
                "source": "local",
                "threadKey": "local:" + e["bookId"],
                "title": e.get("title") or "",
                "author": e.get("author") or "",
                "format": library.fmt_display(e.get("format") or "txt"),
                "progress": pct,
                "readUpdateTime": updated_at,
                "groups": [],
            })
    except Exception as exc:
        local_error = str(exc)
    try:
        books, progress = weread.get_shelf()
        _groups, book_groups = weread.get_shelf_groups()
        w_warning = weread.shelf_warning()
        if w_warning:
            warning = w_warning
            warning_type = "auth" if any(h in w_warning for h in ("登录已失效", "登录超时", "Cookie", "errCode -2012", "errCode -2010", "errCode -2013")) else "shelf"
        for b in books:
            bid = b.get("bookId")
            p = progress.get(bid) or {}
            pct = p.get("progress") or 0
            rt = int(p.get("readUpdateTime") or 0)
            weread_count += 1
            items.append({
                "bookId": bid,
                "source": "weread",
                "threadKey": str(bid),
                "title": b.get("title") or "",
                "author": b.get("author") or "",
                "format": (b.get("format") or "").upper(),
                "progress": int(pct) if pct is not None else 0,
                "readUpdateTime": rt,
                "groups": book_groups.get(bid) or [],
            })
    except Exception as exc:
        if not warning:
            warning = str(exc)
            warning_type = "auth" if _is_auth_error(exc) else "shelf"
    if not warning and local_error:
        warning = local_error
        warning_type = "shelf"
    items.sort(key=lambda x: (-int(x.get("readUpdateTime") or 0), x.get("title") or ""))
    cur = get_current_book()
    return {
        "ok": True,
        "books": items,
        "currentBook": cur,
        "renderStyle": current_style_value(),
        "warning": warning,
        "warningType": warning_type,
        "syncError": sync_error_text(),
        "localCount": local_count,
        "wereadCount": weread_count,
    }


def _open_book_cmd(name):
    name = (name or "").strip().strip("《》").strip('"').strip("'")
    if not name:
        raise ToolError("请写书名，例如：打开 末日乐园")
    book = resolve_any_book(name)
    if book.get("source") == "local":
        text = MCP.tool_open_book({"book": book.get("path")})
    else:
        text = weread.tool_weread_open_book({"book": str(book.get("bookId"))})
    set_current_book(book)
    return text


def _read_current_cmd(extra):
    book = need_book()
    args = {"book": book["path"] if book.get("source") == "local" else str(book.get("bookId"))}
    if extra:
        args.update(extra)
    if book.get("source") == "local":
        return MCP.tool_read_page(args)
    return weread.tool_weread_read_page(args)


def _goto_current_cmd(extra):
    book = need_book()
    args = {"book": book["path"] if book.get("source") == "local" else str(book.get("bookId"))}
    if extra:
        args.update(extra)
    if book.get("source") == "local":
        return MCP.tool_goto_chapter(args)
    return weread.tool_weread_goto_chapter(args)


def _search_current_cmd(query):
    book = need_book()
    args = {"book": book["path"] if book.get("source") == "local" else str(book.get("bookId")), "query": query}
    if book.get("source") == "local":
        return MCP.tool_search_book(args)
    return weread.tool_weread_search(args)


def _local_toc_text(book_entry, query):
    book = library.load_book_file(book_entry["path"])
    saved = library.STORE.data.get("progress", {}).get(book.id) or {}
    size = clamp_size(saved.get("page_size") or DEFAULT_PAGE_CHARS)
    _pages, starts = book.paginate(size)
    toc = effective_toc(book)
    q = (query or "").strip().lower()
    lines = []
    shown = 0
    for i, e in enumerate(toc, 1):
        title = e.get("title") or ""
        if q and q not in title.lower():
            continue
        pg = starts.get(e["section"])
        if pg is None:
            continue
        indent = "  " * max(0, min(6, int(e.get("depth", 1)) - 1))
        lines.append("%d. %s%s —— 第 %d 页" % (i, indent, title, pg))
        shown += 1
        if shown >= 300:
            lines.append("……目录过长，仅显示前 300 项")
            break
    header = "目录（共 %d 项%s）" % (len(toc), ("，含“%s”的 %d 项" % (query, shown)) if q else "")
    if not lines:
        return header + "\n（本书没有目录信息）"
    lines.append("用 第N章 / 下一章 跳转，或用 第N页 翻页。")
    return header + "\n" + "\n".join(lines)


def _toc_current_cmd(query):
    book = need_book()
    if book.get("source") == "local":
        return _local_toc_text(book, query)
    args = {"book": str(book.get("bookId"))}
    if query:
        args["query"] = query
    return weread.tool_weread_toc(args)


def _local_stats_text(book_entry):
    book = library.load_book_file(book_entry["path"])
    saved = library.STORE.data.get("progress", {}).get(book.id) or {}
    size = clamp_size(saved.get("page_size") or DEFAULT_PAGE_CHARS)
    pages, _starts = book.paginate(size)
    total = len(pages)
    cur = int(saved.get("page") or 1)
    cur = max(1, min(total, cur)) if total else 1
    pct = int(round(cur / float(total) * 100)) if total else 0
    return "\n".join([
        "本地图书阅读信息",
        "格式：%s · 共 %d 页 · 当前第 %d 页（%d%%）· 每页 %d 字" % (library.fmt_display(book.fmt), total, cur, pct, size),
        "目录：%d 项" % len(effective_toc(book)),
        "文件：%s" % book.path,
    ])


def _stats_current_cmd(arg):
    arg = (arg or "").strip()
    if arg in ("全部", "书架", "all"):
        local_count = len(_local_entries())
        try:
            wtext = weread.tool_weread_stats({})
        except Exception as exc:
            wtext = "微信读书统计暂不可用：%s" % exc
        return "本地图书：%d 本\n%s" % (local_count, wtext)
    book = get_current_book()
    if book and book.get("source") == "local":
        return _local_stats_text(book)
    if book:
        return weread.tool_weread_stats({"book": str(book.get("bookId"))})
    return _stats_current_cmd("全部")


def _shelf_cmd(query):
    data = shelf_payload()
    books = data.get("books") or []
    q = (query or "").strip().lower()
    rows = []
    for b in books:
        hay = " ".join([b.get("title") or "", b.get("author") or "", str(b.get("bookId") or "")]).lower()
        if q and q not in hay:
            continue
        src = "本地" if b.get("source") == "local" else "微信"
        author_txt = " · %s" % b.get("author") if b.get("author") else ""
        pct = b.get("progress") or 0
        prog_txt = " · 已读完" if pct >= 100 else (" · 已读 %d%%" % int(pct) if pct > 0 else " · 未读")
        rows.append("[%s:%s] 《%s》%s · %s%s" % (src, b.get("bookId"), b.get("title") or "", author_txt, b.get("format") or "", prog_txt))
    lines = ["书架：共 %d 本（本地 %d · 微信读书 %d）" % (len(rows), data.get("localCount", 0), data.get("wereadCount", 0))]
    if q:
        lines[0] += "（筛选关键词“%s”）" % query
    if data.get("warning"):
        lines.append("（提示：%s）" % data.get("warning"))
    if not rows:
        lines.append("没有匹配的书籍。")
    else:
        lines.extend(rows[:200])
        if len(rows) > 200:
            lines.append("……还有 %d 本未显示，可用关键词筛选。" % (len(rows) - 200))
    lines.append("点左侧书架，或输入：打开 书名 / 本地:书名 / 微信:书名")
    return "\n".join(lines)


def import_book_bytes(filename, data):
    name = os.path.basename(str(filename or "").replace("\\", "/")).strip()
    if not name:
        raise ToolError("缺少文件名")
    ext = Path(name).suffix.lower()
    if ext not in IMPORT_EXTS:
        raise ToolError("暂只支持 txt / epub / md / html 文件（PDF/MOBI 请先转换后再导入）")
    if not data:
        raise ToolError("文件内容为空")
    os.makedirs(IMPORT_DIR, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip().strip(".") or ("book" + ext)
    if not safe.lower().endswith(ext):
        safe += ext
    dest = Path(IMPORT_DIR) / safe
    if dest.exists():
        try:
            same = dest.read_bytes() == data
        except Exception:
            same = False
        if same:
            entry = _local_entry_from_path(str(dest))
            return {"skipped": True, "path": str(dest), "bookId": entry["bookId"], "title": entry["title"]}
        stem = dest.stem
        i = 2
        while True:
            cand = Path(IMPORT_DIR) / ("%s-%d%s" % (stem, i, ext))
            if not cand.exists():
                dest = cand
                break
            i += 1
    tmp = Path(str(dest) + ".tmp")
    tmp.write_bytes(data)
    os.replace(str(tmp), str(dest))
    entry = _local_entry_from_path(str(dest))
    return {"skipped": False, "path": str(dest), "bookId": entry["bookId"], "title": entry["title"]}


def _import_path_cmd(path_value):
    path_value = (path_value or "").strip().strip('"').strip("'")
    p = Path(os.path.expanduser(path_value))
    if not p.is_file():
        raise ToolError("找不到文件：%s" % path_value)
    if p.suffix.lower() not in IMPORT_EXTS:
        raise ToolError("暂只支持 txt / epub / md / html 文件（PDF/MOBI 请先转换后再导入）")
    res = import_book_bytes(p.name, p.read_bytes())
    if res.get("skipped"):
        return "跳过导入：%s（文件已存在且内容相同，位置：%s）" % (res.get("title"), res.get("path"))
    return "已导入本地图书：%s\n保存位置：%s\n编号：%s" % (res.get("title"), res.get("path"), res.get("bookId"))


def _notes_cmd(rest):
    book = need_book()
    if book.get("source") == "local":
        return "本地图书暂无划线/笔记功能（当前仅微信读书支持）。"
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
        "book": str(book.get("bookId")),
        "kind": kind,
        "query": query,
    })


def _chapter_step_cmd(delta):
    book = need_book()
    if book.get("source") == "local":
        return MCP.tool_read_page({
            "book": book.get("path"),
            "direction": "next" if delta > 0 else "prev",
            "whole_chapter": True,
        })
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
    book = None
    if action in ("pull", "push"):
        book = need_book()
    elif action == "status":
        book = get_current_book()
    if action in ("on", "off"):
        return weread.tool_weread_sync({"action": action})
    if book and book.get("source") == "local" and action in ("status", "pull", "push"):
        return "本地图书使用本地进度，不参与微信读书进度同步。"
    args = {"action": action}
    if book:
        args["book"] = str(book.get("bookId"))
    return weread.tool_weread_sync(args)


def _status_cmd():
    lines = []
    book = get_current_book()
    if book and book.get("source") == "local":
        source = "本地图书"
    elif book:
        source = "微信读书"
    else:
        source = "未选择"
    lines.append("当前书来源：%s" % source)
    lines.append("渲染风格：%s" % current_style_value())
    if book and book.get("source") == "local":
        lines.append("本地图书进度只保存在本机，不参与微信读书同步。")
    else:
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
        return base | {"text": _shelf_cmd((m.group(1) or "").strip())}

    m = re.match(r"^(?:导入|import)\s+(.+)$", cmd, re.I)
    if m:
        return base | {"text": _import_path_cmd(m.group(1))}

    m = re.match(r"^(?:打开|读)\s*(.+)$", cmd)
    if m:
        return base | {"text": _open_book_cmd(m.group(1))}

    if cmd in ("下一页", "下页", "继续", "next"):
        return base | {"text": _read_current_cmd({"direction": "next"})}

    if cmd in ("上一页", "上页", "prev"):
        return base | {"text": _read_current_cmd({"direction": "prev"})}

    if cmd in ("当前页", "刷新"):
        return base | {"text": _read_current_cmd({"direction": "current"})}

    m = re.match(r"^第\s*(\d+)\s*页$", cmd)
    if m:
        return base | {"text": _read_current_cmd({"page": int(m.group(1)), "direction": "current"})}

    m = re.match(r"^(?:跳到\s*)?第\s*(\d+)\s*章$", cmd)
    if m:
        return base | {"text": _goto_current_cmd({"chapter": m.group(1)})}

    if cmd == "下一章":
        return base | {"text": _chapter_step_cmd(1)}
    if cmd == "上一章":
        return base | {"text": _chapter_step_cmd(-1)}

    if cmd in ("整章", "整章模式"):
        return base | {"text": _read_current_cmd({"direction": "current", "whole_chapter": True})}

    m = re.match(r"^目录(?:\s+(.*))?$", cmd)
    if m:
        return base | {"text": _toc_current_cmd((m.group(1) or "").strip())}

    m = re.match(r"^(?:搜索|搜|找)\s*(.*)$", cmd)
    if m:
        query = (m.group(1) or "").strip()
        if not query:
            raise ToolError("请在“搜索”后面加上关键词，例如：搜索 林三酒")
        return base | {"text": _search_current_cmd(query)}

    m = re.match(r"^(笔记|划线|书签|想法)(?:\s+(.*))?$", cmd)
    if m:
        label = m.group(1)
        rest = (m.group(2) or "").strip()
        if label in ("划线", "书签", "想法"):
            rest = label + (" " + rest if rest else "")
        return base | {"text": _notes_cmd(rest)}

    m = re.match(r"^统计(?:\s+(.*))?$", cmd)
    if m:
        return base | {"text": _stats_current_cmd(m.group(1) or "")}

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
    s = s.replace("在《%s》中找到" % t, "找到")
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
        if book_id and str(book_id).startswith("local:"):
            return {"ok": True, "rt": 0, "skipped": True, "syncError": sync_error_text()}
        seconds = float(data.get("seconds", 0))
        if book_id:
            book = _tag_book(weread.resolve_book(str(book_id)), "weread")
        else:
            book = get_current_book()
        if not book:
            raise ToolError("当前没有打开的书")
        if book.get("source") == "local":
            return {"ok": True, "rt": 0, "skipped": True, "syncError": sync_error_text()}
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


def _is_reading_command(raw):
    cmd = re.sub(r"[\u3000]+", " ", (raw or "").strip())
    cmd = re.sub(r"^[/／]+", "", cmd).strip()
    if not cmd:
        return False
    if re.match(r"^(?:[lL]?[oO]?[aA]?[dD]?\s*)?(?:打开|读)(?:\s|$)", cmd):
        return True
    if cmd in ("下一页", "下页", "继续", "next", "上一页", "上页", "prev", "当前页", "刷新", "整章", "整章模式", "下一章", "上一章"):
        return True
    if re.match(r"^(?:跳到\s*)?第\s*\d+\s*[章页]$", cmd):
        return True
    return False


def command_response(raw):
    try:
        result = handle_command(raw)
        book = get_current_book()
        if result.get("text") and book:
            result["text"] = _strip_book_title(result["text"], book.get("title") or "")
        result["renderStyle"] = current_style_value()
        result["currentBook"] = book if book else None
        result["cached"] = False
        if book and book.get("source") == "weread" and _is_reading_command(raw):
            try:
                saved = weread._load_progress(book) or {}
                uid = saved.get("chapterUid")
                if uid is not None:
                    result["cached"] = bool(weread.chapter_is_cached(str(book.get("bookId")), uid))
            except Exception:
                pass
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
            "currentBook": book if book else None,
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
            "currentBook": book if book else None,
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
        if parsed.path not in ("/api/command", "/api/select", "/api/heartbeat", "/api/import"):
            self.send_error(404)
            return
        if parsed.path == "/api/import":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 200 * 1024 * 1024:
                    raise ToolError("文件太大（最多 200MB）")
                raw = self.rfile.read(length) if length else b""
                filename = unquote(self.headers.get("X-Filename") or "")
                res = import_book_bytes(filename, raw)
                res["ok"] = True
                self._send_json(res)
            except Exception as exc:
                self._send_json({"ok": False, "text": str(exc), "errorType": "import"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json({"ok": False, "text": "请求格式错误：%s" % exc, "clear": False})
            return
        if parsed.path == "/api/select":
            self._send_json(select_book(data.get("bookId", ""), data.get("source")))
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