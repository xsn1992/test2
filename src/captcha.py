"""验证码识别：点选字母型验证码（截图 → 视觉模型识别 → 坐标点击 → 校验）。

用于 DeepSeek 网页版登录时偶发的「点击属于此组的两个字母：XYZ」这类人机验证。
识别失败不会把程序卡死：会重试 N 次，仍失败则抛异常，由上层做告警 + API 回退。
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

DETECT_SELECTORS = [
    "text=点击属于此组的两个字母",
    "text=点击属于此组",
    "text=请选择下列",
    "text=请完成安全验证",
    "text=请完成验证",
    "text=人机验证",
    "text=拖动滑块",
    "text=向右滑动",
    "text=Verify you are human",
    "[class*='captcha']:visible",
    "[id*='captcha']:visible",
    "[class*='geetest']:visible",
    "iframe[title*='captcha']",
    "iframe[title*='验证']",
]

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


def is_email_verify_dialog(page) -> bool:
    """检测是否为「验证账号」邮箱验证码弹窗（含 发送验证码 / 验证码 / 验证并登录）。

    这种弹窗不是图形点选验证码，不能交给视觉模型识别坐标，
    应由 deepseek_web 的邮箱验证码流程（读邮箱填码）处理。
    """
    try:
        body = page.locator("body").inner_text(timeout=2500)
    except Exception:  # noqa: BLE001
        return False
    if "发送验证码" in body or "验证并登录" in body:
        return True
    return "验证账号" in body and "验证码" in body


def find_captcha(page):
    """返回可见的图形验证码组件 locator，没有则返回 None。

    注意：邮箱验证码弹窗不是图形验证码，先排除，否则会误判成
    「验证码组件区域过小」并抛错，导致真正的邮箱验证码流程没机会执行。
    """
    if is_email_verify_dialog(page):
        return None
    for k in DETECT_SELECTORS:
        try:
            loc = page.locator(k).first
            if loc.is_visible():
                return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def _extract_group(page) -> str:
    try:
        text = page.locator("body").inner_text(timeout=3000)
    except Exception:  # noqa: BLE001
        text = ""
    m = re.search(r"(?:两个字母|字符)[：:\s]*([A-Za-z]{2,5})", text)
    return (m.group(1).upper() if m else "XYZ")


def _parse_points(content: str) -> list[tuple[float, float]]:
    """从模型输出里抽出 (x,y) 坐标，兼容 {x,y} / {center:[x,y]} / [[x,y]]。"""
    text = re.sub(r"^```(?:json)?\s*", "", content.strip())
    text = re.sub(r"\s*```$", "", text)
    points: list[tuple[float, float]] = []

    start, end = text.find("["), text.rfind("]")
    if 0 <= start < end:
        text = text[start : end + 1]
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        # 退化：正则抓所有数字对
        pairs = re.findall(r"[\[(]\s*(\d+(?:\.\d+)?)\s*[,，]\s*(\d+(?:\.\d+)?)\s*[\])]", text)
        return [(float(a), float(b)) for a, b in pairs[:4]]

    def walk(obj):
        if isinstance(obj, dict):
            if "x" in obj and "y" in obj:
                try:
                    points.append((float(obj["x"]), float(obj["y"])))
                    return
                except (TypeError, ValueError):
                    pass
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            if len(obj) >= 2 and all(isinstance(v, (int, float)) for v in obj[:2]):
                points.append((float(obj[0]), float(obj[1])))
                return
            for v in obj:
                walk(v)

    walk(data)
    return points[:4]


def _ask_vision(
    img_bytes: bytes, group: str, width: int, height: int, cfg: dict
) -> list[tuple[float, float]]:
    api_key = cfg.get("api_key", "")
    base_url = (cfg.get("base_url") or "https://developer.amd.com.cn/radeon/api/v1").rstrip("/")
    model = cfg.get("model") or "Qwen4-35B-A3B"
    if not api_key:
        raise CaptchaError("视觉模型缺少 api_key，无法识别验证码")

    b64 = base64.b64encode(img_bytes).decode()
    prompt = (
        f"这是一张图形验证码，图片尺寸为 {width}x{height} 像素。\n"
        f"提示要求：点击属于此组的字母：{group}\n"
        "请找出图中属于 X、Y、Z 中任意两个的字母，返回它们的中心像素坐标。\n"
        "只返回 JSON 数组，格式如 [{\"x\":123,\"y\":456},{\"x\":234,\"y\":567}]，不要任何解释文字。"
    )
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        ],
        "temperature": 0,
        "max_tokens": 400,
    }
    last_err = ""
    for attempt in range(1, int(cfg.get("retries", 3)) + 1):
        try:
            r = requests.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
                timeout=int(cfg.get("timeout", 90)),
            )
            content = r.json()["choices"][0]["message"]["content"]
            pts = _parse_points(content)
            if len(pts) >= 2:
                log.info("验证码识别成功（第 %d 次）：%s", attempt, pts[:2])
                return pts[:2]
            last_err = f"坐标不足：{content[:150]}"
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
        log.warning("验证码识别失败（%d/%d）：%s", attempt, cfg.get("retries", 3), last_err)
        time.sleep(2)
    raise CaptchaError(f"视觉模型未能识别验证码坐标：{last_err}")


def solve(page, cfg: dict, screenshot_dir: str = "output") -> bool:
    """尝试解决当前页面上的验证码；成功返回 True。"""
    widget = find_captcha(page)
    if widget is None:
        return True  # 没有验证码

    outdir = Path(screenshot_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    group = _extract_group(page)
    max_attempts = int(cfg.get("max_attempts", 5))

    for attempt in range(1, max_attempts + 1):
        try:
            box = widget.bounding_box()
            if not box or box["width"] < 40 or box["height"] < 40:
                # 组件太小可能是文本节点，保存整页截图供诊断
                full = outdir / f"captcha_small_widget_{int(time.time())}.png"
                page.screenshot(path=str(full))
                log.warning("验证码组件区域过小，已保存整页截图：%s，box=%s", full, box)
                raise CaptchaError("验证码组件没有有效区域")
            shot = outdir / f"captcha_{int(time.time())}_{attempt}.png"
            widget.screenshot(path=str(shot))
            img = shot.read_bytes()

            pts = _ask_vision(img, group, int(box["width"]), int(box["height"]), cfg)

            # 模型返回的坐标是相对截图（即组件）的，换算成页面绝对坐标
            for x, y in pts:
                px = box["x"] + x
                py = box["y"] + y
                page.mouse.click(px, py)
                page.wait_for_timeout(350)

            btn = _first(page, CHECK_SELECTORS, timeout=2000)
            if btn is not None:
                btn.click()
            page.wait_for_timeout(2500)

            if find_captcha(page) is None:
                log.info("验证码通过（第 %d 次尝试）", attempt)
                return True

            log.warning("验证码未通过，刷新重试（%d/%d）", attempt, max_attempts)
            refresh = _first(page, REFRESH_SELECTORS, timeout=1500)
            if refresh is not None:
                refresh.click()
                page.wait_for_timeout(1200)
            else:
                page.reload(wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(1500)
            widget = find_captcha(page)
            if widget is None:
                return True
        except Exception as exc:  # noqa: BLE001
            log.warning("验证码处理异常（%d/%d）：%s", attempt, max_attempts, exc)

    raise CaptchaError(f"验证码尝试 {max_attempts} 次仍未通过，截图见 {outdir}")
