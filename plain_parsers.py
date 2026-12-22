"""TXT / Markdown / HTML parsers for ebook-reader MCP."""
import re
from html.parser import HTMLParser

from book_model import Section
from textutil import clean_para, join_wrapped_lines


TXT_CHAPTER_RE = re.compile(
    r"^(?:"
    r"第[0-9０-９零一二三四五六七八九十百千万两]+[章卷回节部篇集].*"
    r"|(?:Chapter|CHAPTER)\s+[0-9IVXLC].*"
    r"|序[章言]?|楔子|引子|尾声|后记|番外.*|前言"
    r")$"
)


def is_txt_heading(line):
    s = line.strip()
    if not s or len(s) > 40:
        return False
    if s.endswith(("。", "，", "；", "：", "！", "？", ".")):
        return False
    return bool(TXT_CHAPTER_RE.match(s))


def parse_txt_sections(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("\ufeff"):
        text = text[1:]
    sections = []
    cur = Section("")
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if is_txt_heading(line):
            if cur.blocks or cur.title:
                sections.append(cur)
            cur = Section(line)
            continue
        cur.blocks.append(clean_para(line) or line)
    if cur.blocks or cur.title:
        sections.append(cur)
    return [s for s in sections if s.blocks]


MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
MD_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")


def parse_md_sections(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("\ufeff"):
        text = text[1:]
    sections = []
    cur = Section("")
    buf = []
    in_code = False
    code_lines = []

    def flush_para():
        if buf:
            para = join_wrapped_lines(buf)
            del buf[:]
            if para:
                cur.blocks.append(para)

    for line in text.split("\n"):
        if in_code:
            if line.strip().startswith("```"):
                block = "\n".join(code_lines).strip("\n")
                if block.strip():
                    cur.blocks.append(block)
                code_lines = []
                in_code = False
            else:
                code_lines.append(line.rstrip())
            continue
        if line.strip().startswith("```"):
            flush_para()
            in_code = True
            code_lines = []
            continue
        m = MD_HEADING_RE.match(line)
        if m:
            flush_para()
            if cur.blocks or cur.title:
                sections.append(cur)
            title = re.sub(r"[*_`]", "", m.group(2)).strip()
            cur = Section(title)
            continue
        if MD_LIST_RE.match(line) or line.lstrip().startswith(">"):
            flush_para()
            txt = line.rstrip()
            if txt.strip():
                cur.blocks.append(txt.strip())
            continue
        if not line.strip():
            flush_para()
            continue
        buf.append(line.strip())
    flush_para()
    if in_code and code_lines:
        block = "\n".join(code_lines).strip("\n")
        if block.strip():
            cur.blocks.append(block)
    if cur.blocks or cur.title:
        sections.append(cur)
    return [s for s in sections if s.blocks]


BLOCK_TAGS = {
    "p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6",
    "li", "ul", "ol", "tr", "table", "blockquote", "pre", "br", "hr",
    "header", "footer", "aside", "figure", "figcaption", "dd", "dt", "dl",
}
HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
SKIP_TAGS = {"script", "style", "head", "title", "nav", "svg"}


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.buf = []
        self.skip_depth = 0
        self.current_heading = None
        self.heading = ""
        self.pre_depth = 0
        self.anchors = {}
        self.metas = []
        self.cur_tag = ""
        self.cur_attrs = {}

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        anchor = ad.get("id") or ad.get("name") or ""
        if tag in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in BLOCK_TAGS:
            self.flush()
            if anchor:
                self.anchors[anchor] = len(self.blocks)
            self.cur_tag = tag
            self.cur_attrs = ad
            if tag in HEADING_TAGS:
                self.current_heading = tag
            if tag == "pre":
                self.pre_depth += 1
        elif anchor:
            self.anchors[anchor] = len(self.blocks)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if self.skip_depth:
            return
        if tag in ("br", "hr"):
            self.flush()

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if tag in HEADING_TAGS and self.current_heading == tag:
            self.flush()
            self.current_heading = None
        elif tag in BLOCK_TAGS:
            self.flush()
            if tag == "pre":
                self.pre_depth = max(0, self.pre_depth - 1)

    def handle_data(self, data):
        if self.skip_depth:
            return
        if data:
            self.buf.append(data)

    def flush(self):
        if not self.buf:
            return
        raw = "".join(self.buf)
        self.buf = []
        if not raw.strip():
            return
        raw = raw.replace("\u3000", " ").replace("\xa0", " ")
        if self.pre_depth > 0:
            text = "\n".join(line.rstrip() for line in raw.splitlines()).strip("\n")
        else:
            text = re.sub(r"\s+", " ", raw).strip()
        if not text:
            return
        if self.current_heading and not self.heading:
            self.heading = text
        self.blocks.append(text)
        self.metas.append({
            "tag": self.cur_tag,
            "style": (self.cur_attrs.get("style") or "").lower(),
            "class": (self.cur_attrs.get("class") or "").lower(),
            "heading_tag": bool(self.current_heading),
        })
        self.cur_tag = ""
        self.cur_attrs = {}


def html_to_blocks_ex(raw):
    parser = TextExtractor()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        pass
    parser.flush()
    blocks = []
    metas = []
    for b, m in zip(parser.blocks, parser.metas):
        if b and b.strip():
            blocks.append(b)
            metas.append(m)
    return {
        "blocks": blocks,
        "heading": parser.heading.strip(),
        "anchors": dict(parser.anchors),
        "metas": metas,
    }


def html_to_blocks(raw):
    res = html_to_blocks_ex(raw)
    blocks = list(res["blocks"])
    heading = res["heading"]
    anchors = dict(res["anchors"])
    if heading and blocks and blocks[0].strip() == heading:
        blocks = blocks[1:]
        anchors = {k: max(0, v - 1) for k, v in anchors.items()}
    return blocks, heading, anchors


BOILERPLATE_RE = re.compile(r"(project\s+gutenberg|gutenberg™|gutenberg\s+license)", re.I)

AUTO_HEADING_PATTERNS = [
    re.compile(r"^第[0-9０-９零〇一二三四五六七八九十百千万两]+[章回節节卷部篇集编編話话](?:[\s、.．:：-].{0,30})?$"),
    re.compile(r"^[\u3400-\u9fff]{2,7}第[0-9０-９零〇一二三四五六七八九十百千]+$"),
    re.compile(r"^(?:chapter|part|book|section)\s+[0-9ivxlcdm]+(?:\s*[:.\-—]?\s*.{0,50})?$", re.I),
    re.compile(r"^(?:序|序言|自序|前言|後記|后记|楔子|引子|尾聲|尾声|附錄|附录|跋|結語|结语)$"),
    re.compile(r"^《[^》]{1,16}》\s*(?:自序|序|後記|后记)$"),
]
TERMINAL_PUNCT = ("。", "！", "？", "!", "?", "，", ",", "；", ";", "：", ":", "︰")
DIALOGUE_START = ("“", "「", "『", '"', "'", "‘", "—", "……", "□", "注釋", "注释", "注：")
TITLE_STYLE_HINTS = (
    "font-weight:bold", "font-weight:700", "font-weight:600", "text-align:center",
    "margin-top:2em", "margin-top:3em", "margin-top:4em", "margin-top:5em",
    "margin-top:8em", "margin-top:9em", "font-size:1.5em", "font-size:1.6em",
    "font-size:1.4em",
)
TITLE_CLASS_HINTS = ("chapter", "title", "heading", "headline", "section-title", "part-title", "chap")


def is_boilerplate_title(text):
    return bool(BOILERPLATE_RE.search(text or ""))


def looks_like_sentence_title(text):
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t or len(t) > 80 or "\n" in (text or ""):
        return True
    if re.search(r"[。！？!?]", t):
        return True
    if len(t) > 24 and re.search(r"[，,；;]", t):
        return True
    return False


def looks_like_auto_heading(text):
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t or len(t) > 60 or "\n" in (text or ""):
        return False
    if is_boilerplate_title(t):
        return False
    if re.match(r"^[0-9０-９一二三四五六七八九十百]+$", t):
        return False
    for pat in AUTO_HEADING_PATTERNS:
        if pat.match(t):
            return True
    return False


def is_auto_heading(meta, text):
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t or len(t) > 60 or "\n" in (text or ""):
        return False
    if is_boilerplate_title(t) or t.startswith(DIALOGUE_START):
        return False
    if re.match(r"^[0-9０-９一二三四五六七八九十百]+$", t):
        return False
    if looks_like_auto_heading(t):
        return True
    tag = (meta or {}).get("tag", "")
    style = ((meta or {}).get("style") or "").replace(" ", "")
    cls = (meta or {}).get("class", "")
    if tag in ("h1", "h2", "h3"):
        return not t.endswith(TERMINAL_PUNCT)
    hint = tag in ("h4", "h5", "h6")
    if any(k in cls for k in TITLE_CLASS_HINTS):
        hint = True
    if any(k in style for k in TITLE_STYLE_HINTS):
        hint = True
    if hint and len(t) <= 24 and not t.endswith(TERMINAL_PUNCT):
        if re.search(r"[。！？!?，,；;：:︰…]", t):
            return False
        return True
    return False


def auto_split_sections(blocks, heading, metas):
    """Split a flat block list at auto-detected headings.

    Returns (sections, entries, ranges); entries carry title/section/depth/start,
    ranges are (start_block, end_block, section_index) for TOC mapping.
    """
    idxs = []
    for i, b in enumerate(blocks):
        meta = metas[i] if i < len(metas) else {}
        if is_auto_heading(meta, b):
            idxs.append(i)
    if not idxs:
        return None, [], []
    sections = []
    entries = []
    ranges = []
    front = blocks[:idxs[0]]
    if front:
        title = "" if is_boilerplate_title(heading or "") else (heading or "")
        sections.append(Section(title, front))
        ranges.append((0, idxs[0], len(sections) - 1))
    for k, start in enumerate(idxs):
        end = idxs[k + 1] if k + 1 < len(idxs) else len(blocks)
        title = re.sub(r"\s+", " ", blocks[start]).strip()
        body = blocks[start + 1:end]
        if not body:
            continue
        si = len(sections)
        sections.append(Section(title, body))
        ranges.append((start, end, si))
        meta = metas[start] if start < len(metas) else {}
        depth = 2 if meta.get("tag") in ("h3", "h4", "h5", "h6") else 1
        entries.append({"title": title, "section": si, "depth": depth, "start": start})
    if not sections:
        return None, [], []
    return sections, entries, ranges