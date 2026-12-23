#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ebook-reader MCP server: turn the AI chat window into a local ebook reader.

Zero dependencies (Python 3.9+ stdlib only), JSON-RPC 2.0 over stdio.
"""
import json
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import library
import weread
from book_model import (
    DEFAULT_PAGE_CHARS, MAX_PAGE_CHARS, MIN_PAGE_CHARS,
    clamp_size, effective_toc, format_page, section_for_page,
)
from library import ToolError
from render_style import (
    STYLE_IMMERSIVE, STYLE_MARKDOWN, STYLE_PLAIN, resolve_style as resolve_render_style,
)

SERVER_NAME = "ebook-reader"
VERSION = "1.0.0"
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]

INSTRUCTIONS = (
    "本地电子书 + 微信读书阅读器。用户阅读时，把 open_book / read_page / goto_chapter "
    "或 weread_open_book / weread_read_page / weread_goto_chapter 返回的"
    "正文原样展示在聊天里（保留书眉、分隔线和换行），不要总结、翻译、改写或省略；"
    "用户说“下一页/继续”就调用 read_page 或 weread_read_page(direction=\"next\")，"
    "说“上一页”用 direction=\"prev\"，说“第 N 页”用 page=N（页码从 1 开始）；"
    "用户说“整章/把整章放出来”时给阅读工具传 whole_chapter=true；"
    "用户说换渲染风格（Markdown/沉浸/纯文本/经典）时给阅读工具传 render_style=markdown/immersive/plain/classic，不传沿用上次选择的风格；"
    "用户说“我的书架/最近在读”时用 unified_shelf（本地 + 微信读书合并）；"
"查找微信读书里的句子用 weread_search，查看划线和想法用 weread_notes；"
            "看阅读数据用 weread_stats，导出笔记用 weread_export_notes；"
            "不要在回复中输出 Cookie。"
)


def log(msg):
    try:
        sys.stderr.write("[ebook-reader] " + msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Argument helpers
# ---------------------------------------------------------------------------

def need_str(args, key):
    v = args.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ToolError("缺少参数 %s" % key)
    return v.strip()


def opt_int(args, key):
    v = args.get(key)
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ToolError("参数 %s 需要是整数，收到：%r" % (key, v))


def requested_size(args, saved):
    if args.get("page_size") not in (None, ""):
        return clamp_size(opt_int(args, "page_size"))
    if saved.get("page_size") is not None:
        return clamp_size(saved.get("page_size"))
    return DEFAULT_PAGE_CHARS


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
    except Exception as exc:
        raise ToolError(str(exc))


def _style_sep(style):
    if style == STYLE_MARKDOWN:
        return "---"
    if style == STYLE_PLAIN:
        return ""
    return "─" * 24


def _format_whole_section(book, si, style="classic"):
    sec = book.sections[si]
    title = (sec.title or "").strip()
    blocks = sec.blocks or ["（本节没有可显示的文本内容）"]
    body = "\n\n".join(blocks)
    words = sum(len(b) for b in blocks)
    if style == STYLE_MARKDOWN:
        lines = ["## 《%s》" % book.title]
        meta = "> **第 %d/%d 章 · 整章**" % (si + 1, len(book.sections))
        if title:
            meta += " · *%s*" % title
        lines += ["", meta, "", "---", "", body, "", "---", "", "*整章 · 约 %d 字*" % words]
        return "\n".join(lines)
    if style == STYLE_IMMERSIVE:
        lines = []
        if title:
            lines += [title, ""]
        lines += [body, "", "（整章 · 约 %d 字）" % words]
        return "\n".join(lines)
    if style == STYLE_PLAIN:
        head = "《%s》 第 %d/%d 章 · 整章" % (book.title, si + 1, len(book.sections))
        if title:
            head += " · " + title
        return "\n".join([head, "", body, "", "（整章 · 约 %d 字）" % words])
    if title and not body.startswith("【"):
        body = "【%s】\n%s" % (title, body)
    head = "《%s》 第 %d/%d 章 · 整章" % (book.title, si + 1, len(book.sections))
    if title:
        head += " · " + title
    sep = "─" * 24
    footer = "──── 整章 · 约 %d 字 ────" % words
    return "\n".join([head, sep, body, sep, footer])


def flip_page(args, save=True):
    book = library.resolve_book(need_str(args, "book"))
    style = _resolve_style(args)
    saved = library.STORE.data["progress"].get(book.id, {})
    saved_size = clamp_size(saved.get("page_size") or DEFAULT_PAGE_CHARS)
    size = requested_size(args, saved)
    pages, starts = book.paginate(size)
    total = len(pages)
    cur = int(saved.get("page", 1))
    if saved.get("page") and size != saved_size:
        old_pages, _ = book.paginate(saved_size)
        if old_pages:
            cur = int(round((cur - 1) / float(max(1, len(old_pages))) * total)) + 1
    direction = str(args.get("direction") or "current").strip().lower()
    if direction in ("下一页", "下页", "next", "forward"):
        direction = "next"
    elif direction in ("上一页", "上页", "prev", "previous", "back"):
        direction = "prev"
    elif direction in ("当前", "current", ""):
        direction = "current"
    else:
        raise ToolError("direction 只能是 current / next / prev")
    page_arg = opt_int(args, "page")
    if _want_whole_chapter(args):
        base_page = page_arg if page_arg is not None else cur
        base_page = max(1, min(total, base_page))
        si = section_for_page(starts, base_page)
        if si is None:
            si = 0
        note = ""
        if page_arg is None and direction == "next":
            if si + 1 < len(book.sections):
                si += 1
                base_page = starts.get(si, 1)
            else:
                note = "（已经是最后一章）"
        elif page_arg is None and direction == "prev":
            if si > 0:
                si -= 1
                base_page = starts.get(si, 1)
            else:
                note = "（已经是第一章）"
        if save:
            library.save_progress(book, base_page, size)
        out = _format_whole_section(book, si, style)
        if note:
            out += "\n" + note
        return book, size, pages, starts, base_page, out
    if page_arg is not None:
        cur = page_arg
    if direction == "next":
        cur += 1
    elif direction == "prev":
        cur -= 1
    note = ""
    if cur < 1:
        cur = 1
        if direction == "prev":
            note = "（已经是第一页）"
    if cur > total:
        cur = total
        if direction == "next":
            note = "（已经是最后一页）"
    if save:
        library.save_progress(book, cur, size)
    out = format_page(book, pages, starts, cur, style=style)
    if note:
        out += "\n" + note
    return book, size, pages, starts, cur, out


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def tool_list_books(args):
    query = str(args.get("query") or "").strip().lower()
    books = library.scan_books()
    rows = []
    for b in books:
        meta = library.get_meta(b)
        hay = " ".join([meta["title"], meta["author"], b["name"]]).lower()
        if query and query not in hay:
            continue
        prog = library.STORE.data["progress"].get(b["id"])
        prog_txt = ""
        if prog:
            prog_txt = " · 上次读到第 %s 页" % prog.get("page", 1)
        author_txt = " · %s" % meta["author"] if meta["author"] else ""
        rows.append(
            "[%s] 《%s》%s · %s%s\n    %s"
            % (
                b["id"], meta["title"], author_txt,
                library.fmt_display(b["format"]), prog_txt, b["path"],
            )
        )
    dirs = library.library_dirs()
    header = "书架：共 %d 本" % len(rows)
    if query:
        header += "（筛选关键词“%s”）" % args.get("query")
    if dirs:
        header += "\n搜索目录：" + "、".join(dirs)
    if not rows:
        if query:
            tip = "没有匹配“%s”的书。可以换关键词，或不带 query 调 list_books 看全部。" % args.get("query")
        else:
            tip = (
                "没有找到电子书。把 EPUB / TXT / Markdown / HTML 放进 ~/Books、~/Documents/Books、"
                "~/Desktop/Books、~/Downloads（或设置环境变量 EBOOK_MCP_DIRS），"
                "也可以直接用 open_book 传文件绝对路径。\n"
                "PDF 需安装 pdftotext（brew install poppler），MOBI/AZW3 需安装 Calibre（ebook-convert）。"
            )
        return header + "\n\n" + tip
    lines = rows[:200]
    if len(rows) > 200:
        lines.append("……还有 %d 本未显示，可用 query 筛选。" % (len(rows) - 200))
    return (
        header + "\n\n" + "\n".join(lines)
        + "\n\n用 open_book(book=\"编号或书名\") 打开阅读。"
    )


def tool_open_book(args):
    book = library.resolve_book(need_str(args, "book"))
    style = _resolve_style(args)
    saved = library.STORE.data["progress"].get(book.id, {})
    saved_size = clamp_size(saved.get("page_size") or DEFAULT_PAGE_CHARS)
    size = requested_size(args, saved)
    pages, starts = book.paginate(size)
    total = len(pages)
    cur = int(saved.get("page", 1))
    if saved.get("page") and size != saved_size:
        old_pages, _ = book.paginate(saved_size)
        if old_pages:
            cur = int(round((cur - 1) / float(max(1, len(old_pages))) * total)) + 1
    page_arg = opt_int(args, "page")
    if page_arg is not None:
        cur = page_arg
    direction = str(args.get("direction") or "current").strip().lower()
    if direction in ("下一页", "下页", "next"):
        cur += 1
    elif direction in ("上一页", "上页", "prev", "previous"):
        cur -= 1
    cur = max(1, min(total, cur))
    library.save_progress(book, cur, size)
    toc = effective_toc(book)
    pct = int(round(cur / float(total) * 100)) if total else 0
    whole = _want_whole_chapter(args)
    if style == STYLE_IMMERSIVE:
        if whole:
            si = section_for_page(starts, cur)
            return _format_whole_section(book, 0 if si is None else si, style)
        return format_page(book, pages, starts, cur, style=style)
    if style == STYLE_MARKDOWN:
        out = ["# 《%s》" % book.title, ""]
        if book.author:
            out.append("> 作者：%s" % book.author)
        out.append(
            "> %s · 共 %d 页 · 当前第 %d 页（%d%%）· %s"
            % (library.fmt_display(book.fmt), total, cur, pct, "整章模式" if whole else "每页 %d 字" % size)
        )
        out.append("> 文件：`%s`" % book.path)
        out.append("")
        if toc:
            out.append("## 目录（共 %d 项）" % len(toc))
            for i, e in enumerate(toc[:40], 1):
                pg = starts.get(e["section"], 1)
                indent = "  " * max(0, min(6, int(e.get("depth", 1)) - 1))
                out.append("- %d. %s%s —— 第 %d 页" % (i, indent, e["title"], pg))
            if len(toc) > 40:
                out.append("……还有 %d 项，完整目录用 get_toc 查看" % (len(toc) - 40))
        else:
            out.append("（本书没有目录信息，可直接按页阅读）")
        out += ["", "---", ""]
        if whole:
            si = section_for_page(starts, cur)
            out.append(_format_whole_section(book, 0 if si is None else si, style))
        else:
            out.append(format_page(book, pages, starts, cur, style=style))
        return "\n".join(out)
    out = ["《%s》" % book.title]
    if book.author:
        out.append("作者：%s" % book.author)
    out.append(
        "格式：%s · 共 %d 页 · 当前第 %d 页（%d%%）· %s"
        % (library.fmt_display(book.fmt), total, cur, pct, "整章模式" if whole else "每页 %d 字" % size)
    )
    out.append("文件：%s" % book.path)
    out.append(_style_sep(style))
    if toc:
        out.append("目录（共 %d 项）" % len(toc))
        for i, e in enumerate(toc[:40], 1):
            pg = starts.get(e["section"], 1)
            indent = "  " * max(0, min(6, int(e.get("depth", 1)) - 1))
            out.append("%d. %s%s  —— 第 %d 页" % (i, indent, e["title"], pg))
        if len(toc) > 40:
            out.append("……还有 %d 项，完整目录用 get_toc 查看" % (len(toc) - 40))
    else:
        out.append("（本书没有目录信息，可直接按页阅读）")
    out.append(_style_sep(style))
    if whole:
        si = section_for_page(starts, cur)
        out.append(_format_whole_section(book, 0 if si is None else si, style))
    else:
        out.append(format_page(book, pages, starts, cur, style=style))
    return "\n".join(out)


def tool_read_page(args):
    _, _, _, _, _, text = flip_page(args)
    return text


def tool_get_toc(args):
    book = library.resolve_book(need_str(args, "book"))
    saved = library.STORE.data["progress"].get(book.id, {})
    size = requested_size(args, saved)
    pages, starts = book.paginate(size)
    toc = effective_toc(book)
    lines = ["《%s》目录（共 %d 项）" % (book.title, len(toc))]
    shown = 0
    for i, e in enumerate(toc, 1):
        pg = starts.get(e["section"])
        if pg is None:
            continue
        indent = "  " * max(0, min(6, int(e.get("depth", 1)) - 1))
        lines.append("%d. %s%s  —— 第 %d 页" % (i, indent, e["title"], pg))
        shown += 1
        if shown >= 300:
            lines.append("……目录过长，仅显示前 300 项")
            break
    if shown == 0:
        lines.append("（本书没有目录信息）")
    lines.append("用 goto_chapter(book=..., chapter=编号) 跳转，或用 read_page(page=页码) 翻页。")
    return "\n".join(lines)


def tool_goto_chapter(args):
    book = library.resolve_book(need_str(args, "book"))
    style = _resolve_style(args)
    chapter = args.get("chapter")
    if chapter is None or str(chapter).strip() == "":
        raise ToolError("缺少参数 chapter（目录编号或章节标题关键词）")
    toc = effective_toc(book)
    if not toc:
        raise ToolError("《%s》没有目录信息，可用 read_page 按页阅读。" % book.title)
    s = str(chapter).strip()
    idx = None
    if s.isdigit():
        n = int(s)
        if 1 <= n <= len(toc):
            idx = n - 1
        else:
            raise ToolError("目录编号超出范围（1–%d）" % len(toc))
    else:
        q = s.lower()
        exact = [i for i, e in enumerate(toc) if e["title"].strip().lower() == q]
        if len(exact) == 1:
            idx = exact[0]
        else:
            hits = [i for i, e in enumerate(toc) if q in e["title"].lower()]
            if len(hits) == 1:
                idx = hits[0]
            elif not hits:
                sample = "；".join(
                    "%d. %s" % (i + 1, e["title"]) for i, e in enumerate(toc[:8])
                )
                raise ToolError(
                    "没找到章“%s”。可用目录：%s……（完整用 get_toc）" % (chapter, sample)
                )
            else:
                cand = "；".join(
                    "%d. %s" % (i + 1, toc[i]["title"]) for i in hits[:8]
                )
                raise ToolError(
                    "“%s”匹配到多章：%s。请用编号或更完整的标题。" % (chapter, cand)
                )
    si = toc[idx]["section"]
    saved = library.STORE.data["progress"].get(book.id, {})
    size = requested_size(args, saved)
    pages, starts = book.paginate(size)
    page = starts.get(si, 1)
    library.save_progress(book, page, size)
    if _want_whole_chapter(args):
        return _format_whole_section(book, si, style)
    return format_page(book, pages, starts, page, style=style)


def tool_search_book(args):
    book = library.resolve_book(need_str(args, "book"))
    query = need_str(args, "query")
    limit = opt_int(args, "limit") or 8
    limit = max(1, min(30, limit))
    saved = library.STORE.data["progress"].get(book.id, {})
    size = requested_size(args, saved)
    pages, starts = book.paginate(size)
    needle = query.lower()
    lines = []
    found = 0
    for pi, text in enumerate(pages, 1):
        hay = text.lower()
        start = 0
        while found < limit:
            idx = hay.find(needle, start)
            if idx < 0:
                break
            before = text[max(0, idx - 30):idx].replace("\n", " ")
            match = text[idx:idx + len(query)].replace("\n", " ")
            after = text[idx + len(query):idx + len(query) + 40].replace("\n", " ")
            si = None
            for k in sorted(starts, key=lambda x: starts[x]):
                if starts[k] <= pi:
                    si = k
                else:
                    break
            chap = ""
            if si is not None and 0 <= si < len(book.sections):
                chap = book.sections[si].title.strip()
            where = "第 %d 页" % pi + (" · %s" % chap if chap else "")
            lines.append("%d. %s：…%s【%s】%s…" % (found + 1, where, before, match, after))
            found += 1
            start = idx + max(1, len(needle))
        if found >= limit:
            break
    if not lines:
        return "在《%s》中没有找到“%s”。可以换个关键词，或先 get_toc 看目录。" % (book.title, query)
    head = "在《%s》中找到 %d 处“%s”（每页 %d 字，最多显示 %d 处）：" % (
        book.title, found, query, size, limit
    )
    return head + "\n" + "\n".join(lines) + "\n用 read_page(book=..., page=页码) 查看对应页全文。"


def tool_unified_shelf(args):
    query = str(args.get("query") or "").strip().lower()
    group = str(args.get("group") or "").strip()
    group_low = group.lower()
    ungrouped_request = group_low in ("未分组", "无分组", "ungrouped")
    source = str(args.get("source") or "all").strip().lower()
    if source in ("本地", "local"):
        source = "local"
    elif source in ("微信", "微信读书", "weread"):
        source = "weread"
    elif source in ("全部", "all", ""):
        source = "all"
    else:
        raise ToolError("source 只能是 all / local / weread")
    limit = opt_int(args, "limit") or 80
    limit = max(1, min(200, limit))
    rows = []
    notes = []
    local_count = 0
    weread_count = 0
    if source in ("all", "local") and not group:
        for b in library.scan_books():
            meta = library.get_meta(b)
            hay = " ".join([meta["title"], meta["author"], b["name"]]).lower()
            if query and query not in hay:
                continue
            local_count += 1
            prog = library.STORE.data.get("progress", {}).get(b["id"])
            if prog:
                sort_ts = int(prog.get("updated_at") or 0)
                status = "上次读到第 %s 页" % prog.get("page", 1)
                if sort_ts:
                    status += " · " + time.strftime("%Y-%m-%d %H:%M", time.localtime(sort_ts))
            else:
                sort_ts = 0
                status = "未读"
            author_txt = " · %s" % meta["author"] if meta["author"] else ""
            rows.append((
                sort_ts,
                "[本地:%s] 《%s》%s · %s · %s\n    %s"
                % (
                    b["id"], meta["title"], author_txt,
                    library.fmt_display(b["format"]), status, b["path"],
                ),
            ))
    if source in ("all", "weread"):
        try:
            wbooks, wprog = weread.get_shelf()
            _groups, book_groups = weread.get_shelf_groups()
            for b in wbooks:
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
                weread_count += 1
                p = wprog.get(bid) or {}
                pct = p.get("progress")
                rt = int(p.get("readUpdateTime") or 0)
                if pct is None:
                    status = ""
                elif pct >= 100:
                    status = "已读完"
                elif pct > 0:
                    status = "已读 %d%%" % int(pct)
                else:
                    status = "未读"
                if rt:
                    status += (" · " if status else "") + time.strftime("%Y-%m-%d %H:%M", time.localtime(rt))
                author_txt = " · %s" % author if author else ""
                group_txt = " · 分组：%s" % " / ".join(bgs) if bgs else ""
                rows.append((
                    rt,
                    "[微信:%s] 《%s》%s · %s%s · %s"
                    % (
                        bid, title, author_txt,
                        (b.get("format") or "").upper(), group_txt, status,
                    ),
                ))
        except Exception as exc:
            notes.append("（微信读书书架暂不可用：%s）" % exc)
    rows.sort(key=lambda x: (-x[0], x[1]))
    header = "统一书架：本地 %d 本 · 微信读书 %d 本（共 %d 本，按最近阅读排序）" % (
        local_count, weread_count, len(rows)
    )
    if query:
        header += "（筛选关键词“%s”）" % args.get("query")
    if group:
        header += "（微信读书分组：%s）" % group
    if notes:
        header += "\n" + "\n".join(notes)
    if not rows:
        return header + "\n没有找到书籍。"
    lines = [header, ""] + [r[1] for r in rows[:limit]]
    if len(rows) > limit:
        lines.append("……还有 %d 本未显示，可用 query 筛选或调大 limit。" % (len(rows) - limit))
    lines.append("打开方式：本地书用 open_book(book=\"本地编号或书名\")；微信读书用 weread_open_book(book=\"微信编号或书名\")。")
    return "\n".join(lines)


TOOLS = [
    {
        "name": "list_books",
        "description": (
            "列出本地书架（扫描 ~/Books、~/Documents/Books、~/Desktop/Books、~/Downloads，"
            "或环境变量 EBOOK_MCP_DIRS 指定的目录），返回每本书的编号、书名、作者、格式和上次阅读页码。"
            "用户不知道读哪本、或要按关键词找书时先调用。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "可选，按书名/作者/文件名关键词筛选"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "open_book",
        "description": (
            "打开一本书：返回书籍信息、目录和当前页正文，可直接作为阅读窗口展示给用户。"
            "book 可以是书架编号、书名关键词或本地文件绝对路径（.epub/.txt/.md/.html）。"
            "默认接着上次读到的位置；可用 page 指定页码（从 1 开始）或 direction=next/prev。"
            "whole_chapter=true 时返回当前所在章节的整章内容（不分页）。"
            "阅读窗口模式：把返回的正文原样展示给用户，不要总结、翻译或改写。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "书架编号、书名关键词或文件绝对路径"},
                "page": {"type": "integer", "description": "可选，起始页码（从 1 开始）"},
                "direction": {"type": "string", "description": "可选：current / next / prev"},
                "whole_chapter": {"type": "boolean", "description": "可选，true 时返回整章内容（不分页）"},
                "render_style": {"type": "string", "description": "可选：classic（默认）/ markdown（标题/引用排版）/ plain（极简纯文本）/ immersive（沉浸模式，无书眉目录分隔线）；不传时沿用上次选择"},
                "page_size": {"type": "integer", "description": "可选，每页字符数（默认 1500，范围 400–6000）"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_page",
        "description": (
            "阅读翻页：返回指定页或上一页/下一页的正文，像阅读器一样展示。"
            "direction=next 读下一页，prev 读上一页，current 读当前页；page 指定页码（从 1 开始）。"
            "whole_chapter=true 时返回整章内容：direction=current 为当前章，next/prev 为下一章/上一章。"
            "会自动保存阅读进度。阅读窗口模式：把返回文本原样展示给用户，不要总结、翻译、改写或省略。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "书架编号、书名关键词或文件绝对路径"},
                "direction": {"type": "string", "description": "可选：current / next / prev，默认 current"},
                "page": {"type": "integer", "description": "可选，指定页码（从 1 开始）"},
                "whole_chapter": {"type": "boolean", "description": "可选，true 时返回整章内容（不分页）"},
                "render_style": {"type": "string", "description": "可选：classic（默认）/ markdown（标题/引用排版）/ plain（极简纯文本）/ immersive（沉浸模式，无书眉目录分隔线）；不传时沿用上次选择"},
                "page_size": {"type": "integer", "description": "可选，每页字符数（默认沿用上次，1500 左右）"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_toc",
        "description": "查看一本书的完整目录（每项带起始页码），用于找章节或定位页码。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "书架编号、书名关键词或文件绝对路径"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "goto_chapter",
        "description": (
            "跳转到指定章节并返回该章起始页正文。chapter 可以是目录编号（1、2…）或章节标题关键词。"
            "whole_chapter=true 时返回整章内容。返回的正文请原样展示给用户，不要总结或改写。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "书架编号、书名关键词或文件绝对路径"},
                "chapter": {"type": "string", "description": "目录编号或章节标题关键词"},
                "whole_chapter": {"type": "boolean", "description": "可选，true 时返回整章内容（不分页）"},
                "render_style": {"type": "string", "description": "可选：classic（默认）/ markdown（标题/引用排版）/ plain（极简纯文本）/ immersive（沉浸模式，无书眉目录分隔线）；不传时沿用上次选择"},
                "page_size": {"type": "integer", "description": "可选，每页字符数"},
            },
            "required": ["book", "chapter"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_book",
        "description": "在书内搜索关键词，返回匹配所在的页码和上下文片段；再用 read_page(page=页码) 读全文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "书架编号、书名关键词或文件绝对路径"},
                "query": {"type": "string", "description": "要搜索的关键词"},
                "limit": {"type": "integer", "description": "可选，最多返回几处（默认 8，最大 30）"},
            },
            "required": ["book", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_books",
        "description": (
            "列出微信读书书架（用本机登录 Cookie 读取用户自己的书架），返回每本书的 bookId、"
            "书名、作者、格式、分组和阅读进度。用户问“我的微信读书书架”“微信读书里有哪些书”时调用；"
            "可传 query 按书名/作者筛选，group 按分组筛选（如 文学；未分组）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "可选，按书名/作者/bookId 关键词筛选"},
                "group": {"type": "string", "description": "可选，按微信读书分组筛选（如 文学；填 未分组 看未分组书）"},
                "refresh": {"type": "boolean", "description": "可选，强制重新拉取书架"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_open_book",
        "description": (
            "打开微信读书里的一本书，返回书籍信息、附近目录和当前页正文，可直接作为阅读窗口展示。"
            "book 可以是微信读书书架里的书名关键词或 bookId。默认接着上次本地记录的位置（没有则用微信读书的阅读进度）。"
            "可用 chapter 指定目录序号或章节标题关键词，page 指定该章页码（从 1 开始），"
            "whole_chapter=true 时一次返回整章内容（忽略分页）；"
            "page_size 指定每页字符数（默认 1500）。只读取该账号本来能看的章节，不绕过付费/会员限制。"
            "阅读窗口模式：把返回的正文原样展示给用户，不要总结、翻译或改写。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "微信读书书架里的书名关键词或 bookId"},
                "chapter": {"type": "string", "description": "可选，目录序号（1、2…）或章节标题关键词"},
                "page": {"type": "integer", "description": "可选，该章页码（从 1 开始）"},
                "whole_chapter": {"type": "boolean", "description": "可选，true 时一次返回整章内容（不分页）"},
                "render_style": {"type": "string", "description": "可选：classic（默认）/ markdown（标题/引用排版）/ plain（极简纯文本）/ immersive（沉浸模式，无书眉目录分隔线）；不传时沿用上次选择"},
                "page_size": {"type": "integer", "description": "可选，每页字符数（默认 1500）"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_read_page",
        "description": (
            "微信读书阅读翻页：返回当前书上一页/下一页/当前页的正文，自动跨章节翻页并保存本地进度。"
            "direction=next 下一页，prev 上一页，current 当前页；page 可指定当前章第几页（从 1 开始）。"
            "whole_chapter=true 时返回整章内容：direction=current 为当前章，next/prev 为下一章/上一章整章。"
            "阅读窗口模式：把返回的正文原样展示给用户，不要总结、翻译、改写或省略。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "微信读书书架里的书名关键词或 bookId"},
                "direction": {"type": "string", "description": "可选：current / next / prev，默认 current"},
                "page": {"type": "integer", "description": "可选，当前章页码（从 1 开始）"},
                "whole_chapter": {"type": "boolean", "description": "可选，true 时返回整章内容（不分页）"},
                "render_style": {"type": "string", "description": "可选：classic（默认）/ markdown（标题/引用排版）/ plain（极简纯文本）/ immersive（沉浸模式，无书眉目录分隔线）；不传时沿用上次选择"},
                "page_size": {"type": "integer", "description": "可选，每页字符数（默认沿用上次）"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_toc",
        "description": (
            "查看微信读书某本书的章节目录（每项带目录序号）；可传 query 在章节标题里搜索关键词，"
            "或用 page 翻页（每页 200 项）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "微信读书书架里的书名关键词或 bookId"},
                "query": {"type": "string", "description": "可选，按章节标题关键词筛选"},
                "page": {"type": "integer", "description": "可选，目录页码（从 1 开始，每页 200 项）"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_goto_chapter",
        "description": (
            "跳转到微信读书某本书的指定章节并返回该章起始页正文。chapter 可以是目录序号（1、2…）"
            "或章节标题关键词；whole_chapter=true 时返回整章内容。返回的正文请原样展示给用户，不要总结或改写。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "微信读书书架里的书名关键词或 bookId"},
                "chapter": {"type": "string", "description": "目录序号或章节标题关键词"},
                "whole_chapter": {"type": "boolean", "description": "可选，true 时返回整章内容（不分页）"},
                "render_style": {"type": "string", "description": "可选：classic（默认）/ markdown（标题/引用排版）/ plain（极简纯文本）/ immersive（沉浸模式，无书眉目录分隔线）；不传时沿用上次选择"},
                "page_size": {"type": "integer", "description": "可选，每页字符数"},
            },
            "required": ["book", "chapter"],
            "additionalProperties": False,
        },
    },
    {
        "name": "unified_shelf",
        "description": (
            "统一书架：把本地电子书和微信读书书架合并成一个列表，按最近阅读时间排序，"
            "返回来源（本地/微信）、编号、书名、作者、格式、分组和阅读进度。"
            "source 可选 all/local/weread，query 按书名/作者筛选，group 只筛微信读书分组（如 文学；未分组），limit 默认 80。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "可选，按书名/作者关键词筛选"},
                "source": {"type": "string", "description": "可选：all / local / weread，默认 all"},
                "group": {"type": "string", "description": "可选，只筛微信读书的某个分组（如 文学；未分组）"},
                "limit": {"type": "integer", "description": "可选，最多返回几本（默认 80，最大 200）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_search",
        "description": (
            "在微信读书某本书的正文里全文搜索关键词，返回命中的章节序号、章节标题和摘要片段。"
            "可用 max_idx 翻页（用上次结果末尾提示的 max_idx）；跳到某章用 weread_goto_chapter。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "微信读书书架里的书名关键词或 bookId"},
                "query": {"type": "string", "description": "要搜索的关键词"},
                "limit": {"type": "integer", "description": "可选，最多返回几处（默认 10，最大 20）"},
                "max_idx": {"type": "integer", "description": "可选，翻页游标（上次结果末尾给出）"},
            },
            "required": ["book", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_notes",
        "description": (
            "查看微信读书某本书的笔记：划线、书签和自己的想法，返回章节、原文/想法内容和上下文。"
            "kind 可选 all / highlights（划线）/ bookmarks（书签）/ thoughts（想法）；"
            "query 可按文字筛选，limit 默认 40（最大 200）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "微信读书书架里的书名关键词或 bookId"},
                "kind": {"type": "string", "description": "可选：all / highlights / bookmarks / thoughts，默认 all"},
                "query": {"type": "string", "description": "可选，按笔记文字/章节名筛选"},
                "limit": {"type": "integer", "description": "可选，最多显示几条（默认 40，最大 200）"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_stats",
        "description": (
            "微信读书阅读统计：查看书架总数、已读完/在读/未读数、格式分布、分组数量、"
            "累计读完本数和用户信息；传 book 时还会返回该书的阅读进度、全书字数、"
            "阅读人数、读完人数、今日在读、月均阅读、好友在读等数据。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "可选，书名关键词或 bookId，查看单本书的阅读数据"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_export_notes",
        "description": (
            "把微信读书里一本书的划线、书签、想法导出到本地文件（Markdown / JSON / 纯文本）。"
            "默认写到 ~/Documents/ebook-notes/<书名>-微信读书笔记.md；可用 path 指定文件或目录，"
            "kind / query 可筛选导出内容。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "微信读书书架里的书名关键词或 bookId"},
                "kind": {"type": "string", "description": "可选：all / highlights / bookmarks / thoughts，默认 all"},
                "query": {"type": "string", "description": "可选，按笔记文字筛选"},
                "format": {"type": "string", "description": "可选：md（默认）/ json / txt"},
                "path": {"type": "string", "description": "可选，输出文件路径或目录；默认 ~/Documents/ebook-notes/"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_sync",
        "description": (
            "微信读书阅读进度双向同步：action=status 查看同步开关与本地/微信读书进度；"
            "on/off 开启或关闭自动推送；pull 从微信读书拉取最新进度并返回对应页正文；"
            "push 把当前本地进度立即推送到微信读书。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "status / pull / push / on / off，默认 status"},
                "book": {"type": "string", "description": "pull/push/status 时可选或必填的书名关键词或 bookId"},
                "page_size": {"type": "integer", "description": "可选，pull/push 时使用的每页字符数"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "weread_refresh_cookie",
        "description": (
            "从本机 Edge/Chrome 重新提取已登录的微信读书 Cookie，保存并验证。"
            "微信读书登录失效（errCode -2012 等）时调用；macOS 可能弹出钥匙串授权框，需要点允许。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]

TOOL_FUNCS = {
    "list_books": tool_list_books,
    "open_book": tool_open_book,
    "read_page": tool_read_page,
    "get_toc": tool_get_toc,
    "goto_chapter": tool_goto_chapter,
    "search_book": tool_search_book,
    "unified_shelf": tool_unified_shelf,
    "weread_books": weread.tool_weread_books,
    "weread_search": weread.tool_weread_search,
    "weread_notes": weread.tool_weread_notes,
    "weread_stats": weread.tool_weread_stats,
    "weread_export_notes": weread.tool_weread_export_notes,
    "weread_open_book": weread.tool_weread_open_book,
    "weread_read_page": weread.tool_weread_read_page,
    "weread_toc": weread.tool_weread_toc,
    "weread_goto_chapter": weread.tool_weread_goto_chapter,
    "weread_sync": weread.tool_weread_sync,
    "weread_refresh_cookie": weread.tool_weread_refresh_cookie,
}


def call_tool(name, args):
    if name not in TOOL_FUNCS:
        return {
            "content": [{"type": "text", "text": "未知工具：%s" % name}],
            "isError": True,
        }
    if not isinstance(args, dict):
        args = {}
    try:
        text = TOOL_FUNCS[name](args)
        return {"content": [{"type": "text", "text": str(text)}]}
    except ToolError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    except Exception as exc:
        log("tool %s failed: %s" % (name, traceback.format_exc()))
        return {
            "content": [{"type": "text", "text": "工具执行出错：%s" % exc}],
            "isError": True,
        }


# ---------------------------------------------------------------------------
# MCP protocol over stdio
# ---------------------------------------------------------------------------

class Transport:
    def __init__(self, stdin, stdout):
        self.stdin = stdin
        self.stdout = stdout
        self.mode = None

    def read(self):
        while True:
            if self.mode is None:
                line = self.stdin.readline()
                if not line:
                    return None
                if not line.strip():
                    continue
                if line.lower().startswith(b"content-length:"):
                    self.mode = "framed"
                    return self._read_framed(first_line=line)
                self.mode = "lines"
                return json.loads(line.decode("utf-8"))
            if self.mode == "lines":
                line = self.stdin.readline()
                if not line:
                    return None
                if not line.strip():
                    continue
                return json.loads(line.decode("utf-8"))
            return self._read_framed()

    def _read_framed(self, first_line=None):
        import re as _re
        length = None
        line = first_line
        while True:
            if line is None:
                line = self.stdin.readline()
                if not line:
                    return None
            if line in (b"\r\n", b"\n"):
                break
            m = _re.match(rb"(?i)content-length:\s*(\d+)", line.strip())
            if m:
                length = int(m.group(1))
            line = None
        if length is None:
            return None
        body = self.stdin.read(length)
        if not body:
            return None
        return json.loads(body.decode("utf-8"))

    def send(self, msg):
        data = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if self.mode == "framed":
            self.stdout.write(("Content-Length: %d\r\n\r\n" % len(data)).encode("ascii"))
            self.stdout.write(data)
        else:
            self.stdout.write(data + b"\n")
        self.stdout.flush()


def handle_message(msg):
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    msg_id = msg.get("id")
    if "id" not in msg:
        return None
    method = msg.get("method")
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    try:
        if method == "initialize":
            req_ver = params.get("protocolVersion")
            ver = req_ver if req_ver in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            result = {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": VERSION},
                "instructions": INSTRUCTIONS,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            result = call_tool(name, args)
        elif method == "resources/list":
            result = {"resources": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        elif method == "logging/setLevel":
            result = {}
        elif method == "completion/complete":
            result = {"completion": {"values": [], "total": 0, "hasMore": False}}
        else:
            return {
                "jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32601, "message": "Method not found: %s" % method},
            }
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    except Exception as exc:
        log("handle %s failed: %s" % (method, traceback.format_exc()))
        return {
            "jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32603, "message": str(exc)},
        }


def main():
    library.init_store()
    transport = Transport(sys.stdin.buffer, sys.stdout.buffer)
    while True:
        try:
            msg = transport.read()
        except Exception as exc:
            log("read failed: %s" % exc)
            try:
                transport.send({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "Parse error: %s" % exc},
                })
            except Exception:
                pass
            continue
        if msg is None:
            break
        if isinstance(msg, list):
            responses = []
            for item in msg:
                resp = handle_message(item)
                if resp is not None:
                    responses.append(resp)
            if responses:
                transport.send(responses)
            continue
        resp = handle_message(msg)
        if resp is not None:
            try:
                transport.send(resp)
            except Exception as exc:
                log("send failed: %s" % exc)
                break


if __name__ == "__main__":
    main()