"""用 Playwright 驱动 DeepSeek 网页版（免费 + 自带联网搜索）。

为什么这么做：DeepSeek 官方 API 不联网，但网页版/App 有免费的联网搜索。
这里用浏览器自动化模拟真人操作：打开页面 → 开启「联网搜索」→ 输入 → 等回答 → 取文本。

必须知道的几件事：
  1. 需要先登录一次（手机号/扫码），登录态存成 storage_state 文件复用。
  2. 网页版有每日额度限制（2026-11 起对长对话限额），超额会提示。
  3. DOM 会变，所有选择器都放在 config.yaml 的 deepseek_web.selectors 里，
     失效时改配置即可，不用改代码。
  4. 出口 IP 很重要：GitHub Actions 的机房 IP 容易触发风控，
     建议在固定家庭宽带的机器上跑，或只在本机跑这一步。

首次登录：
  python -m src.deepseek_web --login
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)

HOME = "https://chat.deepseek.com/"

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = { runtime: {} };
"""

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 默认选择器，可被 config.yaml 覆盖
DEFAULT_SELECTORS = {
    "input": ["textarea", "div[contenteditable='true']"],
    "send": [
        "div[role='button'][aria-label*='发送']",
        "button[aria-label*='发送']",
        "button[type='submit']",
    ],
    "web_search": ["text=联网搜索"],
    "stop": ["text=停止生成", "text=停止回答", "text=停止输出"],
    "answer": ["div.ds-markdown", ".ds-markdown", "div[class*='markdown']"],
    "new_chat": ["text=开启新对话", "text=新建对话"],
    "login": ["text=登录", "text=Log in"],
}


class DeepSeekWebError(RuntimeError):
    pass


class DeepSeekWeb:
    def __init__(self, cfg: dict | None = None):
        cfg = cfg or {}
        self.state_file = cfg.get("state_file", "deepseek_state.json")
        self.headless = cfg.get("headless", True)
        self.timeout = int(cfg.get("timeout", 300))
        self.web_search = cfg.get("web_search", True)
        self.screenshot_dir = Path(cfg.get("screenshot_dir", "output"))
        sel = cfg.get("selectors") or {}
        self.sel = {**DEFAULT_SELECTORS, **sel}

    # ---------- 内部工具 ----------
    def _first(self, page, keys: list[str], timeout: int = 8000):
        for k in keys:
            try:
                loc = page.locator(k).first
                loc.wait_for(state="visible", timeout=timeout)
                return loc
            except Exception:  # noqa: BLE001
                continue
        return None

    def _shot(self, page, name: str) -> str:
        try:
            self.screenshot_dir.mkdir(parents=True, exist_ok=True)
            p = self.screenshot_dir / f"{name}_{int(time.time())}.png"
            page.screenshot(path=str(p))
            return str(p)
        except Exception:  # noqa: BLE001
            return ""

    # ---------- 主流程 ----------
    def ask(self, prompt: str, web_search: bool | None = None) -> str:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise DeepSeekWebError("未安装 playwright：pip install playwright && playwright install chromium") from exc

        if not Path(self.state_file).exists():
            raise DeepSeekWebError(
                f"缺少登录态 {self.state_file}，请先运行：python -m src.deepseek_web --login"
            )

        use_search = self.web_search if web_search is None else web_search

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless, args=LAUNCH_ARGS)
            ctx = browser.new_context(
                storage_state=self.state_file,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1440, "height": 900},
                user_agent=UA,
            )
            ctx.add_init_script(STEALTH_JS)
            page = ctx.new_page()

            page.goto(HOME, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(3000)

            # 登录态检查
            if "sign_in" in page.url or self._first(page, self.sel["login"], timeout=3000):
                shot = self._shot(page, "deepseek_login_required")
                browser.close()
                raise DeepSeekWebError(f"登录态失效，请重新执行 --login（截图：{shot}）")

            # 风控/验证码检查（触发时人工过，同时算登录失败告警）
            risk = self._first(
                page,
                ["text=请完成安全验证", "text=人机验证", "text=Verify you are human", "text=请完成验证"],
                timeout=1500,
            )
            if risk is not None:
                shot = self._shot(page, "deepseek_captcha")
                browser.close()
                raise DeepSeekWebError(f"触发安全验证/验证码，需要人工处理（截图：{shot}）")

            # 新对话，避免上下文干扰
            nc = self._first(page, self.sel["new_chat"], timeout=4000)
            if nc:
                nc.click()
                page.wait_for_timeout(1500)

            # 开启联网搜索
            if use_search:
                self._toggle_web_search(page)

            # 输入
            box = self._first(page, self.sel["input"], timeout=20000)
            if box is None:
                shot = self._shot(page, "deepseek_no_input")
                browser.close()
                raise DeepSeekWebError(f"未找到输入框（截图：{shot}）")

            box.click()
            page.wait_for_timeout(400)
            box.fill(prompt)
            page.wait_for_timeout(800)

            # 发送
            btn = self._first(page, self.sel["send"], timeout=5000)
            if btn is not None:
                btn.click()
            else:
                box.press("Enter")

            log.info("已提交，等待回答（最长 %ss）…", self.timeout)
            text = self._wait_answer(page)

            # 保存最新登录态
            try:
                ctx.storage_state(path=self.state_file)
            except Exception:  # noqa: BLE001
                pass

            browser.close()

        if not text.strip():
            raise DeepSeekWebError("回答为空")
        return text

    def _toggle_web_search(self, page) -> None:
        """点开联网搜索。默认新对话下是关闭的，点一次即开启。"""
        btn = self._first(page, self.sel["web_search"], timeout=6000)
        if btn is None:
            log.warning("未找到「联网搜索」按钮，跳过（模型将不带检索）")
            return
        try:
            active = self._is_active(btn)
            if active:
                log.info("联网搜索已是开启状态")
                return
            btn.click()
            page.wait_for_timeout(1200)
            if self._is_active(btn):
                log.info("联网搜索已开启")
            else:
                log.warning("已点击「联网搜索」，但状态未确认，请检查截图/选择器")
        except Exception as exc:  # noqa: BLE001
            log.warning("开启联网搜索失败：%s", exc)

    @staticmethod
    def _is_active(btn) -> bool:
        try:
            cls = (btn.get_attribute("class") or "").lower()
            aria = (btn.get_attribute("aria-pressed") or "").lower()
            if "active" in cls or "selected" in cls or "checked" in cls or aria == "true":
                return True
            parent = btn.locator("xpath=..")
            pcls = (parent.get_attribute("class") or "").lower()
            return any(k in pcls for k in ("active", "selected", "checked"))
        except Exception:  # noqa: BLE001
            return False

    def _wait_answer(self, page) -> str:
        """流式输出：文本连续稳定且「停止生成」消失才算完成。"""
        deadline = time.time() + self.timeout
        last_text = ""
        stable = 0

        while time.time() < deadline:
            page.wait_for_timeout(2500)

            # 还在生成？
            stopping = self._first(page, self.sel["stop"], timeout=800)
            if stopping is not None:
                stable = 0
                last_text = self._read_answer(page)
                continue

            cur = self._read_answer(page)
            if cur and cur == last_text:
                stable += 1
                if stable >= 3:
                    return cur
            else:
                stable = 0
                last_text = cur

        if last_text:
            log.warning("等待超时，返回已获取到的部分内容")
            return last_text
        raise DeepSeekWebError("等待回答超时")

    def _read_answer(self, page) -> str:
        for k in self.sel["answer"]:
            try:
                loc = page.locator(k)
                if loc.count() > 0:
                    return loc.last.inner_text().strip()
            except Exception:  # noqa: BLE001
                continue
        return ""


# ---------- 登录助手 ----------
def login_helper() -> None:
    from playwright.sync_api import sync_playwright

    state_file = "deepseek_state.json"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, args=LAUNCH_ARGS)
        ctx = browser.new_context(locale="zh-CN", viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(HOME, timeout=60000)
        print("\n请在弹出的浏览器里登录 DeepSeek（手机号或扫码），登录完成后按回车…")
        input()
        ctx.storage_state(path=state_file)
        print(f"登录态已保存到 {state_file}")
        browser.close()


if __name__ == "__main__":
    import sys

    if "--login" in sys.argv:
        login_helper()
    else:
        print("用法：python -m src.deepseek_web --login")
