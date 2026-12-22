#!/usr/bin/env python3
"""Protocol smoke tests for ebook-reader MCP."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SAMPLE = HERE / "samples" / "窗边读书会.txt"


def build_epub(path):
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""
    opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>测试小书</dc:title>
    <dc:creator>测试作者</dc:creator>
    <dc:language>zh-CN</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="c2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="c1"/><itemref idref="c2"/>
  </spine>
</package>"""
    nav = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<body><nav epub:type="toc"><ol>
  <li><a href="text/ch1.xhtml">第一章 开始</a></li>
  <li><a href="text/ch2.xhtml#c2a">第二章 继续</a></li>
  <li><a href="text/ch2.xhtml#c2b">第三章 尾声</a></li>
</ol></nav></body></html>"""
    ch1 = """<html xmlns="http://www.w3.org/1999/xhtml"><body>
<h1>第一章 开始</h1><p>这是第一章的第一段文字。</p><p>这是第一章的第二段文字。</p></body></html>"""
    ch2 = """<html xmlns="http://www.w3.org/1999/xhtml"><body>
<h1 id="c2a">第二章 继续</h1><p>这是第二章的文字，包含关键词灯塔。</p><p>故事在这里继续。</p>
<div id="c2b"><h2>第三章 尾声</h2><p>第三章的内容在这里。</p><p>全书完。</p></div></body></html>"""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", container)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/nav.xhtml", nav)
        z.writestr("OEBPS/text/ch1.xhtml", ch1)
        z.writestr("OEBPS/text/ch2.xhtml", ch2)


def build_epub_auto(path):
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""
    opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>自动分章书</dc:title><dc:creator>无名</dc:creator><dc:language>zh-CN</dc:language>
  </metadata>
  <manifest><item id="c1" href="text/all.xhtml" media-type="application/xhtml+xml"/></manifest>
  <spine><itemref idref="c1"/></spine>
</package>"""
    content = """<html xmlns="http://www.w3.org/1999/xhtml"><body>
<p style="margin-top: 9em">开篇</p><p>开篇内容。</p>
<h1>第一章 起点</h1><p>第一章内容。</p>
<p style="margin-top: 2em">學而第一</p><p>學而內容。</p>
<p>普通段落，不是标题。</p>
</body></html>"""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", container)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/text/all.xhtml", content)


class ServerProc:
    def __init__(self, env):
        self.p = subprocess.Popen(
            [sys.executable, str(HERE / "server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env,
        )
        self.next_id = 0

    def request(self, method, params=None):
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.p.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        if not line:
            err = self.p.stderr.read().decode("utf-8", "replace")
            raise RuntimeError("server closed: " + err)
        return json.loads(line.decode("utf-8"))

    def call(self, name, args=None):
        resp = self.request("tools/call", {"name": name, "arguments": args or {}})
        assert "result" in resp, resp
        text = resp["result"]["content"][0]["text"]
        if resp["result"].get("isError"):
            raise RuntimeError(text)
        return text


class ReaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ebook-mcp-test-")
        cls.lib = Path(cls.tmp) / "books"
        cls.lib.mkdir()
        shutil.copy(SAMPLE, cls.lib / SAMPLE.name)
        build_epub(str(cls.lib / "测试小书.epub"))
        build_epub_auto(str(cls.lib / "自动分章书.epub"))
        (cls.lib / "笔记.md").write_text(
            "# 第一章 早晨\n\n今天天气很好。\n\n第二段内容。\n\n# 第二章 夜晚\n\n晚上读书。\n",
            encoding="utf-8",
        )
        (cls.lib / "page.html").write_text(
            "<html><head><title>x</title></head><body><h1>网页标题</h1>"
            "<p>第一段&amp;内容</p><p>第二段</p><script>bad()</script></body></html>",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["EBOOK_MCP_DIRS"] = str(cls.lib)
        env["EBOOK_MCP_STATE_DIR"] = str(Path(cls.tmp) / "state")
        env["PYTHONIOENCODING"] = "utf-8"
        cls.env = env
        cls.srv = ServerProc(env)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.srv.p.stdin.close()
            cls.srv.p.stdout.close()
            cls.srv.p.stderr.close()
            cls.srv.p.wait(timeout=5)
        except Exception:
            cls.srv.p.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_01_initialize_and_list(self):
        resp = self.srv.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        })
        self.assertEqual(resp["result"]["serverInfo"]["name"], "ebook-reader")
        self.assertEqual(resp["result"]["protocolVersion"], "2024-11-05")
        tools = self.srv.request("tools/list")["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertTrue({"list_books", "open_book", "read_page", "get_toc",
                         "goto_chapter", "search_book"}.issubset(names))
        shelf = self.srv.call("list_books")
        self.assertIn("窗边读书会", shelf)
        self.assertIn("测试小书", shelf)
        self.assertIn("测试作者", shelf)

    def test_02_txt_reading(self):
        out = self.srv.call("open_book", {"book": "窗边读书会", "page_size": 400})
        self.assertIn("《窗边读书会》", out)
        self.assertIn("目录（共", out)
        self.assertIn("序言", out)
        out2 = self.srv.call("read_page", {"book": "窗边读书会", "direction": "next"})
        self.assertIn("《窗边读书会》", out2)
        self.assertIn("2/", out2)
        toc = self.srv.call("get_toc", {"book": "窗边读书会"})
        self.assertIn("第三章 旧书店", toc)
        out3 = self.srv.call("goto_chapter", {"book": "窗边读书会", "chapter": "第三章"})
        self.assertIn("第三章 旧书店", out3)
        hit = self.srv.call("search_book", {"book": "窗边读书会", "query": "下一页"})
        self.assertIn("下一页", hit)
        self.assertIn("第", hit)

    def test_03_epub_reading(self):
        book = str(self.lib / "测试小书.epub")
        out = self.srv.call("open_book", {"book": book})
        self.assertIn("《测试小书》", out)
        self.assertIn("测试作者", out)
        self.assertIn("第一章 开始", out)
        self.assertIn("这是第一章的第一段文字", out)
        out2 = self.srv.call("read_page", {"book": "测试小书", "direction": "next"})
        self.assertIn("第二章 继续", out2)
        out3 = self.srv.call("goto_chapter", {"book": "测试小书", "chapter": "1"})
        self.assertIn("第一章 开始", out3)
        hit = self.srv.call("search_book", {"book": "测试小书", "query": "灯塔"})
        self.assertIn("灯塔", hit)
        toc = self.srv.call("get_toc", {"book": "测试小书"})
        self.assertIn("第三章 尾声", toc)
        out4 = self.srv.call("goto_chapter", {"book": "测试小书", "chapter": "第三章"})
        self.assertIn("第三章的内容在这里", out4)

    def test_04_md_and_html(self):
        out = self.srv.call("open_book", {"book": "笔记"})
        self.assertIn("第一章 早晨", out)
        self.assertIn("今天天气很好", out)
        out2 = self.srv.call("open_book", {"book": str(self.lib / "page.html")})
        self.assertIn("网页标题", out2)
        self.assertIn("第一段&内容", out2)
        self.assertNotIn("bad()", out2)

    def test_05_not_found_and_prev(self):
        resp = self.srv.request("tools/call", {"name": "open_book", "arguments": {"book": "不存在的书"}})
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("没有找到", resp["result"]["content"][0]["text"])
        self.srv.call("open_book", {"book": "窗边读书会", "page": 1, "page_size": 400})
        first = self.srv.call("read_page", {"book": "窗边读书会", "direction": "prev"})
        self.assertIn("已经是第一页", first)

    def test_07_auto_chapter_split(self):
        toc = self.srv.call("get_toc", {"book": "自动分章书"})
        self.assertIn("开篇", toc)
        self.assertIn("第一章 起点", toc)
        self.assertIn("學而第一", toc)
        out = self.srv.call("goto_chapter", {"book": "自动分章书", "chapter": "學而第一"})
        self.assertIn("學而內容", out)
        self.assertNotIn("普通段落", toc)

    def test_06_framed_transport(self):
        env = dict(self.env)
        p = subprocess.Popen(
            [sys.executable, str(HERE / "server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
            p.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
            p.stdin.flush()
            headers = p.stdout.readline()
            self.assertTrue(headers.lower().startswith(b"content-length:"))
            p.stdout.readline()
            payload = p.stdout.read(int(headers.split(b":")[1].strip()))
            resp = json.loads(payload.decode("utf-8"))
            self.assertEqual(resp["id"], 1)
        finally:
            for stream in (p.stdin, p.stdout, p.stderr):
                try:
                    stream.close()
                except Exception:
                    pass
            p.kill()
            p.wait()


if __name__ == "__main__":
    unittest.main(verbosity=2)