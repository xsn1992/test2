"""一键导出 DeepSeek 网页版登录态（cookies + localStorage）。

用途：把你本机浏览器里已登录的 DeepSeek 会话，导出成 Playwright storage_state，
再转成 base64，填进 GitHub 仓库 Secret `DEEPSEEK_STATE_B64`。
GitHub Actions 运行时会还原这个登录态，页面直接进对话，不会再弹
邮箱验证码 / hCaptcha，从源头避开登录风控。

用法：
    python -m src.export_state

步骤：
    1. 脚本会打开一个真实 Chrome 窗口并进入 chat.deepseek.com
    2. 你在窗口里正常登录（扫码 / 手机号都行，遇到验证码手动点一下即可）
    3. 确认已进入对话界面后，回到终端按回车
    4. 脚本保存 deepseek_state.json 并打印 base64（同时写入 state.b64 文件）
    5. 把 base64 内容复制，填进 GitHub 仓库 Settings → Secrets → DEEPSEEK_STATE_B64

注意：
  - 导出的是完整登录态，等同于你的账号密码，别发给别人、别提交进公开仓库。
  - 登录态会过期（几天到几周不等），失效后重新跑一次本脚本更新 Secret。
  - 机房 IP 突变可能触发二次验证；若触发，脚本里保留的验证码自动处理仍会兜底。
"""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path

try:
    from src.deepseek_web import HOME, _launch, STEALTH_JS, UA
except ModuleNotFoundError:  # 直接运行本文件时兼容
    from deepseek_web import HOME, _launch, STEALTH_JS, UA


def main() -> None:
    from playwright.sync_api import sync_playwright

    state_file = Path("deepseek_state.json")
    b64_file = Path("state.b64")

    with sync_playwright() as p:
        browser = _launch(p, False)  # 有头模式，你能看到并手动登录
        ctx = browser.new_context(
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            viewport={"width": 1440, "height": 900},
            user_agent=UA,
        )
        ctx.add_init_script(STEALTH_JS)
        page = ctx.new_page()
        page.goto(HOME, wait_until="domcontentloaded", timeout=90000)

        print("\n" + "=" * 60, flush=True)
        print("请在打开的浏览器窗口里登录 DeepSeek（扫码/手机号均可）。", flush=True)
        print("如果弹出图形验证码，请手动点一下完成登录。", flush=True)
        print("脚本会自动检测登录是否完成，最长等待 5 分钟，无需回来按回车。", flush=True)
        print("=" * 60, flush=True)

        # 自动轮询检测登录：出现输入框且不在登录页 = 已登录
        deadline = time.time() + 300
        logged_in = False
        while time.time() < deadline:
            try:
                url = (page.url or "").lower()
                not_login_page = not any(k in url for k in ("sign_in", "/login", "passport"))
                box = page.locator("textarea, div[contenteditable='true']")
                has_box = box.count() > 0 and box.first.is_visible()
                if not_login_page and has_box:
                    logged_in = True
                    break
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(1000)

        if not logged_in:
            print("\n等待超时：未检测到登录成功。请重跑脚本并在窗口里完成登录。", flush=True)
            browser.close()
            raise SystemExit(1)

        # 稍等 token 写入 localStorage 再保存
        page.wait_for_timeout(2500)
        print("\n检测到登录成功，正在导出登录态…", flush=True)

        # 保存完整登录态：cookies + localStorage origins
        ctx.storage_state(path=str(state_file))
        browser.close()

    raw = state_file.read_bytes()
    # 用 gzip 压缩再 base64：DeepSeek 的 localStorage 里功能配置很大，
    # 明文 base64 加密后会超 GitHub Secret 64KB 上限。压缩后约 10KB，安全。
    import gzip

    b64 = base64.b64encode(gzip.compress(raw, compresslevel=9)).decode("ascii")
    b64_file.write_text(b64, encoding="ascii")

    # 简单体检：确认关键 token 是否抓到
    try:
        data = json.loads(raw)
        n_cookies = len(data.get("cookies", []))
        origins = data.get("origins", [])
        has_ls = any(
            any("token" in kv.get("name", "").lower() or "auth" in kv.get("name", "").lower()
                for kv in o.get("localStorage", []))
            for o in origins
        )
    except Exception:  # noqa: BLE001
        n_cookies, has_ls = -1, False

    print("\n" + "=" * 60)
    print(f"登录态已保存：{state_file.resolve()}")
    print(f"  cookies 数量：{n_cookies}")
    print(f"  是否抓到 token/auth 类 localStorage：{'是' if has_ls else '未识别到（不影响，直接试）'}")
    print(f"base64 已写入：{b64_file.resolve()}")
    print("\n请把下面这段 base64 全部复制，填进 GitHub 仓库 Secret：")
    print("Settings → Secrets and variables → Actions → New repository secret")
    print("Name:  DEEPSEEK_STATE_B64")
    print("Value: ↓↓↓ 从下一行开始到 ↑↑↑ 结束，全部复制 ↓↓↓")
    print("-" * 60)
    print(b64)
    print("-" * 60)
    print("提示：base64 里可能没有换行，复制时别截断。")


if __name__ == "__main__":
    main()
