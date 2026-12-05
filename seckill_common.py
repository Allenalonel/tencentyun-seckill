"""Shared utilities and live activity parser for Tencent Cloud seckill scripts."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from typing import Any

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIES_PATH = os.path.join(BASE_DIR, "cookies.json")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")

ENTRY_URL = "https://cloud.tencent.com/act/pro/double12-2025"
LOGIN_URL = (
    "https://cloud.tencent.com/login"
    "?s_url=https%3A%2F%2Fcloud.tencent.com%2Fact%2Fpro%2Fdouble12-2025"
)
FACE_URL = "https://cloud.tencent.com/act/pro/face_authentication"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

REGION_NAMES = {
    1: "广州(华南)",
    4: "上海(华东)",
    8: "北京(华北)",
}


def ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 so emoji/Chinese won't crash GBK consoles."""
    with contextlib.suppress(Exception):
        for stream in (sys.stdout, sys.stderr):
            reconfig = getattr(stream, "reconfigure", None)
            if callable(reconfig):
                reconfig(encoding="utf-8", errors="replace")


def compute_g_tk(skey: str) -> str:
    """Compute Tencent g_tk CSRF token from the skey cookie."""
    h = 5381
    for ch in skey:
        h += (h << 5) + ord(ch)
    return str(h & 0x7FFFFFFF)


def load_auto_config() -> dict[str, Any]:
    """Load config.json if present and valid, otherwise return an empty dict."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_auto_config(data: dict[str, Any]) -> None:
    """Persist configuration data to config.json."""
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _session_from_cookies(cookies: list[dict[str, Any]]) -> tuple[requests.Session, str | None]:
    """Populate a requests.Session from Playwright cookies and extract skey."""
    session = requests.Session()
    skey: str | None = None
    for cookie in cookies:
        session.cookies.set(
            cookie.get("name", ""),
            cookie.get("value", ""),
            domain=cookie.get("domain", ""),
            path=cookie.get("path", "/"),
        )
        if (
            cookie.get("name") == "skey"
            and cookie.get("value")
            and (skey is None or cookie.get("domain") == ".cloud.tencent.com")
        ):
            skey = cookie["value"]
    return session, skey


def build_session(fallback_csrf: str = "") -> tuple[requests.Session, str, str]:
    """Load cookies.json into a requests.Session and compute x-csrf-token."""
    if not os.path.exists(COOKIES_PATH):
        raise FileNotFoundError("找不到 cookies.json，请先运行 python get_cookies.py 扫码登录")
    with open(COOKIES_PATH, encoding="utf-8") as f:
        cookies = json.load(f)
    session, skey = _session_from_cookies(cookies)
    if skey:
        return session, compute_g_tk(skey), "skey 自动计算(g_tk)"
    return session, str(fallback_csrf), "CONFIG 手填值(兜底)"


def make_headers(csrf_token: str, act_url: str) -> dict[str, str]:
    """Build standard request headers for act-api calls."""
    return {
        "x-csrf-token": csrf_token,
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
        "referer": act_url,
    }


def query_face_pass(
    cookies_or_session: list[dict[str, Any]] | requests.Session,
    headers: dict[str, str] | None = None,
) -> bool | None:
    """Query user/get-facecheck-info and return True/False/None (unknown)."""
    try:
        if isinstance(cookies_or_session, requests.Session):
            session = cookies_or_session
            req_headers = headers or make_headers("", FACE_URL)
        else:
            session, skey = _session_from_cookies(cookies_or_session)
            if not skey:
                return None
            req_headers = headers or make_headers(compute_g_tk(skey), FACE_URL)

        resp = session.post(
            "https://act-api.cloud.tencent.com/user/get-facecheck-info",
            json={},
            headers=req_headers,
            timeout=10,
        )
        result = resp.json()
        if result.get("code") != 0:
            return None
        return bool((result.get("data") or {}).get("ever_pass"))
    except Exception:
        return None


def _parse_sale_item(sale: dict[str, Any], round_activity_id: int | None) -> dict[str, Any]:
    """Normalize a single sale item from flashResult."""
    default_param = dict(sale.get("defaultGoodsParam") or {})
    sku = default_param.get("type") or ""
    if not sku:
        # Fallback to $goods.limits.type constraint if defaultGoodsParam omits type
        type_vals = (
            ((sale.get("$goods") or {}).get("limits") or {})
            .get("type", {})
            .get("constraint", {})
            .get("value", {})
            .get("1", [])
        )
        if type_vals:
            sku = str(type_vals[0])

    regions: list[int] = []
    region_items = ((sale.get("regionMap") or {}).get("data") or {}).get("1") or []
    for item in region_items:
        val = item.get("value")
        if val is not None:
            with contextlib.suppress(TypeError, ValueError):
                rid = int(val)
                if rid not in regions:
                    regions.append(rid)

    price_data = sale.get("priceData") or {}
    real_cost = price_data.get("real_cost")
    total_cost = price_data.get("total_cost")

    return {
        "act_id": sale.get("act_id"),
        "activity_id": sale.get("activityId") or round_activity_id,
        "goods_name": sale.get("goods_name", ""),
        "sku": sku,
        "default_goods_param": default_param,
        "regions": regions,
        "price_yuan": (real_cost / 100.0) if isinstance(real_cost, (int, float)) else None,
        "orig_price_yuan": (total_cost / 100.0) if isinstance(total_cost, (int, float)) else None,
        "user_condition": (sale.get("$goods") or {}).get("user_condition") or {},
    }


def fetch_live_seckill(entry_url: str | None = None, timeout: int = 15) -> dict[str, Any]:
    """Fetch the live Tencent Cloud promo page and extract seckill rounds from __NEXT_DATA__."""
    url = entry_url or ENTRY_URL
    resp = requests.get(
        url,
        headers={"User-Agent": DEFAULT_USER_AGENT},
        allow_redirects=True,
        timeout=timeout,
    )
    resp.raise_for_status()

    match = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        resp.text,
        re.DOTALL,
    )
    if not match:
        raise ValueError(f"活动页未找到 __NEXT_DATA__: {resp.url}")

    next_data = json.loads(match.group(1))
    page_props = (next_data.get("props") or {}).get("pageProps") or {}
    page_data = page_props.get("pageData") or {}
    activity_data = page_props.get("activityData") or {}
    two_day = activity_data.get("twoDaySeckillState") or {}
    flash_result = two_day.get("flashResult") or {}

    if not flash_result:
        raise ValueError(f"__NEXT_DATA__ 中未找到 twoDaySeckillState.flashResult: {resp.url}")

    rounds: list[dict[str, Any]] = []
    for _day, day_rounds in flash_result.items():
        if not isinstance(day_rounds, list):
            continue
        for rd in day_rounds:
            act_id_top = rd.get("activity_id")
            sales = [_parse_sale_item(s, act_id_top) for s in (rd.get("sales") or [])]
            rounds.append(
                {
                    "business_id": rd.get("id"),
                    "activity_id": act_id_top,
                    "start_date": rd.get("start_date", ""),
                    "start_time": rd.get("start_time", ""),
                    "end_date": rd.get("end_date", ""),
                    "end_time": rd.get("end_time", ""),
                    "start_ms": rd.get("startTime"),
                    "end_ms": rd.get("endTime"),
                    "status": rd.get("dynamic_status"),
                    "status_cn": rd.get("dynamic_status_cn", ""),
                    "sales": sales,
                }
            )

    rounds.sort(key=lambda r: (r.get("start_ms") or 0, r.get("business_id") or 0))
    return {
        "final_url": resp.url,
        "title": page_data.get("title", ""),
        "server_now_ms": two_day.get("nowTime") or activity_data.get("nowTime"),
        "rounds": rounds,
    }


def pick_target_round(
    live_data: dict[str, Any],
    target_time_str: str | None = None,
    sku: str = "bundle_budget_mc_lg4_01",
    now_ms_val: int | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Select the matching seckill round and sale item for the target SKU."""
    rounds = live_data.get("rounds") or []
    ref_now = (
        now_ms_val
        if now_ms_val is not None
        else (live_data.get("server_now_ms") or int(time.time() * 1000))
    )

    def find_sale(rd: dict[str, Any]) -> dict[str, Any] | None:
        for sale in rd.get("sales") or []:
            if sale.get("sku") == sku:
                return sale
        return None

    if target_time_str and target_time_str.upper() != "AUTO":
        for rd in rounds:
            rd_str = f"{rd.get('start_date', '')} {rd.get('start_time', '')}".strip()
            if rd_str == target_time_str.strip():
                sale = find_sale(rd)
                if sale is not None:
                    return rd, sale
        return None, None

    for rd in rounds:
        start_ms = rd.get("start_ms")
        if start_ms is None or start_ms <= ref_now - 60_000:
            continue
        sale = find_sale(rd)
        if sale is not None:
            return rd, sale

    return None, None
