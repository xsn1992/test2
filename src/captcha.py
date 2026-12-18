"""hCaptcha 图形验证码自动识别（DeepSeek 登录风控）。

DeepSeek 在机房 IP 下点「发送验证码」会弹出 hCaptcha（不是极验）：
  - iframe URL 含 newassets.hcaptcha.com ... #frame=challenge
  - 题型如「点击与所在行其他对象不同的对象」——4×4 彩色方块网格，每行一个不同项
必须先过 hCaptcha，DeepSeek 才会真正发邮件；邮件不到是因为验证码没过。

方案（不依赖 hCaptcha 内部 DOM，最稳）：
  1. 遍历 page.frames 找到 hCaptcha 的 challenge frame 及对应 iframe 元素
  2. 截取该 iframe 的可见区域（含题目+网格）
  3. 视觉模型读题并返回「要点击的图案中心」相对坐标（多次投票取中位数）
  4. 换算成页面绝对坐标点击；hCaptcha 通过后 frame 会消失
  5. 点错会换题，循环重试

temperature 必须=0：实测带温度会让坐标在相邻行漂移。
任何失败抛 CaptchaError，由上层告警 + API provider 回退，不阻塞主流程。
"""
from __future__ import annotations

import base64
import concurrent.futures
import json
import logging
import re
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

HCAPTCHA_HOST = "hcaptcha.com"

CHECK_SELECTORS = ["text=检查", "text=验证", "text=确认", "button:has-text('检查')"]
REFRESH_SELECTORS = ["text=换一张", "text=刷新", "[class*='refresh']", "button[aria-label*='刷新']"]


class CaptchaError(RuntimeError):
    pass


def _first(page, keys: list[str], timeout: int = 1500):
    for k in keys:
        try:
            loc = page.locator(k).first
            loc.wait_for(state="visible", timeout=timeout)
            return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def _all_text(page) -> str:
    """合并主页面 + 所有 iframe 的文本。"""
    parts = []
    try:
        parts.append(page.locator("body").inner_text(timeout=2000))
    except Exception:  # noqa: BLE001
        pass
    try:
        for f in page.frames:
            if f == page.main_frame:
                continue
            try:
                parts.append(f.locator("body").inner_text(timeout=1000))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(parts)


def is_email_verify_dialog(page) -> bool:
    """「验证账号」邮箱验证码弹窗（非 hCaptcha），交给 deepseek_web 处理。"""
    text = _all_text(page)
    if has_hcaptcha(page):
        return False  # 当前在过 hCaptcha，不是纯邮箱弹窗
    if "发送验证码" in text or "验证并登录" in text:
        return True
    return "验证账号" in text and "验证码" in text


def has_hcaptcha(page) -> bool:
    """页面是否存在可见的 hCaptcha challenge frame。"""
    return find_hcaptcha_frame(page) is not None


def find_hcaptcha_frame(page):
    """返回 (frame, iframe_element, bounding_box) 或 None。

    hCaptcha 弹出 challenge 时会有：
      iframe src 含 #frame=challenge 且 host 为 hcaptcha.com
    """
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        return None
    challenge_frame = None
    for f in frames:
        u = (f.url or "")
        if HCAPTCHA_HOST in u and "frame=challenge" in u:
            challenge_frame = f
            break
    if challenge_frame is None:
        return None

    # 找到承载它的 iframe 元素（用于截图 + 取偏移）
    try:
        n = page.locator("iframe").count()
    except Exception:  # noqa: BLE001
        n = 0
    for i in range(n):
        try:
            el = page.locator("iframe").nth(i)
            src = el.get_attribute("src") or ""
            if HCAPTCHA_HOST in src and "frame=challenge" in src:
                box = el.bounding_box()
                if box and box["width"] >= 150 and box["height"] >= 120:
                    return challenge_frame, el, box
        except Exception:  # noqa: BLE001
            continue
    # iframe 元素没找到/不可见：仍返回 frame，调用方用 frame body 截图 + 整页点击兜底
    return challenge_frame, None, None


def _parse_point(content: str):
    text = re.sub(r"^```(?:json)?\s*", "", (content or "").strip())
    text = re.sub(r"\s*```$", "", text)
    m = re.search(r'"?x"?\s*[:：]\s*(\d+(?:\.\d+)?).*?"?y"?\s*[:：]\s*(\d+(?:\.\d+)?)', text, re.S)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.search(r"\[\s*(\d+(?:\.\d+)?)\s*[,，]\s*(\d+(?:\.\d+)?)\s*\]", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*[,，]\s*(\d+(?:\.\d+)?)", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


def _vision_click_points(img_bytes: bytes, prompt: str, cfg: dict) -> tuple[float, float] | None:
    """多次视觉识别取坐标中位数（确定性 temperature=0，抗相邻格漂移）。"""
    api_key = cfg.get("api_key", "")
    base_url = (cfg.get("base_url") or "https://developer.amd.com.cn/radeon/api/v1").rstrip("/")
    if not api_key:
        raise CaptchaError("视觉模型缺少 api_key")
    model = cfg.get("model") or "DeepSeek-V4.1-Flash"
    votes = int(cfg.get("votes", 5))
    b64 = base64.b64encode(img_bytes).decode()

    def one(_):
        try:
            r = requests.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ]}],
                    "temperature": 0,
                    "max_tokens": 200,
                },
                timeout=int(cfg.get("timeout", 90)),
            )
            content = r.json()["choices"][0]["message"]["content"]
            return _parse_point(content)
        except Exception as exc:  # noqa: BLE001
            log.warning("视觉识别调用失败：%s", exc)
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(votes, 6)) as ex:
        results = [p for p in ex.map(one, range(votes)) if p]
    if not results:
        return None
    xs = sorted(x for x, _ in results)
    ys = sorted(y for _, y in results)
    pt = (xs[len(xs) // 2], ys[len(ys) // 2])
    log.info("hCaptcha 视觉投票：%d 次，中位数 (%.0f,%.0f)，原始=%s", len(results), pt[0], pt[1], results)
    return pt


def solve_hcaptcha(page, cfg: dict, screenshot_dir: str = "output") -> bool:
    """解决 hCaptcha：截图 iframe → 视觉定位 → 点击 → 直到通过。

    返回 True 表示 hCaptcha 已通过（frame 消失）；失败抛 CaptchaError。
    """
    outdir = Path(screenshot_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    max_attempts = int(cfg.get("max_attempts", 5))

    for attempt in range(1, max_attempts + 1):
        found = find_hcaptcha_frame(page)
        if found is None:
            log.info("hCaptcha 已消失，视为通过")
            return True
        frame, el, box = found

        from PIL import Image

        shot = outdir / f"hcaptcha_{int(time.time())}_{attempt}.png"
        if el is not None:
            # 有可见 iframe 元素：截它，坐标加元素偏移
            try:
                el.screenshot(path=str(shot))
                offset_x, offset_y = box["x"], box["y"]
            except Exception as exc:  # noqa: BLE001
                log.warning("截取 hCaptcha iframe 元素失败：%s", exc)
                el = None
        if el is None:
            # 无可见 iframe：截 frame body；坐标需加 frame 在页面中的偏移
            try:
                frame.locator("body").screenshot(path=str(shot))
                # 找任意 hcaptcha iframe 的 box 作近似偏移
                offset_x = offset_y = 0.0
                for i in range(page.locator("iframe").count()):
                    s = page.locator("iframe").nth(i).get_attribute("src") or ""
                    if HCAPTCHA_HOST in s and "frame=challenge" in s:
                        b = page.locator("iframe").nth(i).bounding_box()
                        if b:
                            offset_x, offset_y = b["x"], b["y"]
                        break
            except Exception as exc:  # noqa: BLE001
                log.warning("截取 hCaptcha frame body 失败（改截整页）：%s", exc)
                page.screenshot(path=str(shot))
                offset_x = offset_y = 0.0
        img = shot.read_bytes()
        iw, ih = Image.open(shot).size

        prompt = (
            "这是 hCaptcha 图片验证码，截图尺寸 %dx%d。请严格按以下步骤做：\n"
            "第一步：逐字读出顶部横幅里的中文题目原文。\n"
            "第二步：严格按题意操作——如果是「点击与所在行其他对象不同的对象」这类题：\n"
            "  图中是 4行4列 彩色方块网格，全场只有一个格子里的图案与它所在行的其他3个"
            "  在形状或朝向上明显不同（其他行可能都相同）。逐行对比，找出这唯一一个不同项。\n"
            "  只需点击这 1 个格子，不是每行都点。\n"
            "第三步：返回这个唯一不同图案的中心像素坐标（相对本截图）。\n"
            "只返回严格 JSON：{\"x\":数字,\"y\":数字}，不要任何解释文字。"
            % (iw, ih)
        )
        pt = _vision_click_points(img, prompt, cfg)
        if pt is None:
            log.warning("hCaptcha 未识别到坐标（%d/%d），刷新重试", attempt, max_attempts)
        else:
            # 坐标相对截图，加截图在页面中的偏移
            ax = offset_x + pt[0]
            ay = offset_y + pt[1]
            log.info("hCaptcha 点击页面绝对坐标 (%.0f,%.0f) [偏移 %.0f,%.0f]", ax, ay, offset_x, offset_y)
            page.mouse.click(ax, ay)
            page.wait_for_timeout(random_sleep_ms())

        # 点完看 frame 是否消失（通过）；hCaptcha 通过后会移除 challenge
        page.wait_for_timeout(1500)
        if find_hcaptcha_frame(page) is None:
            log.info("hCaptcha 通过（第 %d 次尝试）", attempt)
            return True

        # 未过：可能换了新题，点刷新按钮（若有）否则等它自动刷新
        log.warning("hCaptcha 未通过（%d/%d），换新题重试", attempt, max_attempts)
        refresh = _first(page, REFRESH_SELECTORS, timeout=1000)
        if refresh is not None:
            try:
                refresh.click()
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(1200)

    raise CaptchaError(f"hCaptcha 尝试 {max_attempts} 次仍未通过，截图见 {outdir}")


def random_sleep_ms() -> int:
    import random

    return random.randint(400, 900)


def solve(page, cfg: dict, screenshot_dir: str = "output") -> bool:
    """兼容旧入口：当前 DeepSeek 实际是 hCaptcha，统一走 solve_hcaptcha。"""
    if has_hcaptcha(page):
        return solve_hcaptcha(page, cfg, screenshot_dir)
    return True  # 没有 hCaptcha（邮箱验证弹窗由 deepseek_web 单独处理）
