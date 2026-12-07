# -*- coding: utf-8 -*-
"""
集中管理 DB/Cache 連線設定（請勿把帳密寫在其他檔案）。

建議做法：
- 帳密、密鑰、連線字串一律放在專案根目錄的 .env（不 commit；欄位見 .env.example），
  docker-compose 以 env_file 載入；本檔只放結構與非機敏的預設值
- 某環境的連線字串沒設定時，該環境不會出現在 DB_CONN_INFO（工具頁視同未開放）
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

# 本檔所在目錄（Docker 內為 /code；本機為 app/）
_APP_DIR = os.path.dirname(os.path.abspath(__file__))



def _getenv(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or default).strip()


# BigQuery 服務帳號金鑰：檔案放在 app/secrets/ 下（勿 commit），檔名由 BQ_SA_KEY_FILE 指定（也可給絕對路徑）
BQ_SA_KEY_FILE = _getenv("BQ_SA_KEY_FILE")
BQ_SA_KEY_PATH = os.path.join(_APP_DIR, "secrets", BQ_SA_KEY_FILE) if BQ_SA_KEY_FILE else ""


# nginx 反向代理（5488）與 Flask 之間的共用密鑰；需與 nginx.conf 的 X-Proxy-Secret 一致
# 由 .env 的 PROXY_SHARED_SECRET 提供；空字串 = 不信任任何代理（個人設定功能全關）
def get_proxy_secret() -> str:
    return _getenv("PROXY_SHARED_SECRET")


# -------------------------
# Redis
# -------------------------

def get_redis_client() -> Any:
    """
    回傳 redis client；若未安裝 redis 套件會 raise RuntimeError。

    env:
    - REDIS_HOST (default: 127.0.0.1)
    - REDIS_PORT (default: 6379)
    - REDIS_DB   (default: 0)
    - REDIS_DECODE_RESPONSES (default: 1)
    """
    try:
        import redis  # type: ignore
    except Exception as e:  # pragma: no cover
        raise RuntimeError("未安裝 redis 套件：請先 `py -3 -m pip install redis`") from e

    host = _getenv("REDIS_HOST", "127.0.0.1")
    port = int(_getenv("REDIS_PORT", "6379"))
    db = int(_getenv("REDIS_DB", "0"))
    decode = _getenv("REDIS_DECODE_RESPONSES", "1") in ("1", "true", "True", "yes", "Y")
    return redis.Redis(host=host, port=port, db=db, decode_responses=bool(decode))


# -------------------------
# Mongo
# -------------------------

def get_mongo_uri(env_name: str, default: str = "mongodb://localhost:27017") -> str:
    return _getenv(env_name, default)


def get_mongo_db_name(env_name: str, default: str) -> str:
    return _getenv(env_name, default)


def get_mongo_client(
    uri: str,
    *,
    appname: str = "my_web_etc",
    server_selection_timeout_ms: Optional[int] = None,
    connect_timeout_ms: Optional[int] = None,
    socket_timeout_ms: Optional[int] = None,
    tls_allow_invalid_certs: Optional[bool] = None,
    tls: Optional[bool] = None,
) -> Any:
    """
    建立 PyMongo MongoClient（只負責 client；db/collection 由呼叫端決定）。

    timeout / tls 預設值會讀 env，避免各檔案散落一堆連線參數。

    注意：勿對本機 plain mongodb:// 預設傳 tlsAllowInvalidCertificates，
    部分 PyMongo 版本會因此啟用 TLS，造成 SSL handshake 錯誤。
    """
    import pymongo

    if not uri:
        raise RuntimeError("Mongo URI 未設定")

    if uri.strip().startswith("mongodb+srv://"):
        try:
            import dns  # type: ignore  # noqa: F401
        except Exception as e:  # pragma: no cover
            raise RuntimeError("mongodb+srv 需要 dnspython：請先 `py -3 -m pip install dnspython`") from e

    sstm = server_selection_timeout_ms
    ctm = connect_timeout_ms
    stm = socket_timeout_ms
    if sstm is None:
        sstm = int(_getenv("MONGO_SERVER_SELECTION_TIMEOUT_MS", "20000"))
    if ctm is None:
        ctm = int(_getenv("MONGO_CONNECT_TIMEOUT_MS", "20000"))
    if stm is None:
        stm = int(_getenv("MONGO_SOCKET_TIMEOUT_MS", "20000"))
    if tls_allow_invalid_certs is None:
        tls_allow_invalid_certs = _getenv("MONGO_TLS_ALLOW_INVALID_CERTS", "0") in ("1", "true", "True", "yes", "Y")

    kwargs: Dict[str, Any] = {
        "serverSelectionTimeoutMS": sstm,
        "connectTimeoutMS": ctm,
        "socketTimeoutMS": stm,
        "appname": appname,
    }
    # 只在明確需要時才帶 TLS 參數（True 才會 Implies tls=True）
    if tls is not None:
        kwargs["tls"] = bool(tls)
    if tls_allow_invalid_certs:
        kwargs["tls"] = True
        kwargs["tlsAllowInvalidCertificates"] = True

    return pymongo.MongoClient(uri, **kwargs)


# -------------------------
# BigQuery（Kiosk Buffer 對應台幣等）
# -------------------------

def get_bq_config(cfg: dict[str, Any]) -> Dict[str, str]:
    """
    從 page env 設定取出 BQ 連線與表名。

    keys（皆在 DB_CONN_INFO 各 env 內設定）:
    - bq_api_key: 服務帳號 JSON 字串，或 .json 檔案路徑
    - bq_project
    - bq_dataset
    - bq_merchant_info_table_name（例：DimMerchantInfo）
    - bq_exchange_rate_table_name（例：DimExchangeRateReport）
    - bq_currency_relation_table_name（例：DimCurrencyInfoRelation）
    """
    return {
        "api_key": str(cfg.get("bq_api_key", "")).strip(),
        "project": str(cfg.get("bq_project", "")).strip(),
        "dataset": str(cfg.get("bq_dataset", "")).strip(),
        "merchant_table": str(cfg.get("bq_merchant_info_table_name", "")).strip(),
        "exchange_table": str(cfg.get("bq_exchange_rate_table_name", "")).strip(),
        "currency_relation_table": str(cfg.get("bq_currency_relation_table_name", "")).strip(),
    }


def is_bq_configured(cfg: dict[str, Any]) -> bool:
    bq = get_bq_config(cfg)
    return bool(
        bq["api_key"]
        and bq["project"]
        and bq["dataset"]
        and bq["merchant_table"]
        and bq["exchange_table"]
        and bq["currency_relation_table"]
    )


def bq_table_fqn(cfg: dict[str, Any], table_key: str) -> str:
    """table_key: merchant_table | exchange_table | currency_relation_table"""
    bq = get_bq_config(cfg)
    table = bq.get(table_key, "")
    if not (bq["project"] and bq["dataset"] and table):
        return ""
    return f"`{bq['project']}.{bq['dataset']}.{table}`"


# -------------------------
# App-specific env names (集中列在這裡)
# -------------------------

# 各環境 Mongo 連線字串（含帳密，皆由 .env 提供）
_MONGO_MACROSS_TEST_FISHDB = _getenv("MONGO_URI_MACROSS_TEST_FISHDB")
_MONGO_MACROSS_TEST_GAMEDB = _getenv("MONGO_URI_MACROSS_TEST_GAMEDB")
_MONGO_MACROSS_TEST_LOGDB = _getenv("MONGO_URI_MACROSS_TEST_LOGDB")
_MONGO_MACROSS_PROD_FISHDB = _getenv("MONGO_URI_MACROSS_PROD_FISHDB")
_MONGO_MACROSS_PROD_GAMEDB = _getenv("MONGO_URI_MACROSS_PROD_GAMEDB")
_MONGO_SSSAPI_TEST_FISHDB = _getenv("MONGO_URI_SSSAPI_TEST_FISHDB")
_MONGO_SSSAPI_TEST_GAMEDB = _getenv("MONGO_URI_SSSAPI_TEST_GAMEDB")
_MONGO_SSSAPI_TEST_LOGDB = _getenv("MONGO_URI_SSSAPI_TEST_LOGDB")
_MONGO_SSSAPI_STG_FISHDB = _getenv("MONGO_URI_SSSAPI_STG_FISHDB")
_MONGO_SSSAPI_STG_GAMEDB = _getenv("MONGO_URI_SSSAPI_STG_GAMEDB")
_MONGO_SSSAPI_STG_LOGDB = _getenv("MONGO_URI_SSSAPI_STG_LOGDB")
_MONGO_SSSAPI_PROD_FISHDB = _getenv("MONGO_URI_SSSAPI_PROD_FISHDB")
_MONGO_SSSAPI_PROD_GAMEDB = _getenv("MONGO_URI_SSSAPI_PROD_GAMEDB")
_MONGO_SSSAPI_PROD_LOGDB = _getenv("MONGO_URI_SSSAPI_PROD_LOGDB")

_BQ_MACROSS = {
    "bq_api_key": BQ_SA_KEY_PATH,
    "bq_project": "macross-384902",
    "bq_dataset": "Custom_Macross",
    "bq_merchant_info_table_name": "DimMerchantInfo",
    "bq_exchange_rate_table_name": "DimExchangeRateReport",
    "bq_currency_relation_table_name": "DimCurrencyInfoRelation",
}
_BQ_NONE = {
    "bq_api_key": "",
    "bq_project": "",
    "bq_dataset": "",
    "bq_merchant_info_table_name": "",
    "bq_exchange_rate_table_name": "",
    "bq_currency_relation_table_name": "",
}


def _configured(envs: dict[str, dict[str, Any]], uri_key: str) -> dict[str, dict[str, Any]]:
    """只留下連線字串有設定的環境。"""
    return {env: cfg for env, cfg in envs.items() if cfg.get(uri_key)}


DB_CONN_INFO: dict[str, dict[str, dict[str, Any]]] = {
    # 此網頁帳號管理的DB
    "my_web_etc": {
        "mongo_uri": _getenv("MY_WEB_ETC_MONGO_URI", "mongodb://host.docker.internal:27017/?directConnection=true&tls=false"),
        "mongo_db": "my_web_etc",
        "user_collection": "UserInfo",
    },
    # BufferKioskInfoWeb（此頁目前沒有 db_env 選擇，但仍用一致結構）
    "BufferKioskInfoWeb": _configured({
        "macross-test": {
            "fishdb_mongo_uri": _MONGO_MACROSS_TEST_FISHDB,
            "fishdb_db_name": "Buffer",
            "gamedb_mongo_uri": _MONGO_MACROSS_TEST_GAMEDB,
            "gamedb_db_name": "MainGame",
            **_BQ_MACROSS,
        },
        "macross-prod": {
            "fishdb_mongo_uri": _MONGO_MACROSS_PROD_FISHDB,
            "fishdb_db_name": "Buffer",
            "gamedb_mongo_uri": _MONGO_MACROSS_PROD_GAMEDB,
            "gamedb_db_name": "MainGame",
            **_BQ_MACROSS,
        },
        "sssapi-test": {
            "fishdb_mongo_uri": _MONGO_SSSAPI_TEST_FISHDB,
            "fishdb_db_name": "Buffer",
            "gamedb_mongo_uri": _MONGO_SSSAPI_TEST_GAMEDB,
            "gamedb_db_name": "MainGame",
            **_BQ_NONE,
        },
        "sssapi-stg": {
            "fishdb_mongo_uri": _MONGO_SSSAPI_STG_FISHDB,
            "fishdb_db_name": "Buffer",
            "gamedb_mongo_uri": _MONGO_SSSAPI_STG_GAMEDB,
            "gamedb_db_name": "MainGame",
            **_BQ_NONE,
        },
        "sssapi-prod": {
            "fishdb_mongo_uri": _MONGO_SSSAPI_PROD_FISHDB,
            "fishdb_db_name": "Buffer",
            "gamedb_mongo_uri": _MONGO_SSSAPI_PROD_GAMEDB,
            "gamedb_db_name": "MainGame",
            **_BQ_NONE,
        },
    }, "fishdb_mongo_uri"),
    # EventFishScheduleWeb
    "EventFishScheduleWeb": _configured({
        "macross-test": {
            "fishdb_mongo_uri": _MONGO_MACROSS_TEST_FISHDB,
            "fishdb_stage_db_name": "Stage",
            "fishdb_stage_script_db_name": "StageScript",
        },
        "macross-prod": {
            "fishdb_mongo_uri": _MONGO_MACROSS_PROD_FISHDB,
            "fishdb_stage_db_name": "Stage",
            "fishdb_stage_script_db_name": "StageScript",
        },
        "sssapi-test": {
            "fishdb_mongo_uri": _MONGO_SSSAPI_TEST_FISHDB,
            "fishdb_stage_db_name": "Stage",
            "fishdb_stage_script_db_name": "StageScript",
        },
        "sssapi-stg": {
            "fishdb_mongo_uri": _MONGO_SSSAPI_STG_FISHDB,
            "fishdb_stage_db_name": "Stage",
            "fishdb_stage_script_db_name": "StageScript",
        },
        "sssapi-prod": {
            "fishdb_mongo_uri": _MONGO_SSSAPI_PROD_FISHDB,
            "fishdb_stage_db_name": "Stage",
            "fishdb_stage_script_db_name": "StageScript",
        },
    }, "fishdb_mongo_uri"),
    # ExperienceMeetingAnalyzeWeb（topbar db_env 會對應到這裡的 key）
    "ExperienceMeetingAnalyzeWeb": {
        "gd-test": {
            "mongo_uri": _getenv("EXPERIENCE_GD_TEST_MONGO_URI", "mongodb://127.0.0.1:17122"),
            "mongo_db": "Data",
        },
    },
    # FishTeeYanAnalyzeWeb（topbar db_env 會對應到這裡的 key）
    "FishTeeYanAnalyzeWeb": _configured({
        "macross-test": {"mongo_uri": _MONGO_MACROSS_TEST_LOGDB, "mongo_db": "BackendLog"},
        "sssapi-test": {"mongo_uri": _MONGO_SSSAPI_TEST_LOGDB, "mongo_db": "BackendLog"},
        "sssapi-stg": {"mongo_uri": _MONGO_SSSAPI_STG_LOGDB, "mongo_db": "BackendLog"},
        "sssapi-prod": {"mongo_uri": _MONGO_SSSAPI_PROD_LOGDB, "mongo_db": "BackendLog"},
    }, "mongo_uri"),
    # FishPlayerInOutAnalyzeWeb（玩家流量監測工具；與 FishTeeYanAnalyzeWeb 連線設定分開）
    "FishPlayerInOutAnalyzeWeb": _configured({
        "macross-test": {"logdb_mongo_url": _MONGO_MACROSS_TEST_LOGDB, "logdb_db_name": "BackendLog"},
        "sssapi-test": {"logdb_mongo_url": _MONGO_SSSAPI_TEST_LOGDB, "logdb_db_name": "BackendLog"},
        "sssapi-stg": {"logdb_mongo_url": _MONGO_SSSAPI_STG_LOGDB, "logdb_db_name": "BackendLog"},
        "sssapi-prod": {"logdb_mongo_url": _MONGO_SSSAPI_PROD_LOGDB, "logdb_db_name": "BackendLog"},
    }, "logdb_mongo_url"),
    # ProdWarning 正式機警告頁連線日誌（寫入主機本機 Mongo，非容器內 localhost）
    # Docker Desktop / compose 請搭配 host.docker.internal（見 docker-compose extra_hosts）
    # 本機直接跑 Python 可改成 mongodb://127.0.0.1:27017，或設環境變數 CONNECT_LOG_MONGO_URI
    "ProdWarning": {
        "default": {
            # Docker → 主機：勿用 localhost；本機 mongod 通常無 SSL
            "mongo_uri": "mongodb://host.docker.internal:27017/?directConnection=true&tls=false",
            "mongo_db": "my_web_etc",
            "mongo_collection": "ConnectLog",
        },
    },
}


def get_connect_log_config() -> dict[str, str]:
    """
    正式機警告頁 ConnectLog 連線設定。

    優先順序：
    1. 環境變數 CONNECT_LOG_MONGO_URI / CONNECT_LOG_MONGO_DB / CONNECT_LOG_MONGO_COLLECTION
    2. DB_CONN_INFO['ProdWarning']['default']
    """
    cfg = get_db_conn("ProdWarning", "default") or {}
    return {
        "mongo_uri": _getenv("CONNECT_LOG_MONGO_URI", str(cfg.get("mongo_uri", "")).strip()),
        "mongo_db": _getenv("CONNECT_LOG_MONGO_DB", str(cfg.get("mongo_db", "my_web_etc")).strip() or "my_web_etc"),
        "mongo_collection": _getenv(
            "CONNECT_LOG_MONGO_COLLECTION",
            str(cfg.get("mongo_collection", "ConnectLog")).strip() or "ConnectLog",
        ),
    }



def get_db_conn(page: str, env: str, *, default_env: str = "default") -> dict[str, Any]:
    """
    以 page + env 取得連線設定。不存在則 fallback 到 default_env。
    """
    page_map = DB_CONN_INFO.get(page) or {}
    e = (env or "").strip()
    hit = page_map.get(e)
    if hit is not None:
        return hit
    fallback = page_map.get(default_env)
    if fallback is not None:
        return fallback
    # last resort: return empty to keep caller errors obvious
    return {}


def list_envs(page: str) -> list[str]:
    return sorted((DB_CONN_INFO.get(page) or {}).keys())

