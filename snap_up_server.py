"""Tencent Cloud seckill runner with automatic live parameter extraction.

Workflow:
1. Fetch the live promo page (__NEXT_DATA__) to bind activity_id, act_id, business.id,
   goods_param, regionMap, and target round start time automatically.
2. Load cookies.json -> compute x-csrf-token (g_tk) -> verify face-auth & check-available.
3. Calibrate clock skew against server Date header (timezone-safe UTC parsing).
4. Start firing LEAD_MS early across REGION_PRIORITY concurrently with smart error handling.
"""

from __future__ import annotations

import argparse
import copy
import email.utils
import json
import os
import random
import re
import sys
import time
import webbrowser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from seckill_common import (
    DEFAULT_USER_AGENT,
    ENTRY_URL,
    FACE_URL,
    LOG_DIR,
    REGION_NAMES,
    build_session,
    ensure_utf8_stdio,
    fetch_live_seckill,
    load_auto_config,
    make_headers,
    pick_target_round,
    query_face_pass,
)

# ================= CONFIG: 默认策略与兜底参数 =================
CONFIG: dict[str, Any] = {
    # "AUTO" 自动选取下一场未开始(或刚开闸1分钟内)的场次; 也可填 "2026-12-06 10:00:00"
    "SECKILL_TIME_STR": "AUTO",
    "SKU": "bundle_budget_mc_lg4_01",  # 轻量 4核4G3M (38元/年)
    "REGION_PRIORITY": [4, 8, 1],  # 4=上海, 8=北京, 1=广州
    # --- 开打策略 ---
    "LEAD_MS": 0,  # 提前抢跑毫秒数(默认0=整点准时开打，可用 --lead 覆盖)
    "CONCURRENCY": 1,  # 默认串行单发(1)，避免同账号并发撞 1100110 互斥锁和瞬间 408
    "REGION_STAGGER_S": 0.12,  # 仅 CONCURRENCY>1 时生效: 同轮内各地域错峰间隔(秒)
    "RETRY_WINDOW_S": 30,  # 开闸后持续重试窗口(秒)
    "EARLY_BACKOFF_408_S": 0.5,  # 开闸后前 3 秒内遇到 408 的短退避秒数
    "BACKOFF_408_S": 1.5,  # 其余时段遇到 408/429 限流后的退避秒数
    "BUY_TIMEOUT_S": 3.0,  # 单次下单请求超时(秒)
    "ROUND_GAP_S": 0.35,  # 轮间基础间隔(秒)
    "ROUND_JITTER_S": 0.25,  # 轮间随机抖动上限(秒)
    "VERBOSE": False,  # True 打印每次 do-goods 完整返回
    "WAIT_POLL_S": 1.0,
    "NEAR_POLL_S": 0.2,
    "SYNC_AHEAD_S": 60,  # 开抢前多少秒做一次性钟差校准
    "SYNC_SAMPLES": 5,
    # --- 兜底参数(仅当活动页在线抓取失败时使用) ---
    "ACTIVITY_ID": 166111704417621,
    "CHECK_ACT_ID": 1996855673581677,
    "BUY_ACT_ID": 1996855673581677,
    "BUSINESS_ID": 25402,
    "GOODS_PARAM": {
        "BlueprintId": "LINUX_UNIX",
        "area": 1,
        "ddocUnionConnect": 0,
        "goodsNum": 1,
        "imageId": "lhbp-eqora508",
        "scenario": "0",
        "timeSpanUnit": "12m",
        "zone": "",
        "regionId": 4,
        "type": "bundle_budget_mc_lg4_01",
    },
    "X_CSRF_TOKEN_MANUAL": "",
    "SERVER_TIME_URL": ENTRY_URL,
}

BJT = timezone(timedelta(hours=8))
CLOCK_SKEW_MS = 0

FATAL_CODES: dict[int | str, str] = {
    1100202: "需完成人脸核身校验",
    1100201: "账号未完成实名认证",
    1100203: "实名主体类型不符(个人/企业)",
    1100204: "仅限腾讯云首购新用户购买",
    1100208: "账号不满足活动购买资格",
    1100209: "已达到本商品限购数量上限",
    1100211: "已达到本商品限购数量上限",
    1100403: "账号风控拦截，暂不支持参与本活动",
}
AUTH_CODES: dict[str, str] = {
    "CSRF-ERROR": "CSRF 校验失败，请重新扫码",
    "NOT-LOGINED": "登录态失效，请重新运行 get_cookies.py",
}
RATE_CODES = {408, 429}
UNPAID_CODES = {1101411}

CODE_TAGS = {
    0: "成功",
    408: "限流",
    429: "限流",
    1100136: "未开闸/已售罄",
    1100110: "并发锁冲突",
    1100201: "未实名",
    1100202: "需人脸",
    1100203: "主体不符",
    1100204: "非新用户",
    1100205: "系统繁忙",
    1100208: "无资格",
    1100209: "达限购",
    1100210: "地域无货",
    1100211: "达限购",
    1100403: "风控拦截",
    1101411: "有未付单",
    None: "网络异常",
}

PAY_URL_KEYS = frozenset(
    {
        "pay_url",
        "payurl",
        "cashier_url",
        "cashierurl",
        "pay_link",
        "paylink",
        "redirect_url",
        "redirecturl",
        "pay_gate_url",
    }
)
ORDER_ID_KEYS = frozenset(
    {
        "order_id",
        "orderid",
        "order_no",
        "orderno",
        "deal_id",
        "dealid",
        "bill_id",
        "billid",
        "transaction_id",
        "transactionid",
    }
)
ORDER_KEYS = PAY_URL_KEYS | ORDER_ID_KEYS


class Tee:
    """Write output simultaneously to console and log file."""

    def __init__(self, stream: Any, log_path: str) -> None:
        self.stream = stream
        self.log_path = log_path

    def write(self, data: str) -> int:
        self.stream.write(data)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(data)
        self.stream.flush()
        return len(data)

    def flush(self) -> None:
        self.stream.flush()

    def isatty(self) -> bool:
        return bool(self.stream.isatty()) if hasattr(self.stream, "isatty") else False


def setup_logging() -> str:
    """Create logs/ directory and attach Tee to stdout/stderr."""
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f"snap_{time.strftime('%Y%m%d_%H%M%S')}.log")
    sys.stdout = Tee(sys.stdout, log_path)  # type: ignore[assignment]
    sys.stderr = Tee(sys.stderr, log_path)  # type: ignore[assignment]
    return log_path


def region_label(rid: int) -> str:
    return f"{REGION_NAMES.get(rid, '未知地域')}(region_id={rid})"


def now_ms() -> int:
    return int(time.time() * 1000) + CLOCK_SKEW_MS


def sync_clock(time_url: str) -> int:
    """Calibrate local clock skew against server Date header using UTC-aware parsing."""
    global CLOCK_SKEW_MS
    skews: list[int] = []
    last_err: Exception | None = None
    samples = int(CONFIG["SYNC_SAMPLES"])
    for _ in range(samples):
        try:
            t0 = int(time.time() * 1000)
            resp = requests.head(
                time_url,
                headers={"User-Agent": DEFAULT_USER_AGENT},
                allow_redirects=True,
                timeout=5,
            )
            t1 = int(time.time() * 1000)
            server_time = resp.headers.get("Date")
            if not server_time:
                continue
            dt = email.utils.parsedate_to_datetime(server_time)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            date_ms = int(dt.timestamp() * 1000)
            server_at_t1 = date_ms + 500 + (t1 - t0) // 2
            skews.append(server_at_t1 - t1)
        except Exception as e:
            last_err = e
    if skews:
        skews.sort()
        CLOCK_SKEW_MS = skews[len(skews) // 2]
        print(f"🕒 钟差已校准: {CLOCK_SKEW_MS:+d}ms ({len(skews)}/{samples} 样本中位数)")
    else:
        print(f"⚠️ 钟差校准失败 ({last_err})，沿用当前钟差 {CLOCK_SKEW_MS:+d}ms")
    return CLOCK_SKEW_MS


def parse_bjt_ms(time_str: str) -> int:
    """Parse 'YYYY-MM-DD HH:MM:SS' in UTC+8 into epoch milliseconds."""
    dt = datetime.strptime(time_str.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJT)
    return int(dt.timestamp() * 1000)


def format_bjt(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=BJT).strftime("%Y-%m-%d %H:%M:%S")


def resolve_runtime_params(
    target_time_str: str,
    target_sku: str,
    user_region_priority: list[int],
) -> dict[str, Any]:
    """Fetch live __NEXT_DATA__ and bind all current-round parameters automatically."""
    auto_cfg = load_auto_config()
    entry_url = auto_cfg.get("act_url") or ENTRY_URL

    try:
        live = fetch_live_seckill(entry_url)
    except Exception as e:
        print(f"⚠️ 在线解析活动页失败 ({e})，回退到内置兜底配置")
        if target_time_str.upper() == "AUTO":
            raise RuntimeError(
                "在线解析失败且 SECKILL_TIME_STR=AUTO，请用 --time 'YYYY-MM-DD HH:MM:SS' 手动指定开抢时间"
            ) from e
        seckill_ms = parse_bjt_ms(target_time_str)
        return {
            "act_url": entry_url,
            "title": "兜底模式",
            "activity_id": CONFIG["ACTIVITY_ID"],
            "check_act_id": CONFIG["CHECK_ACT_ID"],
            "buy_act_id": CONFIG["BUY_ACT_ID"],
            "business_id": CONFIG["BUSINESS_ID"],
            "sku": target_sku,
            "goods_param": copy.deepcopy(CONFIG["GOODS_PARAM"]),
            "check_regions": list(user_region_priority),
            "buy_regions": list(user_region_priority),
            "seckill_ms": seckill_ms,
            "seckill_str": target_time_str,
            "user_condition": {},
        }

    print(f"🌐 已同步最新活动页: {live['final_url']}")
    if live.get("title"):
        print(f"🏷️  活动名称: {live['title']}")

    rd, sale = pick_target_round(live, target_time_str=target_time_str, sku=target_sku)

    print("📅 当前页面可用秒杀场次:")
    for item in live.get("rounds") or []:
        rd_time = f"{item['start_date']} {item['start_time']}"
        matched_sale = next(
            (s for s in item.get("sales") or [] if s.get("sku") == target_sku),
            None,
        )
        price_txt = (
            f"{matched_sale['price_yuan']:.2f}元"
            if matched_sale and matched_sale.get("price_yuan") is not None
            else "未含目标SKU"
        )
        marker = "👉" if (rd and item.get("business_id") == rd.get("business_id")) else "  "
        print(
            f"  {marker} {rd_time} ~ {item['end_time']} | "
            f"business.id={item['business_id']} | {item['status_cn']} | {price_txt}"
        )

    if not rd or not sale:
        raise RuntimeError(
            f"未找到匹配的场次 (time={target_time_str}, sku={target_sku})，请确认活动页是否仍有该场次"
        )

    all_regions = sale.get("regions") or list(user_region_priority)
    ordered_check = [r for r in user_region_priority if r in all_regions]
    ordered_check += [r for r in all_regions if r not in ordered_check]
    buy_regions = [r for r in user_region_priority if r in all_regions] or list(all_regions)

    goods_param = copy.deepcopy(sale.get("default_goods_param") or CONFIG["GOODS_PARAM"])
    goods_param["type"] = sale.get("sku") or target_sku
    seckill_ms = int(rd["start_ms"])
    seckill_str = f"{rd['start_date']} {rd['start_time']}"

    print(
        f"🎯 已自动锁定目标: {seckill_str} | "
        f"activity_id={rd['activity_id']} | act_id={sale['act_id']} | "
        f"business.id={rd['business_id']} | SKU={goods_param['type']} | "
        f"现价={sale.get('price_yuan')}元 (原价{sale.get('orig_price_yuan')}元)"
    )
    print(f"🗺️  查库存全量地域: {[region_label(r) for r in ordered_check]}")
    print(f"🚀 下单优先级地域: {[region_label(r) for r in buy_regions]}")

    return {
        "act_url": live["final_url"],
        "title": live.get("title", ""),
        "activity_id": rd["activity_id"],
        "check_act_id": sale["act_id"],
        "buy_act_id": sale["act_id"],
        "business_id": rd["business_id"],
        "sku": goods_param["type"],
        "goods_param": goods_param,
        "check_regions": ordered_check,
        "buy_regions": buy_regions,
        "seckill_ms": seckill_ms,
        "seckill_str": seckill_str,
        "user_condition": sale.get("user_condition") or {},
    }


def face_from_config() -> bool | None:
    """Fallback to face verification status recorded by get_cookies.py within 24 hours."""
    record = load_auto_config().get("facecheck") or {}
    if record.get("ever_pass") is not True:
        return None
    try:
        checked = datetime.strptime(record.get("checked", ""), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    if datetime.now() - checked < timedelta(hours=24):
        print(f"ℹ️ 沿用登录时记录的人脸核身状态 (已通过, {record['checked']})")
        return True
    return None


def check_face_status(session: requests.Session, headers: dict[str, str]) -> bool | None:
    """Check face verification status via API, falling back to recent config.json record."""
    res = query_face_pass(session, headers)
    if res is not None:
        return res
    return face_from_config()


def check_available(
    session: requests.Session,
    headers: dict[str, str],
    params: dict[str, Any],
) -> tuple[bool, list[int]]:
    """Query dianshi/check-available to verify session connectivity and pre-stock."""
    payload = {
        "activity_id": params["activity_id"],
        "goods": [
            {
                "act_id": params["check_act_id"],
                "region_id": params["check_regions"],
            }
        ],
        "preview": 0,
    }
    try:
        resp = session.post(
            "https://act-api.cloud.tencent.com/dianshi/check-available",
            json=payload,
            headers=headers,
            timeout=10,
        )
        resp.raise_for_status()
        result = resp.json()
    except Exception as e:
        print(f"❌ 库存检查接口调用失败: {e}")
        return False, []

    if result.get("code") != 0 or result.get("msg") != "ok":
        print(f"❌ 库存检查接口返回异常: {json.dumps(result, ensure_ascii=False)}")
        return False, []

    goods_data = (result.get("data") or [{}])[0]
    quota = goods_data.get("quota") or {}
    sku = params["sku"]
    in_stock: list[int] = []
    for rid in params["check_regions"]:
        available = (quota.get(str(rid)) or {}).get(sku, {}).get("available", 0)
        if available > 0:
            in_stock.append(rid)
    return True, in_stock


def buy_now(
    session: requests.Session,
    headers: dict[str, str],
    params: dict[str, Any],
    region_id: int,
) -> tuple[int, dict[str, Any] | None]:
    """Place a single seckill order request for one region."""
    goods_param = copy.deepcopy(params["goods_param"])
    goods_param["regionId"] = region_id
    do_data = {
        "activity_id": params["activity_id"],
        "agent_channel": {
            "fromChannel": "",
            "fromSales": "",
            "isAgentClient": False,
            "fromUrl": params["act_url"],
        },
        "business": {
            "id": params["business_id"],
            "from": "lightningDeals",
        },
        "goods": [
            {
                "act_id": params["buy_act_id"],
                "type": params["sku"],
                "goods_param": goods_param,
            }
        ],
        "preview": 0,
    }
    try:
        resp = session.post(
            "https://act-api.cloud.tencent.com/dianshi/do-goods",
            json=do_data,
            headers=headers,
            timeout=CONFIG["BUY_TIMEOUT_S"],
        )
        if CONFIG["VERBOSE"]:
            print(f"🎯 下单返回 [{region_label(region_id)}]: {resp.text}")
        return region_id, resp.json()
    except Exception as e:
        if CONFIG["VERBOSE"]:
            print(f"❌ 下单异常 [{region_label(region_id)}]: {e}")
        return region_id, None


def result_code(result: Any) -> int | str | None:
    if isinstance(result, dict):
        return result.get("code")
    return None


def code_tag(code: int | str | None) -> str:
    return CODE_TAGS.get(code, str(code))


def hist_line(hist: Counter[Any] | dict[Any, int]) -> str:
    return ", ".join(
        f"{code_tag(code)}×{n}"
        for code, n in sorted(hist.items(), key=lambda kv: (-kv[1], str(kv[0])))
    )


def extract_order_url(result: Any) -> str | None:
    msg = result.get("msg", "") if isinstance(result, dict) else ""
    if not isinstance(msg, str) or not msg:
        return None
    m = re.search(r"bigDealId=(\d+)", msg)
    if m:
        return f"https://console.cloud.tencent.com/expense/deal/info?bigDealId={m.group(1)}"
    m = re.search(r'href="(//console\.cloud\.tencent\.com[^"]+)"', msg)
    if m:
        return "https:" + m.group(1)
    return None


def handle_unpaid(order_url: str | None) -> None:
    print("🛑 检测到已有未支付订单（可能刚才超时但后台已建单），停止继续发包")
    if order_url and order_url.startswith("http"):
        print(f"🧾 订单详情页: {order_url}")
        try:
            webbrowser.open(order_url)
            print("🌐 已自动打开订单页，请直接付款（或取消后再抢）")
        except Exception as e:
            print(f"⚠️ 自动打开浏览器失败 ({e})，请手动访问上面链接")
    else:
        print("ℹ️ 请前往控制台订单中心查看: https://console.cloud.tencent.com/expense/order")


def find_keys(obj: Any, found: dict[str, list[Any]]) -> dict[str, list[Any]]:
    if isinstance(obj, dict):
        items = list(obj.items())
    elif isinstance(obj, list):
        items = list(enumerate(obj))
    else:
        return found
    for k, v in items:
        if isinstance(k, str) and k.lower() in ORDER_KEYS:
            found.setdefault(k.lower(), []).append(v)
        find_keys(v, found)
    return found


def extract_order_info(result: Any) -> dict[str, list[Any]]:
    info: dict[str, list[Any]] = {"order_ids": [], "pay_urls": []}
    for key, vals in find_keys(result, {}).items():
        for v in vals:
            if key in PAY_URL_KEYS and isinstance(v, str) and v.startswith("http"):
                if v not in info["pay_urls"]:
                    info["pay_urls"].append(v)
            elif key in ORDER_ID_KEYS and v not in (None, ""):
                if str(v) not in {str(x) for x in info["order_ids"]}:
                    info["order_ids"].append(v)
    return info


def handle_success(payload: Any) -> None:
    print("🎉 抢购成功！完整返回：")
    if isinstance(payload, dict):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(payload)
        return
    info = extract_order_info(payload)
    if info["order_ids"]:
        print(f"🧾 订单号: {', '.join(str(x) for x in info['order_ids'])}")
    if info["pay_urls"]:
        pay_url = info["pay_urls"][0]
        print(f"💳 付款链接: {pay_url}")
        try:
            webbrowser.open(pay_url)
            print("🌐 已弹出浏览器付款页，请尽快完成支付（超时订单会自动释放）")
        except Exception as e:
            print(f"⚠️ 自动弹付款页失败 ({e})，请手动打开上面链接付款")
    else:
        print("ℹ️ 请前往控制台订单中心完成支付: https://console.cloud.tencent.com/expense/order")


def _log_unknown_code(
    code: int | str | None,
    result: Any,
    seen_unknown_codes: set[Any] | None,
) -> None:
    if (
        code not in CODE_TAGS
        and seen_unknown_codes is not None
        and code not in seen_unknown_codes
        and not CONFIG["VERBOSE"]
    ):
        seen_unknown_codes.add(code)
        print(f"ℹ️ 首次遇到未知返回码 code={code}: {json.dumps(result, ensure_ascii=False)}")


def buy_round(
    session: requests.Session,
    headers: dict[str, str],
    params: dict[str, Any],
    round_no: int,
    seen_unknown_codes: set[Any] | None = None,
) -> tuple[str, str | None, dict[Any, int], Any]:
    region_ids = params["buy_regions"]
    if not region_ids:
        return "retry", "空地域列表", {}, None

    concurrency = int(CONFIG["CONCURRENCY"])
    hist: Counter[Any] = Counter()
    hits: list[tuple[int | str | None, Any]] = []

    if concurrency <= 1:
        rid = region_ids[(round_no - 1) % len(region_ids)]
        _, result = buy_now(session, headers, params, rid)
        code = result_code(result)
        if code == 0:
            print(f"—— 第 {round_no} 轮 —— 🎉 抢购成功！{region_label(rid)}")
            return "success", region_label(rid), {0: 1}, result
        _log_unknown_code(code, result, seen_unknown_codes)
        hist[code] += 1
        hits.append((code, result))
    else:
        stagger = float(CONFIG["REGION_STAGGER_S"])
        with ThreadPoolExecutor(max_workers=min(concurrency, len(region_ids))) as executor:
            futures = {}
            for idx, rid in enumerate(region_ids):
                if idx > 0 and stagger > 0:
                    time.sleep(stagger)
                futures[executor.submit(buy_now, session, headers, params, rid)] = rid
            for future in as_completed(futures):
                rid, result = future.result()
                code = result_code(result)
                if code == 0:
                    print(f"—— 第 {round_no} 轮 —— 🎉 抢购成功！{region_label(rid)}")
                    return "success", region_label(rid), dict(hist), result
                _log_unknown_code(code, result, seen_unknown_codes)
                hist[code] += 1
                hits.append((code, result))

    print(f"—— 第 {round_no} 轮 —— {hist_line(hist)}")
    for code, result in hits:
        if code in UNPAID_CODES:
            return "unpaid", extract_order_url(result), dict(hist), None
    for code, result in hits:
        if code in FATAL_CODES:
            msg = result.get("msg", "") if isinstance(result, dict) else result
            return "fatal", f"code={code} ({FATAL_CODES[code]}) {msg}", dict(hist), None
        if code in AUTH_CODES:
            msg = result.get("msg", "") if isinstance(result, dict) else result
            return "fatal", f"code={code} ({AUTH_CODES[code]}) {msg}", dict(hist), None
    if any(code in RATE_CODES for code, _ in hits):
        return "rate_limited", "触发接口限流", dict(hist), None
    return "retry", "继续", dict(hist), None


def wait_until(target_ms: int) -> None:
    while True:
        remain = target_ms - now_ms()
        if remain <= 0:
            return
        if remain > 5000:
            time.sleep(min(float(CONFIG["WAIT_POLL_S"]), remain / 2000.0))
        else:
            print(f"⏳ 临近开抢，剩余 {remain}ms")
            time.sleep(min(float(CONFIG["NEAR_POLL_S"]), remain / 2000.0))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="腾讯云秒杀抢购脚本（自动抓取最新参数）")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只检不抢：在线抓取最新场次与商品参数、校准钟差并检查登录态（不下单）",
    )
    parser.add_argument(
        "--time",
        dest="seckill_time",
        default=None,
        help="指定抢购场次时间，格式 YYYY-MM-DD HH:MM:SS（默认 AUTO 自动选下一场）",
    )
    parser.add_argument(
        "--regions",
        default=None,
        help="地域优先级，逗号分隔，例如 4,8,1（4=上海, 8=北京, 1=广州）",
    )
    parser.add_argument(
        "--sku",
        default=None,
        help=f"目标商品 SKU（默认 {CONFIG['SKU']}）",
    )
    parser.add_argument(
        "--lead",
        type=int,
        default=None,
        help=f"提前开打毫秒数（默认 {CONFIG['LEAD_MS']}ms）",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help=f"单轮并发数（默认 {CONFIG['CONCURRENCY']} 串行单发，避免 1100110 互斥锁与 408）",
    )
    parser.add_argument(
        "--stagger",
        type=float,
        default=None,
        help=f"CONCURRENCY>1 时同轮内各地域错峰间隔秒数（默认 {CONFIG['REGION_STAGGER_S']}）",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="打印每次 do-goods 的完整返回体",
    )
    return parser.parse_args()


def main() -> int:
    ensure_utf8_stdio()
    args = parse_args()

    if args.verbose:
        CONFIG["VERBOSE"] = True
    if args.lead is not None:
        CONFIG["LEAD_MS"] = args.lead
    if args.concurrency is not None:
        CONFIG["CONCURRENCY"] = max(1, args.concurrency)
    if args.stagger is not None:
        CONFIG["REGION_STAGGER_S"] = max(0.0, args.stagger)
    target_time_str = args.seckill_time or CONFIG["SECKILL_TIME_STR"]
    target_sku = args.sku or CONFIG["SKU"]
    if args.regions:
        region_priority = [int(x.strip()) for x in args.regions.split(",") if x.strip()]
    else:
        region_priority = list(CONFIG["REGION_PRIORITY"])

    if not args.check:
        log_path = setup_logging()
        print(f"📝 日志落盘: {log_path}")

    print("🚀 启动腾讯云秒杀脚本（自动解析最新活动参数）...")
    params = resolve_runtime_params(target_time_str, target_sku, region_priority)

    cond = params.get("user_condition") or {}
    if cond.get("qcloud_new_user_by_idcard"):
        print("📌 资格要求: 仅限已实名认证的腾讯云首购新用户（同身份证主体限购 1 台）")

    # 钟差预先校准一次
    sync_clock(params["act_url"])

    # 登录态与前置检查
    try:
        session, csrf_token, token_source = build_session(CONFIG["X_CSRF_TOKEN_MANUAL"])
        print(f"🔑 x-csrf-token 来源: {token_source}")
        headers = make_headers(csrf_token, params["act_url"])

        face = check_face_status(session, headers)
        if face is True:
            print("✅ 人脸核身已通过 (ever_pass)")
        elif face is False:
            print(f"⛔ 账号需先完成人脸核身！请访问 {FACE_URL} 完成微信扫码人脸识别")
        else:
            print("⚠️ 未能确认人脸核身状态，建议提前打开核身页面确认")

        ok, pre_stock = check_available(session, headers, params)
        if not ok:
            print("⚠️ 会话自检未通过（请检查 cookies.json 是否已过期）")
        elif pre_stock:
            print(f"ℹ️ 当前提前查到有货地域: {[region_label(r) for r in pre_stock]}")
        else:
            print("✅ 会话自检通过（当前场次未开闸或暂无库存）")
    except FileNotFoundError as e:
        if args.check:
            print(f"ℹ️ {e}，--check 模式已跳过登录态与人脸检测")
        else:
            print(f"❌ {e}")
            return 1

    if args.check:
        print("✅ --check 预检完成（未发起任何下单请求）")
        return 0

    seckill_ms = params["seckill_ms"]
    fire_ms = seckill_ms - int(CONFIG["LEAD_MS"])
    print(
        f"🎯 目标开抢时间: {params['seckill_str']} ({seckill_ms}), "
        f"提前 {CONFIG['LEAD_MS']}ms 于 {format_bjt(fire_ms)} 开打"
    )

    sync_point = fire_ms - int(CONFIG["SYNC_AHEAD_S"]) * 1000
    if now_ms() < sync_point:
        print("💤 距离开抢还远，休眠至开抢前 60 秒再做最终校准...")
        wait_until(sync_point)
        sync_clock(params["act_url"])

    wait_until(fire_ms)
    print("🔥 开打！")

    deadline_ms = seckill_ms + int(CONFIG["RETRY_WINDOW_S"]) * 1000
    round_no = 0
    totals: Counter[Any] = Counter()
    seen_unknown_codes: set[Any] = set()

    while True:
        round_no += 1
        outcome, detail, hist, payload = buy_round(
            session, headers, params, round_no, seen_unknown_codes
        )
        totals.update(hist)

        if outcome == "success":
            handle_success(payload)
            break
        if outcome == "unpaid":
            handle_unpaid(detail)
            break
        if outcome == "fatal":
            print(f"🛑 {detail}，停止重试")
            break
        if outcome == "rate_limited":
            cur_ms = now_ms()
            if cur_ms < seckill_ms:
                wait_s = max(0.05, (seckill_ms - cur_ms - 50) / 1000.0)
                print(f"🐢 {detail}，未到开闸点，短等 {wait_s:.2f}s 在整点前再打")
                time.sleep(wait_s)
                continue
            if cur_ms < seckill_ms + 3000:
                early_backoff = float(CONFIG["EARLY_BACKOFF_408_S"])
                print(f"🐢 {detail}，开闸黄金 3s 内短退避 {early_backoff}s 后继续")
                time.sleep(early_backoff)
                continue
            backoff = float(CONFIG["BACKOFF_408_S"])
            print(f"🐢 {detail}，退避 {backoff}s 后继续")
            time.sleep(backoff)

        if now_ms() > deadline_ms:
            print(f"🛑 已超过重试窗口 ({CONFIG['RETRY_WINDOW_S']}s)，收工")
            break

        gap = float(CONFIG["ROUND_GAP_S"]) + random.uniform(0, float(CONFIG["ROUND_JITTER_S"]))
        if now_ms() < seckill_ms:
            gap = min(gap, max(0.05, (seckill_ms - now_ms()) / 1000.0))
        time.sleep(gap)

    if totals:
        print(f"📊 本场统计（共 {round_no} 轮）: {hist_line(totals)}")
    print("✅ 脚本结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
