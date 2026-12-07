# -*- coding: utf-8 -*-
from flask import Flask, render_template, request, redirect, url_for, jsonify, make_response, abort, send_from_directory, g
import os
import re
from werkzeug.serving import WSGIRequestHandler
import webbrowser
from OpenWeb import getIpOption, getIpFromOption, getReportIpOptions, getUrl
import json
from datetime import datetime
import traceback
import time
import uuid
import threading
import hmac
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from DBConnect import get_connect_log_config, get_mongo_client, list_envs, get_db_conn, get_proxy_secret, DB_CONN_INFO
from FishTeeYanAnalyzeWeb import init_play_fish_analyze_routes
from ExperienceMeetingAnalyzeWeb import init_experience_meeting_analyze_routes
from BufferKioskInfoWeb import init_buffer_kiosk_info_routes
from EventFishScheduleWeb import init_event_fish_schedule_routes
from FishPlayerInOutAnalyzeWeb import init_player_traffic_monitor_routes
import AdAuth

app = Flask(__name__)

# --- connect_prod warning gate / local logging ---
PROD_ACK_COOKIE = "my_web_etc_prod_ack"
# 同意後短期內不再重跳（cookie + in-memory token 同步）
PROD_ACK_MAX_AGE_SEC = 15 * 60  # 15 分鐘
_LOCAL_MONGO_CLIENT = None
_LOCAL_MONGO_INIT_LOCK = threading.Lock()
_PROD_ACK_TOKENS = {}
# URL/API 用 token TTL 與 cookie 對齊（表單未帶 token 時仍可靠 cookie）
PROD_ACK_TOKEN_TTL_SEC = PROD_ACK_MAX_AGE_SEC
# ConnectLog 專用短 timeout，避免擋住正式頁轉跳
_CONNECT_LOG_TIMEOUT_MS = 800


def _no_cache(resp):
    """
    避免警告頁被瀏覽器/代理快取而造成「看似可跳過」的情況。
    """
    try:
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    except Exception:
        pass
    return resp


def _is_truthy(v):
    if v is None:
        return False
    s = str(v).strip().lower()
    return s in ("1", "true", "yes", "y", "on")


def _purge_expired_prod_ack_tokens(now=None) -> None:
    now = time.time() if now is None else now
    expired = [k for k, exp in _PROD_ACK_TOKENS.items() if exp <= now]
    for k in expired:
        _PROD_ACK_TOKENS.pop(k, None)


def _issue_prod_ack_token(ttl_sec=None) -> str:
    """發放正式機放行 token，並寫入記憶體表。"""
    token = uuid.uuid4().hex
    ttl = int(ttl_sec if ttl_sec is not None else PROD_ACK_TOKEN_TTL_SEC)
    _PROD_ACK_TOKENS[token] = time.time() + max(1, ttl)
    return token


def _set_prod_ack_cookie(resp, token: str):
    """同意後寫入短期 cookie；之後同瀏覽器操作不必再帶 __prod_ack。"""
    try:
        resp.set_cookie(
            PROD_ACK_COOKIE,
            token,
            max_age=PROD_ACK_MAX_AGE_SEC,
            httponly=True,
            samesite="Lax",
            path="/",
        )
    except Exception:
        pass
    return resp


def _prod_ack_token_from_request() -> str:
    """從 query / form / cookie 取出放行 token（任一即可）。"""
    try:
        t = (request.args.get("__prod_ack") or "").strip()
        if t:
            return t
    except Exception:
        pass
    try:
        if request.method in ("POST", "PUT", "PATCH"):
            t = (request.form.get("__prod_ack") or "").strip()
            if t:
                return t
    except Exception:
        pass
    try:
        return (request.cookies.get(PROD_ACK_COOKIE) or "").strip()
    except Exception:
        return ""


def _has_valid_prod_ack() -> bool:
    """
    是否已在短期內同意正式機警告。

    優先認 cookie（瀏覽器 max_age 控管，查詢/表單不必帶參數）；
    其次認 query/form 的 __prod_ack（相容 GameMonitor / 舊頁面 JS）。
    """
    try:
        cookie_val = (request.cookies.get(PROD_ACK_COOKIE) or "").strip()
        if cookie_val:
            return True
    except Exception:
        pass

    token = _prod_ack_token_from_request()
    if not token:
        return False
    now = time.time()
    _purge_expired_prod_ack_tokens(now)
    exp = _PROD_ACK_TOKENS.get(token)
    return bool(exp and exp > now)


def _get_connect_prod():
    # 不依賴 connect_prod 參數（避免被繞過）
    # 規則：
    # - 若 db_env=macross-prod => 視為 connect_prod
    # - 若 endpoint 屬於明確的 prod page => 視為 connect_prod
    # - 若 path 屬於明確的 prod page（保險） => 視為 connect_prod
    try:
        if str(request.args.get("db_env") or "").strip().lower() in ("macross-prod", "sssapi-prod"):
            return True
    except Exception:
        pass
    try:
        if str(request.path or "").startswith("/KioskBufferInfoMacrossProd"):
            return True
    except Exception:
        pass
    try:
        if str(request.path or "").startswith("/KioskBufferInfoSssapiProd"):
            return True
    except Exception:
        pass
    try:
        if str(request.path or "").startswith("/PlayerTrafficMonitorSssapiProd"):
            return True
    except Exception:
        pass
    try:
        if str(request.path or "").startswith("/EventFishScheduleMacrossProd"):
            return True
    except Exception:
        pass
    try:
        if str(request.path or "").startswith("/EventFishScheduleSssapiProd"):
            return True
    except Exception:
        pass
    try:
        if str(request.path or "").startswith("/PlayFishAnalyzeSssapiProd"):
            return True
    except Exception:
        pass
    ep = getattr(request, "endpoint", None)
    if ep in (
        "kiosk_buffer_info_macross_prod",
        "kiosk_buffer_info_sssapi_prod",
        "event_fish_schedule_macross_prod",
        "event_fish_schedule_sssapi_prod",
        "player_traffic_monitor_sssapi_prod",
        "play_fish_analyze_sssapi_prod",
    ):
        return True
    return False


def _get_local_mongo():
    """正式機警告頁日誌用：連到主機 Mongo（設定見 DBConnect.ProdWarning）。"""
    global _LOCAL_MONGO_CLIENT
    if _LOCAL_MONGO_CLIENT is not None:
        return _LOCAL_MONGO_CLIENT
    with _LOCAL_MONGO_INIT_LOCK:
        if _LOCAL_MONGO_CLIENT is not None:
            return _LOCAL_MONGO_CLIENT
        try:
            cfg = get_connect_log_config()
            uri = (cfg.get("mongo_uri") or "").strip()
            if not uri:
                return None
            cli = get_mongo_client(
                uri,
                appname="my_web_etc_connect_log",
                server_selection_timeout_ms=_CONNECT_LOG_TIMEOUT_MS,
                connect_timeout_ms=_CONNECT_LOG_TIMEOUT_MS,
                socket_timeout_ms=_CONNECT_LOG_TIMEOUT_MS,
                tls=False,
                tls_allow_invalid_certs=False,
            )
            # 短 ping：失敗則不 cache，避免之後 insert 卡住請求
            cli.admin.command("ping")
            _LOCAL_MONGO_CLIENT = cli
            return _LOCAL_MONGO_CLIENT
        except Exception:
            print("=== ConnectLog mongo client init failed ===")
            print(traceback.format_exc())
            return None


def _log_connect(event, extra=None):
    """
    記錄連線資訊到 ConnectLog（背景寫入，不擋頁面回應）。
    """
    try:
        cfg = get_connect_log_config()
        doc = {
            "ts_utc": datetime.utcnow(),
            "event": event,
            "remote_addr": request.headers.get("X-Forwarded-For", request.remote_addr),
            "method": request.method,
            "path": request.path,
            "full_path": request.full_path,
            "query": dict(request.args),
            "user_agent": request.headers.get("User-Agent", ""),
            "referer": request.headers.get("Referer", ""),
            "connect_prod": True,
        }
        if extra and isinstance(extra, dict):
            doc.update(extra)
        db_name = cfg.get("mongo_db") or "my_web_etc"
        col_name = cfg.get("mongo_collection") or "ConnectLog"
    except Exception:
        print("=== ConnectLog build doc failed ===")
        print(traceback.format_exc())
        return

    def _worker():
        try:
            cli = _get_local_mongo()
            if cli is None:
                return
            cli[db_name].get_collection(col_name).insert_one(doc)
        except Exception:
            print("=== ConnectLog insert failed ===")
            print(traceback.format_exc())

    threading.Thread(target=_worker, name="ConnectLogWriter", daemon=True).start()


@app.context_processor
def inject_connect_prod():
    return {"connect_prod": _get_connect_prod()}


def _is_trusted_proxy(secret_header) -> bool:
    """X-Proxy-Secret 與 nginx 共用密鑰相符才信任（bytes 比對，避免非 ASCII 時 compare_digest 例外）。"""
    secret = get_proxy_secret()
    return bool(secret) and hmac.compare_digest((secret_header or "").encode("utf-8"), secret.encode("utf-8"))


def get_client_ip():
    """
    經 nginx（5488，帶正確 X-Proxy-Secret）進來才回傳真實用戶端 IP，作為個人設定的帳號；
    直連 5487 無法分辨來源，回傳 None（個人設定功能應關閉）。
    """
    if not _is_trusted_proxy(request.headers.get("X-Proxy-Secret")):
        return None
    return request.headers.get("X-Real-IP") or None


class _RealIpLogHandler(WSGIRequestHandler):
    """存取 log 結尾附上真實用戶端 IP（僅經 nginx 且密鑰相符時）。"""

    def log(self, type, message, *args):
        env = getattr(self, "environ", None) or {}
        if _is_trusted_proxy(env.get("HTTP_X_PROXY_SECRET")):
            message += " real_ip=%s"
            args += (env.get("HTTP_X_REAL_IP", "-"),)
        super().log(type, message, *args)


# nginx 對外 port（經此進來才能辨識真實 IP）；AD 登入只開放走這個 port
ACCOUNT_PROXY_PORT = 5488


def _proxy_url(path):
    """同 host、改走 nginx port 的網址。"""
    host = request.host
    hostname = host if host.endswith("]") else host.rsplit(":", 1)[0]  # 保留 IPv6 的 [::1]
    return f"{request.scheme}://{hostname}:{ACCOUNT_PROXY_PORT}{path}"


def _account_login_url():
    """功能選單「登入」：5488 的登入頁，登入後回到目前這頁（cookie 不分 port，5487 也會是登入狀態）。"""
    return _proxy_url(url_for("login", next=request.full_path.rstrip("?")))


def _current_user():
    """登入中的 AD 帳號（session cookie 對到 AdSessions）；未登入或 DB 異常為 None。"""
    if "account_user" not in g:
        try:
            g.account_user = AdAuth.session_user(request.cookies.get(AdAuth.SESSION_COOKIE))
        except Exception:
            print("=== session lookup failed ===")
            print(traceback.format_exc())
            g.account_user = None
    return g.account_user


@app.context_processor
def inject_account():
    # 模板以 {% if account_user %} 決定是否顯示帳號相關功能（未登入時顯示「登入」）
    username = _current_user()
    if not username:
        return {"account_user": None, "account_login_url": _account_login_url(), "account_display_name": None,
                "account_prototypes": []}
    try:
        account = _load_account(username)
        display_name = account["display_name"]
        prototypes = _allowed_prototypes(account)
    except Exception:
        # DB 異常不影響頁面：功能列退回只顯示帳號，prototype 視同無權限
        print("=== account load failed (topbar) ===")
        print(traceback.format_exc())
        display_name = username
        prototypes = []
    return {"account_user": username, "account_login_url": None, "account_display_name": display_name,
            "account_prototypes": prototypes}


@app.before_request
def prod_warning_gate():
    if not _get_connect_prod():
        return None

    # allow warning endpoints
    if request.path.startswith("/ProdWarning"):
        return None

    # 短期放行：cookie / query / form 的 __prod_ack（同意後 15 分鐘內不重跳）
    if _has_valid_prod_ack():
        _log_connect("page_view", {"ack_token": "ok"})
        return None

    # keep original url (no-cache redirect)
    next_url = request.full_path
    if next_url.endswith("?"):
        next_url = next_url[:-1]
    return _no_cache(redirect(url_for("prod_warning", next=next_url)))


@app.route("/ProdWarning", methods=["GET"], endpoint="prod_warning")
def prod_warning():
    nxt = request.args.get("next") or "/"
    # 若 cookie 仍有效，直接導回目標頁（避免多餘警告頁）
    if _has_valid_prod_ack():
        return _no_cache(redirect(nxt))
    cancel = "/"
    try:
        cancel = request.headers.get("Referer") or "/"
    except Exception:
        cancel = "/"
    resp = make_response(
        render_template(
        "ProdWarning.html",
        # topbar context
        brand_title="正式機風險提示",
        brand_url=url_for("index"),
        active_route="prod_warning",
        show_env_select=False,
        db_env=(request.args.get("db_env", "macross-test") or "macross-test").strip(),
        db_presets=["macross-test", "sssapi-test"],
        next_url=nxt,
        cancel_url=cancel,
        ack_minutes=max(1, int(PROD_ACK_MAX_AGE_SEC // 60)),
        )
    )
    return _no_cache(resp)


# --- 遊戲監控工具（整合頁）設定 ---
# 6 環境（依品牌分組），is_prod 決定是否跳氣泡警告
GAME_MONITOR_ENVS = [
    {"value": "sssapi-test",  "label": "SSSAPI · test", "is_prod": False},
    {"value": "sssapi-stg",   "label": "SSSAPI · stg",  "is_prod": False},
    {"value": "sssapi-prod",  "label": "SSSAPI · prod", "is_prod": True},
    {"value": "macross-test", "label": "Macross · test", "is_prod": False},
    {"value": "macross-stg",  "label": "Macross · stg",  "is_prod": False},
    {"value": "macross-prod", "label": "Macross · prod", "is_prod": True},
]

# 各工具與 DB_CONN_INFO 的對應：
# - conn_page：DBConnect.DB_CONN_INFO 的 key（用來動態判斷各 env 是否已設定連線）
# - base_path：非正式環境(test/stg)用的參數路由（?db_env=<env>）
# - prod_routes：正式環境(prod)專用路由（prod 需獨立 route，故仍需在此列出）
_GM_TOOL_DEFS = [
    {
        "key": "kiosk_buffer",
        "label": "Kiosk Buffer 資訊",
        "conn_page": "BufferKioskInfoWeb",
        "base_path": "/KioskBufferInfo",
        "prod_routes": {
            "macross-prod": "/KioskBufferInfoMacrossProd",
            "sssapi-prod": "/KioskBufferInfoSssapiProd",
        },
    },
    {
        "key": "event_fish_schedule",
        "label": "活動魚排程",
        "conn_page": "EventFishScheduleWeb",
        "base_path": "/EventFishSchedule",
        "prod_routes": {
            "macross-prod": "/EventFishScheduleMacrossProd",
            "sssapi-prod": "/EventFishScheduleSssapiProd",
        },
    },
    {
        "key": "player_traffic",
        "label": "玩家流量監控",
        "conn_page": "FishPlayerInOutAnalyzeWeb",
        "base_path": "/PlayerTrafficMonitor",
        "prod_routes": {
            "sssapi-prod": "/PlayerTrafficMonitorSssapiProd",
        },
    },
    {
        "key": "play_fish_analyze",
        "label": "玩家遊玩狀況分析",
        "conn_page": "FishTeeYanAnalyzeWeb",
        "base_path": "/PlayFishAnalyze",
        "prod_routes": {
            "sssapi-prod": "/PlayFishAnalyzeSssapiProd",
        },
    },
]


def _build_game_monitor_tools():
    """依 DB_CONN_INFO 動態判斷各工具在哪些環境已設定連線，回傳前端用的 tools。"""
    tools = []
    for d in _GM_TOOL_DEFS:
        urls = {}
        for env in list_envs(d["conn_page"]):
            if env == "default":
                continue
            if not get_db_conn(d["conn_page"], env):
                continue
            if env.endswith("-prod"):
                # 正式環境需有專用路由才點亮
                route = d["prod_routes"].get(env)
                if route:
                    urls[env] = route
            else:
                urls[env] = f"{d['base_path']}?db_env={env}"
        tools.append({"key": d["key"], "label": d["label"], "urls": urls})
    return tools


@app.route("/GameMonitor", methods=["GET"], endpoint="game_monitor")
def game_monitor():
    return render_template(
        "GameMonitor.html",
        brand_title="遊戲監控工具",
        brand_url=url_for("index"),
        active_route="game_monitor",
        envs=GAME_MONITOR_ENVS,
        tools=_build_game_monitor_tools(),
    )


@app.route("/GameMonitor/prod_ack", methods=["POST"], endpoint="game_monitor_prod_ack")
def game_monitor_prod_ack():
    """氣泡警告同意後發放正式機放行 token + cookie（短期內 iframe 內操作不重跳）。"""
    _log_connect("ack", {"via": "game_monitor", "env": (request.form.get("env") or "").strip()})
    token = _issue_prod_ack_token()
    resp = make_response(jsonify({"token": token, "ttl_sec": PROD_ACK_TOKEN_TTL_SEC}))
    _set_prod_ack_cookie(resp, token)
    return _no_cache(resp)


@app.route("/ProdWarning/accept", methods=["POST"], endpoint="prod_warning_accept")
def prod_warning_accept():
    agree = _is_truthy(request.form.get("agree"))
    nxt = request.form.get("next") or "/"
    if not agree:
        return _no_cache(redirect(url_for("prod_warning", next=nxt)))

    _log_connect("ack", {"next": nxt})
    token = _issue_prod_ack_token()

    # append token to next url（舊頁面 JS 仍可能依賴 URL token；cookie 為主要放行）
    try:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

        sp = urlsplit(nxt)
        q = dict(parse_qsl(sp.query, keep_blank_values=True))
        q["__prod_ack"] = token
        nxt2 = urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(q, doseq=True), sp.fragment))
    except Exception:
        sep = "&" if ("?" in nxt) else "?"
        nxt2 = nxt + sep + "__prod_ack=" + token

    resp = make_response(redirect(nxt2))
    _set_prod_ack_cookie(resp, token)
    return _no_cache(resp)

# Redis 連線設定
try:
    import redis  # type: ignore
except Exception:  # pragma: no cover
    redis = None  # type: ignore
    redis_client = None
else:
    try:
        from DBConnect import get_redis_client
        redis_client = get_redis_client()
    except Exception:  # pragma: no cover
        redis_client = None

# Register Fish analyze web routes
init_play_fish_analyze_routes(app)
# Register Experience Meeting analyze routes
init_experience_meeting_analyze_routes(app)
# Register Kiosk Buffer info route (not in topbar list)
init_buffer_kiosk_info_routes(app)
# Register EventFishSchedule routes
init_event_fish_schedule_routes(app)
# Register 玩家流量監測工具 (FishPlayerInOutTime P0/P1/P2)
init_player_traffic_monitor_routes(app)


@app.route('/api/ip_list', methods=['GET'])
def api_ip_list():
    """回傳可用的 IP 選項清單，供 Agent Skill 動態查詢"""
    return jsonify({
        'ip_options': getIpOption(),
        'games': [
            {"code": "ZombieAwaken",           "name": "惡靈覺醒",         "type": "魚機"},
            {"code": "LuckyBuddha",            "name": "彌勒佛",           "type": "魚機"},
            {"code": "MrFortune",              "name": "至尊財神",         "type": "魚機"},
            {"code": "MoneyTree",              "name": "搖錢樹",           "type": "魚機"},
            {"code": "IceFire",                "name": "冰焰龍戰",         "type": "魚機"},
            {"code": "AladdinAdventure",       "name": "阿拉丁冒險",       "type": "魚機"},
            {"code": "Circus",                 "name": "馬戲團",           "type": "魚機"},
            {"code": "SuperStar",              "name": "明星派對",         "type": "魚機"},
            {"code": "OceanParadise",          "name": "海洋開拓者",       "type": "魚機"},
            {"code": "AgeOfFrost",             "name": "泰坦冰紀元",       "type": "魚機"},
            {"code": "CatFish",                "name": "功夫喵",           "type": "魚機"},
            {"code": "JackpotFrenzy",          "name": "彩金狂飆",         "type": "魚機"},
            {"code": "RagingDragonDeluxe",     "name": "炙焰魔龍",         "type": "魚機"},
            {"code": "AladdinMirage",          "name": "阿拉丁2",          "type": "魚機"},
            {"code": "GoldenBuffalo",          "name": "野牛",             "type": "魚機"},
            {"code": "TycoonLegends",          "name": "富豪傳說",         "type": "魚機"},
            {"code": "PiggyFortunes",          "name": "三隻小豬",         "type": "魚機"},
            {"code": "ChampionShot",           "name": "冠軍射門",         "type": "魚機"},
            {"code": "CleopatraMummy",         "name": "木乃伊",           "type": "魚機"},
            {"code": "SkyKing",                "name": "雷霆戰機",         "type": "類魚"},
            {"code": "ZombieCarnival",         "name": "萬聖派對",         "type": "類魚"},
            {"code": "GhostHunters",           "name": "魔鬼剋星",         "type": "類魚"},
            {"code": "SuperStarHighRoller",    "name": "明星派對高廳館",   "type": "高分"},
            {"code": "CatFishHighRoller",      "name": "功夫喵高廳館",     "type": "高分"},
            {"code": "AladdinMirageHighRoller","name": "阿拉丁2高廳館",    "type": "高分"},
            {"code": "TycoonLegendsHighRoller","name": "富豪傳說高廳館",   "type": "高分"},
            {"code": "SkyKingHighRoller",      "name": "雷霆戰機高廳館",   "type": "類魚"},
        ],
        'langs': ['en-us', 'zh-cn'],
    })


@app.route('/', methods=['GET'])
def index():
    db_env = (request.args.get("db_env", "macross-test") or "macross-test").strip()
    client_ips = getIpOption()
    selected_client_ip = "Client - ICE"
    selected_server_ip = "DEV - Cross(macross-dev)"
    games = [
        # 5701
        {"display": "惡靈覺醒", "value": "ZombieAwaken"}, # 5702
        {"display": "彌勒佛", "value": "LuckyBuddha"}, # 5703
        # 5704
        {"display": "至尊財神", "value": "MrFortune"}, # 5705
        {"display": "搖錢樹", "value": "MoneyTree"}, # 5706
        {"display": "冰焰龍戰", "value": "IceFire"}, # 5707
        {"display": "阿拉丁冒險", "value": "AladdinAdventure"}, # 5708
        {"display": "馬戲團", "value": "Circus"}, # 5709
        {"display": "明星派對", "value": "SuperStar"}, # 5710
        {"display": "海洋開拓者", "value": "OceanParadise"}, # 5711
        {"display": "泰坦冰紀元", "value": "AgeOfFrost"}, # 5712
        {"display": "功夫喵", "value": "CatFish"}, # 5713
        {"display": "彩金狂飆", "value": "JackpotFrenzy"}, # 5714
        {"display": "炙焰魔龍", "value": "RagingDragonDeluxe"}, # 5715
        {"display": "阿拉丁2", "value": "AladdinMirage"}, # 5716
        {"display": "野牛", "value": "GoldenBuffalo"}, # 5717
        {"display": "富豪傳說", "value": "TycoonLegends"}, # 5718
        {"display": "三隻小豬", "value": "PiggyFortunes"}, # 5719
        {"display": "至尊財神", "value": "MrFortuneTree"}, # 5720
        {"display": "冠軍射門", "value": "ChampionShot"}, # 5721
        {"display": "木乃伊", "value": "CleopatraMummy"}, # 5722
        {"display": "冠軍射門 X JK8", "value": "ChampionShotJK8", "kind": "聯名"}, # 5724
        {"display": "冠軍射門 X SyarikatMR", "value": "ChampionShotSyarikatMR", "kind": "聯名"}, # 5725
        {"display": "冠軍射門 X SyarikatCUCI", "value": "ChampionShotSyarikatCUCI", "kind": "聯名"}, # 5726
        {"display": "彩金狂飆 X JK8", "value": "JackpotFrenzyJK8", "kind": "聯名"}, # 5727
        {"display": "明星派對高廳館", "value": "SuperStarHighRoller", "kind": "高分"}, # 5728
        {"display": "功夫喵高廳館", "value": "CatFishHighRoller", "kind": "高分"}, # 5729
        {"display": "阿拉丁2高廳館", "value": "AladdinMirageHighRoller", "kind": "高分"}, # 5730
        {"display": "富豪傳說高廳館", "value": "TycoonLegendsHighRoller", "kind": "高分"}, # 5731
        {"display": "三隻小豬高廳館", "value": "PiggyFortunesHighRoller", "kind": "高分"}, # 5732
        {"display": "冠軍射門 X 100VIP", "value": "ChampionShot100VIP", "kind": "聯名"}, # 5733
        {"display": "冠軍射門高廳館", "value": "ChampionShotHighRoller", "kind": "高分"}, # 5734
        # -------
        {"display": "雷霆戰機", "value": "SkyKing", "kind": "類魚"}, # 5901
        {"display": "萬聖派對(射繩)", "value": "ZombieCarnival", "kind": "類魚"}, # 5902
        {"display": "雷霆戰機高廳館", "value": "SkyKingHighRoller", "kind": "類魚"}, # 5903
        {"display": "魔鬼剋星", "value": "GhostHunters", "kind": "類魚"}, # 5904
        {"display": "魔鬼剋星高廳館", "value": "GhostHuntersHighRoller", "kind": "類魚"}, # 5905

    ]
    langs = ["en-us", "zh-cn"]
    kind_list = ["魚機", "聯名", "高分", "類魚"]
    tmp = {k: [] for k in kind_list}
    for g in games:
        k = g.pop("kind","魚機")
        if k not in kind_list:
            continue
        tmp[k].append(g)
    ordered_games = []
    for k in kind_list:
        ordered_games.append({"display": k, "value": "- - - - - -"})
        ordered_games.extend(sorted(tmp.get(k,[]), key=lambda x: x['value']))
    ordered_games = [{"display": "{} - {}".format(game['value'], game['display']), "value": game['value']} for game in ordered_games]
    return render_template(
        'SifuLink.html',
        client_ips=client_ips,
        report_ips=getReportIpOptions(),
        games=ordered_games,
        langs=langs,
        selected_client_ip=selected_client_ip,
        selected_server_ip=selected_server_ip,
        # topbar context
        brand_title="魚機私服連結轉跳",
        brand_url=url_for("index"),
        active_route="index",
        show_env_select=False,
        db_env=db_env,
        db_presets=["macross-test", "sssapi-test"],
    )


@app.route('/api/sifulink_check', methods=['POST'])
def sifulink_check():
    """
    SifuLink 頁面連線偵測：TCP 連線測試 Client(IP:Port) 與 Server(8080/18080/5000)。
    """
    import socket as _socket

    data = request.get_json(silent=True) or {}
    targets = []

    # Client 與 Server 判定分開：帶哪組參數就測哪組
    if data.get('client_ip'):
        try:
            client_ip = getIpFromOption(data.get('client_ip'))
        except KeyError:
            return jsonify({"error": "invalid client_ip option"}), 400
        # Client 固定測 7456~7460，輸入的 port 不在範圍內時額外測
        client_ports = list(range(7456, 7461))
        try:
            input_port = int(data.get('client_port'))
            if input_port not in client_ports:
                client_ports.append(input_port)
        except (TypeError, ValueError):
            pass
        targets += [{"key": "client_{}".format(p), "host": client_ip, "port": p} for p in client_ports]

    if data.get('server_ip'):
        try:
            server_ip = getIpFromOption(data.get('server_ip'))
        except KeyError:
            return jsonify({"error": "invalid server_ip option"}), 400
        targets += [
            {"key": "login", "host": server_ip, "port": 8080},
            {"key": "table", "host": server_ip, "port": 18080},
            {"key": "socket", "host": server_ip, "port": 5000},
        ]

    if not targets:
        return jsonify({"error": "no target"}), 400

    def _check(t):
        start = time.time()
        try:
            conn = _socket.create_connection((t["host"], t["port"]), timeout=1)
            conn.close()
            return {"key": t["key"], "host": t["host"], "port": t["port"],
                    "ok": True, "latency_ms": int((time.time() - start) * 1000)}
        except Exception as e:
            return {"key": t["key"], "host": t["host"], "port": t["port"],
                    "ok": False, "error": str(e)}

    results = {}
    threads = []

    def _run(t):
        results[t["key"]] = _check(t)

    for t in targets:
        th = threading.Thread(target=_run, args=(t,))
        th.start()
        threads.append(th)
    for th in threads:
        th.join()

    return jsonify(results)


# --- SifuLink Server 連線通報（Telegram Bot）---
# token / chat_id 由環境變數提供（docker-compose environment）；未設定時通報回覆未設定
_TG_BOT_TOKEN = (os.environ.get("TG_BOT_TOKEN") or "").strip()
_TG_CHAT_ID = (os.environ.get("TG_CHAT_ID") or "").strip()
# 同一 server 目標 60 秒內只送一次，避免連點灌爆通知
_SIFULINK_REPORT_COOLDOWN_SEC = 60
_SIFULINK_REPORT_SENT = {}


@app.route('/api/sifulink_report', methods=['POST'])
def sifulink_report():
    """
    Server 連不上時的通報：後端重測一次 8080/18080/5000，
    把確實連不上的項目組成訊息發到 Telegram（只發不收，單向 HTTPS POST）。
    """
    import socket as _socket
    from urllib import request as _urlreq

    if not _TG_BOT_TOKEN or not _TG_CHAT_ID:
        return jsonify({"ok": False, "error": "通報功能未設定（TG_BOT_TOKEN / TG_CHAT_ID）"}), 503

    data = request.get_json(silent=True) or {}
    option = (data.get('server_ip') or "").strip()
    try:
        server_ip = getIpFromOption(option)
    except KeyError:
        return jsonify({"ok": False, "error": "invalid server_ip option"}), 400
    if option not in getReportIpOptions():
        return jsonify({"ok": False, "error": "此目標未開放通報"}), 403

    now = time.time()
    last = _SIFULINK_REPORT_SENT.get(option, 0)
    if now - last < _SIFULINK_REPORT_COOLDOWN_SEC:
        wait = int(_SIFULINK_REPORT_COOLDOWN_SEC - (now - last)) + 1
        return jsonify({"ok": False, "error": "此目標剛通報過，請 {} 秒後再試".format(wait)}), 429

    # 發送前後端重測一次，確保通報內容與當下狀況一致（避免送出過期狀態）
    fails = []
    for label, port in (("登入", 8080), ("配桌", 18080), ("Socket", 5000)):
        try:
            conn = _socket.create_connection((server_ip, port), timeout=1)
            conn.close()
        except Exception:
            fails.append("{}({})".format(label, port))

    if not fails:
        return jsonify({"ok": True, "sent": False, "message": "重新偵測後三個 port 皆可連線，未發送通報"})

    msg = "🔴 私服 Server 連線通報\n目標: {} ({})\n無法連線: {}\n時間: {}".format(
        option, server_ip, "、".join(fails), datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    try:
        payload = json.dumps({"chat_id": _TG_CHAT_ID, "text": msg}).encode("utf-8")
        req = _urlreq.Request(
            "https://api.telegram.org/bot{}/sendMessage".format(_TG_BOT_TOKEN),
            data=payload, headers={"Content-Type": "application/json"})
        with _urlreq.urlopen(req, timeout=5) as resp:
            resp.read()
    except Exception:
        print("=== sifulink report send failed ===")
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": "Telegram 發送失敗，請確認 token/chat_id 與對外網路"}), 502

    _SIFULINK_REPORT_SENT[option] = now
    return jsonify({"ok": True, "sent": True, "message": "已通報：{}".format("、".join(fails))})


@app.route('/generate_url', methods=['POST'])
def generate_url():
    client_ip = getIpFromOption(request.form['client_ip'])
    client_port = request.form.get('client_port', 7456)  # Default port changed to 7456
    server_ip = getIpFromOption(request.form['server_ip'])
    account = request.form['account']
    if not account:  # Check if account is empty
        return "Account cannot be empty", 400  # Return an error message
    game = request.form['game']
    lang = request.form['lang']
    url = getUrl(client_ip, client_port, server_ip, account, game, lang)
    print(url)
    return redirect(url)


@app.route('/GetFishSetting', methods=['POST'])
def get_fish_setting():
    data = request.get_json()
    user_id = data.get('UserId')

    # Mock response data
    response_data = {
        "Currency": "THB",
        "Multiple": 0.01,
        "FuncSwitch": [1, 1, 1],
        "BetData": {
            "happy": ["1", "5", "10", "20", "50"],
            "regal": ["50", "100", "150", "200"]
        },
        "AssetLimit": {
            "happy": None,
            "regal": None
        },
        "DefaultBetIndex": {
            "happy": 0,
            "regal": 0
        },
        "Ratio": 10,
        "RTP": 0.98
    }

    return json.dumps(response_data)


@app.route('/EventSettingTool/Fish', methods=['GET'])
def fish_event_setting_tool():
    return render_template("FishEventSetting.html")


@app.route('/api/open_link', methods=['GET'])
def api_open_link():
    """
    Agent-friendly endpoint：帶參數呼叫即可在本機開啟私服連結。
    Query params:
      client  - Client IP option name (e.g. "Client - ICE")
      server  - Server IP option name (e.g. "DEV - Cross(macross-dev)")
      account - player account
      game    - game code (e.g. "ZombieAwaken")
      lang    - "en-us" or "zh-cn" (default: "en-us")
      port    - client port (default: 7456)
    """
    try:
        client_opt = request.args.get('client', 'Client - ICE')
        server_opt = request.args.get('server', 'DEV - Cross(macross-dev)')
        account    = request.args.get('account', '')
        game       = request.args.get('game', '')
        lang       = request.args.get('lang', 'en-us')
        port       = request.args.get('port', 7456)

        if not account:
            return jsonify({'success': False, 'message': 'account 不能為空'}), 400
        if not game:
            return jsonify({'success': False, 'message': 'game 不能為空'}), 400

        client_ip = getIpFromOption(client_opt)
        server_ip = getIpFromOption(server_opt)
        url = getUrl(client_ip, port, server_ip, account, game, lang)
        webbrowser.open(url)
        return jsonify({'success': True, 'url': url})
    except KeyError as e:
        return jsonify({'success': False, 'message': '找不到 IP 選項: {}'.format(str(e))}), 400
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/download/skill', methods=['GET'])
def download_skill():
    """動態組裝 Agent Skill zip 下載（每次請求從 SKILL.md 重新打包，永遠是最新版）"""
    import os, io, zipfile
    from flask import Response
    skill_md = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'skills', 'sifulink', 'SKILL.md')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.write(skill_md, 'sifulink/SKILL.md')
    buf.seek(0)
    return Response(
        buf.read(),
        mimetype='application/zip',
        headers={
            'Content-Disposition': 'attachment; filename="sifulink.zip"',
            'Cache-Control': 'no-store, no-cache, must-revalidate',
            'Pragma': 'no-cache',
        }
    )


@app.route('/FishBetWinSimulator', methods=['GET'])
def fish_bet_win_simulator():
    return render_template(
        "FishBetWinSimulator.html",
        # topbar context
        brand_title="魚機注單模擬器",
        brand_url=url_for("index"),
        active_route="fish_bet_win_simulator",
        show_env_select=False,
        db_env=(request.args.get("db_env", "macross-test") or "macross-test").strip(),
        db_presets=["macross-test", "sssapi-test"],
    )


# --- 帳號（公司 AD 帳號登入；未登入時帳號相關頁一律 404，不顯示）---
# UserInfo 文件：{_id: 流水號 id, username（AD 帳號，unique）, mail, nickname, points,
#                 permissions: {prototype: [可看的 prototype 檔名]}, created_at, updated_at, last_login_at}
# 舊版以 IP 當帳號的文件（只有 ip、沒有 username）保留在 DB 不動，不會再被讀到。
ACCOUNT_NICKNAME_MAX_LEN = 30
# 流水號計數器：同 DB 的 Counters collection，{_id: <user_collection 名稱>, seq: 目前最大 id}
ACCOUNT_COUNTER_COLLECTION = "Counters"
# 功能列每頁都會查帳號，DB 異常時不要讓頁面卡太久
_ACCOUNT_DB_TIMEOUT_MS = 3000
_USER_COL = None
_USER_COL_LOCK = threading.Lock()


def _get_user_collection():
    """DB_CONN_INFO['my_web_etc'] 的使用者資料 collection（client 快取共用；首次建立 username 唯一索引）。"""
    global _USER_COL
    if _USER_COL is None:
        with _USER_COL_LOCK:
            if _USER_COL is None:
                cfg = DB_CONN_INFO["my_web_etc"]
                cli = get_mongo_client(
                    cfg["mongo_uri"],
                    tls=False,
                    server_selection_timeout_ms=_ACCOUNT_DB_TIMEOUT_MS,
                    connect_timeout_ms=_ACCOUNT_DB_TIMEOUT_MS,
                    socket_timeout_ms=_ACCOUNT_DB_TIMEOUT_MS,
                )
                col = cli[cfg["mongo_db"]][cfg["user_collection"]]
                # 舊版的 ip 唯一索引：AD 帳號文件沒有 ip 欄位，留著會讓第二個新帳號撞到 ip=null
                if "ip_1" in col.index_information():
                    col.drop_index("ip_1")
                # 只對有 username 的文件唯一，舊的 IP 文件不受影響
                col.create_index("username", unique=True,
                                 partialFilterExpression={"username": {"$type": "string"}})
                _USER_COL = col
    return _USER_COL


def _require_account_user():
    username = _current_user()
    if username is None:
        abort(404)
    return username


def _account_view(doc):
    nickname = doc.get("nickname", "")
    return {
        "id": doc["_id"],
        "username": doc["username"],
        "mail": doc.get("mail", ""),
        "nickname": nickname,
        "points": doc.get("points", 0),
        "display_name": nickname or doc["username"],
        # 可看的 prototype 頁（檔名不含 .html）；預設空 = 都看不到
        "prototypes": list((doc.get("permissions") or {}).get("prototype") or []),
    }


def _load_account(username):
    """取得帳號資料；此 AD 帳號首次出現時建立（配發流水號 id，暱稱空白、點數 0）。"""
    col = _get_user_collection()
    doc = col.find_one({"username": username})
    if doc:
        return _account_view(doc)
    for _ in range(10):
        seq = col.database[ACCOUNT_COUNTER_COLLECTION].find_one_and_update(
            {"_id": col.name}, {"$inc": {"seq": 1}}, upsert=True, return_document=ReturnDocument.AFTER,
        )["seq"]
        doc = {"_id": seq, "username": username, "nickname": "", "points": 0, "permissions": {"prototype": []},
               "created_at": datetime.utcnow()}
        try:
            col.insert_one(doc)
            return _account_view(doc)
        except DuplicateKeyError:
            # 同帳號同時建立：以先建立的為準（這次配發的流水號作廢）
            existing = col.find_one({"username": username})
            if existing:
                return _account_view(existing)
            # 流水號已被佔用（計數器落後於既有資料）：跳過這個號碼再配一次
    raise RuntimeError("UserInfo 流水號配發失敗（Counters 落後太多）")


def _safe_next(next_url):
    """登入後只允許跳回本站路徑（擋掉 //evil.com、http://… 之類的外部網址）。"""
    if not next_url or not next_url.startswith("/") or next_url.startswith("//") or "\\" in next_url \
            or next_url.startswith(url_for("login")):
        return url_for("index")
    return next_url


@app.route('/Login', methods=['GET'], endpoint="login")
def login_page():
    if get_client_ip() is None:
        # 只能經 nginx（5488）登入：「同一來源錯 3 次」要用真實 IP 計算，直連 5487 大家都是 Docker 閘道 IP
        return redirect(_proxy_url(request.full_path.rstrip("?")))
    next_url = _safe_next(request.args.get("next"))
    if _current_user():
        return redirect(next_url)
    return _no_cache(make_response(render_template(
        "Login.html",
        next_url=next_url,
        # topbar context
        brand_title="登入",
        brand_url=url_for("index"),
        active_route="login",
    )))


@app.route('/api/auth/challenge', methods=['POST'])
def api_auth_challenge():
    """登入前取得伺服器公鑰與一次性 challenge（前端用來加密密碼）。"""
    if get_client_ip() is None:
        abort(404)
    return _no_cache(jsonify(AdAuth.new_challenge()))


@app.route('/api/auth/login', methods=['POST'])
def api_auth_login():
    """JSON {username, client_public_key, nonce, ciphertext, next}；密碼只在這裡解開、bind 一次就丟。"""
    source = get_client_ip()
    if source is None:
        abort(404)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "請以 JSON 格式送出"}), 400
    try:
        user = AdAuth.authenticate(data.get("username"), AdAuth.decrypt_password(data), source)
        _load_account(user["username"])
        _get_user_collection().update_one(
            {"username": user["username"]}, {"$set": {"mail": user["mail"], "last_login_at": datetime.utcnow()}})
        token = AdAuth.create_session(user["username"], source, request.headers.get("User-Agent"))
    except AdAuth.AuthError as e:
        return jsonify({"ok": False, "error": e.message}), e.status
    except Exception:
        # 自己接住：避免 debug 模式的錯誤頁把區域變數（含密碼）顯示出來
        print("=== login failed ===")
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": "登入失敗，請稍後再試"}), 500
    resp = jsonify({"ok": True, "next": _safe_next(data.get("next"))})
    resp.set_cookie(AdAuth.SESSION_COOKIE, token, max_age=AdAuth.SESSION_MAX_AGE_SEC,
                    httponly=True, samesite="Lax", secure=request.is_secure)
    return _no_cache(resp)


@app.route('/api/auth/logout', methods=['POST'])
def api_auth_logout():
    if not request.is_json:
        return jsonify({"ok": False, "error": "請以 JSON 格式送出"}), 400
    try:
        AdAuth.delete_session(request.cookies.get(AdAuth.SESSION_COOKIE))
    except Exception:
        print("=== logout failed ===")
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": "登出失敗，請稍後再試"}), 500
    resp = jsonify({"ok": True})
    resp.delete_cookie(AdAuth.SESSION_COOKIE)
    return resp


@app.route('/Account', methods=['GET'], endpoint="account")
def account_page():
    username = _require_account_user()
    return render_template(
        "Account.html",
        account=_load_account(username),
        nickname_max_len=ACCOUNT_NICKNAME_MAX_LEN,
        # topbar context
        brand_title="帳號管理",
        brand_url=url_for("index"),
        active_route="account",
    )


@app.route('/api/account', methods=['POST'])
def api_account_update():
    """更新暱稱（點數唯讀，不開放自行修改）。只收 JSON，避免跨站表單直接送出。"""
    username = _require_account_user()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "請以 JSON 格式送出"}), 400
    nickname = str(data.get("nickname") or "").strip()
    if len(nickname) > ACCOUNT_NICKNAME_MAX_LEN:
        return jsonify({"ok": False, "error": f"暱稱最多 {ACCOUNT_NICKNAME_MAX_LEN} 字"}), 400
    try:
        account = _load_account(username)
        _get_user_collection().update_one(
            {"_id": account["id"]},
            {"$set": {"nickname": nickname, "updated_at": datetime.utcnow()}},
        )
        return jsonify({"ok": True, "account": _load_account(username)})
    except Exception:
        print("=== account update failed ===")
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": "儲存失敗，請稍後再試"}), 500


# --- Prototype 單頁（repo 的 prototype/；Docker 內掛載為 /prototype）---
# 只有帳號 permissions.prototype 有列到的頁才會出現在功能列、才能開啟；其餘一律 404
PROTOTYPE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "prototype")


def _list_prototypes():
    """{檔名(不含 .html): 頁面 <title>}；新增 html 到資料夾即自動列入。"""
    pages = {}
    if not os.path.isdir(PROTOTYPE_DIR):
        return pages
    for fn in sorted(os.listdir(PROTOTYPE_DIR)):
        name, ext = os.path.splitext(fn)
        if ext.lower() != ".html":
            continue
        with open(os.path.join(PROTOTYPE_DIR, fn), encoding="utf-8", errors="ignore") as f:
            m = re.search(r"<title>(.*?)</title>", f.read(4096), re.I | re.S)
        pages[name] = (m.group(1).strip() if m else "") or name
    return pages


def _allowed_prototypes(account):
    """此帳號可看的 prototype：[(檔名, 標題)]，依資料夾順序。"""
    allowed = set(account["prototypes"])
    return [(name, title) for name, title in _list_prototypes().items() if name in allowed]


@app.route('/Prototype/<name>', methods=['GET'], endpoint="prototype_page")
def prototype_page(name):
    username = _require_account_user()
    if name not in dict(_allowed_prototypes(_load_account(username))):
        abort(404)
    return send_from_directory(PROTOTYPE_DIR, f"{name}.html")


@app.route('/pocSIFU/setArk', methods=['GET', 'POST'])
def set_ark():
    """
    Ark Token 管理路由
    GET: 顯示管理頁面
    POST: 設定或查詢 Token
    """
    if request.method == 'GET':
        return render_template("ArkTokenManager.html")
    
    # POST 請求處理
    try:
        if redis_client is None:
            return jsonify({
                'success': False,
                'message': 'Redis 套件/連線未設定（請先安裝 redis 套件並確認 Redis 服務）。'
            }), 500

        data = request.get_json()
        action = data.get('action')
        ark_id = data.get('arkId')
        
        # 驗證 Ark ID 格式
        if not ark_id or not ark_id.isdigit() or len(ark_id) != 8:
            return jsonify({
                'success': False,
                'message': 'Ark ID 必須是8位數字'
            }), 400
        
        redis_key = "token_{}".format(ark_id)
        
        if action == 'set':
            # 設定 Token
            ark_token = data.get('arkToken')
            if not ark_token:
                return jsonify({
                    'success': False,
                    'message': 'Ark Token 不能為空'
                }), 400
            
            redis_client.set(redis_key, ark_token)
            return jsonify({
                'success': True,
                'message': '成功設定 {}'.format(redis_key),
                'key': redis_key,
                'token': ark_token
            })
        
        elif action == 'get':
            # 查詢 Token
            token = redis_client.get(redis_key)
            return jsonify({
                'success': True,
                'message': '成功查詢 {}'.format(redis_key),
                'key': redis_key,
                'token': token
            })
        
        else:
            return jsonify({
                'success': False,
                'message': '不支援的操作'
            }), 400
            
    except Exception as e:
        # 如果有 redis module，優先辨識 ConnectionError
        if redis is not None and isinstance(e, getattr(redis, "ConnectionError", Exception)):
            return jsonify({
                'success': False,
                'message': 'Redis 連線失敗，請確認 Redis 服務是否啟動'
            }), 500
        return jsonify({
            'success': False,
            'message': '發生錯誤: {}'.format(str(e))
        }), 500


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5487, debug=True, request_handler=_RealIpLogHandler)
