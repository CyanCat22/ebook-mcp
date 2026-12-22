"""Library scanning, book loading and reading progress store."""
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from book_model import Book, Section, book_id
from epub_parser import parse_epub, quick_epub_meta
from plain_parsers import (
    auto_split_sections, html_to_blocks_ex, parse_md_sections, parse_txt_sections,
)
from textutil import decode_text


SUPPORTED_EXTENSIONS = {
    ".epub", ".txt", ".md", ".markdown", ".html", ".htm",
    ".pdf", ".mobi", ".azw3",
}
DEFAULT_FALLBACK_DIRS = (
    "~/Books", "~/Documents/Books", "~/Desktop/Books", "~/Downloads", "~/ebooks",
)


class ToolError(Exception):
    """User-facing readable error."""


def state_dir():
    env = os.environ.get("EBOOK_MCP_STATE_DIR")
    p = Path(env).expanduser() if env else Path.home() / ".config" / "ebook-mcp"
    p.mkdir(parents=True, exist_ok=True)
    return p


class Store:
    def __init__(self):
        self.dir = state_dir()
        self.file = self.dir / "state.json"
        self.data = {
            "version": 1, "progress": {}, "meta_cache": {},
            "weread_progress": {}, "settings": {},
        }
        try:
            if self.file.is_file():
                loaded = json.loads(self.file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data["progress"] = loaded.get("progress") or {}
                    self.data["meta_cache"] = loaded.get("meta_cache") or {}
                    self.data["weread_progress"] = loaded.get("weread_progress") or {}
                    self.data["settings"] = loaded.get("settings") or {}
        except Exception:
            pass

    def save(self):
        try:
            tmp = str(self.file) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, str(self.file))
        except Exception:
            pass


STORE = None
BOOK_CACHE = {}


def init_store():
    global STORE
    STORE = Store()


def library_dirs():
    env = os.environ.get("EBOOK_MCP_DIRS") or os.environ.get("EBOOK_DIR")
    dirs = []
    for part in (env or "").split(os.pathsep):
        part = os.path.expanduser(part.strip())
        if part and os.path.isdir(part):
            dirs.append(os.path.realpath(part))
    for rel in DEFAULT_FALLBACK_DIRS:
        p = Path(os.path.expanduser(rel))
        if p.is_dir():
            dirs.append(os.path.realpath(str(p)))
    seen = set()
    out = []
    for d in dirs:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def scan_books():
    out = []
    seen = set()
    skip_dirs = {"node_modules", "__MACOSX", "Library", ".git", ".Trash", "Applications"}
    for base in library_dirs():
        is_downloads = Path(base).name == "Downloads"
        max_depth = 2 if is_downloads else 6
        for root, dirnames, filenames in os.walk(base):
            try:
                depth = len(Path(root).relative_to(base).parts)
            except ValueError:
                depth = 0
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d not in skip_dirs
            )
            if depth >= max_depth:
                dirnames[:] = []
            for fn in sorted(filenames):
                if fn.startswith("."):
                    continue
                ext = Path(fn).suffix.lower()
                if ext not in SUPPORTED_EXTENSIONS:
                    continue
                if is_downloads and ext not in (".epub", ".pdf", ".mobi", ".azw3"):
                    continue
                full = os.path.join(root, fn)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                rp = os.path.realpath(full)
                if rp in seen:
                    continue
                seen.add(rp)
                out.append({
                    "id": book_id(rp),
                    "path": rp,
                    "name": fn,
                    "format": ext.lstrip("."),
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                })
    return out


def fmt_display(fmt):
    return {"markdown": "MD", "htm": "HTML"}.get(fmt, fmt.upper())


def get_meta(entry):
    cache = STORE.data["meta_cache"]
    path = entry["path"]
    cached = cache.get(path)
    if (
        isinstance(cached, dict)
        and cached.get("mtime") == entry["mtime"]
        and cached.get("size") == entry["size"]
    ):
        return cached
    title = Path(path).stem
    author = ""
    if entry["format"] == "epub":
        t, a = quick_epub_meta(path)
        title = t or title
        author = a
    meta = {
        "title": title,
        "author": author,
        "mtime": entry["mtime"],
        "size": entry["size"],
    }
    cache[path] = meta
    STORE.save()
    return meta


def _parse_pdf(path):
    exe = shutil.which("pdftotext")
    if not exe:
        raise ToolError(
            "暂不支持 PDF：请先安装 poppler（brew install poppler），或把 PDF 转成 EPUB/TXT。"
        )
    try:
        proc = subprocess.run(
            [exe, "-enc", "UTF-8", path, "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        )
    except Exception as exc:
        raise ToolError("PDF 转换失败：%s" % exc)
    if proc.returncode != 0 and not proc.stdout:
        raise ToolError(
            "PDF 解析失败（可能有加密或扫描版）：%s"
            % proc.stderr.decode("utf-8", "replace")[:200]
        )
    return parse_txt_sections(decode_text(proc.stdout))


def _parse_mobi(path):
    exe = shutil.which("ebook-convert")
    if not exe:
        raise ToolError(
            "暂不支持 MOBI/AZW3：请先安装 Calibre（brew install --cask calibre），或转成 EPUB 后再读。"
        )
    tmp = tempfile.NamedTemporaryFile(suffix=".txt", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        proc = subprocess.run(
            [exe, path, tmp_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180,
        )
        data = Path(tmp_path).read_bytes()
        if not data:
            raise ToolError(
                "MOBI/AZW3 转换失败：%s"
                % proc.stderr.decode("utf-8", "replace")[:200]
            )
        return parse_txt_sections(decode_text(data))
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError("MOBI/AZW3 转换失败：%s" % exc)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def load_book_file(path):
    rp = os.path.realpath(os.path.expanduser(path))
    try:
        st = os.stat(rp)
    except OSError:
        raise ToolError("找不到文件：%s" % path)
    cached = BOOK_CACHE.get(rp)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    ext = Path(rp).suffix.lower()
    fmt = ext.lstrip(".")
    title = ""
    author = ""
    sections = []
    toc = []
    try:
        if ext == ".epub":
            title, author, sections, toc = parse_epub(rp)
        elif ext == ".txt":
            sections = parse_txt_sections(decode_text(Path(rp).read_bytes()))
        elif ext in (".md", ".markdown"):
            sections = parse_md_sections(decode_text(Path(rp).read_bytes()))
        elif ext in (".html", ".htm"):
            raw = decode_text(Path(rp).read_bytes())
            res = html_to_blocks_ex(raw)
            if res["blocks"]:
                auto_secs, _entries, _ranges = auto_split_sections(
                    res["blocks"], res["heading"], res["metas"]
                )
                if auto_secs:
                    sections = auto_secs
                else:
                    sections = [Section(res["heading"] or "", res["blocks"])]
        elif ext == ".pdf":
            sections = _parse_pdf(rp)
        elif ext in (".mobi", ".azw3"):
            sections = _parse_mobi(rp)
        else:
            raise ToolError(
                "不支持的格式：%s（支持 EPUB、TXT、Markdown、HTML；PDF/MOBI 需本机安装转换工具）"
                % (ext or "无扩展名")
            )
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError("打开《%s》失败：%s" % (Path(rp).name, exc))
    book = Book(rp, fmt, title=title, author=author, sections=sections, toc=toc)
    BOOK_CACHE[rp] = (st.st_mtime, st.st_size, book)
    return book


def resolve_book(param):
    param = (param or "").strip().strip('"').strip("'")
    if not param:
        raise ToolError("请提供 book 参数（书架编号、书名关键词或文件绝对路径）")
    p = Path(os.path.expanduser(param))
    if p.is_file():
        return load_book_file(str(p))
    books = scan_books()
    low = param.lower()
    by_id = [b for b in books if b["id"].startswith(low)] if len(low) >= 4 else []
    if len(by_id) == 1:
        return load_book_file(by_id[0]["path"])
    if len(by_id) > 1:
        cands = "；".join("[%s] %s" % (b["id"], Path(b["name"]).stem) for b in by_id[:8])
        raise ToolError("编号前缀匹配到多本书：%s。请写完整编号。" % cands)
    metas = [(b, get_meta(b)) for b in books]
    exact = [
        b for b, m in metas
        if low in (Path(b["path"]).stem.lower(), m["title"].lower(), Path(b["path"]).name.lower())
    ]
    if len(exact) == 1:
        return load_book_file(exact[0]["path"])
    hits = [
        b for b, m in metas
        if low in m["title"].lower() or low in m["author"].lower()
        or low in Path(b["path"]).stem.lower()
    ]
    if len(hits) == 1:
        return load_book_file(hits[0]["path"])
    if len(hits) > 1:
        cands = "；".join(
            "[%s] 《%s》" % (b["id"], next(m["title"] for bb, m in metas if bb is b))
            for b in hits[:8]
        )
        raise ToolError(
            "“%s”匹配到多本书：%s。请用更完整的书名或书架编号。" % (param, cands)
        )
    if not books:
        raise ToolError(
            "书架为空，没找到《%s》。可以把电子书放进 ~/Books、~/Documents/Books、"
            "~/Desktop/Books、~/Downloads（或设置 EBOOK_MCP_DIRS），也可以直接用 "
            "open_book 传文件绝对路径。" % param
        )
    titles = "；".join(
        "《%s》" % m["title"] for _, m in metas[:10]
    )
    raise ToolError(
        "没有找到《%s》。当前书架有：%s%s。可用 list_books 看完整书架。"
        % (param, titles, " 等" if len(metas) > 10 else "")
    )


def save_progress(book, page, page_size):
    STORE.data["progress"][book.id] = {
        "page": int(page),
        "page_size": int(page_size),
        "path": book.path,
        "title": book.title,
        "updated_at": int(time.time()),
    }
    STORE.save()