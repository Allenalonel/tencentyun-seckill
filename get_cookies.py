"""Playwright QR-code login & face-verification helper for Tencent Cloud seckill.

1. Launches Chromium to Tencent Cloud login page and waits for redirect to any **/act/pro/** page.
2. Saves cookies to cookies.json.
3. Checks face verification status (user/get-facecheck-info); if not passed, opens the verification page
   in the same browser and polls until completed or timed out.
4. Syncs captured act_url and facecheck status into config.json.
"""

from __future__ import annotations

import contextlib
import json
import sys
import time

from seckill_common import (
    COOKIES_PATH,
    FACE_URL,
    LOGIN_URL,
    ensure_utf8_stdio,
    load_auto_config,
    query_face_pass,
    save_auto_config,
)

FACE_POLL_S = 15
FACE_TIMEOUT_S = 600


def ensure_face_verified(page, cookies: list[dict]) -> tuple[bool | None, str]:
    """Ensure account face verification has passed; open FACE_URL and wait if required."""
    checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
    passed = query_face_pass(cookies)
    if passed is True:
        print("✅ 人脸核身已通过，无需额外操作")
        return True, checked_at
    if passed is None:
        print("⚠️ 未能确认人脸核身状态，请在开抢前手动检查")
        return None, checked_at

    print("⛔ 账号需先完成人脸核身校验，否则开抢必报 1100202！")
    print("👉 已在当前浏览器打开核身页面，请完成验证（微信扫一扫 + 人脸识别）...")
    try:
        page.goto(FACE_URL)
    except Exception as e:
        print(f"⚠️ 验证页打开失败，请手动访问 {FACE_URL} ({e})")

    deadline = time.time() + FACE_TIMEOUT_S
    while time.time() < deadline:
        time.sleep(FACE_POLL_S)
        # Re-read cookies in case the browser updated session cookies during verification
        with contextlib.suppress(Exception):
            cookies = page.context.cookies()
        if query_face_pass(cookies) is True:
            print("✅ 人脸核身已通过！")
            return True, time.strftime("%Y-%m-%d %H:%M:%S")
        print("⌛ 等待人脸核身完成...")

    print(f"⚠️ 等待超时，请开抢前手动确认: {FACE_URL}")
    return False, checked_at


def launch_browser(p):
    """Launch system Chrome/Edge first, falling back to bundled Playwright Chromium."""
    attempts = [
        ("系统 Chrome", {"headless": False, "channel": "chrome"}),
        ("系统 Edge", {"headless": False, "channel": "msedge"}),
        ("Playwright Chromium", {"headless": False}),
    ]
    errors = []
    for label, kwargs in attempts:
        try:
            browser = p.chromium.launch(**kwargs)
            print(f"🌐 已启动浏览器: {label}")
            return browser
        except Exception as e:
            errors.append(f"{label}: {e}")
    raise RuntimeError("无法启动任何可用浏览器:\n" + "\n".join(errors))


def main() -> int:
    ensure_utf8_stdio()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("❌ 未安装 playwright，请先执行以下命令安装依赖：")
        print("   pip install requests playwright")
        return 1

    with sync_playwright() as p:
        browser = launch_browser(p)
        context = browser.new_context()
        page = context.new_page()
        page.goto(LOGIN_URL)

        print("📱 请在打开的浏览器中扫码登录腾讯云（建议直接使用微信/QQ扫码）...")
        page.wait_for_url("**/act/pro/**", timeout=0)
        page.wait_for_timeout(2000)

        act_url = page.url
        print(f"✅ 登录成功！当前活动页: {act_url}")

        cookies = context.cookies()
        with open(COOKIES_PATH, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False, indent=2)
        print(f"💾 已保存 {len(cookies)} 条 Cookie 到 cookies.json")

        face_pass, face_checked = ensure_face_verified(page, cookies)

        # Refresh cookies once more in case face verification refreshed any session cookie
        with contextlib.suppress(Exception):
            latest_cookies = context.cookies()
            if latest_cookies:
                with open(COOKIES_PATH, "w", encoding="utf-8") as f:
                    json.dump(latest_cookies, f, ensure_ascii=False, indent=2)

        auto_config = load_auto_config()
        auto_config["act_url"] = act_url
        auto_config["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        auto_config["facecheck"] = {
            "ever_pass": face_pass,
            "checked": face_checked,
        }
        save_auto_config(auto_config)
        print("📝 活动 URL 与人脸核身状态已同步到 config.json")

        with contextlib.suppress(Exception):
            browser.close()
        print("🎉 浏览器已关闭，现在可以运行 python snap_up_server.py --check 或直接启动抢购了")
    return 0


if __name__ == "__main__":
    sys.exit(main())
