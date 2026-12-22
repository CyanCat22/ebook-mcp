"""EPUB parser for ebook-reader MCP (stdlib only)."""
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote

from book_model import Section
from plain_parsers import (
    auto_split_sections, html_to_blocks_ex, is_boilerplate_title,
    looks_like_sentence_title,
)
from textutil import local_tag


class NavParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.navs = []
        self.cur_nav = None
        self.in_a = False
        self.a_href = ""
        self.a_buf = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        if tag == "nav":
            if self.cur_nav is None:
                typ = (ad.get("epub:type") or ad.get("type") or "").lower()
                self.cur_nav = {"toc": "toc" in typ, "entries": [], "depth": 0}
                self.navs.append(self.cur_nav)
            return
        if self.cur_nav is None:
            return
        if tag in ("ol", "ul"):
            self.cur_nav["depth"] += 1
        elif tag == "a":
            self.in_a = True
            self.a_href = ad.get("href", "")
            self.a_buf = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "nav":
            self.cur_nav = None
            return
        if self.cur_nav is None:
            return
        if tag in ("ol", "ul"):
            self.cur_nav["depth"] = max(0, self.cur_nav["depth"] - 1)
        elif tag == "a" and self.in_a:
            text = re.sub(r"\s+", " ", "".join(self.a_buf)).strip()
            href = self.a_href.strip()
            if href and text:
                depth = max(1, int(self.cur_nav["depth"]))
                self.cur_nav["entries"].append((text, href, depth))
            self.in_a = False
            self.a_href = ""
            self.a_buf = []

    def handle_data(self, data):
        if self.in_a and self.cur_nav is not None:
            self.a_buf.append(data)


def read_epub_package(zf):
    container = ET.fromstring(zf.read("META-INF/container.xml"))
    rootfile = None
    for el in container.iter():
        if local_tag(el.tag) == "rootfile":
            rootfile = el.attrib.get("full-path")
            if rootfile:
                break
    if not rootfile:
        raise ValueError("EPUB 缺少 rootfile")
    opf_dir = posixpath.dirname(rootfile)
    opf = ET.fromstring(zf.read(rootfile))
    title = ""
    author = ""
    manifest = {}
    spine = []
    toc_id = None
    nav_href = None
    for el in opf.iter():
        tag = local_tag(el.tag)
        if tag == "title" and not title:
            title = (el.text or "").strip()
        elif tag == "creator" and not author:
            author = (el.text or "").strip()
        elif tag == "item":
            iid = el.attrib.get("id")
            href = el.attrib.get("href")
            mt = el.attrib.get("media-type", "")
            props = el.attrib.get("properties", "")
            if iid and href:
                manifest[iid] = {"href": href, "media_type": mt}
                if "nav" in props.split() and nav_href is None:
                    nav_href = href
                if mt == "application/x-dtbncx+xml":
                    toc_id = iid
        elif tag == "spine":
            toc_id = el.attrib.get("toc") or toc_id
        elif tag == "itemref":
            idref = el.attrib.get("idref")
            if idref:
                spine.append(idref)
    nav_path = None
    if nav_href:
        nav_path = posixpath.normpath(posixpath.join(opf_dir, unquote(nav_href)))
    ncx_path = None
    if toc_id and toc_id in manifest:
        ncx_path = posixpath.normpath(
            posixpath.join(opf_dir, unquote(manifest[toc_id]["href"]))
        )
    if ncx_path is None:
        for item in manifest.values():
            if item.get("media_type") == "application/x-dtbncx+xml":
                ncx_path = posixpath.normpath(
                    posixpath.join(opf_dir, unquote(item["href"]))
                )
                break
    return {
        "opf_dir": opf_dir,
        "manifest": manifest,
        "spine": spine,
        "title": title,
        "author": author,
        "nav_path": nav_path,
        "ncx_path": ncx_path,
    }


def parse_nav(zf, nav_path):
    raw = zf.read(nav_path).decode("utf-8", "replace")
    parser = NavParser()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        pass
    chosen = None
    for nav in parser.navs:
        if nav.get("toc"):
            chosen = nav
            break
    if chosen is None and parser.navs:
        chosen = parser.navs[0]
    if not chosen:
        return []
    toc_dir = posixpath.dirname(nav_path)
    out = []
    for text, href, depth in chosen["entries"]:
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", href):
            continue
        base, sep, frag = href.partition("#")
        if base:
            full = posixpath.normpath(posixpath.join(toc_dir, unquote(base)))
        else:
            full = nav_path
        out.append((unescape(text), depth, full, unquote(frag) if sep else ""))
    return out


def parse_ncx(zf, ncx_path):
    root = ET.fromstring(zf.read(ncx_path))
    nav_map = None
    for el in root.iter():
        if local_tag(el.tag) == "navMap":
            nav_map = el
            break
    if nav_map is None:
        return []
    ncx_dir = posixpath.dirname(ncx_path)
    out = []

    def walk(parent, depth):
        for el in list(parent):
            if local_tag(el.tag) != "navPoint":
                continue
            title = ""
            src = ""
            for child in list(el):
                ct = local_tag(child.tag)
                if ct == "navLabel":
                    for t in child.iter():
                        if local_tag(t.tag) == "text":
                            title = (t.text or "").strip()
                            break
                elif ct == "content":
                    src = (child.attrib.get("src") or "").strip()
            if src and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", src):
                base, sep, frag = src.partition("#")
                if base:
                    full = posixpath.normpath(posixpath.join(ncx_dir, unquote(base)))
                else:
                    full = ncx_path
                out.append((title, depth, full, unquote(frag) if sep else ""))
            walk(el, depth + 1)

    walk(nav_map, 1)
    return out


def parse_epub(path):
    """Return (title, author, sections, toc)."""
    with zipfile.ZipFile(path) as zf:
        pkg = read_epub_package(zf)
        opf_dir = pkg["opf_dir"]
        manifest = pkg["manifest"]
        docs = []
        for idref in pkg["spine"]:
            item = manifest.get(idref)
            if not item:
                continue
            full = posixpath.normpath(
                posixpath.join(opf_dir, unquote(item["href"]))
            )
            mt = item.get("media_type", "")
            if not (
                mt in ("application/xhtml+xml", "text/html", "application/xml")
                or full.lower().endswith((".xhtml", ".html", ".htm"))
            ):
                continue
            try:
                raw = zf.read(full).decode("utf-8", "replace")
            except Exception:
                continue
            res = html_to_blocks_ex(raw)
            blocks = res["blocks"]
            if not blocks:
                continue
            docs.append({
                "full": full,
                "blocks": blocks,
                "heading": res["heading"],
                "anchors": res["anchors"],
                "metas": res["metas"],
            })
        toc_raw = []
        if pkg.get("nav_path"):
            try:
                toc_raw = parse_nav(zf, pkg["nav_path"])
            except Exception:
                toc_raw = []
        if not toc_raw and pkg.get("ncx_path"):
            try:
                toc_raw = parse_ncx(zf, pkg["ncx_path"])
            except Exception:
                toc_raw = []
        toc_by_path = {}
        for order, (title, depth, full, frag) in enumerate(toc_raw):
            if is_boilerplate_title(title) or looks_like_sentence_title(title):
                continue
            toc_by_path.setdefault(full, []).append({
                "order": order,
                "title": (title or "").strip(),
                "depth": depth or 1,
                "frag": frag or "",
            })
        sections = []
        toc = []
        for doc_idx, doc in enumerate(docs):
            blocks = doc["blocks"]
            n = len(blocks)
            entries = toc_by_path.get(doc["full"], [])
            items = []
            for e in entries:
                idx = 0
                if e["frag"]:
                    idx = doc["anchors"].get(e["frag"], 0)
                if idx >= n:
                    idx = n - 1
                if idx < 0:
                    idx = 0
                items.append((idx, e["order"], e))
            items.sort(key=lambda x: (x[0], x[1]))
            toc_cuts = sorted(set(i for i, _, _ in items))
            auto_sections, auto_entries, auto_ranges = auto_split_sections(
                blocks, doc["heading"], doc["metas"]
            )
            use_auto = (
                (len(toc_cuts) == 0 and auto_sections is not None)
                or (len(toc_cuts) <= 1 and len(auto_entries) >= 2)
            )
            if use_auto:
                offset = len(sections)
                sections.extend(auto_sections)
                covered = set()

                def locate(idx):
                    best = None
                    for s0, s1, sec_i in auto_ranges:
                        if s0 <= idx < s1:
                            return offset + sec_i
                        if s0 <= idx:
                            best = offset + sec_i
                    if best is not None:
                        return best
                    return offset + auto_ranges[0][2]

                for idx, order, e in items:
                    target_si = locate(idx)
                    covered.add(target_si)
                    toc.append({
                        "sort": (doc_idx, idx, order),
                        "title": e["title"] or sections[target_si].title or "第 %d 节" % (target_si + 1),
                        "depth": e["depth"],
                        "section": target_si,
                    })
                for ae in auto_entries:
                    global_si = offset + ae["section"]
                    if global_si in covered:
                        continue
                    toc.append({
                        "sort": (doc_idx, ae["start"], -1),
                        "title": ae["title"] or "第 %d 节" % (global_si + 1),
                        "depth": ae["depth"],
                        "section": global_si,
                    })
                continue
            if not toc_cuts:
                sections.append(Section(doc["heading"] or "", list(blocks)))
                continue
            boundaries = []
            if toc_cuts[0] > 0:
                boundaries.append((0, ""))
            for c in toc_cuts:
                title = ""
                for i, _order, e in items:
                    if i == c and e["title"]:
                        title = e["title"]
                        break
                boundaries.append((c, title))
            for bi, (start, title) in enumerate(boundaries):
                end = boundaries[bi + 1][0] if bi + 1 < len(boundaries) else n
                chunk = list(blocks[start:end])
                if title and chunk and chunk[0].strip() == title.strip():
                    chunk = chunk[1:]
                if not chunk:
                    continue
                sec_title = title or doc["heading"] or ""
                sections.append(Section(sec_title, chunk))
                si = len(sections) - 1
                for i, order, e in items:
                    if i != start:
                        continue
                    toc.append({
                        "sort": (doc_idx, start, order),
                        "title": e["title"] or sec_title or "第 %d 节" % (si + 1),
                        "depth": e["depth"],
                        "section": si,
                    })
        toc.sort(key=lambda x: x["sort"])
        for e in toc:
            e.pop("sort", None)
        return pkg["title"], pkg["author"], sections, toc


def quick_epub_meta(path):
    try:
        with zipfile.ZipFile(path) as zf:
            pkg = read_epub_package(zf)
            return pkg["title"], pkg["author"]
    except Exception:
        return "", ""