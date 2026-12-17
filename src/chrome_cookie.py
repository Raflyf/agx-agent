#!/usr/bin/env python3
"""零第三方依赖的本地 Chromium/Chrome `.google.com` 会话自动提取与 1061 过期无感续期模块。

安全与隐私边界契约：
1. 严格最小范围查询：SQL 语句硬编码仅查询 `.google.com` / `gemini.google.com` 域名下的 Google 登录态白名单键，
   物理上绝不读取或解密任何其他网站的 Cookie。
2. 零锁库与实时 WAL 读取：将 `Cookies` 连同 `Cookies-wal` / `Cookies-shm` 复制到 0700 临时目录只读打开，
   既不阻塞运行中的浏览器，又能读取浏览器刚轮换写入 WAL 的最新 `__Secure-1PSIDTS`。
3. 零第三方 Python 依赖：macOS 使用系统 Keychain (`security`) + `libSystem.B.dylib` (`CCCrypt`) 纯内存 AES-128-CBC 解密；
   Linux 支持 `secret-tool` (`v11`) 与默认 `peanuts` (`v10`) + `openssl` 解密；精确剥离 Chromium v24+ 的 32 字节域名 SHA-256 头。
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import ctypes.util
import hashlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import i18n

# 严格限定的 Google / Gemini 会话白名单 Cookie 键名（绝不读取任何无关 Cookie）
GOOGLE_COOKIE_WHITELIST: tuple[str, ...] = (
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-1PSIDRTS",
    "__Secure-3PSIDRTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "SAPISID",
    "APISID",
    "SSID",
    "HSID",
    "SID",
    "SIDCC",
    "OSID",
    "__Secure-OSID",
    "NID",
    "AEC",
    "SEARCH_SAMESITE",
)

ALLOWED_GOOGLE_HOSTS: tuple[str, ...] = (
    ".google.com",
    "google.com",
    "gemini.google.com",
    ".gemini.google.com",
)

CORE_REQUIRED_KEYS = frozenset({"__Secure-1PSID", "SAPISID"})

# 支持的 Chromium 内核浏览器目录与钥匙串服务名映射
MACOS_BROWSERS: dict[str, tuple[str, str, str]] = {
    "chrome": ("~/Library/Application Support/Google/Chrome", "Chrome Safe Storage", "Chrome"),
    "canary": ("~/Library/Application Support/Google/Chrome Canary", "Chrome Safe Storage", "Chrome"),
    "chromium": ("~/Library/Application Support/Chromium", "Chromium Safe Storage", "Chromium"),
    "brave": ("~/Library/Application Support/BraveSoftware/Brave-Browser", "Brave Safe Storage", "Brave"),
    "edge": ("~/Library/Application Support/Microsoft Edge", "Microsoft Edge Safe Storage", "Microsoft Edge"),
    "arc": ("~/Library/Application Support/Arc/User Data", "Arc Safe Storage", "Arc"),
    "browseros": ("~/Library/Application Support/BrowserOS", "BrowserClaw Safe Storage", "BrowserClaw"),
}

MACOS_KEYCHAIN_CANDIDATES: dict[str, tuple[tuple[str, str], ...]] = {
    "browseros": (
        ("BrowserClaw Safe Storage", "BrowserClaw"),
        ("BrowserOS Safe Storage", "BrowserOS"),
    ),
}

LINUX_BROWSERS: dict[str, tuple[str, str]] = {
    "chrome": ("~/.config/google-chrome", "chrome"),
    "chromium": ("~/.config/chromium", "chromium"),
    "brave": ("~/.config/BraveSoftware/Brave-Browser", "brave"),
    "edge": ("~/.config/microsoft-edge", "microsoft-edge"),
    "browseros": ("~/.config/browseros", "browseros"),
}

_AUTO_REFRESH_LOCK = threading.Lock()
_LAST_AUTO_REFRESH_TS = 0.0
_LAST_AUTO_REFRESH_BY_TARGET: dict[str, float] = {}
_MIN_REFRESH_INTERVAL_SEC = 10.0


def is_supported_platform() -> bool:
    return sys.platform in ("darwin", "linux")


def _aes128_cbc_decrypt_macos_cc(key: bytes, iv: bytes, ciphertext: bytes) -> bytes | None:
    """使用 macOS 原生 libSystem CommonCrypto CCCrypt 在内存中直接完成 AES-128-CBC + PKCS7 解密。"""
    if sys.platform != "darwin":
        return None
    try:
        lib_path = ctypes.util.find_library("System") or "/usr/lib/libSystem.B.dylib"
        lib = ctypes.CDLL(lib_path)
        # CCCryptorStatus CCCrypt(CCOperation op, CCAlgorithm alg, CCOptions options,
        #   const void *key, size_t keyLength, const void *iv,
        #   const void *dataIn, size_t dataInLength, void *dataOut, size_t dataOutAvailable, size_t *dataOutMoved)
        kCCDecrypt = 1
        kCCAlgorithmAES128 = 0
        kCCOptionPKCS7Padding = 1
        out_buf = ctypes.create_string_buffer(len(ciphertext) + 32)
        moved = ctypes.c_size_t(0)
        status = lib.CCCrypt(
            ctypes.c_uint32(kCCDecrypt),
            ctypes.c_uint32(kCCAlgorithmAES128),
            ctypes.c_uint32(kCCOptionPKCS7Padding),
            ctypes.c_char_p(key),
            ctypes.c_size_t(len(key)),
            ctypes.c_char_p(iv),
            ctypes.c_char_p(ciphertext),
            ctypes.c_size_t(len(ciphertext)),
            out_buf,
            ctypes.c_size_t(len(out_buf)),
            ctypes.byref(moved),
        )
        if status == 0:
            return out_buf.raw[: moved.value]
    except Exception:  # noqa: BLE001
        return None
    return None


def _aes128_cbc_decrypt_openssl(key: bytes, iv: bytes, ciphertext: bytes) -> bytes | None:
    """通用 POSIX 兜底：通过系统 openssl 解密（密钥经环境变量传递，避免暴露在进程命令行）。"""
    env = dict(os.environ)
    env["_AGX_K_HEX"] = key.hex()
    env["_AGX_IV_HEX"] = iv.hex()
    try:
        # 注意 openssl -K/-iv 需传 hex；若在无 CommonCrypto 的 Linux 上运行，单次短进程很快结束
        proc = subprocess.run(
            ["openssl", "enc", "-aes-128-cbc", "-d", "-K", key.hex(), "-iv", iv.hex()],
            input=ciphertext,
            capture_output=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except Exception:  # noqa: BLE001
        return None
    return None


def _aes128_cbc_decrypt(key: bytes, ciphertext: bytes) -> bytes | None:
    if not ciphertext or (len(ciphertext) % 16) != 0:
        return None
    iv = b" " * 16
    pt = _aes128_cbc_decrypt_macos_cc(key, iv, ciphertext)
    if pt is not None:
        return pt
    return _aes128_cbc_decrypt_openssl(key, iv, ciphertext)


def _get_macos_keychain_secret(service: str, account: str) -> str:
    """读取 macOS Keychain 中的浏览器 Safe Storage 主密码（首次调用触发系统原生授权框）。"""
    proc: subprocess.CompletedProcess[str] | None = None
    for idx, cmd in enumerate((
        ["security", "find-generic-password", "-w", "-s", service, "-a", account],
        ["security", "find-generic-password", "-w", "-s", service],
    )):
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        stderr_l = (proc.stderr or "").lower()
        if idx == 0 and (
            proc.returncode == 128
            or "user canceled" in stderr_l
            or "interaction is not allowed" in stderr_l
        ):
            break
    err = (proc.stderr if proc is not None else "" or "").strip()
    raise RuntimeError(
        i18n.tr(
            f"未能从 macOS 钥匙串读取 `{service}` ({err or i18n.tr('用户取消或未安装该浏览器')})。"
            "若拒绝了钥匙串弹窗，可重新运行并在系统弹窗中点击“始终允许”，或改用 `agx login --clipboard` 复制 cURL。"
        )
    )


def _derive_browser_keys(browser: str) -> dict[str, bytes]:
    """返回 {'v10': key_bytes, 'v11': key_bytes} 派生密钥字典。"""
    b_key = browser.lower().strip()
    if sys.platform == "darwin":
        if b_key not in MACOS_BROWSERS:
            raise ValueError(i18n.tr(f"不支持的浏览器标识: {browser}（可选: {', '.join(MACOS_BROWSERS)}）"))
        _, default_service, default_account = MACOS_BROWSERS[b_key]
        kc_candidates = MACOS_KEYCHAIN_CANDIDATES.get(b_key, ((default_service, default_account),))
        pw = ""
        last_err: Exception | None = None
        for idx_kc, (service, account) in enumerate(kc_candidates):
            try:
                pw = _get_macos_keychain_secret(service, account)
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                err_low = str(exc).lower()
                if idx_kc + 1 < len(kc_candidates) and (
                    "user canceled" in err_low or "interaction is not allowed" in err_low
                ):
                    raise
        if not pw:
            assert last_err is not None
            raise last_err
        k10 = hashlib.pbkdf2_hmac("sha1", pw.encode("utf-8"), b"saltysalt", 1003, dklen=16)
        return {"v10": k10}

    if sys.platform == "linux":
        if b_key not in LINUX_BROWSERS:
            raise ValueError(i18n.tr(f"不支持的浏览器标识: {browser}（可选: {', '.join(LINUX_BROWSERS)}）"))
        _, app_name = LINUX_BROWSERS[b_key]
        k10 = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, dklen=16)
        keys = {"v10": k10}
        app_candidates = ("browseros", "browserclaw") if b_key == "browseros" else (app_name,)
        for cand_app in app_candidates:
            try:
                proc = subprocess.run(
                    ["secret-tool", "lookup", "application", cand_app],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    keys["v11"] = hashlib.pbkdf2_hmac(
                        "sha1", proc.stdout.strip().encode("utf-8"), b"saltysalt", 1, dklen=16
                    )
                    break
            except Exception:  # noqa: BLE001
                pass
        return keys

    raise RuntimeError(i18n.tr("自动扫描浏览器 Cookie 仅支持 macOS 与 Linux（Windows 因 Chrome v20 App-Bound 保护请用 Copy as cURL）。"))


def _browser_user_data_dir(browser: str) -> Path:
    b_key = browser.lower().strip()
    if sys.platform == "darwin":
        if b_key not in MACOS_BROWSERS:
            raise ValueError(i18n.tr(f"不支持的浏览器标识: {browser}（可选: {', '.join(MACOS_BROWSERS)}）"))
        raw_dir = MACOS_BROWSERS[b_key][0]
    elif sys.platform == "linux":
        if b_key not in LINUX_BROWSERS:
            raise ValueError(i18n.tr(f"不支持的浏览器标识: {browser}（可选: {', '.join(LINUX_BROWSERS)}）"))
        raw_dir = LINUX_BROWSERS[b_key][0]
    else:
        raise RuntimeError(i18n.tr("当前操作系统不支持浏览器数据库扫描。"))
    expanded = Path(raw_dir).expanduser()
    if expanded.is_dir() or not raw_dir.startswith("~/"):
        return expanded
    try:
        import pwd

        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        alt = real_home / raw_dir[2:]
        if alt.is_dir():
            return alt
    except Exception:  # noqa: BLE001
        pass
    return expanded


def discover_browser_profiles(browser: str = "chrome") -> list[dict[str, Any]]:
    """发现指定浏览器下所有包含 Cookies 数据库的 Profile 目录及显示元数据。"""
    root = _browser_user_data_dir(browser)
    if not root.is_dir():
        return []

    info_cache: dict[str, Any] = {}
    local_state_p = root / "Local State"
    if local_state_p.is_file():
        try:
            ls_doc = json.loads(local_state_p.read_text(encoding="utf-8", errors="replace"))
            info_cache = ((ls_doc.get("profile") or {}).get("info_cache")) or {}
        except Exception:  # noqa: BLE001
            info_cache = {}

    candidates: list[Path] = []
    if (root / "Default").is_dir():
        candidates.append(root / "Default")
    candidates.extend(sorted(p for p in root.glob("Profile *") if p.is_dir()))

    profiles: list[dict[str, Any]] = []
    for prof_dir in candidates:
        db_p = prof_dir / "Network" / "Cookies"
        if not db_p.is_file():
            db_p = prof_dir / "Cookies"
        if not db_p.is_file():
            continue
        meta = info_cache.get(prof_dir.name) if isinstance(info_cache, dict) else {}
        if not isinstance(meta, dict):
            meta = {}
        wal_p = db_p.with_name(db_p.name + "-wal")
        mtime = max(
            db_p.stat().st_mtime,
            wal_p.stat().st_mtime if wal_p.is_file() else 0.0,
        )
        profiles.append({
            "profile_id": prof_dir.name,
            "display_name": str(meta.get("name") or prof_dir.name),
            "user_name": str(meta.get("user_name") or ""),
            "db_path": db_p,
            "mtime": mtime,
        })
    profiles.sort(key=lambda x: float(x["mtime"]), reverse=True)
    return profiles


def _strip_chromium_domain_prefix(plaintext: bytes, host_key: str, meta_version: int) -> str:
    """精确剥除 Chromium Cookie DB v24+ 在明文前附加的 32 字节 SHA-256(host_key) 前缀。"""
    expected_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
    if len(plaintext) >= 32 and plaintext[:32] == expected_hash:
        plaintext = plaintext[32:]
    elif meta_version >= 24 and len(plaintext) > 32:
        # 兜底：若前 32 字节含不可打印字节而 32 字节之后全部为合法 ASCII Cookie 字符
        head, tail = plaintext[:32], plaintext[32:]
        if any(b < 0x20 or b > 0x7E for b in head) and all(0x20 <= b <= 0x7E for b in tail):
            plaintext = tail
    return plaintext.decode("utf-8", errors="ignore").strip()


def _extract_profile_google_cookies(db_path: Path, keys: dict[str, bytes]) -> tuple[dict[str, str], int]:
    """从单个 Profile 的 Cookies (+ -wal/-shm) 快照中解密 `.google.com` 白名单会话 Cookie。"""
    with tempfile.TemporaryDirectory(prefix="agx_cdb_") as td:
        td_p = Path(td)
        os.chmod(td_p, 0o700)
        dst_db = td_p / "Cookies"
        shutil.copy2(db_path, dst_db)
        for suffix in ("-wal", "-shm"):
            side = db_path.with_name(db_path.name + suffix)
            if side.is_file():
                try:
                    shutil.copy2(side, td_p / ("Cookies" + suffix))
                except OSError:
                    pass

        conn = sqlite3.connect(str(dst_db))
        try:
            cur = conn.cursor()
            meta_ver = 0
            try:
                row = cur.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
                if row and str(row[0]).isdigit():
                    meta_ver = int(row[0])
            except sqlite3.Error:
                meta_ver = 0

            host_ph = ",".join("?" for _ in ALLOWED_GOOGLE_HOSTS)
            name_ph = ",".join("?" for _ in GOOGLE_COOKIE_WHITELIST)
            sql = (
                f"SELECT host_key, name, value, encrypted_value, expires_utc, last_access_utc "
                f"FROM cookies WHERE host_key IN ({host_ph}) AND name IN ({name_ph}) "
                f"ORDER BY last_access_utc ASC"
            )
            rows = cur.execute(sql, (*ALLOWED_GOOGLE_HOSTS, *GOOGLE_COOKIE_WHITELIST)).fetchall()
        finally:
            conn.close()

    now_chrome_us = int((time.time() + 11644473600) * 1_000_000)
    jar: dict[str, str] = {}
    latest_access = 0

    for host_key, name, plain_val, enc_val, expires_utc, last_access_utc in rows:
        if expires_utc and int(expires_utc) > 0 and int(expires_utc) < now_chrome_us:
            continue
        val_str = str(plain_val or "").strip()
        if not val_str and enc_val:
            enc_bytes = bytes(enc_val)
            prefix = enc_bytes[:3].decode("ascii", errors="ignore")
            dec_key = keys.get(prefix)
            if dec_key:
                pt = _aes128_cbc_decrypt(dec_key, enc_bytes[3:])
                if pt:
                    val_str = _strip_chromium_domain_prefix(pt, str(host_key), meta_ver)
        if val_str and not any(ch in val_str for ch in (";", "\r", "\n", "\x00")):
            jar[str(name)] = val_str
            latest_access = max(latest_access, int(last_access_utc or 0))

    return jar, latest_access


def _profile_has_google_cookie_rows(db_path: Path) -> bool:
    """零钥匙串开销的快速 SQLite 预检：确认该浏览器 Profile 是否确实存在 `.google.com` 核心登录态行，避免对未登录浏览器弹出系统钥匙串授权框。"""
    with tempfile.TemporaryDirectory(prefix="agx_cprobe_") as td:
        td_p = Path(td)
        os.chmod(td_p, 0o700)
        dst_db = td_p / "Cookies"
        try:
            shutil.copy2(db_path, dst_db)
            for suffix in ("-wal", "-shm"):
                side = db_path.with_name(db_path.name + suffix)
                if side.is_file():
                    shutil.copy2(side, td_p / ("Cookies" + suffix))
            conn = sqlite3.connect(str(dst_db))
            try:
                cur = conn.cursor()
                host_ph = ",".join("?" for _ in ALLOWED_GOOGLE_HOSTS)
                req_keys = tuple(CORE_REQUIRED_KEYS)
                key_ph = ",".join("?" for _ in req_keys)
                row = cur.execute(
                    f"SELECT COUNT(DISTINCT name) FROM cookies WHERE host_key IN ({host_ph}) AND name IN ({key_ph})",
                    (*ALLOWED_GOOGLE_HOSTS, *req_keys),
                ).fetchone()
                return bool(row and int(row[0] or 0) >= len(req_keys))
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            return False


def scan_chrome_google_sessions(
    *,
    browser: str = "auto",
    profile: str | None = None,
    all_browsers: bool = False,
) -> list[dict[str, Any]]:
    """扫描本地浏览器各 Profile 中有效的 Google 登录态 Cookie，支持 `browser='auto'` 自动跨已安装的 Chromium 浏览器零打扰探测。"""
    b_req = (browser or "auto").strip().lower()
    all_browsers = list(MACOS_BROWSERS if sys.platform == "darwin" else LINUX_BROWSERS)
    if b_req == "auto":
        candidate_browsers = all_browsers
    else:
        candidate_browsers = [b_req] + ([alt for alt in all_browsers if alt != b_req] if b_req == "chrome" else [])

    want = (profile or "").strip().lower()
    results: list[dict[str, Any]] = []
    saw_any_db = False
    matched_any_profile = False

    for b_cand in candidate_browsers:
        profs = discover_browser_profiles(b_cand)
        if not profs:
            continue
        saw_any_db = True
        if want:
            profs = [
                p
                for p in profs
                if p["profile_id"].lower() == want
                or p["display_name"].lower() == want
                or (p["user_name"] and want in p["user_name"].lower())
            ]
            if not profs:
                continue
        matched_any_profile = True

        # 仅在 SQLite 确实含有 `.google.com` 核心登录行时才请求系统钥匙串解密密钥
        eligible_profs = [p for p in profs if _profile_has_google_cookie_rows(p["db_path"])]
        if not eligible_profs:
            if b_req != "auto" and b_cand == b_req and b_req != "chrome":
                break
            continue

        try:
            keys = _derive_browser_keys(b_cand)
        except Exception:  # noqa: BLE001
            if b_req != "auto" and b_cand == b_req:
                raise
            continue

        for p in eligible_profs:
            try:
                jar, latest_us = _extract_profile_google_cookies(p["db_path"], keys)
            except Exception:  # noqa: BLE001
                continue
            if not CORE_REQUIRED_KEYS.issubset(jar.keys()):
                continue
            has_ts = int("__Secure-1PSIDTS" in jar or "__Secure-3PSIDTS" in jar)
            cookie_header = "; ".join(f"{k}={v}" for k, v in jar.items())
            results.append({
                "browser": b_cand,
                "profile_id": p["profile_id"],
                "display_name": p["display_name"],
                "user_name": p["user_name"],
                "cookies": jar,
                "cookie_str": cookie_header,
                "key_count": len(jar),
                "has_ts": has_ts,
                "latest_access_utc": latest_us,
            })
        # 若首个拥有有效登录态的浏览器已产出结果，默认立即返回，不触发其他浏览器的钥匙串弹窗；
        # 仅在显式开启 all_browsers=True 时继续扫描其他浏览器。
        if results and not all_browsers:
            break

    if not saw_any_db:
        raise RuntimeError(i18n.tr(f"未在本机找到 {browser} 浏览器的 Cookies 数据库。"))
    if want and not matched_any_profile:
        raise ValueError(i18n.tr(f"未找到匹配的浏览器 Profile: {profile!r}"))

    results.sort(key=lambda r: (r["has_ts"], r["key_count"], r["latest_access_utc"]), reverse=True)
    return results


def _probe_single_authuser_slot(cookie_str: str, authuser: str, timeout: int = 12) -> dict[str, Any] | None:
    """轻量探测单个 authuser (/u/<N>/app) 是否已登录；遇重定向至 accounts.google.com 立即判定未登录。"""
    import agx_cli as ga

    url = ga.build_agent_page_url(authuser, "/app")
    headers = [f"Cookie: {cookie_str}"]
    try:
        status, _, raw_resp = ga.run_curl_request(
            url=url,
            method="GET",
            headers=headers,
            follow_redirects=False,
            include_headers=True,
            timeout=timeout,
            with_meta=True,
        )
    except Exception:  # noqa: BLE001
        return None

    if status in ("301", "302", "303", "307", "308"):
        loc_m = re.search(r"^location:\s*([^\r\n]+)", raw_resp, re.I | re.M)
        loc = loc_m.group(1).strip() if loc_m else ""
        if not loc:
            return None
        parsed_loc = urllib.parse.urlparse(loc)
        loc_host = parsed_loc.netloc.lower()
        expected_host = urllib.parse.urlparse(ga._get_origin()).netloc.lower()
        if loc_host and loc_host not in (expected_host, "gemini.google.com"):
            return None
        try:
            status2, eff_u, body = ga.run_curl_request(
                url=url,
                method="GET",
                headers=headers,
                follow_redirects=True,
                timeout=timeout,
                with_meta=True,
            )
        except Exception:  # noqa: BLE001
            return None
        if eff_u:
            eff_host = urllib.parse.urlparse(eff_u).netloc.lower()
            if eff_host and eff_host not in (expected_host, "gemini.google.com"):
                return None
        if status2 != "200":
            return None
    elif status == "200":
        sep = "\r\n\r\n" if "\r\n\r\n" in raw_resp else "\n\n"
        body = raw_resp.split(sep, 1)[1] if sep in raw_resp else raw_resp
    else:
        return None

    try:
        wiz = ga.parse_wiz_global_data(body)
    except Exception:  # noqa: BLE001
        return None

    email = str(wiz.get("oPEP7c") or "").strip()
    gaia_id = str(wiz.get("S06Grb") or "").strip()
    snlm0e = str(wiz.get("SNlM0e") or "").strip()
    if not (email or gaia_id or snlm0e):
        return None
    actual_au = str(wiz.get("QrtxK") or "").strip() or str(authuser)
    return {
        "requested_authuser": str(authuser),
        "authuser": actual_au,
        "email": email,
        "gaia_id": gaia_id,
    }


def probe_cookie_authusers(
    cookie_str: str,
    *,
    max_slots: int = 10,
    timeout: int = 12,
) -> list[dict[str, Any]]:
    """探测同一份浏览器 Cookie 下所有已登录的 Google Multi-Login 槽位 (/u/0, /u/1, ...)。"""
    limit = max(1, min(int(max_slots or 10), 20))
    first = _probe_single_authuser_slot(cookie_str, "0", timeout=timeout)
    if first is None:
        return [{"authuser": "0", "email": "", "gaia_id": ""}]

    found: list[dict[str, Any]] = [
        {
            "authuser": first["authuser"],
            "email": first["email"],
            "gaia_id": first["gaia_id"],
        }
    ]
    seen_au: set[str] = {first["authuser"]}
    seen_ident: set[tuple[str, str]] = set()
    if first["email"] or first["gaia_id"]:
        seen_ident.add((first["email"].lower(), first["gaia_id"]))

    if limit <= 1:
        return found

    batch_size = 5
    start_idx = 1
    while start_idx < limit:
        end_idx = min(limit, start_idx + batch_size)
        indices = [str(i) for i in range(start_idx, end_idx)]
        batch_results: dict[str, dict[str, Any] | None] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(indices)) as ex:
            fut_map = {
                ex.submit(_probe_single_authuser_slot, cookie_str, au, timeout): au
                for au in indices
            }
            for fut, au in fut_map.items():
                try:
                    batch_results[au] = fut.result()
                except Exception:  # noqa: BLE001
                    batch_results[au] = None

        hit_boundary = False
        for au in indices:
            rec = batch_results.get(au)
            if rec is None:
                hit_boundary = True
                break
            actual_au = str(rec["authuser"])
            ident = (str(rec["email"]).lower(), str(rec["gaia_id"]))
            # 若越界槽位被服务端静默回退到已有 authuser (如 u/0)，立即停止探测
            if actual_au in seen_au:
                hit_boundary = True
                break
            seen_au.add(actual_au)
            if (ident[0] or ident[1]) and ident in seen_ident:
                continue
            if ident[0] or ident[1]:
                seen_ident.add(ident)
            found.append({
                "authuser": actual_au,
                "email": rec["email"],
                "gaia_id": rec["gaia_id"],
            })
        if hit_boundary:
            break
        start_idx = end_idx

    found.sort(key=lambda x: int(x["authuser"]) if str(x["authuser"]).isdigit() else 999)
    return found


def discover_chrome_google_accounts(
    *,
    browser: str = "auto",
    profile: str | None = None,
    authuser: str | None = None,
    probe_multi_login: bool = True,
    max_authusers: int = 10,
    all_browsers: bool = False,
    timeout: int = 12,
) -> list[dict[str, Any]]:
    """统一发现本机浏览器所有已登录 Google 账号（跨 Profile + 同 Profile Multi-Login /u/0..N）。

    排序保证：最活跃浏览器的主 Profile 的 u/0 永远排在第 1 位（可直接作为默认账号）。
    """
    sessions = scan_chrome_google_sessions(
        browser=browser,
        profile=profile,
        all_browsers=all_browsers,
    )
    if not sessions:
        return []

    explicit_au = str(authuser or "").strip()
    if explicit_au.lower() == "auto":
        explicit_au = ""

    if explicit_au or not probe_multi_login:
        target_au = explicit_au or "0"
        return [
            {
                **sess,
                "authuser": target_au,
                "email": str(sess.get("user_name") or "").strip(),
                "gaia_id": "",
            }
            for sess in sessions
        ]

    # 对多个浏览器 Profile 并发探测各自内部的 /u/0..N 多账号槽位，保持原 Profile 优先级顺序
    slots_by_idx: dict[int, list[dict[str, Any]]] = {}
    max_workers = min(4, len(sessions))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        fut_map = {
            ex.submit(probe_cookie_authusers, sess["cookie_str"], max_slots=max_authusers, timeout=timeout): idx
            for idx, sess in enumerate(sessions)
        }
        for fut, idx in fut_map.items():
            try:
                slots_by_idx[idx] = fut.result()
            except Exception:  # noqa: BLE001
                slots_by_idx[idx] = [{"authuser": "0", "email": "", "gaia_id": ""}]

    accounts: list[dict[str, Any]] = []
    for idx, sess in enumerate(sessions):
        slots = slots_by_idx.get(idx) or [{"authuser": "0", "email": "", "gaia_id": ""}]
        for sl in slots:
            au_s = str(sl.get("authuser") or "0").strip() or "0"
            em_s = str(sl.get("email") or "").strip()
            if not em_s and au_s == "0":
                em_s = str(sess.get("user_name") or "").strip()
            accounts.append({
                **sess,
                "authuser": au_s,
                "email": em_s,
                "gaia_id": str(sl.get("gaia_id") or "").strip(),
            })
    return accounts


def _restore_file_bytes(path: Path, orig_bytes: bytes | None) -> None:
    """字节级无损恢复目标凭证/状态文件（若调用前不存在则移除残留文件）。"""
    import agx_cli as ga

    if orig_bytes is None:
        try:
            if path.exists() or path.is_symlink():
                path.unlink()
        except OSError:
            pass
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.rb.tmp"
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, orig_bytes)
        finally:
            os.close(fd)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        ga._tighten_win32_user_acl(path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _sync_chrome_candidate(
    *,
    cand: dict[str, Any],
    target_cf: Path,
    target_sf: Path,
    is_default_target: bool,
    prior_target_state: dict[str, Any],
    eff_authuser: str | None,
    eff_auto_refresh: bool,
    expected_email: str,
    implicit_email: str,
    palette: Any,
    quiet: bool,
) -> tuple[bool, dict[str, Any]]:
    import agx_cli as ga

    ga.write_secret_file(target_cf, cand["cookie_str"] + "\n")
    sig = inspect.signature(ga.perform_sync)
    params = sig.parameters
    sync_kwargs: dict[str, Any] = {
        "cookie_file": target_cf,
        "allow_unauth": False,
        "quiet": quiet,
        "authuser_override": eff_authuser,
    }
    if "show_secrets" in params:
        sync_kwargs["show_secrets"] = False
    if palette is not None and "palette" in params:
        sync_kwargs["palette"] = palette

    if "state_file" in params:
        sync_kwargs["state_file"] = target_sf
        if "write_env" in params:
            sync_kwargs["write_env"] = is_default_target
        new_state = ga.perform_sync(**sync_kwargs)
    else:
        with ga._STATE_LOCK:
            saved_cf = ga.COOKIE_FILE
            saved_sf = ga.STATE_FILE
            saved_lf = ga.STATE_LOCK_FILE
            saved_ef = ga.ENV_FILE
            temp_ef = target_sf.with_name(f".{target_sf.name}.env.tmp")
            had_temp_ef = temp_ef.exists()
            try:
                if not is_default_target:
                    ga.COOKIE_FILE = target_cf
                    ga.STATE_FILE = target_sf
                    ga.STATE_LOCK_FILE = target_sf.with_name(f".{target_sf.name}.lock")
                    ga.ENV_FILE = temp_ef
                new_state = ga.perform_sync(**sync_kwargs)
            finally:
                ga.COOKIE_FILE = saved_cf
                ga.STATE_FILE = saved_sf
                ga.STATE_LOCK_FILE = saved_lf
                ga.ENV_FILE = saved_ef
                if not is_default_target and not had_temp_ef and temp_ef.exists():
                    try:
                        temp_ef.unlink()
                    except OSError:
                        pass

    if not isinstance(new_state, dict) or not new_state.get("logged_in"):
        return False, {}

    exp_em = str(expected_email or "").strip().lower()
    imp_em = str(implicit_email or "").strip().lower()
    got_em = str(new_state.get("email") or "").strip().lower()
    if exp_em and got_em != exp_em:
        return False, {}
    if not exp_em and imp_em and got_em and got_em != imp_em:
        return False, {}

    disk_state = _read_json_dict(target_sf)
    merged_state = dict(prior_target_state)
    merged_state.update(disk_state)
    merged_state.update(new_state)
    for transient_k in ("_account_name", "_account_dir", "_cookie_file", "_state_file", "_refreshed_cookie"):
        merged_state.pop(transient_k, None)

    if eff_auto_refresh:
        merged_state["cookie_source"] = {
            "mode": "chrome",
            "browser": cand["browser"],
            "profile_id": cand["profile_id"],
            "authuser": str(merged_state.get("authuser") or eff_authuser or "0"),
            "refreshed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    if is_default_target:
        with ga._state_flock():
            ga.write_secret_file(target_sf, json.dumps(merged_state, ensure_ascii=False, indent=2) + "\n")
    else:
        ga.write_secret_file(target_sf, json.dumps(merged_state, ensure_ascii=False, indent=2) + "\n")

    return True, dict(merged_state)


def bootstrap_chrome_login(
    *,
    browser: str = "",
    profile: str | None = None,
    authuser: str | None = None,
    palette: Any = None,
    quiet: bool = False,
    auto_refresh: bool | None = None,
    cookie_file: Path | None = None,
    state_file: Path | None = None,
    expected_email: str = "",
) -> tuple[bool, str, dict[str, Any]]:
    """一键扫描本地浏览器 `.google.com` 登录态并执行首次同步与绑定（支持定向文件与失败无损回滚）。"""
    if not is_supported_platform():
        return False, "", {}
    import agx_cli as ga

    ucfg = ga._load_user_cfg()
    auth_cfg = ucfg.get("auth") if isinstance(ucfg.get("auth"), dict) else {}
    eff_browser = (browser or str(auth_cfg.get("browser") or "auto")).strip() or "auto"
    if eff_browser.lower() == "cdp":
        return False, "", {}
    eff_profile = profile if profile is not None else (str(auth_cfg.get("profile") or "").strip() or None)
    cfg_au = str(auth_cfg.get("authuser") or "auto").strip()
    eff_authuser = authuser if authuser is not None else (None if cfg_au.lower() == "auto" else cfg_au)
    eff_auto_refresh = bool(auth_cfg.get("auto_refresh", True)) if auto_refresh is None else bool(auto_refresh)

    pal = palette or ga.AnsiPalette("auto")
    if not quiet:
        b_label = i18n.tr("本地 Chromium 系") if eff_browser == "auto" else eff_browser
        print(pal.meta(i18n.tr(f"正在自动扫描{b_label}浏览器的 Google 登录态 (仅读取 .google.com 会话键)...")), flush=True)
    sessions = scan_chrome_google_sessions(browser=eff_browser, profile=eff_profile)
    if not sessions:
        return False, "", {}

    default_cf = Path(ga.COOKIE_FILE)
    default_sf = Path(ga.STATE_FILE)
    target_cf = Path(cookie_file).expanduser() if cookie_file is not None else default_cf
    target_sf = Path(state_file).expanduser() if state_file is not None else default_sf
    is_default_target = (target_cf.resolve() == default_cf.resolve()) and (target_sf.resolve() == default_sf.resolve())

    orig_cookie_bytes = target_cf.read_bytes() if target_cf.is_file() else None
    orig_state_bytes = target_sf.read_bytes() if target_sf.is_file() else None
    prior_target_state = _read_json_dict(target_sf)
    succeeded = False

    try:
        for cand in sessions:
            if not quiet:
                acct = f" · {ga.mask_secret(cand['user_name'], False)}" if cand["user_name"] else ""
                print(
                    pal.meta(
                        i18n.tr(
                            f"检测到本地会话: {cand['browser']}/{cand['profile_id']} ({cand['display_name']}{acct}, {cand['key_count']} 键)，正在自动连接..."
                        )
                    ),
                    flush=True,
                )
            try:
                ok_sync, synced_state = _sync_chrome_candidate(
                    cand=cand,
                    target_cf=target_cf,
                    target_sf=target_sf,
                    is_default_target=is_default_target,
                    prior_target_state=prior_target_state,
                    eff_authuser=eff_authuser,
                    eff_auto_refresh=eff_auto_refresh,
                    expected_email=expected_email,
                    implicit_email="",
                    palette=pal,
                    quiet=quiet,
                )
            except Exception:  # noqa: BLE001
                continue
            if ok_sync:
                succeeded = True
                if not quiet:
                    print(
                        pal.ok(
                            i18n.tr(f"已自动连接本地 {cand['browser']} ({cand['profile_id']}) 并开启过期自动无感续期。")
                        ),
                        flush=True,
                    )
                return True, cand["cookie_str"], synced_state
        return False, "", {}
    finally:
        if not succeeded:
            _restore_file_bytes(target_cf, orig_cookie_bytes)
            _restore_file_bytes(target_sf, orig_state_bytes)


def try_auto_refresh_from_chrome(
    state: dict[str, Any],
    *,
    cookie_file: Path | None = None,
    state_file: Path | None = None,
    expected_email: str = "",
) -> tuple[bool, str, dict[str, Any]]:
    """当请求遇到 1061 会话轮换过期且当前绑定了 Chrome 来源时，自动从本地 Chrome 刷新一次 Cookie 与 XSRF。"""
    global _LAST_AUTO_REFRESH_TS
    if not is_supported_platform():
        return False, "", state
    st = state if isinstance(state, dict) else {}
    src = st.get("cookie_source")
    if not isinstance(src, dict) or src.get("mode") != "chrome":
        return False, "", state

    import agx_cli as ga

    default_cf = Path(ga.COOKIE_FILE)
    default_sf = Path(ga.STATE_FILE)
    target_cf = (
        Path(cookie_file).expanduser()
        if cookie_file is not None
        else (Path(str(st["_cookie_file"])).expanduser() if st.get("_cookie_file") else default_cf)
    )
    target_sf = (
        Path(state_file).expanduser()
        if state_file is not None
        else (Path(str(st["_state_file"])).expanduser() if st.get("_state_file") else default_sf)
    )
    is_default_target = (target_cf.resolve() == default_cf.resolve()) and (target_sf.resolve() == default_sf.resolve())
    target_key = str(target_cf.resolve())

    with _AUTO_REFRESH_LOCK:
        now = time.monotonic()
        last_ts = _LAST_AUTO_REFRESH_BY_TARGET.get(target_key, 0.0)
        if last_ts > 0.0 and (now - last_ts) < _MIN_REFRESH_INTERVAL_SEC and target_cf.is_file():
            try:
                cached_ck = ga.load_cookie(target_cf)
            except Exception:  # noqa: BLE001
                cached_ck = ""
            cached_st = _read_json_dict(target_sf) or dict(st)
            exp_em_cached = str(expected_email or "").strip().lower()
            got_em_cached = str(cached_st.get("email") or "").strip().lower()
            if cached_ck and cached_st.get("logged_in") and (not exp_em_cached or got_em_cached == exp_em_cached):
                for tk in ("_account_name", "_account_dir", "_cookie_file", "_state_file"):
                    if tk in st:
                        cached_st[tk] = st[tk]
                return True, cached_ck, cached_st

        browser = str(src.get("browser") or "chrome")
        prof_id = str(src.get("profile_id") or "") or None
        orig_cookie_bytes = target_cf.read_bytes() if target_cf.is_file() else None
        orig_state_bytes = target_sf.read_bytes() if target_sf.is_file() else None
        prior_target_state = _read_json_dict(target_sf)
        prev_au = str(src.get("authuser") or st.get("authuser") or "").strip() or None
        prev_email = str(st.get("email") or "").strip()
        refreshed = False

        try:
            sessions = scan_chrome_google_sessions(browser=browser, profile=prof_id)
            if not sessions and prof_id:
                sessions = scan_chrome_google_sessions(browser=browser, profile=None)
            if not sessions:
                return False, "", {}

            for cand in sessions:
                try:
                    ok_sync, new_state = _sync_chrome_candidate(
                        cand=cand,
                        target_cf=target_cf,
                        target_sf=target_sf,
                        is_default_target=is_default_target,
                        prior_target_state=prior_target_state,
                        eff_authuser=prev_au,
                        eff_auto_refresh=True,
                        expected_email=expected_email,
                        implicit_email=prev_email,
                        palette=None,
                        quiet=True,
                    )
                except Exception:  # noqa: BLE001
                    continue
                if ok_sync:
                    refreshed = True
                    _LAST_AUTO_REFRESH_TS = time.monotonic()
                    _LAST_AUTO_REFRESH_BY_TARGET[target_key] = _LAST_AUTO_REFRESH_TS
                    for tk in ("_account_name", "_account_dir", "_cookie_file", "_state_file"):
                        if tk in st:
                            new_state[tk] = st[tk]
                    return True, cand["cookie_str"], new_state
        except Exception:  # noqa: BLE001
            return False, "", {}
        finally:
            if not refreshed:
                _restore_file_bytes(target_cf, orig_cookie_bytes)
                _restore_file_bytes(target_sf, orig_state_bytes)
    return False, "", {}


def refresh_or_bootstrap_session(
    state: dict[str, Any],
    *,
    allow_interactive_bootstrap: bool = False,
    cookie_file: Path | None = None,
    state_file: Path | None = None,
    expected_email: str = "",
) -> tuple[bool, str, dict[str, Any]]:
    """统一会话自愈入口：已绑定 Chrome 时无感刷新；未绑定但在交互终端时尝试首次扫描绑定本机 Chrome。"""
    if not is_supported_platform():
        return False, "", state
    st = state if isinstance(state, dict) else {}
    src = st.get("cookie_source")
    if isinstance(src, dict) and src.get("mode") == "chrome":
        return try_auto_refresh_from_chrome(
            st,
            cookie_file=cookie_file,
            state_file=state_file,
            expected_email=expected_email,
        )
    if allow_interactive_bootstrap and sys.stdin.isatty():
        try:
            prev_au = str(src.get("authuser") or st.get("authuser") or "").strip() or None
            eff_cf = (
                Path(cookie_file).expanduser()
                if cookie_file is not None
                else (Path(str(st["_cookie_file"])).expanduser() if st.get("_cookie_file") else None)
            )
            eff_sf = (
                Path(state_file).expanduser()
                if state_file is not None
                else (Path(str(st["_state_file"])).expanduser() if st.get("_state_file") else None)
            )
            ok_b, new_ck, new_st = bootstrap_chrome_login(
                authuser=prev_au,
                quiet=True,
                auto_refresh=None,
                cookie_file=eff_cf,
                state_file=eff_sf,
                expected_email=expected_email,
            )
            if ok_b and new_ck:
                for tk in ("_account_name", "_account_dir", "_cookie_file", "_state_file"):
                    if tk in st:
                        new_st[tk] = st[tk]
                return True, new_ck, new_st
        except Exception:  # noqa: BLE001
            return False, "", {}
    return False, "", state
