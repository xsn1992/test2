"""用 Playwright 驱动 DeepSeek 网页版（免费 + 自带联网搜索 + 深度思考）。

为什么这么做：DeepSeek 官方 API 不联网，但网页版/App 有免费的联网搜索。
这里用浏览器自动化模拟真人操作：打开页面 → 登录（账号密码 + 自动识别点选验证码）
→ 检查「深度思考」「联网搜索」两个开关都打开 → 输入 → 等回答 → 取文本。

必须知道的几件事：
  1. 登录态存成 storage_state 文件复用；登录态失效时可用账号密码自动重登。
  2. 登录遇到「点击属于此组的两个字母」验证码时，用视觉模型识别坐标并点选。
  3. 网页版有每日额度限制（2026-11 起对长对话限额），超额会提示。
  4. DOM 会变，所有选择器都放在 config.yaml 的 deepseek_web.selectors 里。
  5. 出口 IP 很重要：GitHub Actions 机房 IP 容易触发风控。

首次登录（人工扫码）：
  python -m src.deepseek_web --login
自动登录（账号密码 + 验证码识别，凭据走环境变量）：
  DEEPSEEK_EMAIL=xxx DEEPSEEK_PASSWORD=xxx python -m src.deepseek_web --login-auto
"""
from __future__ import annotations

import json
import logging
import os
import random
import time
from pathlib import Path

log = logging.getLogger(__name__)

HOME = "https://chat.deepseek.com/"

# 尽量把 Playwright 痕迹抹掉：webdriver / 语言 / 插件 / window.chrome / 屏幕尺寸
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [
  {name:'Chrome PDF Plugin', filename:'internal-pdf-viewer'},
  {name:'Chrome PDF Viewer', filename:'mhjfbmdgcfjbbpaeojofohoefgiehjai'},
  {name:'Native Client', filename:'internal-nacl-plugin'}
]});
Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8});
Object.defineProperty(navigator, 'deviceMemory', {get: () => 8});
window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){} };
Object.defineProperty(screen, 'width', {get: () => 1920});
Object.defineProperty(screen, 'height', {get: () => 1080});
Object.defineProperty(screen, 'availWidth', {get: () => 1920});
Object.defineProperty(screen, 'availHeight', {get: () => 1040});
"""

# 只保留真实浏览器会带的参数；不要 --enable-automation / --disable-blink-features 之外的自动化痕迹
LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--lang=zh-CN",
    "--start-maximized",
    "--window-size=1440,900",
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
    "deep_thinking": ["text=深度思考", "text=深度思考(R1)", "text=深度思考（R1）"],
    "web_search": ["text=联网搜索", "text=智能搜索", "text=搜索"],
    "stop": ["text=停止生成", "text=停止回答", "text=停止输出"],
    "answer": ["div.ds-markdown", ".ds-markdown", "div[class*='markdown']"],
    "new_chat": ["text=开启新对话", "text=新建对话"],
    "login": ["text=登录", "text=Log in"],
    # 自动登录用：邮箱/密码页
    "login_email_tab": ["text=邮箱登录", "text=密码登录", "text=邮箱/密码"],
    "login_email": ["input[type='email']", "input[placeholder*='邮箱']"],
    "login_password": ["input[type='password']"],
    "login_submit": ["button[type='submit']", "text=登录", "text=登 录", "button:has-text('登录')"],
    "cookie_accept": ["text=接受全部", "text=Accept all", "button:has-text('接受全部')", "text=仅接受必要 Cookies"],
    # 邮箱验证码弹窗（DeepSeek 在机房 IP 下触发的「验证账号」）
    "verify_dialog": ["text=验证账号", "text=验证邮箱", "text=请输入验证码", "text=发送验证码"],
    "verify_code_input": ["input[placeholder*='验证码']", "input[placeholder*='代码']", "input[type='text']"],
    "send_code": ["button:has-text('发送验证码')", "text=发送验证码", "text=获取验证码"],
    "verify_submit": ["button:has-text('验证并登录')", "text=验证并登录", "text=验证"],
}


class DeepSeekWebError(RuntimeError):
    pass


def _launch(p, headless: bool):
    """优先用系统安装的真实 Chrome（指纹更接近真人），没有则退回 Chromium。"""
    try:
        return p.chromium.launch(channel="chrome", headless=headless, args=LAUNCH_ARGS)
    except Exception as exc:  # noqa: BLE001
        log.warning("系统 Chrome 不可用，改用 Chromium：%s", exc)
        return p.chromium.launch(headless=headless, args=LAUNCH_ARGS)


class DeepSeekWeb:
    def __init__(self, cfg: dict | None = None):
        cfg = cfg or {}
        self.state_file = cfg.get("state_file", "deepseek_state.json")
        self.headless = cfg.get("headless", True)
        # force_login=True：忽略本地 storage_state，强制在云端走账号密码登录，
        # 让 DeepSeek 会话在云端 IP 下新建，避免「本地登录态跨 IP 重放」被后端拒绝。
        self.force_login = bool(cfg.get("force_login", False))
        self.timeout = int(cfg.get("timeout", 300))
        self.web_search = cfg.get("web_search", True)
        # 深度思考(R1)会大幅拖慢回答（实测常在 240s 超时）且易输出结构跑偏；
        # 时效性靠联网搜索保证即可，默认关掉深度思考换取稳定快速。
        self.deep_thinking = cfg.get("deep_thinking", False)
        self.require_toggles = cfg.get("require_toggles", True)
        self.email = cfg.get("email") or os.environ.get("DEEPSEEK_EMAIL", "")
        self.password = cfg.get("password") or os.environ.get("DEEPSEEK_PASSWORD", "")
        self.screenshot_dir = Path(cfg.get("screenshot_dir", "output"))
        self.captcha_cfg = cfg.get("captcha") or {}
        # 邮箱验证码自动读取（DeepSeek 机房 IP 触发「验证账号」时用）
        self.email_verify_cfg = cfg.get("email_verification") or {}
        self.temp_mail_key = os.environ.get("TEMPORAM_API_KEY", "") or self.email_verify_cfg.get("api_key", "")
        self.temp_mail_addr = os.environ.get("TEMPORAM_EMAIL", "") or self.email_verify_cfg.get("email", "")
        sel = cfg.get("selectors") or {}
        self.sel = {**DEFAULT_SELECTORS, **sel}
        # 登录降级链配置：state_retries=登录态失效时 reload 重试次数（应对偶发误判）
        self.login_cfg = cfg.get("login_chain") or {}

    # ---------- 内部工具 ----------
    @staticmethod
    def _pause(min_ms: int = 80, max_ms: int = 350) -> None:
        """真人操作都会有停顿，别用固定值。"""
        time.sleep(random.uniform(min_ms, max_ms) / 1000.0)

    @staticmethod
    def _human_click(page, loc) -> None:
        """真人操作：先滚动到可见区域，再移动鼠标到目标附近点击。"""
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
            box = loc.bounding_box()
            vp = page.viewport_size or {"width": 1440, "height": 900}
            if box:
                x = box["x"] + box["width"] * random.uniform(0.25, 0.75)
                y = box["y"] + box["height"] * random.uniform(0.25, 0.75)
                x = max(2, min(vp["width"] - 2, x))
                y = max(2, min(vp["height"] - 2, y))
                page.mouse.move(x - random.randint(20, 80), y - random.randint(10, 40), steps=8)
                page.mouse.move(x, y, steps=12)
                page.wait_for_timeout(random.randint(60, 180))
                page.mouse.click(x, y)
            else:
                loc.click(timeout=5000)
        except Exception as exc:  # noqa: BLE001
            log.warning("真人点击失败，改用直接点击：%s", exc)
            try:
                loc.click(force=True, timeout=5000)
            except Exception:  # noqa: BLE001
                pass
        DeepSeekWeb._pause(120, 400)

    @staticmethod
    def _human_type(loc, text: str, simple_fill: bool = False) -> None:
        """整段输入：真人处理上千字长提示词通常是一次性粘贴（Ctrl+V），不是逐字敲。

        逐字 press_sequentially + sleep 会让 1400 字耗时 140+ 秒（实测），
        是「手动 2 分钟 vs 自动 6 分钟」的主要差距来源。这里改成 fill 一次性
        填入（触发 input 事件，DeepSeek 能识别），前后加轻微拟人停顿即可。

        simple_fill=True（密码/邮箱等短文本）：直接 fill，不用剪贴板粘贴。
        实测 WARP 出口下 navigator.clipboard.writeText 被拒但旧逻辑仍标记 pasted=True，
        导致密码框没填进去（视觉诊断「密码框为空」）。短文本本就不需要拟人粘贴。
        """
        try:
            loc.click()
            loc.fill("")
            page = loc.page
            if simple_fill:
                loc.fill(text)
            else:
                pasted = False
                try:
                    # writeText 返回 Promise，必须 await 结果；失败要能被发现
                    ok = page.evaluate(
                        """async t => {
                            try { await navigator.clipboard.writeText(t); return true; }
                            catch (e) { return false; }
                        }""",
                        text,
                    )
                    if ok:
                        loc.press("ControlOrMeta+V")
                        pasted = True
                except Exception:  # noqa: BLE001
                    pass
                if not pasted:
                    loc.fill(text)
            # 确认内容真的进去了：用 input_value 而非 inner_text（input 的 inner_text 恒为空）
            DeepSeekWeb._pause(300, 700)
            try:
                cur = loc.input_value()
                if len(cur or "") < len(text) * 0.9:
                    loc.fill(text)
            except Exception:  # noqa: BLE001
                loc.fill(text)
        except Exception:  # noqa: BLE001
            try:
                loc.fill(text)
            except Exception:  # noqa: BLE001
                pass
        DeepSeekWeb._pause(200, 500)

    def _first_button(self, page, names: list[str], timeout: int = 3000, index: int = -1):
        """按按钮角色+名称定位，避免点到同名文本节点；默认取最后一个（通常是表单按钮）。"""
        for name in names:
            try:
                loc = page.get_by_role("button", name=name, exact=False)
                loc.first.wait_for(state="visible", timeout=timeout)
                n = loc.count()
                return loc.nth(index if index < n else n - 1)
            except Exception:  # noqa: BLE001
                continue
        return None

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

        use_search = self.web_search if web_search is None else web_search

        with sync_playwright() as p:
            browser = _launch(p, self.headless)
            use_state = Path(self.state_file).exists() and not self.force_login
            if self.force_login:
                log.info("force_login=True：忽略 storage_state，强制走云端账号密码登录")
            ctx = browser.new_context(
                storage_state=self.state_file if use_state else None,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1440, "height": 900},
                user_agent=UA,
            )
            ctx.add_init_script(STEALTH_JS)
            page = ctx.new_page()

            had_state = use_state
            page.goto(HOME, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(3000)

            self._accept_cookies(page)

            # ---- 三级登录降级链：登录态 → 账号密码 → 抛异常回退 API ----
            # 第 1 级：登录态免密直进。带有效 storage_state 时页面直接进对话，
            # 绝不弹登录/验证码。偶发失效时 reload 重试，避免误降到第 2 级触发验证码。
            logged_in = self._is_logged_in(page)
            state_retries = int(self.login_cfg.get("state_retries", 2))
            for state_attempt in range(1, state_retries + 1):
                if logged_in:
                    break
                if not had_state:
                    break  # 本来就没登录态，没必要 reload 重试
                log.warning("登录态首次判定失效，reload 重试（第 %d/%d 次）",
                            state_attempt, state_retries)
                page.goto(HOME, wait_until="domcontentloaded", timeout=90000)
                page.wait_for_timeout(2500)
                self._accept_cookies(page)
                logged_in = self._is_logged_in(page)

            if logged_in:
                log.info("已登录（%s）——跳过图形验证码与邮箱验证，直接进入对话",
                         "使用已有 storage_state" if had_state else "会话有效")
            else:
                # 第 2 级：账号密码登录（会触发 hCaptcha + 邮箱验证码）。
                # 注意：这一级失败会抛 DeepSeekWebError，由 analyze 的 provider 链回退到 API（第 3 级）。
                reason = ("reload 后仍失效" if had_state
                          else ("强制登录" if self.force_login else "无 storage_state"))
                log.warning("登录态不可用（%s），降级到账号密码登录", reason)
                # 登录页才可能有 hCaptcha / 邮箱验证，未登录时先处理掉
                self._handle_captcha(page)
                self._handle_email_verification(page)
                if self.email and self.password:
                    log.info("用账号密码自动登录：%s", self.email)
                    self._login_with_password(page)
                    self._handle_captcha(page)
                    self._handle_email_verification(page)
                    ctx.storage_state(path=self.state_file)
                else:
                    shot = self._shot(page, "deepseek_login_required")
                    browser.close()
                    raise DeepSeekWebError(
                        f"登录态失效且没有配置账号密码，请执行 --login-export 重新导出登录态"
                        f"并更新仓库 Secret DEEPSEEK_STATE_B64（截图：{shot}）"
                    )

                # 登录流程走完再复核一次，仍没登录就判失败（→ 第 3 级回退 API）
                if not self._is_logged_in(page):
                    shot = self._shot(page, "deepseek_login_still_failed")
                    browser.close()
                    raise DeepSeekWebError(
                        f"登录后仍未进入对话页，登录失败（截图：{shot}）"
                    )

            # 新对话，避免上下文干扰
            nc = self._first(page, self.sel["new_chat"], timeout=4000)
            if nc:
                self._human_click(page, nc)
                page.wait_for_timeout(random.randint(900, 1600))

            # 每次运行都强制检查开关：联网搜索必开，深度思考按配置（默认关，避免超时）
            self.ensure_toggles(page, want_search=use_search, want_thinking=self.deep_thinking)

            # 输入
            box = self._first(page, self.sel["input"], timeout=20000)
            if box is None:
                shot = self._shot(page, "deepseek_no_input")
                browser.close()
                raise DeepSeekWebError(f"未找到输入框（截图：{shot}）")

            self._human_click(page, box)
            self._human_type(box, prompt)
            page.wait_for_timeout(random.randint(500, 1000))

            # 发送（带失败重试：机房 IP 下 DeepSeek 偶发「消息未能发送，请稍后重试」）
            # 关键：同时监听 hCaptcha 域名——聊天环节的 rqdata 挑战此前被旧过滤器漏掉，
            # 导致误以为「验证码没弹」，实际可能是弹了我们没记录也没解决。
            api_events: list[str] = []

            def _on_api_resp(resp):
                u = resp.url
                if "hcaptcha.com" in u and any(
                    k in u for k in ("checkcaptcha", "challenge", "verify", "captcha.js")
                ):
                    body = ""
                    try:
                        body = resp.text()[:150]
                    except Exception:  # noqa: BLE001
                        pass
                    api_events.append(f"HCAPTCHA {resp.status} {u.split('?')[0]} body={body}")
                    return
                if "chat.deepseek.com/api" in u and any(
                    k in u for k in ("chat", "pow", "completion", "search", "session")
                ):
                    body = ""
                    try:
                        body = resp.text()[:320]
                    except Exception:  # noqa: BLE001
                        pass
                    api_events.append(f"{resp.status} {u.split('?')[0]} body={body}")

            def _on_api_req(req):
                # 记录 completion 请求体：确认 PoW 字段（pow_response/nonce）是否正常提交
                if "chat.deepseek.com/api/v0/chat/completion" in req.url:
                    api_events.append(f"REQ completion post_data={(req.post_data or '')[:600]}")

            def _on_api_fail(req):
                if "chat.deepseek.com" in req.url or "hcaptcha.com" in req.url:
                    api_events.append(f"FAILED {req.failure} {req.url.split('?')[0]}")

            page.on("response", _on_api_resp)
            page.on("request", _on_api_req)
            page.on("requestfailed", _on_api_fail)

            text = ""
            last_exc: Exception | None = None
            for ask_attempt in (1, 2):
                try:
                    if ask_attempt > 1:
                        log.warning("消息发送失败，刷新页面后重试（第 %d/2 次）", ask_attempt)
                        page.goto(HOME, wait_until="domcontentloaded", timeout=90000)
                        page.wait_for_timeout(3000)
                        nc2 = self._first(page, self.sel["new_chat"], timeout=4000)
                        if nc2:
                            self._human_click(page, nc2)
                            page.wait_for_timeout(random.randint(900, 1600))
                        self.ensure_toggles(page, want_search=use_search, want_thinking=self.deep_thinking)
                        box = self._first(page, self.sel["input"], timeout=20000)
                        if box is None:
                            shot = self._shot(page, "deepseek_no_input_retry")
                            raise DeepSeekWebError(f"重试时未找到输入框（截图：{shot}）")
                        self._human_click(page, box)
                        self._human_type(box, prompt)
                        page.wait_for_timeout(random.randint(500, 1000))

                    self._submit_with_retry(page, box, prompt)
                    log.info("已提交，等待回答（最长 %ss）…", self.timeout)
                    log.info("发送接口记录：%s", api_events[-8:] if api_events else "（无）")
                    text = self._wait_answer(page)
                    last_exc = None
                    break
                except DeepSeekWebError as exc:
                    last_exc = exc
                    msg = str(exc)
                    if "发送失败" in msg or "未能发送" in msg:
                        log.warning("发送失败（第 %d/2 次）：%s；接口记录=%s",
                                    ask_attempt, msg, api_events[-10:] if api_events else "（无）")
                        if ask_attempt == 1:
                            continue
                    raise
            if last_exc is not None:
                raise last_exc

            # 保存最新登录态
            try:
                ctx.storage_state(path=self.state_file)
            except Exception:  # noqa: BLE001
                pass

            browser.close()

        if not text.strip():
            raise DeepSeekWebError("回答为空")
        return text

    def _diagnose(self, page, name: str) -> str:
        """失败时把页面状态 + 视觉模型判断写进日志，便于定位根因。"""
        info = []
        try:
            info.append(f"url={page.url}")
            info.append(f"title={page.title()}")
            body = page.locator("body").inner_text(timeout=3000)
            info.append("body=" + body[:1200].replace("\n", " | "))
            inputs = page.locator("input, textarea, [contenteditable='true']")
            desc = []
            for i in range(min(inputs.count(), 12)):
                el = inputs.nth(i)
                desc.append(
                    f"{el.get_attribute('type') or el.evaluate('e=>e.tagName')}:"
                    f"{el.get_attribute('placeholder') or ''}"
                )
            info.append("inputs=" + ", ".join(desc))
            btns = page.locator("button, [role='button']")
            texts = []
            for i in range(min(btns.count(), 20)):
                t = btns.nth(i).inner_text().strip().replace("\n", " ")
                if t:
                    texts.append(t[:30])
            info.append("buttons=" + ", ".join(texts))
        except Exception as exc:  # noqa: BLE001
            info.append(f"diagnose_error={exc}")

        shot = self._shot(page, name)
        if shot:
            info.append(f"screenshot={shot}")
            api_key = os.environ.get("LLM_API_KEY", "")
            if api_key:
                try:
                    import base64

                    import requests

                    b64 = base64.b64encode(Path(shot).read_bytes()).decode()
                    payload = {
                        "model": "Qwen4-35B-A3B",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "这是浏览器登录失败后的截图。请判断：页面现在是什么状态？是否出现验证码/滑块/风控提示？要继续登录应该点哪里或填什么？用中文简洁回答。",
                                    },
                                    {
                                        "type": "image_url",
                                        "image_url": {"url": f"data:image/png;base64,{b64}"},
                                    },
                                ],
                            }
                        ],
                        "temperature": 0,
                        "max_tokens": 300,
                    }
                    r = requests.post(
                        "https://developer.amd.com.cn/radeon/api/v1/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json=payload,
                        timeout=90,
                    )
                    answer = r.json()["choices"][0]["message"]["content"]
                    info.append(f"视觉诊断={answer[:500]}")
                except Exception as exc:  # noqa: BLE001
                    info.append(f"视觉诊断失败={exc}")

        text = "\n".join(info)
        log.warning("页面诊断[%s]：\n%s", name, text)
        return text

    def _handle_captcha(self, page) -> None:
        """发现 hCaptcha 就用视觉模型识别并点击，失败则抛 DeepSeekWebError。"""
        from src.captcha import CaptchaError, has_hcaptcha, solve

        if not has_hcaptcha(page):
            return
        log.info("检测到 hCaptcha 图形验证码，尝试自动识别…")
        cfg = {**self.captcha_cfg}
        cfg.setdefault("api_key", os.environ.get("LLM_API_KEY", ""))
        cfg.setdefault("base_url", os.environ.get("LLM_BASE_URL", "https://developer.amd.com.cn/radeon/api/v1"))
        cfg.setdefault("screenshot_dir", str(self.screenshot_dir))
        try:
            solve(page, cfg, screenshot_dir=str(self.screenshot_dir))
        except CaptchaError as exc:
            # 失败时保存整页截图，artifact 里能看到验证码真实样式
            shot = self._shot(page, "deepseek_captcha_failed")
            raise DeepSeekWebError(f"验证码自动识别失败：{exc}（截图：{shot}）") from exc

    def _has_email_verify_dialog(self, page) -> bool:
        """检测是否出现 DeepSeek 的「验证账号 / 请输入验证码」邮箱验证弹窗。"""
        try:
            body = page.locator("body").inner_text(timeout=3000)
        except Exception:  # noqa: BLE001
            return False
        hits = sum(
            1 for kw in ("验证账号", "验证邮箱", "发送验证码", "请输入验证码", "验证并登录")
            if kw in body
        )
        if "发送验证码" in body and ("验证码" in body or "验证" in body):
            return True
        return hits >= 2

    def _handle_email_verification(self, page) -> bool:
        """处理「验证账号」邮箱验证码弹窗：点发送 → Temporam API 读码 → 填入 → 验证并登录。

        返回 True 表示确实遇到并处理了该弹窗；没遇到返回 False；处理失败抛 DeepSeekWebError。
        """
        if self.email_verify_cfg.get("enabled", True) is False:
            return False
        if not self._has_email_verify_dialog(page):
            return False
        if not self.temp_mail_key or not self.temp_mail_addr:
            shot = self._shot(page, "deepseek_email_verify_no_config")
            raise DeepSeekWebError(
                "DeepSeek 触发邮箱验证码，但未配置 TEMPORAM_API_KEY / TEMPORAM_EMAIL，无法自动读取"
                f"（截图：{shot}）"
            )

        from src.temp_mail import TempMailError, wait_for_code

        log.info("检测到「验证账号」邮箱验证码弹窗，开始自动处理：%s", self.temp_mail_addr)
        started = time.time()

        # 监听验证码发送相关接口，记录真实响应（诊断「验证码发送失败」根因）
        send_events: list[str] = []

        def _on_resp(resp):
            u = resp.url
            if any(k in u.lower() for k in ("email", "verify", "captcha", "code", "sms")):
                snippet = ""
                try:
                    snippet = resp.text()[:200]
                except Exception:  # noqa: BLE001
                    pass
                send_events.append(f"{resp.status} {u.split('?')[0]} body={snippet}")

        page.on("response", _on_resp)

        # 1) 点「发送验证码」（真人式）→ 先过 hCaptcha → 检查是否发送失败，失败重试一次
        from src.captcha import has_hcaptcha, solve_hcaptcha, CaptchaError

        for send_attempt in (1, 2):
            send = self._first_button(page, ["发送验证码", "获取验证码", "重新发送"], timeout=4000)
            if send is None:
                log.warning("未找到「发送验证码」按钮，跳过发送")
                break
            log.info("点击「发送验证码」（第 %d 次）", send_attempt)
            self._human_click(page, send)
            page.wait_for_timeout(1500)

            # === 关键顺序：先过 hCaptcha，DeepSeek 才会真正发邮件 ===
            # hCaptcha 异步弹出，最多等 8 秒
            for _ in range(8):
                if has_hcaptcha(page):
                    break
                page.wait_for_timeout(1000)
            if has_hcaptcha(page):
                log.info("发送验证码弹出 hCaptcha，开始识别…")
                cfg = dict(self.captcha_cfg)
                cfg.setdefault("api_key", os.environ.get("LLM_API_KEY", ""))
                cfg.setdefault("base_url", os.environ.get("LLM_BASE_URL", "https://developer.amd.com.cn/radeon/api/v1"))
                cfg.setdefault("screenshot_dir", str(self.screenshot_dir))
                try:
                    solve_hcaptcha(page, cfg, screenshot_dir=str(self.screenshot_dir))
                    log.info("hCaptcha 已通过，等待邮件发出")
                    page.wait_for_timeout(3000)
                except CaptchaError as exc:
                    shot = self._shot(page, "hcaptcha_failed")
                    raise DeepSeekWebError(f"hCaptcha 未通过，邮件无法发出：{exc}（截图：{shot}）") from exc
            else:
                log.warning("点发送后未检测到 hCaptcha，检查是否为其他拦截")

            log.info("发送阶段接口：%s", send_events[-6:] if send_events else "（无）")
            # 重置起始时间：hCaptcha 通过后邮件才发出
            started = time.time()

            body_text = ""
            try:
                body_text = page.locator("body").inner_text(timeout=2500)
            except Exception:  # noqa: BLE001
                pass
            if "验证码发送失败" in body_text and send_attempt == 1:
                log.warning("页面提示「验证码发送失败，请重试」，重新发起一次发送流程")
                page.wait_for_timeout(2000)
                continue
            if "验证码发送失败" in body_text:
                shot = self._shot(page, "deepseek_send_code_failed")
                raise DeepSeekWebError(f"DeepSeek 提示验证码发送失败（已重试）：（截图：{shot}）")
            break

        # 2) 轮询 Temporam 邮箱读取验证码
        timeout = int(self.email_verify_cfg.get("timeout", 120))
        poll = float(self.email_verify_cfg.get("poll", 3))
        hint = self.email_verify_cfg.get("sender_hint", "deepseek")
        try:
            code = wait_for_code(
                self.temp_mail_addr, self.temp_mail_key,
                timeout=timeout, poll=poll,
                sender_hint=hint, after_ts=started,
            )
        except TempMailError as exc:
            shot = self._shot(page, "deepseek_email_verify_timeout")
            diag = f"；发送接口={send_events[-6:]}" if send_events else "；发送接口=（无记录）"
            raise DeepSeekWebError(f"读取邮箱验证码失败：{exc}（截图：{shot}）{diag}") from exc

        # 3) 真人式逐字填入验证码
        code_box = self._first(page, self.sel["verify_code_input"], timeout=6000)
        if code_box is None:
            shot = self._shot(page, "deepseek_verify_code_box_missing")
            raise DeepSeekWebError(f"未找到验证码输入框（截图：{shot}）")
        self._human_click(page, code_box)
        self._human_type(code_box, code)
        page.wait_for_timeout(random.randint(400, 900))

        # 4) 点「验证并登录」
        submit = self._first_button(page, ["验证并登录", "验证", "确认"], timeout=4000)
        if submit is None:
            submit = self._first(page, self.sel["verify_submit"], timeout=3000)
        if submit is not None:
            self._human_click(page, submit)
        else:
            try:
                code_box.press("Enter")
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(random.randint(3500, 5500))

        log.info("邮箱验证码已提交：%s", code[:2] + "****")
        return True

    def _is_logged_in(self, page) -> bool:
        """判断是否已经处于登录态（能直接在对话框提问）。

        判定优先级：
          1. URL 含 sign_in / login → 未登录
          2. 出现「登录 / Log in」按钮且同时没有输入框 → 未登录
          3. 能找到输入框（textarea / contenteditable）→ 已登录
          4. 兜底：body 文本含明显登录引导词 → 未登录
        带有效 storage_state 时第 3 条命中，直接跳过所有验证码环节。
        """
        # 输入框是「已登录」的核心标志。页面刚加载时可能还没渲染完，
        # 多等几轮再判，避免把有效登录态误判为未登录（误判会触发账号密码登录→验证码）。
        for _ in range(4):
            box = self._first(page, self.sel["input"], timeout=4000)
            if box is not None:
                return True
            # 有明确的登录按钮且无输入框，再结合 URL 判定
            url = (page.url or "").lower()
            on_login_page = any(k in url for k in ("sign_in", "/login", "passport"))
            has_login_btn = self._first(page, self.sel["login"], timeout=1200) is not None
            if on_login_page and has_login_btn:
                return False
            page.wait_for_timeout(1500)

        return False

    def _accept_cookies(self, page) -> None:
        """Cookie 弹窗会挡住登录按钮，先处理掉。"""
        for _ in range(2):
            btn = self._first_button(
                page, ["接受全部", "Accept all", "仅接受必要 Cookies", "必要 Cookies"], timeout=2500
            )
            if btn is None:
                return
            log.info("关闭 Cookie 弹窗")
            self._human_click(page, btn)
            page.wait_for_timeout(random.randint(800, 1400))
            # 弹窗消失才算成功；还在就换下一个按钮再点
            still = self._first_button(page, ["接受全部", "Accept all"], timeout=1200)
            if still is None:
                return

    def _login_with_password(self, page) -> None:
        """用邮箱/密码登录（凭据来自环境变量 DEEPSEEK_EMAIL / DEEPSEEK_PASSWORD）。"""
        if not self.email or not self.password:
            raise DeepSeekWebError("缺少 DEEPSEEK_EMAIL / DEEPSEEK_PASSWORD，无法自动登录")

        # 记录登录接口返回，确认按钮是否真的提交了请求
        auth_events: list[str] = []

        def _on_response(resp):
            u = resp.url
            if any(k in u for k in ("/login", "sign_in", "auth", "captcha", "verify")):
                auth_events.append(f"{resp.status} {u.split('?')[0]}")

        page.on("response", _on_response)
        self._accept_cookies(page)

        btn = self._first_button(page, ["登录", "Log in"], timeout=8000, index=-1)
        if btn is not None:
            self._human_click(page, btn)
            page.wait_for_timeout(random.randint(1000, 1800))

        # 有些页面默认展示扫码登录，需要切到「密码登录/邮箱登录」
        tab = self._first(page, self.sel["login_email_tab"], timeout=3000)
        if tab is not None:
            self._human_click(page, tab)
            page.wait_for_timeout(random.randint(900, 1500))

        email_box = self._first(page, self.sel["login_email"], timeout=8000)
        pass_box = self._first(page, self.sel["login_password"], timeout=8000)
        if email_box is None or pass_box is None:
            shot = self._shot(page, "deepseek_login_form_not_found")
            raise DeepSeekWebError(f"未找到登录表单（截图：{shot}）")

        # 邮箱/密码是短文本，直接 fill（不要剪贴板粘贴，WARP/HTTPS 下剪贴板 API 会失败）
        self._human_type(email_box, self.email, simple_fill=True)
        self._pause(250, 700)
        self._human_type(pass_box, self.password, simple_fill=True)
        # 提交前再确认密码真的填进去了，没有就补 fill
        try:
            if len(pass_box.input_value() or "") < len(self.password):
                pass_box.fill(self.password)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(random.randint(400, 900))

        submit = self._first_button(page, ["登录", "登 录", "Log in"], timeout=4000, index=-1)
        if submit is None:
            submit = self._first(page, self.sel["login_submit"], timeout=3000)

        # 真人提交：先点按钮；没跳转就用密码框回车（绕过自绘按钮监听问题）
        if submit is not None:
            self._human_click(page, submit)
        page.wait_for_timeout(random.randint(2500, 3500))
        if "sign_in" in page.url:
            log.info("点击登录后仍在登录页，改用回车提交")
            try:
                pass_box.click()
                pass_box.press("Enter")
            except Exception as exc:  # noqa: BLE001
                log.warning("回车提交失败：%s", exc)
        page.wait_for_timeout(random.randint(3500, 5000))

        log.info("登录阶段网络请求：%s", auth_events[-12:] if auth_events else "（无）")

        # 登录过程可能弹验证码（多种文案都检查）
        self._handle_captcha(page)

        # 机房 IP 会触发「验证账号」邮箱验证码：点发送 → 读邮箱 → 填入 → 验证并登录
        self._handle_email_verification(page)

        # 多种成功信号：输入框出现 或 登录按钮消失 且 URL 不再是 sign_in
        box = self._first(page, self.sel["input"], timeout=15000)
        if box is None:
            if auth_events:
                log.warning("登录相关接口：%s", auth_events[-10:])
            diag = self._diagnose(page, "deepseek_login_failed")
            raise DeepSeekWebError(f"账号密码登录后仍无输入框，登录失败。{diag[:900]}")
        log.info("账号密码登录成功：%s", self.email)

    def ensure_toggles(self, page, want_search: bool = True, want_thinking: bool = False) -> None:
        """每次调用都检查「深度思考」「联网搜索」开关，按配置决定开/关。"""
        for name, key, want in (
            ("深度思考", "deep_thinking", want_thinking),
            ("联网搜索", "web_search", want_search),
        ):
            btn = self._first(page, self.sel[key], timeout=6000)
            if btn is None:
                msg = f"未找到「{name}」开关（请检查 config.yaml 的 selectors.{key}）"
                if self.require_toggles and want:
                    raise DeepSeekWebError(msg)
                log.warning(msg)
                continue
            for attempt in range(1, 3):
                active = self._is_active(btn)
                if active == want:
                    log.info("「%s」已%s（第 %d 次检查）", name, "开启" if want else "关闭", attempt)
                    break
                try:
                    self._human_click(page, btn)
                    page.wait_for_timeout(random.randint(900, 1500))
                except Exception as exc:  # noqa: BLE001
                    log.warning("切换「%s」失败：%s", name, exc)
            else:
                msg = f"「{name}」开关状态无法确认，当前 active={self._is_active(btn)}"
                if self.require_toggles and want:
                    raise DeepSeekWebError(msg)
                log.warning(msg)

    def _toggle_web_search(self, page) -> None:
        """兼容旧调用：只检查联网搜索。"""
        self.ensure_toggles(page, want_search=True)

    @staticmethod
    def _is_active(btn) -> bool:
        try:
            cls = (btn.get_attribute("class") or "").lower()
            aria = (btn.get_attribute("aria-pressed") or "").lower()
            checked = (btn.get_attribute("aria-checked") or "").lower()
            data_state = (btn.get_attribute("data-state") or "").lower()
            if any(k in cls for k in ("active", "selected", "checked", "on")):
                return True
            if aria == "true" or checked == "true" or data_state in ("on", "checked", "active"):
                return True
            parent = btn.locator("xpath=..")
            pcls = (parent.get_attribute("class") or "").lower()
            return any(k in pcls for k in ("active", "selected", "checked"))
        except Exception:  # noqa: BLE001
            return False

    def _solve_chat_captcha(self, page, tag: str = "chat") -> bool:
        """聊天发送阶段主动检测并解决 hCaptcha。

        机房 IP 下 DeepSeek 会对「发消息」额外弹一道带 rqdata 的 hCaptcha
        （chat/completion 返回 40303 CHALLENGE_REQUIRED）。此前只在登录阶段
        处理验证码，聊天阶段从不检测，导致验证码弹出后无人解决、超时显示
        「消息未能发送」。这里复用同一套视觉识别能力，在发送和等待两处调用。
        返回 True 表示本轮确实检测并处理过验证码。
        """
        try:
            from src.captcha import CaptchaError, has_hcaptcha, solve_hcaptcha
        except ImportError:  # noqa: BLE001
            return False
        if not has_hcaptcha(page):
            return False
        log.info("[%s] 聊天发送阶段弹出 hCaptcha，开始自动识别…", tag)
        cfg = {**self.captcha_cfg}
        cfg.setdefault("api_key", os.environ.get("LLM_API_KEY", ""))
        cfg.setdefault("base_url", os.environ.get("LLM_BASE_URL", "https://developer.amd.com.cn/radeon/api/v1"))
        cfg.setdefault("screenshot_dir", str(self.screenshot_dir))
        try:
            solve_hcaptcha(page, cfg, screenshot_dir=str(self.screenshot_dir))
            log.info("[%s] 聊天阶段 hCaptcha 已通过", tag)
            return True
        except CaptchaError as exc:
            shot = self._shot(page, f"chat_captcha_failed_{tag}")
            log.warning("[%s] 聊天阶段 hCaptcha 未通过：%s（截图：%s）", tag, exc, shot)
            return False

    def _send_failed(self, page) -> bool:
        """检测 DeepSeek 是否提示「消息未能发送，请稍后重试」。"""
        try:
            body = page.locator("body").inner_text(timeout=2500)
        except Exception:  # noqa: BLE001
            return False
        return any(
            kw in body
            for kw in ("消息未能发送", "发送失败", "请稍后重试", "发送出错", "重试")
        )

    def _submit_with_retry(self, page, box, prompt: str) -> None:
        """发送 prompt，检测到「消息未能发送」就清空重发，最多 3 次。

        机房 IP + 长消息时 DeepSeek 偶发发送失败（实测 run 50309274180），
        单次发送后干等 300s 是纯浪费；这里主动检测并重试。
        """
        for attempt in range(1, 4):
            btn = self._first(page, self.sel["send"], timeout=4000)
            if btn is not None:
                self._human_click(page, btn)
            else:
                box.press("Enter")
            page.wait_for_timeout(2500)

            # 聊天发送阶段可能弹 hCaptcha（40303 CHALLENGE_REQUIRED + rqdata）。
            # 必须先过验证码，消息才会真正发出；否则干等到超时只会显示「未能发送」。
            self._solve_chat_captcha(page, tag=f"submit{attempt}")
            page.wait_for_timeout(1200)

            if not self._send_failed(page):
                # 二次确认：实测 2.5 秒时页面还没报错，5 分钟后却显示
                # 「消息未能发送，请稍后重试」。这里多等 3 秒再确认一次，
                # 避免把迟到的发送失败误判为成功。
                page.wait_for_timeout(3000)
                # 二次确认期间验证码也可能延迟弹出，再查一次
                self._solve_chat_captcha(page, tag=f"submit{attempt}_confirm")
                if not self._send_failed(page):
                    log.info("消息发送成功（二次确认，第 %d 次）", attempt)
                    return

            log.warning("消息未能发送（第 %d/3 次），重试…", attempt)
            page.wait_for_timeout(1500 * attempt)
            # 清空输入框，重新填入（fill 快速）
            try:
                box.fill("")
                box.fill(prompt)
                page.wait_for_timeout(400)
            except Exception as exc:  # noqa: BLE001
                log.warning("重试时重新填入失败：%s", exc)
        # 3 次都失败，抛错让上层回退 api
        shot = self._shot(page, "deepseek_send_failed")
        raise DeepSeekWebError(f"消息连续 3 次未能发送（截图：{shot}）")

    def _wait_answer(self, page) -> str:
        """流式输出完成判定：以「停止生成」按钮消失为准，辅以文本长度不再增长。

        不用「文本完全相同」判定——联网回答的 inner_text 每次可能带细微空白差异，
        强求完全相同会一直无法判定完成直到超时（实测踩坑）。
        """
        deadline = time.time() + self.timeout
        last_text = ""
        last_len = -1
        stable = 0
        ever_had_text = False

        captcha_round = 0
        while time.time() < deadline:
            page.wait_for_timeout(2000)

            # 等待回答期间也可能弹聊天 hCaptcha（rqdata 挑战），先解决再读回答。
            # 只有真正检测到验证码才计数，避免每轮都做无谓的 iframe 扫描。
            if self._solve_chat_captcha(page, tag=f"wait{captcha_round}"):
                captcha_round += 1
                page.wait_for_timeout(1500)

            cur = self._read_answer(page)
            if cur:
                ever_had_text = True

            # 迟到的发送失败：提交时没报，等待过程中才出现红字。
            # 若这一轮刚过完验证码，先给消息一点时间进回答区，别急着判失败。
            if not cur and self._send_failed(page):
                if captcha_round > 0 and self._solve_chat_captcha(page, tag=f"wait_retry{captcha_round}"):
                    page.wait_for_timeout(2500)
                    cur = self._read_answer(page)
                if not cur:
                    shot = self._shot(page, "wait_answer_send_failed")
                    raise DeepSeekWebError(f"等待回答期间检测到消息发送失败（截图：{shot}）")

            # 还在生成中（停止生成按钮还在）→ 继续等，重置稳定计数
            stopping = self._first(page, self.sel["stop"], timeout=600)
            if stopping is not None:
                stable = 0
                last_text = cur
                last_len = len(cur)
                continue

            # 停止按钮消失：若已有文本且长度连续 2 次不增长，判定完成
            if cur and len(cur) == last_len:
                stable += 1
                if stable >= 2:
                    log.info("回答生成完成（%d 字）", len(cur))
                    return cur
            else:
                stable = 0
                last_text = cur
                last_len = len(cur)

        # 超时兜底：只要拿到过文本就返回（哪怕可能是部分），总比整段回退强
        if last_text or ever_had_text:
            log.warning("等待超时，返回已获取到的内容（%d 字）", len(last_text))
            return last_text
        # 完全没读到文本——做一次页面诊断，便于定位 DOM 变化
        diag = self._diagnose(page, "wait_answer_empty")
        raise DeepSeekWebError(f"等待回答超时且未读到内容。{diag[:600]}")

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
        browser = _launch(p, False)
        ctx = browser.new_context(locale="zh-CN", viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(HOME, timeout=60000)
        print("\n请在弹出的浏览器里登录 DeepSeek（手机号或扫码），登录完成后按回车…")
        input()
        ctx.storage_state(path=state_file)
        print(f"登录态已保存到 {state_file}")
        browser.close()


def login_auto() -> None:
    """自动登录：账号密码 + 验证码识别，保存 storage_state。"""
    from playwright.sync_api import sync_playwright

    cfg = DeepSeekWeb({})
    if not cfg.email or not cfg.password:
        raise DeepSeekWebError("请先设置环境变量 DEEPSEEK_EMAIL / DEEPSEEK_PASSWORD")
    headless = os.environ.get("DEEPSEEK_HEADLESS", "").lower() in ("1", "true", "yes")
    with sync_playwright() as p:
        browser = _launch(p, headless)
        ctx = browser.new_context(locale="zh-CN", viewport={"width": 1440, "height": 900})
        ctx.add_init_script(STEALTH_JS)
        page = ctx.new_page()
        page.goto(HOME, timeout=90000)
        page.wait_for_timeout(2000)
        cfg._handle_captcha(page)
        cfg._login_with_password(page)
        cfg._handle_email_verification(page)
        cfg.ensure_toggles(page, want_search=True)
        ctx.storage_state(path=cfg.state_file)
        browser.close()
    print(f"自动登录成功，登录态已保存到 {cfg.state_file}")


if __name__ == "__main__":
    import sys

    if "--login" in sys.argv:
        login_helper()
    elif "--login-auto" in sys.argv:
        login_auto()
    elif "--login-export" in sys.argv:
        from src.export_state import main as export_main

        export_main()
    else:
        print("用法：python -m src.deepseek_web --login | --login-auto | --login-export")
