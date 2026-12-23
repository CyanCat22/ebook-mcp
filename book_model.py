"""Book model and pagination for ebook-reader MCP."""
import hashlib
import re
from pathlib import Path

from render_style import STYLE_IMMERSIVE, STYLE_MARKDOWN, STYLE_PLAIN, strip_title_prefix


DEFAULT_PAGE_CHARS = 1500
MIN_PAGE_CHARS = 400
MAX_PAGE_CHARS = 6000


class Section:
    __slots__ = ("title", "blocks")

    def __init__(self, title="", blocks=None):
        self.title = title or ""
        self.blocks = blocks or []


def book_id(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:10]


class Book:
    def __init__(self, path, fmt, title="", author="", sections=None, toc=None):
        self.path = path
        self.fmt = fmt
        self.title = (title or "").strip() or Path(path).stem
        self.author = (author or "").strip()
        self.sections = sections or []
        self.toc = toc or []
        self.id = book_id(path)
        self._paginations = {}

    def paginate(self, page_size):
        ps = int(page_size)
        if ps not in self._paginations:
            self._paginations[ps] = paginate_sections(self.sections, ps)
        return self._paginations[ps]


def effective_toc(book):
    if book.toc:
        return book.toc
    out = []
    single = len(book.sections) == 1
    for i, sec in enumerate(book.sections):
        if not sec.blocks:
            continue
        title = sec.title.strip()
        if not title:
            if single:
                title = "正文"
            elif i == 0:
                title = "扉页"
            else:
                title = "第 %d 节" % (i + 1)
        out.append({"title": title, "depth": 1, "section": i})
    return out


def split_long_block(text, budget):
    budget = max(80, int(budget))
    if len(text) <= budget:
        return [text]
    parts = re.split(r"(?<=[。！？!?…；;])", text)
    pieces = []
    cur = ""
    for part in parts:
        if not part:
            continue
        if len(part) > budget:
            if cur:
                pieces.append(cur)
                cur = ""
            for i in range(0, len(part), budget):
                chunk = part[i:i + budget]
                if chunk.strip():
                    pieces.append(chunk)
            continue
        if len(cur) + len(part) > budget:
            if cur:
                pieces.append(cur)
            cur = part
        else:
            cur += part
    if cur and cur.strip():
        pieces.append(cur)
    return [p for p in pieces if p.strip()] or [text[:budget]]


def paginate_sections(sections, page_size):
    pages = []
    starts = {}
    cur = []
    cur_len = 0

    def flush():
        nonlocal cur, cur_len
        if cur:
            pages.append("\n\n".join(cur))
            cur = []
            cur_len = 0

    budget = max(100, page_size - 4)
    for si, sec in enumerate(sections):
        first = True
        for block in sec.blocks:
            for chunk in split_long_block(block, budget):
                text = chunk
                if first and sec.title:
                    text = "【" + sec.title + "】\n" + text
                if cur and cur_len + 2 + len(text) > page_size:
                    flush()
                if first:
                    first = False
                if si not in starts:
                    starts[si] = len(pages) + 1
                if cur:
                    cur_len += 2
                cur.append(text)
                cur_len += len(text)
    flush()
    if not pages:
        pages = ["（本书暂无可显示的文本内容）"]
    return pages, starts


def section_for_page(starts, page_no):
    best = None
    for si in sorted(starts, key=lambda k: starts[k]):
        if starts[si] == page_no:
            return si
        if starts[si] < page_no:
            best = si
        else:
            break
    return best


def format_page(book, pages, starts, page_no, style="classic"):
    total = len(pages)
    pct = int(round(page_no / float(total) * 100)) if total else 0
    si = section_for_page(starts, page_no)
    chap = ""
    if si is not None and 0 <= si < len(book.sections):
        chap = book.sections[si].title.strip()
    body = pages[page_no - 1]
    if style in (STYLE_MARKDOWN, STYLE_PLAIN, STYLE_IMMERSIVE):
        body = strip_title_prefix(body, chap)
    if style == STYLE_MARKDOWN:
        lines = ["### 《%s》" % book.title, ""]
        meta = "> **第 %d/%d 页**" % (page_no, total)
        if chap:
            meta += " · *%s*" % chap
        lines.append(meta)
        lines += ["", "---", "", body, "", "---", "",
                  "*第 %d/%d 页%s*" % (page_no, total, " · 本章末页" if page_no >= total else "")]
        return "\n".join(lines)
    if style == STYLE_PLAIN:
        head = "《%s》 第 %d/%d 页" % (book.title, page_no, total)
        if chap:
            head += " · " + chap
        return "\n".join([
            head, "", body, "", "（第 %d/%d 页%s）" % (
                page_no, total, " · 本章末页" if page_no >= total else ""
            ),
        ])
    if style == STYLE_IMMERSIVE:
        lines = []
        if chap:
            lines += [chap, ""]
        lines += [body, ""]
        if page_no >= total:
            lines.append("（本章完）")
            lines.append("")
        lines.append("%d/%d" % (page_no, total))
        return "\n".join(lines)
    head = "《%s》 %d/%d 页 · %d%%" % (book.title, page_no, total, pct)
    if chap:
        head += " · " + chap
    sep = "─" * 24
    footer = "──── 第 %d/%d 页%s ────" % (
        page_no, total, " · 已读完" if page_no >= total else ""
    )
    return "\n".join([head, sep, body, sep, footer])


def clamp_size(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PAGE_CHARS
    return max(MIN_PAGE_CHARS, min(MAX_PAGE_CHARS, n))