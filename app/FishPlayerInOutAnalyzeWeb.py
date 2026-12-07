# -*- coding: utf-8 -*-
"""
玩家流量監測工具

以 Mongo `FishPlayerInOutTime_YYYYMMDD` 做進出房 session 分析與視覺化。
資料於離桌才落盤，非即時在線表。
"""

from __future__ import annotations

import os
import time
import traceback
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import mean
from typing import Any, Optional

import pymongo
from flask import Flask, request, render_template

from DBConnect import get_db_conn, list_envs

try:
    import plotly.graph_objects as go
except Exception as e:  # pragma: no cover
    raise SystemExit(
        "需要安裝 plotly。請先 `py -3 -m pip install plotly`。\n"
        f"import error: {e}"
    )


TEMPLATE_NAME = "FishPlayerInOutAnalyze.html"

# 預設環境：網址沒帶 db_env、或帶了未設定的環境時使用
DEFAULT_DB_ENV = "sssapi-test"
INPUT_TZ_OFFSET_HOURS = int(os.getenv("INPUT_TZ_OFFSET_HOURS", "8"))
CACHE_TTL_SEC = int(os.getenv("TRAFFIC_CACHE_TTL_SEC", "300"))
# 同桌分析單次最多處理的 session 筆數，避免頁面卡住
MAX_SESSIONS_FOR_TABLE_ANALYSIS = int(os.getenv("TRAFFIC_MAX_SESSIONS", "80000"))
# 同桌同時人數表最多顯示列
MAX_TABLE_OCCUPANCY_ROWS = int(os.getenv("TRAFFIC_MAX_TABLE_ROWS", "80"))
MAX_ANOMALY_ROWS = int(os.getenv("TRAFFIC_MAX_ANOMALY_ROWS", "80"))
CHART_TOP_N = int(os.getenv("TRAFFIC_CHART_TOP_N", "15"))
DEFAULT_WATCH_MERCHANTS = os.getenv("TRAFFIC_WATCH_MERCHANTS", "183070704,263004691").strip()
DEFAULT_LOOKBACK_HOURS = int(os.getenv("TRAFFIC_DEFAULT_LOOKBACK_HOURS", "12"))

# 玩家流量監測工具獨立連線（參數 logdb_mongo_url），不與 FishTeeYanAnalyzeWeb 共用
_CONN_APP = "FishPlayerInOutAnalyzeWeb"

DB_PRESETS: dict[str, dict[str, str]] = {}
for _env in list_envs(_CONN_APP):
    if _env == "default":
        continue
    _cfg = get_db_conn(_CONN_APP, _env)
    if not _cfg:
        continue
    DB_PRESETS[_env] = {
        "logdb_mongo_url": str(_cfg.get("logdb_mongo_url", "")).strip(),
        "logdb_db_name": str(_cfg.get("logdb_db_name", "BackendLog")).strip(),
    }

_MONGO_CLIENT_CACHE: dict[str, Any] = {}
_MONGO_DBS: dict[str, Any] = {}
_QUERY_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}


def _cache_get(key: tuple[Any, ...]) -> Optional[dict[str, Any]]:
    now = time.time()
    expired = [k for k, (exp, _) in _QUERY_CACHE.items() if exp <= now]
    for k in expired:
        _QUERY_CACHE.pop(k, None)
    hit = _QUERY_CACHE.get(key)
    if not hit:
        return None
    exp, payload = hit
    if exp <= now:
        _QUERY_CACHE.pop(key, None)
        return None
    return payload


def _cache_set(key: tuple[Any, ...], payload: dict[str, Any]) -> None:
    _QUERY_CACHE[key] = (time.time() + CACHE_TTL_SEC, payload)


def _safe_str(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip()


def _to_date_key(date_str: str) -> str:
    return datetime.strptime(date_str, "%Y-%m-%d").strftime("%Y%m%d")


def _local_tz() -> timezone:
    return timezone(timedelta(hours=INPUT_TZ_OFFSET_HOURS))


def _default_window_local() -> tuple[datetime, datetime]:
    now_local = datetime.now(_local_tz()).replace(second=0, microsecond=0)
    start_local = now_local - timedelta(hours=DEFAULT_LOOKBACK_HOURS)
    # 不跨日：起點最早夾在今日 00:00
    day_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    if start_local < day_start:
        start_local = day_start
    return start_local, now_local


def _build_dt_range_utc(
    start_date: str, start_hhmm: str, end_date: str, end_hhmm: str
) -> tuple[datetime, datetime]:
    sh, sm = [int(x) for x in (start_hhmm or "00:00").split(":")[:2]]
    eh, em = [int(x) for x in (end_hhmm or "23:59").split(":")[:2]]
    start_local = datetime.strptime(start_date, "%Y-%m-%d").replace(
        hour=sh, minute=sm, second=0, microsecond=0, tzinfo=_local_tz()
    )
    end_local = datetime.strptime(end_date, "%Y-%m-%d").replace(
        hour=eh, minute=em, second=59, microsecond=999000, tzinfo=_local_tz()
    )
    start_dt = start_local.astimezone(timezone.utc)
    end_dt = end_local.astimezone(timezone.utc)
    if end_dt < start_dt:
        start_dt, end_dt = end_dt, start_dt
    return start_dt, end_dt


def _date_keys_between(start_date: str, end_date: str) -> list[str]:
    d0 = datetime.strptime(start_date, "%Y-%m-%d").date()
    d1 = datetime.strptime(end_date, "%Y-%m-%d").date()
    if d1 < d0:
        d0, d1 = d1, d0
    out: list[str] = []
    cur = d0
    while cur <= d1 and len(out) < 8:
        out.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    return out


def _parse_watch_merchants(raw: str) -> set[str]:
    out: set[str] = set()
    for tok in (raw or "").replace(",", " ").replace("\n", " ").split():
        tok = tok.strip()
        if not tok:
            continue
        try:
            out.add(str(int(tok)))
        except Exception:
            out.add(tok)
    return out


def _merchant_id_key(v: Any) -> Optional[str]:
    if v is None:
        return None
    try:
        return str(int(v))
    except Exception:
        s = str(v).strip()
        return s or None


def _build_time_range_utc(date_str: str, start_hhmm: str, end_hhmm: str) -> tuple[datetime, datetime]:
    """相容舊單日呼叫。"""
    return _build_dt_range_utc(date_str, start_hhmm, date_str, end_hhmm)


def _build_mongo(uri: str, db_name: str):
    if uri.strip().startswith("mongodb+srv://"):
        try:
            import dns  # type: ignore  # noqa: F401
        except Exception:
            raise RuntimeError("mongodb+srv 需要 dnspython：請先安裝 dnspython")

    if "<pwd>" in uri:
        raise RuntimeError("請在 Mongo URI 放入正確密碼。")

    cached = _MONGO_CLIENT_CACHE.get(uri)
    if cached is None:
        client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=15000, connectTimeoutMS=10000)
        client.admin.command("ping")
        _MONGO_CLIENT_CACHE[uri] = client
        cached = client
    return cached[db_name]


def _percentile(sorted_vals: list[float], p: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


def _group_dim_rows(docs: list[dict[str, Any]], key_fields: list[str]) -> list[dict[str, Any]]:
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}
    for d in docs:
        key = tuple(d.get(f) if d.get(f) is not None else "-" for f in key_fields)
        b = buckets.get(key)
        if b is None:
            b = {
                "keys": {f: (key[i] if key[i] is not None else "-") for i, f in enumerate(key_fields)},
                "sessions": 0,
                "players": set(),
                "play_secs": [],
            }
            buckets[key] = b
        b["sessions"] += 1
        ark = d.get("ArkID")
        if ark is not None:
            b["players"].add(str(ark))
        ps = d.get("PlaySec")
        if ps is not None:
            try:
                b["play_secs"].append(float(ps))
            except Exception:
                pass

    rows = []
    for b in buckets.values():
        secs = b["play_secs"]
        rows.append(
            {
                **{f: b["keys"][f] for f in key_fields},
                "sessions": b["sessions"],
                "unique_players": len(b["players"]),
                "avg_play_sec": round(mean(secs), 1) if secs else None,
            }
        )
    rows.sort(key=lambda r: (-r["sessions"], -r["unique_players"]))
    return rows


def _connected_overlap_components(sessions: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """依時間重疊切成連通分量（同桌共現群）。"""
    if not sessions:
        return []
    ordered = sorted(sessions, key=lambda s: (int(s["EnterTs"]), int(s["LeaveTs"])))
    comps: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = [ordered[0]]
    cur_end = int(ordered[0]["LeaveTs"])
    for s in ordered[1:]:
        ent = int(s["EnterTs"])
        lev = int(s["LeaveTs"])
        if ent <= cur_end:
            cur.append(s)
            if lev > cur_end:
                cur_end = lev
        else:
            comps.append(cur)
            cur = [s]
            cur_end = lev
    comps.append(cur)
    return comps


def _max_concurrent(sessions: list[dict[str, Any]]) -> tuple[int, Optional[int]]:
    """回傳 (最大同時人數, 達到最大值時的時間戳 us)。"""
    if not sessions:
        return 0, None
    events: list[tuple[int, int]] = []
    for s in sessions:
        events.append((int(s["EnterTs"]), 1))
        events.append((int(s["LeaveTs"]), -1))
    # 同時間先離再進，避免離桌瞬間仍算在桌
    events.sort(key=lambda x: (x[0], x[1]))
    cur = 0
    peak = 0
    peak_ts: Optional[int] = None
    for ts, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
            peak_ts = ts
    return peak, peak_ts


def _occupancy_at(sessions: list[dict[str, Any]], t_us: int) -> int:
    n = 0
    for s in sessions:
        if int(s["EnterTs"]) <= t_us <= int(s["LeaveTs"]):
            n += 1
    return n


def _us_to_local_str(ts_us: Optional[int]) -> str:
    if ts_us is None:
        return "-"
    try:
        dt = datetime.fromtimestamp(int(ts_us) / 1_000_000, tz=timezone.utc)
        local = dt.astimezone(timezone(timedelta(hours=INPUT_TZ_OFFSET_HOURS)))
        return local.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts_us)


def _fig_to_html(fig: go.Figure, *, include_js: bool) -> str:
    fig.update_layout(
        margin=dict(l=48, r=24, t=48, b=48),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family="Microsoft JhengHei, Noto Sans TC, sans-serif", size=12),
        height=360,
    )
    return fig.to_html(
        full_html=False,
        include_plotlyjs=("cdn" if include_js else False),
        config={"displayModeBar": False, "responsive": True},
    )


def _bar_chart(
    title: str,
    labels: list[str],
    values: list[float],
    *,
    horizontal: bool = False,
    value_name: str = "Sessions",
) -> Optional[go.Figure]:
    if not labels or not values:
        return None
    if horizontal:
        fig = go.Figure(
            data=[
                go.Bar(
                    y=labels[::-1],
                    x=values[::-1],
                    orientation="h",
                    marker_color="#3b82f6",
                    hovertemplate="%{y}<br>" + value_name + "=%{x}<extra></extra>",
                )
            ]
        )
        fig.update_layout(title=title, xaxis_title=value_name, yaxis_title="")
    else:
        fig = go.Figure(
            data=[
                go.Bar(
                    x=labels,
                    y=values,
                    marker_color="#3b82f6",
                    hovertemplate="%{x}<br>" + value_name + "=%{y}<extra></extra>",
                )
            ]
        )
        fig.update_layout(title=title, xaxis_title="", yaxis_title=value_name)
        fig.update_xaxes(tickangle=-35)
    return fig


def _pie_chart(title: str, labels: list[str], values: list[float]) -> Optional[go.Figure]:
    if not labels or not values:
        return None
    fig = go.Figure(
        data=[
            go.Pie(
                labels=labels,
                values=values,
                hole=0.35,
                textinfo="label+percent",
                hovertemplate="%{label}<br>Sessions=%{value}<br>%{percent}<extra></extra>",
            )
        ]
    )
    fig.update_layout(title=title)
    return fig


def _playsec_histogram(play_secs: list[float]) -> Optional[go.Figure]:
    if not play_secs:
        return None
    fig = go.Figure(
        data=[
            go.Histogram(
                x=play_secs,
                nbinsx=30,
                marker_color="#0ea5e9",
                hovertemplate="秒數區間 %{x}<br>次數 %{y}<extra></extra>",
            )
        ]
    )
    fig.update_layout(title="遊玩時長分布（PlaySec）", xaxis_title="秒", yaxis_title="Sessions")
    return fig


def _build_charts(result: dict[str, Any]) -> list[str]:
    """由分析結果組圖；第一張注入 plotly.js CDN。"""
    figs: list[go.Figure] = []
    summary = result.get("summary") or {}
    by_game = result.get("by_game") or []
    by_api = result.get("by_api") or []
    by_credit = result.get("by_credit") or []
    by_merchant = result.get("by_merchant") or []
    play_secs = result.get("play_secs") or []

    # GameName 彙總
    game_agg: dict[str, int] = defaultdict(int)
    stage_rows = []
    for r in by_game:
        g = _safe_str(r.get("GameName")) or "-"
        game_agg[g] += int(r.get("sessions") or 0)
        stage_label = f"{r.get('GameName') or '-'} / {r.get('StageName') or '-'}"
        stage_rows.append((stage_label, int(r.get("sessions") or 0), int(r.get("unique_players") or 0)))
    game_sorted = sorted(game_agg.items(), key=lambda kv: -kv[1])[:CHART_TOP_N]
    if game_sorted:
        f = _bar_chart(
            "遊戲 Sessions（GameName）",
            [k for k, _ in game_sorted],
            [float(v) for _, v in game_sorted],
            horizontal=True,
        )
        if f:
            figs.append(f)

    stage_sorted = sorted(stage_rows, key=lambda x: -x[1])[:CHART_TOP_N]
    if stage_sorted:
        f = _bar_chart(
            "廳館 Sessions（StageName Top）",
            [x[0] for x in stage_sorted],
            [float(x[1]) for x in stage_sorted],
            horizontal=True,
        )
        if f:
            figs.append(f)

    api_sorted = sorted(by_api, key=lambda r: -int(r.get("sessions") or 0))[:CHART_TOP_N]
    if api_sorted:
        labels = [
            f"{r.get('ApiID')}" + (f" ({r.get('ApiName')})" if _safe_str(r.get("ApiName")) not in ("", "-") else "")
            for r in api_sorted
        ]
        f = _bar_chart(
            "平台 ApiID Sessions",
            labels,
            [float(r.get("sessions") or 0) for r in api_sorted],
            horizontal=True,
        )
        if f:
            figs.append(f)

    if by_credit:
        credit_sorted = sorted(by_credit, key=lambda r: -int(r.get("sessions") or 0))[:CHART_TOP_N]
        f = _pie_chart(
            "幣別 CreditType 占比",
            [_safe_str(r.get("CreditType")) or "-" for r in credit_sorted],
            [float(r.get("sessions") or 0) for r in credit_sorted],
        )
        if f:
            figs.append(f)

    merchant_sorted = sorted(by_merchant, key=lambda r: -int(r.get("sessions") or 0))[:CHART_TOP_N]
    if merchant_sorted:
        labels = [
            f"{r.get('MerchantID')}"
            + (f" {r.get('MerchantName')}" if _safe_str(r.get("MerchantName")) not in ("", "-") else "")
            for r in merchant_sorted
        ]
        f = _bar_chart(
            "商戶 Merchant Sessions",
            labels,
            [float(r.get("sessions") or 0) for r in merchant_sorted],
            horizontal=True,
        )
        if f:
            figs.append(f)

    pct_labels = ["Avg", "P50", "P90", "P95", "P99"]
    pct_vals = [
        summary.get("avg_play_sec"),
        summary.get("p50_play_sec"),
        summary.get("p90_play_sec"),
        summary.get("p95_play_sec"),
        summary.get("p99_play_sec"),
    ]
    if any(v is not None for v in pct_vals):
        f = _bar_chart(
            "遊玩時長分位（秒）",
            pct_labels,
            [float(v or 0) for v in pct_vals],
            value_name="秒",
        )
        if f:
            figs.append(f)

    hist = _playsec_histogram([float(x) for x in play_secs if x is not None])
    if hist:
        figs.append(hist)

    anomaly_n = len(result.get("anomalies") or [])
    if summary.get("sessions"):
        f = go.Figure(
            data=[
                go.Bar(
                    x=["Sessions", "Unique 玩家", "開桌數", "異群異常"],
                    y=[
                        float(summary.get("sessions") or 0),
                        float(summary.get("unique_players") or 0),
                        float(summary.get("distinct_tables") or 0),
                        float(anomaly_n),
                    ],
                    marker_color=["#3b82f6", "#10b981", "#f59e0b", "#ef4444"],
                    hovertemplate="%{x}=%{y}<extra></extra>",
                )
            ]
        )
        f.update_layout(title="總覽指標")
        figs.insert(0, f)

    charts: list[str] = []
    for i, fig in enumerate(figs):
        charts.append(_fig_to_html(fig, include_js=(i == 0)))
    return charts


def _find_watch_outside_coexist_anomalies(
    sessions: list[dict[str, Any]],
    watch_merchants: set[str],
) -> list[dict[str, Any]]:
    """
    關注清單內商戶彼此可同桌。
    異常：同一時刻同桌同時存在「至少 1 個關注商戶」與「至少 1 個清單外商戶」。
    以掃線找連續異常時段（半開區間 [start, end)）。
    """
    if not watch_merchants or len(sessions) < 2:
        return []

    # (ts, kind, mid, sess_idx)  kind: 0=leave 先處理, 1=enter
    events: list[tuple[int, int, str, int]] = []
    for i, s in enumerate(sessions):
        mid = _merchant_id_key(s.get("MerchantID"))
        if mid is None:
            continue
        try:
            ent = int(s["EnterTs"])
            lev = int(s["LeaveTs"])
        except Exception:
            continue
        if lev <= ent:
            continue
        events.append((ent, 1, mid, i))
        events.append((lev, 0, mid, i))
    if not events:
        return []
    events.sort(key=lambda x: (x[0], x[1]))

    mid_counts: dict[str, int] = defaultdict(int)
    active_idxs: set[int] = set()
    rows: list[dict[str, Any]] = []

    seg_start: Optional[int] = None
    seg_watched: set[str] = set()
    seg_outside: set[str] = set()
    seg_players: set[str] = set()
    seg_indices: set[int] = set()

    def _active_sets() -> tuple[set[str], set[str]]:
        watched = {m for m, c in mid_counts.items() if c > 0 and m in watch_merchants}
        outside = {m for m, c in mid_counts.items() if c > 0 and m not in watch_merchants}
        return watched, outside

    def _snapshot_players_indices() -> tuple[set[str], set[int]]:
        pls: set[str] = set()
        idxs: set[int] = set(active_idxs)
        for i in idxs:
            ark = sessions[i].get("ArkID")
            if ark is not None:
                pls.add(str(ark))
        return pls, idxs

    def _close_seg(end_ts: int) -> None:
        nonlocal seg_start, seg_watched, seg_outside, seg_players, seg_indices
        if seg_start is None or end_ts <= seg_start:
            seg_start = None
            return
        rows.append(
            {
                "overlap_from_us": seg_start,
                "overlap_to_us": end_ts,
                "overlap_from": _us_to_local_str(seg_start),
                "overlap_to": _us_to_local_str(end_ts),
                "session_count": len(seg_indices),
                "players": sorted(seg_players),
                "watched_merchants": sorted(seg_watched),
                "outside_merchants": sorted(seg_outside),
                "MerchantID_values": sorted(seg_watched | seg_outside),
                "StageName_values": sorted(
                    {_safe_str(sessions[i].get("StageName")) or "-" for i in seg_indices}
                ),
                "CreditType_values": sorted(
                    {_safe_str(sessions[i].get("CreditType")) or "-" for i in seg_indices}
                ),
            }
        )
        seg_start = None
        seg_watched = set()
        seg_outside = set()
        seg_players = set()
        seg_indices = set()

    i = 0
    n = len(events)
    while i < n:
        ts = events[i][0]
        # 先處理此時間點全部 leave，再 enter（離桌當下不算在桌）
        while i < n and events[i][0] == ts and events[i][1] == 0:
            _, _, mid, idx = events[i]
            mid_counts[mid] -= 1
            if mid_counts[mid] <= 0:
                mid_counts.pop(mid, None)
            active_idxs.discard(idx)
            i += 1

        watched, outside = _active_sets()
        bad = bool(watched) and bool(outside)
        if bad:
            if seg_start is None:
                seg_start = ts
            seg_watched |= watched
            seg_outside |= outside
            pls, idxs = _snapshot_players_indices()
            seg_players |= pls
            seg_indices |= idxs
        else:
            _close_seg(ts)

        while i < n and events[i][0] == ts and events[i][1] == 1:
            _, _, mid, idx = events[i]
            mid_counts[mid] += 1
            active_idxs.add(idx)
            i += 1

        watched, outside = _active_sets()
        bad = bool(watched) and bool(outside)
        if bad:
            if seg_start is None:
                seg_start = ts
            seg_watched |= watched
            seg_outside |= outside
            pls, idxs = _snapshot_players_indices()
            seg_players |= pls
            seg_indices |= idxs
        else:
            _close_seg(ts)

    if mid_counts:
        # 理論上 leave 會清光；保險關閉
        last_ts = events[-1][0]
        _close_seg(last_ts)

    return rows


def _analyze_tables(
    sessions: list[dict[str, Any]],
    sample_ts_us: Optional[int],
    watch_merchants: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """
    同桌同時人數 + 配桌異群異常。
    關注清單內可互配；異常僅限「關注商戶 + 清單外商戶」同一時刻同桌。
    """
    by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in sessions:
        tno = _safe_str(s.get("TableNO")) or "-"
        by_table[tno].append(s)

    occ_rows: list[dict[str, Any]] = []
    anomaly_rows: list[dict[str, Any]] = []

    for tno, sess in by_table.items():
        peak, peak_ts = _max_concurrent(sess)
        at_sample = _occupancy_at(sess, sample_ts_us) if sample_ts_us is not None else None
        seats = sorted({s.get("SeatNO") for s in sess if s.get("SeatNO") is not None})
        occ_rows.append(
            {
                "TableNO": tno,
                "sessions": len(sess),
                "unique_players": len({str(s.get("ArkID")) for s in sess if s.get("ArkID") is not None}),
                "max_concurrent": peak,
                "peak_at": _us_to_local_str(peak_ts),
                "at_sample": at_sample,
                "seat_nos": ",".join(str(x) for x in seats) if seats else "-",
            }
        )

        for a in _find_watch_outside_coexist_anomalies(sess, watch_merchants):
            a["TableNO"] = tno
            anomaly_rows.append(a)

    occ_rows.sort(key=lambda r: (-r["max_concurrent"], -r["sessions"], r["TableNO"]))
    anomaly_rows.sort(key=lambda r: (-r["session_count"], r["TableNO"], r.get("overlap_from") or ""))
    truncated = 0
    if len(occ_rows) > MAX_TABLE_OCCUPANCY_ROWS:
        truncated = len(occ_rows) - MAX_TABLE_OCCUPANCY_ROWS
        occ_rows = occ_rows[:MAX_TABLE_OCCUPANCY_ROWS]
    if len(anomaly_rows) > MAX_ANOMALY_ROWS:
        anomaly_rows = anomaly_rows[:MAX_ANOMALY_ROWS]
    return occ_rows, anomaly_rows, truncated


def _fetch_overlapping_sessions(
    col,
    start_us: int,
    end_us: int,
    match_extra: dict[str, Any],
    limit: int,
) -> list[dict[str, Any]]:
    q: dict[str, Any] = {
        "EnterTs": {"$lte": end_us},
        "LeaveTs": {"$gte": start_us},
    }
    q.update(match_extra)
    projection = {
        "_id": 0,
        "ArkID": 1,
        "UserID": 1,
        "NickName": 1,
        "GameName": 1,
        "StageName": 1,
        "TableNO": 1,
        "SeatNO": 1,
        "EnterTs": 1,
        "LeaveTs": 1,
        "PlaySec": 1,
        "ApiID": 1,
        "ApiName": 1,
        "CreditType": 1,
        "MerchantID": 1,
        "MerchantName": 1,
        "ProjectCode": 1,
    }
    cursor = col.find(q, projection).limit(limit + 1)
    return list(cursor)


def _build_match_extra(
    game_name: str,
    stage_name: str,
    credit_type: str,
    api_id: str,
    merchant_id: str,
) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if game_name:
        extra["GameName"] = {"$regex": game_name, "$options": "i"}
    if stage_name:
        extra["StageName"] = {"$regex": stage_name, "$options": "i"}
    if credit_type:
        extra["CreditType"] = credit_type
    if api_id:
        try:
            extra["ApiID"] = int(api_id)
        except Exception:
            extra["ApiID"] = api_id
    if merchant_id:
        try:
            extra["MerchantID"] = int(merchant_id)
        except Exception:
            extra["MerchantID"] = merchant_id
    return extra


def _run_analysis(
    mdb,
    date_keys: list[str],
    start_us: int,
    end_us: int,
    sample_ts_us: Optional[int],
    match_extra: dict[str, Any],
    watch_merchants: set[str],
) -> dict[str, Any]:
    raw: list[dict[str, Any]] = []
    used_cols: list[str] = []
    remain = MAX_SESSIONS_FOR_TABLE_ANALYSIS + 1
    for date_key in date_keys:
        if remain <= 0:
            break
        col_name = f"FishPlayerInOutTime_{date_key}"
        col = mdb.get_collection(col_name)
        used_cols.append(col_name)
        chunk = _fetch_overlapping_sessions(col, start_us, end_us, match_extra, remain)
        raw.extend(chunk)
        remain = MAX_SESSIONS_FOR_TABLE_ANALYSIS + 1 - len(raw)

    truncated_fetch = len(raw) > MAX_SESSIONS_FOR_TABLE_ANALYSIS
    if truncated_fetch:
        raw = raw[:MAX_SESSIONS_FOR_TABLE_ANALYSIS]

    # 確保 Enter/Leave 可解析；跨日可能有重複，依關鍵欄位去重
    seen: set[tuple[Any, ...]] = set()
    sessions = []
    for d in raw:
        try:
            ent = int(d["EnterTs"])
            lev = int(d["LeaveTs"])
        except Exception:
            continue
        if lev < ent:
            ent, lev = lev, ent
        key = (d.get("ArkID"), d.get("TableNO"), ent, lev, d.get("MerchantID"))
        if key in seen:
            continue
        seen.add(key)
        d = dict(d)
        d["EnterTs"] = ent
        d["LeaveTs"] = lev
        sessions.append(d)

    players = {str(s.get("ArkID")) for s in sessions if s.get("ArkID") is not None}
    tables = {_safe_str(s.get("TableNO")) for s in sessions if _safe_str(s.get("TableNO"))}
    play_secs: list[float] = []
    for s in sessions:
        if s.get("PlaySec") is None:
            continue
        try:
            play_secs.append(float(s["PlaySec"]))
        except Exception:
            pass
    play_secs_sorted = sorted(play_secs)

    summary = {
        "sessions": len(sessions),
        "unique_players": len(players),
        "distinct_tables": len(tables),
        "avg_play_sec": round(mean(play_secs_sorted), 1) if play_secs_sorted else None,
        "p50_play_sec": _percentile(play_secs_sorted, 50),
        "p90_play_sec": _percentile(play_secs_sorted, 90),
        "p95_play_sec": _percentile(play_secs_sorted, 95),
        "p99_play_sec": _percentile(play_secs_sorted, 99),
        "truncated_fetch": truncated_fetch,
        "fetch_cap": MAX_SESSIONS_FOR_TABLE_ANALYSIS,
    }
    if summary["p50_play_sec"] is not None:
        for k in ("p50_play_sec", "p90_play_sec", "p95_play_sec", "p99_play_sec"):
            if summary[k] is not None:
                summary[k] = round(float(summary[k]), 1)

    by_game = _group_dim_rows(sessions, ["GameName", "StageName"])
    by_api = _group_dim_rows(sessions, ["ApiID", "ApiName"])
    by_credit = _group_dim_rows(sessions, ["CreditType"])
    by_merchant = _group_dim_rows(sessions, ["MerchantID", "MerchantName"])

    occ_rows, anomaly_rows, occ_truncated = _analyze_tables(sessions, sample_ts_us, watch_merchants)

    return {
        "summary": summary,
        "by_game": by_game,
        "by_api": by_api,
        "by_credit": by_credit,
        "by_merchant": by_merchant,
        "table_occupancy": occ_rows,
        "anomalies": anomaly_rows,
        "occ_truncated": occ_truncated,
        "collection": ",".join(used_cols),
        "play_secs": play_secs_sorted,
    }


def _empty_result() -> dict[str, Any]:
    return {
        "summary": None,
        "by_game": [],
        "by_api": [],
        "by_credit": [],
        "by_merchant": [],
        "table_occupancy": [],
        "anomalies": [],
        "occ_truncated": 0,
        "collection": "",
        "play_secs": [],
    }


def _resolve_preset(db_env: str) -> dict[str, str]:
    preset = DB_PRESETS.get(db_env)
    if preset and preset.get("logdb_mongo_url"):
        return preset
    cfg = get_db_conn(_CONN_APP, db_env, default_env=DEFAULT_DB_ENV) or {}
    return {
        "logdb_mongo_url": str(cfg.get("logdb_mongo_url", "")).strip(),
        "logdb_db_name": str(cfg.get("logdb_db_name", "BackendLog")).strip(),
    }


def _handle_player_traffic_monitor(
    db_env_override=None,
    show_env_select_override=None,
    brand_title_override=None,
    brand_url_override=None,
    active_route_override=None,
):
    # 正式頁用 override 強制環境；一般頁才吃 query db_env
    db_env = (db_env_override or (request.args.get("db_env", DEFAULT_DB_ENV) or DEFAULT_DB_ENV)).strip()
    if db_env_override is None:
        if db_env not in DB_PRESETS and DB_PRESETS:
            # 一般頁不允許切到 prod（需走專用路由）
            if db_env in ("macross-prod", "sssapi-prod"):
                db_env = DEFAULT_DB_ENV
            elif db_env not in DB_PRESETS:
                db_env = DEFAULT_DB_ENV if DEFAULT_DB_ENV in DB_PRESETS else next(
                    iter(e for e in DB_PRESETS if e not in ("macross-prod", "sssapi-prod")), DEFAULT_DB_ENV)
    preset = _resolve_preset(db_env)

    win_start, win_end = _default_window_local()
    start_date = (request.args.get("start_date") or "").strip() or win_start.strftime("%Y-%m-%d")
    end_date = (request.args.get("end_date") or "").strip() or win_end.strftime("%Y-%m-%d")
    start_time = (request.args.get("start_time") or "").strip() or win_start.strftime("%H:%M")
    end_time = (request.args.get("end_time") or "").strip() or win_end.strftime("%H:%M")
    sample_time = (request.args.get("sample_time") or "").strip()
    game_name = (request.args.get("game_name") or "").strip()
    stage_name = (request.args.get("stage_name") or "").strip()
    credit_type = (request.args.get("credit_type") or "").strip()
    api_id = (request.args.get("api_id") or "").strip()
    merchant_id = (request.args.get("merchant_id") or "").strip()
    if "watch_merchants" in request.args:
        watch_merchants_raw = (request.args.get("watch_merchants") or "").strip()
    else:
        watch_merchants_raw = DEFAULT_WATCH_MERCHANTS
    run = request.args.get("run", "") in ("1", "true", "True", "yes", "Y")
    refresh = request.args.get("refresh", "") in ("1", "true", "True", "yes", "Y")

    brand_title = brand_title_override or "玩家流量監測工具"
    brand_url = brand_url_override or "/PlayerTrafficMonitor"
    active_route = active_route_override or "player_traffic_monitor"
    show_env_select = True if show_env_select_override is None else bool(show_env_select_override)

    warning = ""
    meta = ""
    result = _empty_result()

    form_ctx = dict(
        start_date=start_date,
        end_date=end_date,
        start_time=start_time,
        end_time=end_time,
        sample_time=sample_time,
        game_name=game_name,
        stage_name=stage_name,
        credit_type=credit_type,
        api_id=api_id,
        merchant_id=merchant_id,
        watch_merchants=watch_merchants_raw,
        run=run,
    )

    if run:
        try:
            if not preset.get("logdb_mongo_url"):
                raise RuntimeError(f"尚未設定 {db_env} 的 logdb_mongo_url（FishPlayerInOutAnalyzeWeb）。")
            start_dt, end_dt = _build_dt_range_utc(start_date, start_time, end_date, end_time)
            start_us = int(start_dt.timestamp() * 1_000_000)
            end_us = int(end_dt.timestamp() * 1_000_000)
            date_keys = _date_keys_between(start_date, end_date)

            sample_ts_us: Optional[int] = None
            if sample_time:
                # 抽樣時刻落在結束日；若跨越則用區間中點更穩妥，但保留「指定時刻＋結束日」語意
                sample_dt, _ = _build_dt_range_utc(end_date, sample_time, end_date, sample_time)
                sample_ts_us = int(sample_dt.timestamp() * 1_000_000)
                if sample_ts_us < start_us or sample_ts_us > end_us:
                    sample_ts_us = (start_us + end_us) // 2
            else:
                sample_ts_us = (start_us + end_us) // 2

            match_extra = _build_match_extra(game_name, stage_name, credit_type, api_id, merchant_id)
            watch_set = _parse_watch_merchants(watch_merchants_raw)
            cache_key = (
                db_env,
                tuple(date_keys),
                start_us,
                end_us,
                sample_ts_us,
                tuple(sorted((k, str(v)) for k, v in match_extra.items())),
                tuple(sorted(watch_set)),
            )
            cached = None if refresh else _cache_get(cache_key)
            if cached:
                result = cached
                meta = (
                    f"{db_env} | {result.get('collection')} | UTC {start_dt.strftime('%Y-%m-%d %H:%M')}-"
                    f"{end_dt.strftime('%Y-%m-%d %H:%M')} "
                    f"| sample={_us_to_local_str(sample_ts_us)} | cache=HIT"
                )
            else:
                mdb = _MONGO_DBS.get(db_env)
                if mdb is None:
                    mdb = _build_mongo(preset["logdb_mongo_url"], preset["logdb_db_name"])
                    _MONGO_DBS[db_env] = mdb
                result = _run_analysis(
                    mdb, date_keys, start_us, end_us, sample_ts_us, match_extra, watch_set
                )
                _cache_set(cache_key, result)
                meta = (
                    f"{db_env} | {result.get('collection')} | UTC {start_dt.strftime('%Y-%m-%d %H:%M')}-"
                    f"{end_dt.strftime('%Y-%m-%d %H:%M')} "
                    f"| sample={_us_to_local_str(sample_ts_us)} | cache=MISS "
                    f"| sessions={result['summary']['sessions'] if result.get('summary') else 0}"
                )
                if result.get("summary") and result["summary"].get("truncated_fetch"):
                    warning = (
                        f"查詢結果達到上限 {result['summary']['fetch_cap']} 筆，已截斷；"
                        "請縮小時段或加上篩選條件。"
                    )
        except Exception as e:
            print("=== FishPlayerInOutAnalyzeWeb error ===")
            print(traceback.format_exc())
            warning = f"查詢失敗：{type(e).__name__}: {e}"
            result = _empty_result()

    db_presets = [e for e in DB_PRESETS.keys() if e not in ("macross-prod", "sssapi-prod")]
    charts: list[str] = []
    if result.get("summary"):
        try:
            charts = _build_charts(result)
        except Exception:
            print("=== FishPlayerInOutAnalyzeWeb chart error ===")
            print(traceback.format_exc())
            charts = []

    return render_template(
        TEMPLATE_NAME,
        brand_title=brand_title,
        brand_url=brand_url,
        active_route=active_route,
        show_env_select=show_env_select,
        db_env=db_env,
        db_presets=db_presets or ["macross-test", "sssapi-test"],
        warning=warning,
        meta=meta,
        summary=result.get("summary"),
        by_game=result.get("by_game") or [],
        by_api=result.get("by_api") or [],
        by_credit=result.get("by_credit") or [],
        by_merchant=result.get("by_merchant") or [],
        table_occupancy=result.get("table_occupancy") or [],
        anomalies=result.get("anomalies") or [],
        occ_truncated=result.get("occ_truncated") or 0,
        collection=result.get("collection") or "",
        charts=charts,
        **form_ctx,
    )


def init_player_traffic_monitor_routes(flask_app: Flask) -> None:
    # 啟動時只預連測試環境；正式環境延遲到進入正式頁再連（與 Kiosk Buffer 類似）
    for env, preset in DB_PRESETS.items():
        if env.endswith("-prod"):
            continue
        try:
            if preset.get("logdb_mongo_url"):
                _MONGO_DBS[env] = _build_mongo(preset["logdb_mongo_url"], preset["logdb_db_name"])
        except Exception as e:
            print(f"[FishPlayerInOutAnalyzeWeb] Mongo init failed for {env}: {type(e).__name__}: {e}")

    @flask_app.route("/PlayerTrafficMonitor", methods=["GET"], endpoint="player_traffic_monitor")
    def player_traffic_monitor():  # noqa: F811
        return _handle_player_traffic_monitor()

    @flask_app.route("/PlayerTrafficMonitor/", methods=["GET"], endpoint="player_traffic_monitor_slash")
    def player_traffic_monitor_slash():  # noqa: F811
        return _handle_player_traffic_monitor()

    @flask_app.route("/PlayerTrafficMonitorSssapiProd", methods=["GET"], endpoint="player_traffic_monitor_sssapi_prod")
    def player_traffic_monitor_sssapi_prod():  # noqa: F811
        # 環境強制指定到 sssapi-prod，且不顯示 env select
        # connect_prod 由全站 gate 依 endpoint/path 自動判定
        return _handle_player_traffic_monitor(
            db_env_override="sssapi-prod",
            show_env_select_override=False,
            brand_title_override="[Sssapi正式環境]玩家流量監測工具",
            brand_url_override="/PlayerTrafficMonitorSssapiProd",
            active_route_override="player_traffic_monitor_sssapi_prod",
        )
