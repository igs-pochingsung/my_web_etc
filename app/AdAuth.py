# -*- coding: utf-8 -*-
"""
公司 AD 帳號登入（LDAPS simple bind）與登入工作階段。

- 密碼只在 authenticate() 內拿來 bind 一次，不寫檔、不寫 log、不快取。
- 網站沒有 HTTPS：前端先用伺服器公鑰（NaCl box）加密密碼再送，伺服器用 decrypt_password() 解開。
- 登入成功只記「session token（雜湊後）= 帳號」，存在 my_web_etc.AdSessions。

管理者指令（在容器內執行，例：docker compose exec web python AdAuth.py sessions）：
  python AdAuth.py sessions          列出目前已綁定的帳號與裝置數
  python AdAuth.py revoke <帳號>     撤銷該帳號的所有登入
"""
import base64
import hashlib
import json
import os
import re
import secrets
import ssl
import sys
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timedelta

import ldap3
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars
from nacl.exceptions import CryptoError
from nacl.public import Box, PrivateKey, PublicKey

from DBConnect import DB_CONN_INFO, get_mongo_client

# AD 位址、網域、信箱網域由 .env 提供（不寫死在程式內）
LDAP_URL = (os.environ.get("LDAP_URL") or "").strip()
LDAP_DOMAIN = (os.environ.get("LDAP_DOMAIN") or "").strip()
MAIL_DOMAIN = (os.environ.get("MAIL_DOMAIN") or "").strip()
LDAP_BASE_DN = ",".join("dc=" + part for part in LDAP_DOMAIN.split("."))
LDAP_TIMEOUT_SEC = 5

USERNAME_RE = re.compile(r"^[a-z0-9._-]{1,64}$")
UAC_ACCOUNTDISABLE = 2  # userAccountControl 第 2 位元：帳號已停用

FAIL_LIMIT = 3
FAIL_WINDOW_SEC = 15 * 60

SESSION_COOKIE = "my_web_etc_session"
SESSION_MAX_AGE_SEC = 30 * 24 * 3600
SESSION_COLLECTION = "AdSessions"

CHALLENGE_TTL_SEC = 120

MESSAGES = {
    401: "帳號或密碼不對",
    403: "這個帳號沒有公司信箱",
    429: "錯太多次，15 分鐘後再試",
    502: "連不到公司 AD",
}


class AuthError(Exception):
    def __init__(self, status, message=None):
        super().__init__(status)
        self.status = status
        self.message = message or MESSAGES[status]


# --- 帳號格式 ---
def normalize_username(raw):
    name = str(raw or "").strip().lower()
    if not USERNAME_RE.match(name):
        raise AuthError(400, "帳號格式不對（只能用英數字與 . _ -，最長 64 字）")
    return name


# --- 密碼加密傳送（伺服器金鑰只在記憶體，重啟就換一組）---
_SERVER_KEY = PrivateKey.generate()
_CHALLENGES = {}  # challenge -> 到期時間；一次性，防止攔到的密文被重送
_CHALLENGE_LOCK = threading.Lock()


def new_challenge():
    now = time.time()
    challenge = base64.b64encode(secrets.token_bytes(16)).decode()
    with _CHALLENGE_LOCK:
        for k in [k for k, exp in _CHALLENGES.items() if exp < now]:
            del _CHALLENGES[k]
        _CHALLENGES[challenge] = now + CHALLENGE_TTL_SEC
    return {"server_public_key": base64.b64encode(bytes(_SERVER_KEY.public_key)).decode(), "challenge": challenge}


def decrypt_password(data):
    """data：{client_public_key, nonce, ciphertext}（base64）；明文為 JSON {password, challenge}。"""
    try:
        client_pk = PublicKey(base64.b64decode(data["client_public_key"], validate=True))
        nonce = base64.b64decode(data["nonce"], validate=True)
        ciphertext = base64.b64decode(data["ciphertext"], validate=True)
        payload = json.loads(Box(_SERVER_KEY, client_pk).decrypt(ciphertext, nonce).decode("utf-8"))
    except (KeyError, TypeError, ValueError, CryptoError):
        raise AuthError(400, "登入資料無法解讀，請重新整理頁面再試")
    if not isinstance(payload, dict):
        raise AuthError(400, "登入資料無法解讀，請重新整理頁面再試")
    with _CHALLENGE_LOCK:
        exp = _CHALLENGES.pop(str(payload.get("challenge")), None)
    if exp is None or exp < time.time():
        raise AuthError(400, "登入頁已過期，請重新整理頁面再試")
    password = payload.get("password")
    if not isinstance(password, str):
        raise AuthError(400, "請輸入密碼")
    return password


# --- 失敗次數限制（同一帳號或同一來源 15 分鐘內錯 3 次）---
_FAILS = {}  # "u:<帳號>" / "ip:<來源>" -> deque[失敗時間]
_FAIL_LOCK = threading.Lock()


def _recent_fails(key, now):
    q = _FAILS.get(key)
    while q and q[0] <= now - FAIL_WINDOW_SEC:
        q.popleft()
    if q is not None and not q:
        del _FAILS[key]
        return 0
    return len(q) if q else 0


def _check_rate_limit(username, source):
    now = time.time()
    with _FAIL_LOCK:
        if any(_recent_fails(k, now) >= FAIL_LIMIT for k in ("u:" + username, "ip:" + source)):
            raise AuthError(429)


def _record_failure(username, source):
    now = time.time()
    with _FAIL_LOCK:
        for k in ("u:" + username, "ip:" + source):
            _FAILS.setdefault(k, deque()).append(now)


def _clear_user_failures(username):
    with _FAIL_LOCK:
        _FAILS.pop("u:" + username, None)


# --- AD ---
def _ldap_connection(username, password):
    # AD 用內部自簽憑證：只有這條連到 AD 的 TLS 連線不驗證憑證
    tls = ldap3.Tls(validate=ssl.CERT_NONE)
    server = ldap3.Server(LDAP_URL, use_ssl=True, tls=tls, connect_timeout=LDAP_TIMEOUT_SEC, get_info=ldap3.NONE)
    return ldap3.Connection(
        server, user=f"{username}@{LDAP_DOMAIN}", password=password, authentication=ldap3.SIMPLE,
        receive_timeout=LDAP_TIMEOUT_SEC, auto_referrals=False, raise_exceptions=False,
    )


def _search_users(conn, usernames):
    """{帳號(小寫): {"mail": str, "disabled": bool}}；AD 查詢失敗丟 LDAPException（不可當成「找不到」）。"""
    found = {}
    names = sorted(usernames)
    for i in range(0, len(names), 50):
        terms = "".join(f"(sAMAccountName={escape_filter_chars(n)})" for n in names[i:i + 50])
        conn.search(LDAP_BASE_DN, f"(|{terms})", attributes=["sAMAccountName", "mail", "userAccountControl"])
        if conn.result.get("result") != 0:
            raise LDAPException(f"AD search failed: {conn.result.get('description')}")
        for item in conn.response or []:
            if item.get("type") != "searchResEntry":
                continue
            attrs = item["attributes"]
            name = _first(attrs.get("sAMAccountName"))
            if not name:
                continue
            uac = _first(attrs.get("userAccountControl"))
            found[str(name).lower()] = {
                "mail": str(_first(attrs.get("mail")) or ""),
                "disabled": bool(int(uac) & UAC_ACCOUNTDISABLE) if str(uac or "").isdigit() else False,
            }
    return found


def _first(value):
    """沒有載入 schema 時 ldap3 每個屬性都回傳字串 list（['514']），取第一個值。"""
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _revoke_departed(conn, exclude):
    """順便檢查其他已綁定的帳號：AD 找不到或已停用就撤銷。查詢失敗則這次不撤銷任何人。"""
    try:
        bound = set(_sessions().distinct("username")) - {exclude}
        if not bound:
            return
        info = _search_users(conn, bound)
        for name in sorted(bound):
            if name not in info or info[name]["disabled"]:
                print(f"=== AD 離職檢查：撤銷 {name}（{'已停用' if name in info else 'AD 找不到'}），"
                      f"共 {revoke(name)} 個登入 ===")
    except Exception:
        print("=== AD 離職檢查失敗（未撤銷任何帳號）===")
        print(traceback.format_exc())


def authenticate(raw_username, password, source):
    """帳密正確且為在職員工 → {"username", "mail"}；否則丟 AuthError。"""
    username = normalize_username(raw_username)
    if not isinstance(password, str) or password == "":
        # 空密碼一定要在 bind 前擋掉：LDAP 會當成匿名登入而「成功」
        raise AuthError(400, "請輸入密碼")
    if not (LDAP_URL and LDAP_DOMAIN and MAIL_DOMAIN):
        raise AuthError(502, "AD 登入未設定（LDAP_URL / LDAP_DOMAIN / MAIL_DOMAIN）")
    _check_rate_limit(username, source)

    conn = _ldap_connection(username, password)
    password = None
    try:
        try:
            ok = conn.bind()
        except (LDAPException, OSError) as e:
            print(f"=== AD bind error（{username}）：{type(e).__name__}: {e} ===")
            raise AuthError(502)
        finally:
            conn.password = None
        if not ok:
            if conn.result.get("result") == 49:  # invalidCredentials（含帳號鎖定/停用/密碼過期）
                _record_failure(username, source)
                raise AuthError(401)
            print(f"=== AD bind failed（{username}）：{conn.result.get('result')} {conn.result.get('description')} ===")
            raise AuthError(502)
        _clear_user_failures(username)

        try:
            info = _search_users(conn, [username]).get(username)
        except (LDAPException, OSError) as e:
            print(f"=== AD search error（{username}）：{type(e).__name__}: {e} ===")
            raise AuthError(502)
        if not info or not info["mail"].lower().endswith("@" + MAIL_DOMAIN.lower()):
            raise AuthError(403)
        if info["disabled"]:
            raise AuthError(403, "這個帳號已停用")

        _revoke_departed(conn, exclude=username)
        return {"username": username, "mail": info["mail"]}
    finally:
        try:
            conn.unbind()
        except Exception:
            pass


# --- 登入工作階段（DB 只存 token 的 SHA-256）---
_SESSION_COL = None
_SESSION_COL_LOCK = threading.Lock()
_DB_TIMEOUT_MS = 3000


def _sessions():
    global _SESSION_COL
    if _SESSION_COL is None:
        with _SESSION_COL_LOCK:
            if _SESSION_COL is None:
                cfg = DB_CONN_INFO["my_web_etc"]
                cli = get_mongo_client(
                    cfg["mongo_uri"], tls=False, server_selection_timeout_ms=_DB_TIMEOUT_MS,
                    connect_timeout_ms=_DB_TIMEOUT_MS, socket_timeout_ms=_DB_TIMEOUT_MS,
                )
                col = cli[cfg["mongo_db"]][SESSION_COLLECTION]
                col.create_index("username")
                col.create_index("created_at", expireAfterSeconds=SESSION_MAX_AGE_SEC)
                _SESSION_COL = col
    return _SESSION_COL


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(username, ip, user_agent):
    token = secrets.token_urlsafe(32)
    _sessions().insert_one({
        "_id": _token_hash(token), "username": username, "ip": ip,
        "user_agent": (user_agent or "")[:300], "created_at": datetime.utcnow(),
    })
    return token


def session_user(token):
    if not token:
        return None
    doc = _sessions().find_one({"_id": _token_hash(token)})
    # TTL 索引約每分鐘才清一次，這裡再檢查一次期限
    if not doc or doc["created_at"] < datetime.utcnow() - timedelta(seconds=SESSION_MAX_AGE_SEC):
        return None
    return doc["username"]


def delete_session(token):
    if token:
        _sessions().delete_one({"_id": _token_hash(token)})


def revoke(username):
    """撤銷該帳號的所有登入，回傳撤銷數量。"""
    return _sessions().delete_many({"username": username}).deleted_count


def _main(argv):
    if argv[:1] == ["sessions"] and len(argv) == 1:
        rows = list(_sessions().aggregate([
            {"$group": {"_id": "$username", "count": {"$sum": 1}, "last": {"$max": "$created_at"}}},
            {"$sort": {"_id": 1}},
        ]))
        for r in rows:
            print(f"{r['_id']}\t{r['count']} 個登入\t最近登入 {r['last']:%Y-%m-%d %H:%M} UTC")
        print(f"共 {len(rows)} 個帳號")
        return 0
    if argv[:1] == ["revoke"] and len(argv) == 2:
        name = normalize_username(argv[1])
        print(f"已撤銷 {name} 的 {revoke(name)} 個登入")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(_main(sys.argv[1:]))
    except AuthError as e:
        print(e.message)
        sys.exit(2)
