"""Re-extract WeRead cookies from local Edge / Chrome profile on macOS."""
import glob
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path


COOKIE_FILE = os.path.expanduser("~/.config/ebook-mcp/weread-cookie.txt")
_KEYS = {}
_NEEDED = ("wr_vid", "wr_skey", "wr_rt", "wr_ql", "wr_gid", "wr_fp", "wr_pf")


class CookieRefreshError(Exception):
    pass


def _candidate_dbs():
    home = Path.home()
    bases = [
        home / "Library" / "Application Support" / "Microsoft Edge",
        home / "Library" / "Application Support" / "Google Chrome",
    ]
    out = []
    for base in bases:
        if not base.is_dir():
            continue
        rels = ["Default/Cookies", "Default/Network/Cookies"]
        for profile in ("Profile *",):
            rels += [profile + "/Cookies", profile + "/Network/Cookies"]
        for rel in rels:
            for item in glob.glob(str(base / rel)):
                p = Path(item)
                if p.is_file():
                    try:
                        out.append((p.stat().st_mtime, p))
                    except OSError:
                        pass
    out.sort(key=lambda x: x[0], reverse=True)
    return [p for _mtime, p in out]


def _read_cookie_rows(db_path):
    uri = "file:" + urllib.parse.quote(str(db_path)) + "?mode=ro"
    con = None
    tmpdir = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5)
        rows = con.execute(
            "SELECT host_key, name, value, encrypted_value FROM cookies "
            "WHERE host_key LIKE '%weread.qq.com'"
        ).fetchall()
        return rows
    except Exception:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
        tmpdir = tempfile.mkdtemp(prefix="weread-cookie-db-")
        try:
            dst = os.path.join(tmpdir, "Cookies")
            shutil.copy2(str(db_path), dst)
            for ext in ("wal", "shm", "journal"):
                src = str(db_path) + "-" + ext
                if os.path.exists(src):
                    shutil.copy2(src, dst + "-" + ext)
            con = sqlite3.connect(dst, timeout=5)
            return con.execute(
                "SELECT host_key, name, value, encrypted_value FROM cookies "
                "WHERE host_key LIKE '%weread.qq.com'"
            ).fetchall()
        except Exception as exc:
            raise CookieRefreshError("读取浏览器 Cookie 数据库失败：%s" % exc)
        finally:
            try:
                if con is not None:
                    con.close()
            except Exception:
                pass
            shutil.rmtree(tmpdir, ignore_errors=True)


def _keychain_password(service, account, timeout, allow_prompt=True):
    if sys.platform != "darwin":
        raise CookieRefreshError("自动从浏览器提取 Cookie 目前仅支持 macOS（Edge/Chrome）。")
    cached = _KEYS.get(service)
    if cached is not None:
        return cached
    if not allow_prompt:
        raise CookieRefreshError("需要先显式运行 weread_refresh_cookie 完成一次钥匙串授权。")
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", service, "-a", account],
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise CookieRefreshError(
            "读取钥匙串授权超时。请在弹出的系统钥匙串提示中点击“允许/始终允许”后重试。"
        )
    except FileNotFoundError:
        raise CookieRefreshError("找不到 macOS security 命令。")
    if proc.returncode != 0 or not proc.stdout.strip():
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise CookieRefreshError("读取钥匙串失败：%s" % (err or "无权限"))
    value = proc.stdout.strip()
    _KEYS[service] = value
    return value


def _decrypt_value(host, encrypted, key):
    if not encrypted:
        return ""
    if encrypted[:3] not in (b"v10", b"v11"):
        return ""
    openssl = shutil.which("openssl")
    if not openssl:
        raise CookieRefreshError("找不到 openssl，无法解密浏览器 Cookie。")
    iv = b" " * 16
    proc = subprocess.run(
        [openssl, "enc", "-d", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex(), "-nopad"],
        input=encrypted[3:],
        capture_output=True,
    )
    if proc.returncode != 0:
        return ""
    raw = proc.stdout
    host_hash = hashlib.sha256(host.encode("utf-8")).digest()
    if raw.startswith(host_hash):
        raw = raw[len(host_hash):]
    if raw:
        pad = raw[-1]
        if 1 <= pad <= 16 and raw.endswith(bytes([pad]) * pad):
            raw = raw[:-pad]
    return raw.decode("utf-8", "replace")


def _browser_keychain(db_path):
    path = str(db_path)
    if "Microsoft Edge" in path:
        return "Microsoft Edge Safe Storage", "Microsoft Edge", "Edge"
    if "Google Chrome" in path:
        return "Chrome Safe Storage", "Chrome", "Chrome"
    return None


def _save_cookie(pairs):
    outdir = Path(os.path.expanduser("~/.config/ebook-mcp"))
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / "weread-cookie.txt"
    tmp = outdir / ".weread-cookie.txt.tmp"
    tmp.write_text("; ".join("%s=%s" % (n, v) for n, v in pairs), encoding="utf-8")
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(out))
    try:
        os.chmod(str(out), 0o600)
    except OSError:
        pass
    return out


def refresh_cookie_from_browser(timeout=25, allow_prompt=True):
    """Find the newest logged-in WeRead cookies in Edge/Chrome and save them."""
    if sys.platform != "darwin":
        raise CookieRefreshError("自动从浏览器提取 Cookie 目前仅支持 macOS（Edge/Chrome）。")
    candidates = _candidate_dbs()
    if not candidates:
        raise CookieRefreshError("没有找到 Edge 或 Chrome 的 Cookie 数据库。")
    errors = []
    for db_path in candidates:
        info = _browser_keychain(db_path)
        if not info:
            continue
        service, account, browser = info
        try:
            rows = _read_cookie_rows(db_path)
        except Exception as exc:
            errors.append(str(exc))
            continue
        if not rows:
            continue
        names = {r[1] for r in rows}
        if "wr_vid" not in names or "wr_skey" not in names:
            continue
        try:
            password = _keychain_password(service, account, timeout, allow_prompt=allow_prompt)
        except CookieRefreshError as exc:
            errors.append(str(exc))
            continue
        key = hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1003, 16)
        decrypted = {}
        for host, name, value, encrypted in rows:
            if name not in _NEEDED:
                continue
            try:
                if value:
                    val = value
                else:
                    val = _decrypt_value(host, encrypted, key)
            except Exception:
                val = ""
            if val:
                decrypted[name] = val
        if "wr_vid" not in decrypted or "wr_skey" not in decrypted:
            errors.append("%s Cookie 解密失败" % browser)
            continue
        ordered = [(name, decrypted[name]) for name in _NEEDED if name in decrypted]
        _save_cookie(ordered)
        return {
            "browser": browser,
            "profile": str(db_path),
            "names": [n for n, _v in ordered],
            "updated_at": int(time.time()),
        }
    detail = ("；".join(dict.fromkeys(errors))[:200]) if errors else "未找到已登录的微信读书 Cookie"
    raise CookieRefreshError(
        "没有从 Edge/Chrome 提取到已登录的微信读书 Cookie（%s）。请确认浏览器里已登录 weread.qq.com。" % detail
    )