#!/usr/bin/env python3
"""Offline regression tests for WeRead request signing, content decoding and cache."""
import base64
import hashlib
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def _md5hex(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _positions_for(s):
    n = len(s)
    if n < 4:
        return []
    if n < 11:
        return [0, 2]
    key_len = min(4, int(math.ceil(n / 10.0)))
    bits = ""
    for i in range(n - 1, n - 1 - key_len, -1):
        bits += str(int(bin(ord(s[i]))[2:], 4))
    base = n - key_len - 2
    base_len = len(str(base))
    positions = []
    off = 0
    while len(positions) < 10 and off + base_len < len(bits):
        positions.append(int(bits[off:off + base_len]) % base)
        positions.append(int(bits[off + 1:off + 1 + base_len]) % base)
        off += base_len
    return positions


def _apply_swap(text):
    positions = _positions_for(text)
    chars = list(text)
    for i in range(1, len(positions), 2):
        p1 = positions[i]
        p0 = positions[i - 1]
        for j in (1, 0):
            a = p1 + j
            b = p0 + j
            if 0 <= a < len(chars) and 0 <= b < len(chars):
                chars[a], chars[b] = chars[b], chars[a]
    return "".join(chars)


class WeReadAlgorithmTest(unittest.TestCase):
    def test_encode_id(self):
        import weread
        self.assertEqual(weread.encode_id("505099"), "ebe3211057b50bebef12f7d")
        self.assertEqual(weread.encode_id(505099), "ebe3211057b50bebef12f7d")
        self.assertEqual(weread.encode_id("2210"), "1363254038a21368ba1a47f")

    def test_get_hash_matches_captured_signature(self):
        import weread
        payload = {
            "appId": "wb115321887464h321848725",
            "b": "ebe3211057b50bebef12f7d",
            "c": "1363254038a21368ba1a47f",
            "ci": 1913,
            "co": 145,
            "sm": "当林三酒反应过来的时候，一切都晚了——那",
            "pr": 75,
            "ct": 1797919762,
            "ps": "22c32be07ab76867g01578d",
            "pc": "904324b07ab76868g01023b",
        }
        self.assertEqual(weread._get_hash(weread._sorted_query(payload)), "63e5cbda")
        chapter_payload = {
            "b": "ebe3211057b50bebef12f7d",
            "c": "1363254038a21368ba1a47f",
            "ct": 1797909672,
            "pc": "80f325607ab76477g012fe8",
            "ps": "9d6324207ab76477g0117d7",
            "r": 53012961,
            "sc": 0,
            "st": 0,
        }
        self.assertEqual(weread._get_hash(weread._sorted_query(chapter_payload)), "aae12106")

    def test_decode_content_roundtrip(self):
        import weread
        plaintext = "测试微信读书正文解码：2026 年，读书窗口继续。" * 3
        b64 = base64.b64encode(plaintext.encode("utf-8")).decode("ascii")
        obfuscated = _apply_swap(b64)
        data = "K" + obfuscated
        decoded = weread._decode_content(data)
        self.assertEqual(decoded, plaintext)
        payload = _md5hex(data).upper() + data
        self.assertEqual(weread._chk(payload), data)
        self.assertEqual(weread._chk(payload[:-1] + "x"), "")

    def test_app_id_shape(self):
        import weread
        app_id = weread._app_id()
        self.assertTrue(app_id.startswith("wb"))
        self.assertIn("h", app_id)

    @unittest.skipUnless(shutil.which("openssl") and sys.platform == "darwin", "needs openssl on macOS")
    def test_decrypt_chrome_value(self):
        import weread_auth
        key = bytes(range(16))
        plaintext = "wr_skey=AbCd1234".encode("utf-8")
        host = ".weread.qq.com"
        raw = hashlib.sha256(host.encode()).digest() + plaintext
        proc = subprocess.run(
            ["openssl", "enc", "-aes-128-cbc", "-K", key.hex(), "-iv", (b" " * 16).hex()],
            input=raw, capture_output=True,
        )
        encrypted = b"v10" + proc.stdout
        self.assertEqual(weread_auth._decrypt_value(host, encrypted, key), plaintext.decode("utf-8"))


class WeReadCacheTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="weread-cache-test-")
        os.environ["EBOOK_MCP_STATE_DIR"] = cls.tmp
        import library
        library.init_store()
        import weread_cache
        cls.cache = weread_cache

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_shelf_and_reader_roundtrip(self):
        self.cache.put_shelf([{"bookId": "1", "title": "书"}], {"1": {"progress": 10}}, ts=100.0)
        row = self.cache.get_shelf()
        self.assertEqual(row["ts"], 100.0)
        self.assertEqual(row["books"][0]["title"], "书")
        self.cache.put_reader("1", {"chapters": [{"chapterUid": 2}], "format": "epub"}, ts=200.0)
        row = self.cache.get_reader("1")
        self.assertEqual(row["data"]["chapters"][0]["chapterUid"], 2)

    def test_chapter_cache_and_prune(self):
        self.cache.clear_chapters()
        for i in range(6):
            self.cache.put_chapter("1", i, ["第%d段" % i], max_entries=3)
        self.assertIsNone(self.cache.get_chapter("1", 0))
        self.assertEqual(self.cache.get_chapter("1", 5), ["第5段"])
        self.assertTrue(self.cache.chapter_exists("1", 4))


if __name__ == "__main__":
    unittest.main(verbosity=2)