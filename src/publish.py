"""发布层 —— 抖音全自动发布。

三种模式：
  dry_run   只生成视频，不上传（默认，安全）
  open_api  抖音开放平台官方接口（需企业主体 + 应用审核）
  browser   浏览器自动化（Playwright）—— 个人号唯一可行的自动化路径

⚠️ 关于 browser 模式：
  抖音开放平台没有给个人创作者的发布 API，所以只能走浏览器自动化。
  这条路违反抖音用户协议，账号风险自负。为了把风险降到最低，代码里做了：
    · 反自动化检测（webdriver 标记抹除、真实 UA、时区语言对齐）
    · 人工节奏（打字带延迟、上传后等待、发布后等待）
    · 登录态失效检测（自动截图并告警，不硬闯）
    · 失败重试 + 退避
    · 每次只发一条（配置层面限制，不做批量刷屏）

  另外强烈建议：用自建 runner（家里电脑 / 固定 IP 的云服务器）跑发布，
  不要用 GitHub 托管的 runner —— 后者出口 IP 是 Azure 机房段且每次都变，
  风控命中率极高。

本地首次登录（导出 cookies）：
  python -m src.publish --login
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

UPLOAD_URL = "https://open.douyin.com/api/douyin/v1/video/upload_video/"
CREATE_URL = "https://open.douyin.com/api/douyin/v1/video/create_video/"
CREATOR_UPLOAD_PAGE = "https://creator.douyin.com/creator-micro/content/upload"

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = { runtime: {} };
"""

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class BasePublisher:
    def publish(self, video: Path, title: str, tags: list[str]) -> dict:
        raise NotImplementedError


class DryRunPublisher(BasePublisher):
    def publish(self, video: Path, title: str, tags: list[str]) -> dict:
        log.info("[dry_run] 跳过上传，视频位于 %s", video)
        return {"ok": True, "mode": "dry_run", "video": str(video), "title": title}


class DouyinOpenAPIPublisher(BasePublisher):
    """官方接口：先上传拿 video_id，再创建视频。需要 access_token。"""

    def __init__(self, access_token: str, open_id: str):
        if not access_token or not open_id:
            raise ValueError("缺少 DOUYIN_ACCESS_TOKEN / DOUYIN_OPEN_ID")
        self.token = access_token
        self.open_id = open_id

    def publish(self, video: Path, title: str, tags: list[str]) -> dict:
        text = title + " " + " ".join(f"#{t}" for t in tags)

        with video.open("rb") as fh:
            r = requests.post(
                UPLOAD_URL,
                params={"open_id": self.open_id},
                headers={"access-token": self.token},
                files={"video": (video.name, fh, "video/mp4")},
                timeout=300,
            )
        r.raise_for_status()
        up = r.json()
        video_id = (up.get("data") or {}).get("video_id")
        if not video_id:
            log.error("上传失败: %s", up)
            return {"ok": False, "step": "upload", "resp": up}

        r2 = requests.post(
            CREATE_URL,
            params={"open_id": self.open_id},
            headers={"access-token": self.token, "Content-Type": "application/json"},
            json={"video_id": video_id, "text": text},
            timeout=60,
        )
        r2.raise_for_status()
        res = r2.json()
        return {"ok": res.get("data", {}).get("error_code", 0) == 0, "resp": res}


class BrowserPublisher(BasePublisher):
    """Playwright 模拟创作者服务平台上传。"""

    def __init__(
        self,
        cookie_file: str = "",
        user_data_dir: str = "",
        headless: bool = True,
        max_retry: int = 2,
        screenshot_dir: str = "output",
    ):
        self.cookie_file = cookie_file
        self.user_data_dir = user_data_dir
        self.headless = headless
        self.max_retry = max_retry
        self.screenshot_dir = Path(screenshot_dir)

    # ---------- 公开方法 ----------
    def publish(self, video: Path, title: str, tags: list[str]) -> dict:
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except ImportError:
            return {"ok": False, "msg": "未安装 playwright：pip install playwright && playwright install chromium"}

        if not self.user_data_dir and not (self.cookie_file and Path(self.cookie_file).exists()):
            return {"ok": False, "msg": "缺少登录态：请先运行 python -m src.publish --login"}

        last_err = ""
        for attempt in range(self.max_retry + 1):
            try:
                return self._publish_once(video, title, tags)
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
                log.warning("发布失败（第 %d 次）：%s", attempt + 1, exc)
                if attempt < self.max_retry:
                    time.sleep(20 * (attempt + 1))
        return {"ok": False, "msg": f"重试耗尽：{last_err}"}

    # ---------- 内部 ----------
    def _shot(self, page, name: str) -> str:
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        p = self.screenshot_dir / f"{name}_{int(time.time())}.png"
        try:
            page.screenshot(path=str(p), full_page=False)
        except Exception:  # noqa: BLE001
            return ""
        return str(p)

    def _first(self, page, selectors: list[str], timeout: int = 8000):
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                loc.wait_for(state="visible", timeout=timeout)
                return loc
            except Exception:  # noqa: BLE001
                continue
        return None

    def _publish_once(self, video: Path, title: str, tags: list[str]) -> dict:
        from playwright.sync_api import sync_playwright

        text = title + " " + " ".join(f"#{t}" for t in tags)

        with sync_playwright() as p:
            args = [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ]

            if self.user_data_dir:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=self.user_data_dir,
                    headless=self.headless,
                    args=args,
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    viewport={"width": 1440, "height": 900},
                    user_agent=UA,
                )
                browser = None
            else:
                browser = p.chromium.launch(headless=self.headless, args=args)
                ctx = browser.new_context(
                    storage_state=self.cookie_file,
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    viewport={"width": 1440, "height": 900},
                    user_agent=UA,
                )

            ctx.add_init_script(STEALTH_JS)
            page = ctx.new_page()

            page.goto(CREATOR_UPLOAD_PAGE, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(3000)

            # 登录态检测
            if "login" in page.url or page.locator("text=扫码登录").count() > 0:
                shot = self._shot(page, "login_expired")
                raise RuntimeError(f"登录态失效，需要重新导出 cookies（截图：{shot}）")

            # 上传视频
            page.set_input_files("input[type=file]", str(video))
            log.info("视频已提交上传，等待处理…")

            # 等待上传完成：出现「上传成功」或发布按钮可用
            uploaded = False
            deadline = time.time() + 240
            while time.time() < deadline:
                if page.locator("text=上传成功").count() > 0:
                    uploaded = True
                    break
                page.wait_for_timeout(2000)
            if not uploaded:
                log.warning("未检测到「上传成功」标识，继续尝试填写标题")

            page.wait_for_timeout(4000)

            # 填写标题/正文
            title_loc = self._first(
                page,
                [
                    "div[data-placeholder*='作品标题']",
                    "input[placeholder*='标题']",
                    "div[contenteditable=true]",
                    "textarea",
                ],
                timeout=15000,
            )
            if title_loc is not None:
                try:
                    title_loc.click()
                    page.wait_for_timeout(500)
                    title_loc.type(text, delay=60)  # 拟人打字节奏
                except Exception as exc:  # noqa: BLE001
                    log.warning("填写标题失败：%s", exc)
            else:
                log.warning("未找到标题输入框，跳过")

            page.wait_for_timeout(2500)

            # 点击发布
            pub_btn = self._first(
                page,
                [
                    "button:has-text('发布')",
                    "button:has-text('发布作品')",
                    "div[role=button]:has-text('发布')",
                ],
                timeout=10000,
            )
            if pub_btn is None:
                shot = self._shot(page, "no_publish_button")
                raise RuntimeError(f"未找到发布按钮（截图：{shot}）")

            pub_btn.click()
            log.info("已点击发布，等待结果…")
            page.wait_for_timeout(8000)

            # 检测风控/验证
            body_text = page.locator("body").inner_text()
            if any(k in body_text for k in ["验证码", "滑块", "安全验证", "操作频繁", "账号异常"]):
                shot = self._shot(page, "risk_control")
                raise RuntimeError(f"触发风控验证（截图：{shot}）")

            shot = self._shot(page, "after_publish")

            # 刷新登录态
            if not self.user_data_dir and self.cookie_file:
                try:
                    ctx.storage_state(path=self.cookie_file)
                except Exception:  # noqa: BLE001
                    pass

            ctx.close()
            if browser:
                browser.close()

        return {"ok": True, "mode": "browser", "screenshot": shot}


def get_publisher(cfg: dict, env: dict) -> BasePublisher:
    mode = cfg.get("mode", "dry_run")
    if mode == "open_api":
        return DouyinOpenAPIPublisher(
            env.get("DOUYIN_ACCESS_TOKEN", ""), env.get("DOUYIN_OPEN_ID", "")
        )
    if mode == "browser":
        return BrowserPublisher(
            cookie_file=env.get("DOUYIN_COOKIE_FILE", ""),
            user_data_dir=env.get("DOUYIN_USER_DATA_DIR", ""),
            headless=str(env.get("HEADLESS", "true")).lower() != "false",
            max_retry=int(env.get("PUBLISH_RETRY", "2")),
        )
    return DryRunPublisher()


# ---------- 本地登录助手 ----------
def _login_helper() -> None:
    """打开有头浏览器，人工扫码登录，把登录态存下来。"""
    from playwright.sync_api import sync_playwright

    cookie_file = os.environ.get("DOUYIN_COOKIE_FILE", "cookies.json")
    user_data = os.environ.get("DOUYIN_USER_DATA_DIR", "")

    with sync_playwright() as p:
        args = ["--disable-blink-features=AutomationControlled"]
        if user_data:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=user_data, headless=False, args=args,
                locale="zh-CN", viewport={"width": 1440, "height": 900},
            )
            page = ctx.new_page()
        else:
            browser = p.chromium.launch(headless=False, args=args)
            ctx = browser.new_context(locale="zh-CN", viewport={"width": 1440, "height": 900})
            page = ctx.new_page()

        page.goto(CREATOR_UPLOAD_PAGE, timeout=60000)
        print("\n请在浏览器里扫码登录抖音创作者平台，登录完成后按回车…")
        input()

        if not user_data:
            ctx.storage_state(path=cookie_file)
            print(f"登录态已保存到 {cookie_file}")
        else:
            print(f"登录态已保存在 user_data_dir: {user_data}")
        ctx.close()


if __name__ == "__main__":
    import sys

    if "--login" in sys.argv:
        _login_helper()
    else:
        print("用法：python -m src.publish --login")
