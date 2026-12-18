"""极验图形验证码自动识别（DeepSeek 登录风控）。

支持两种题型：
  1. 找不同：提示「点击与所在行其他对象不同的对象」——4×4 网格，每行有一个图案与同行其他不同。
     用视觉模型多次投票，把坐标映射到网格单元中心后点击（这是当前 DeepSeek 实际题型）。
  2. 点选字母：提示「点击属于此组的两个字母：XYZ」——返回两个坐标依次点击。

识别结果用「多次投票取众数」提高稳定性（单次模型对旋转/镜像细节易错）。
任何失败都不阻塞：抛 CaptchaError，由上层告警 + API provider 回退。
"""
from __future__ import annotations

import base64
import concurrent.futures
import json
import logging
import re
import time
from collections import Counter
from pathlib import Path

import requests

log = logging.getLogger(__name__)

# 图形验证码组件（不含「邮箱验证码弹窗」，那个由 deepseek_web 单独处理）
DETECT_SELECTORS = [
    "text=点击与所在行其他对象不同的对象",
    "text=点击与所在行其他对象不同",
    "text=点击属于此组的两个字母",
    "text=点击属于此组",
    "text=请选择下列",
    "text=请完成安全验证",
    "text=人机验证",
    "text=拖动滑块",
    "text=向右滑动",
    "text=Verify you are human",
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
    """「验证账号」邮箱验证码弹窗不是图形验证码，交给 deepseek_web 处理。

    若同时出现极验图形验证码提示，说明当前在过人机验证，不算邮箱弹窗。
    """
    text = _all_text(page)
    # 极验图形验证码优先：出现「找不同 / 点选字母」提示时，当前是图形验证而非邮箱弹窗
    if any(k in text for k in ("与所在行其他对象不同", "点击与所在行", "属于此组的两个字母")):
        return False
    if "发送验证码" in text or "验证并登录" in text:
        return True
    return "验证账号" in text and "验证码" in text


def _all_text(page) -> str:
    """合并主页面 + 所有 iframe 的文本（极验验证码提示词常在 iframe 里）。"""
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
                parts.append(f.locator("body").inner_text(timeout=1200))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(parts)


def captcha_kind(page) -> str:
    """返回 'find_diff'（找不同）/ 'letters'（点选字母）/ ''（无图形验证码）。"""
    if is_email_verify_dialog(page):
        return ""
    body = _all_text(page)
    if any(k in body for k in ("与所在行其他对象不同", "不同的对象", "找出不同", "其他对象不同", "点击与所在行")):
        return "find_diff"
    if any(k in body for k in ("属于此组的两个字母", "两个字母", "点击属于此组")):
        return "letters"
    # 兜底：页面存在明显的极验/验证码 iframe 或 canvas 也算图形验证码
    try:
        if page.locator("iframe[title*='验证'], iframe[src*='captcha'], iframe[src*='geetest']").count() > 0:
            return "find_diff"
        if page.locator("canvas").count() > 0 and "验证" in body:
            return "find_diff"
    except Exception:  # noqa: BLE001
        pass
    return ""


def find_captcha(page):
    """返回可见的图形验证码组件 locator，没有则返回 None。"""
    if not captcha_kind(page):
        # 页面没出现已知提示词，再兜底看选择器（避免漏检）
        pass
    else:
        pass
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


def _parse_point(content: str):
    """从模型输出里解析一个 (x, y) 像素坐标。"""
    text = re.sub(r"^```(?:json)?\s*", "", content.strip())
    text = re.sub(r"\s*```$", "", text)
    # 优先 x/y 键
    m = re.search(r'"?x"?\s*[:：]\s*(\d+(?:\.\d+)?).*?"?y"?\s*[:：]\s*(\d+(?:\.\d+)?)', text, re.S)
    if m:
        return float(m.group(1)), float(m.group(2))
    # 其次 [x, y]
    m = re.search(r"\[\s*(\d+(?:\.\d+)?)\s*[,，]\s*(\d+(?:\.\d+)?)\s*\]", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    # 兜底：任意数字对
    m = re.search(r"(\d+(?:\.\d+)?)\s*[,，]\s*(\d+(?:\.\d+)?)", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


def _parse_points(content: str) -> list[tuple[float, float]]:
    """解析多个坐标（点选字母题用）。"""
    text = re.sub(r"^```(?:json)?\s*", "", content.strip())
    text = re.sub(r"\s*```$", "", text)
    points: list[tuple[float, float]] = []

    start, end = text.find("["), text.rfind("]")
    if 0 <= start < end:
        text = text[start : end + 1]
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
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


def _vision_call(img_bytes: bytes, prompt: str, cfg: dict) -> str:
    """单次视觉模型调用，返回文本响应。"""
    api_key = cfg.get("api_key", "")
    base_url = (cfg.get("base_url") or "https://developer.amd.com.cn/radeon/api/v1").rstrip("/")
    if not api_key:
        raise CaptchaError("视觉模型缺少 api_key")
    b64 = base64.b64encode(img_bytes).decode()
    payload = {
        "model": cfg.get("model") or "DeepSeek-V4.1-Flash",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        ],
        "temperature": 0,  # 必须确定性：实测 0.2/0.3 会让「找不同」坐标在相邻行间漂移
        "max_tokens": 200,
    }
    r = requests.post(
        f"{base_url}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json=payload,
        timeout=int(cfg.get("timeout", 90)),
    )
    return r.json()["choices"][0]["message"]["content"]


def _vote_point(img_bytes: bytes, prompt: str, width: int, height: int, cfg: dict, kind: str):
    """多次调用模型取众数坐标，抗单次误判。

    返回 (绝对像素坐标) 或 (网格 row, col) 的映射由调用方处理。
    """
    votes = int(cfg.get("votes", 5))
    workers = min(votes, 6)
    models = cfg.get("models") or [cfg.get("model") or "DeepSeek-V4.1-Flash"]

    def one(i):
        local_cfg = dict(cfg)
        local_cfg["model"] = models[i % len(models)]
        try:
            content = _vision_call(img_bytes, prompt, local_cfg)
            if kind == "find_diff":
                return _parse_point(content)
            return _parse_points(content)
        except Exception as exc:  # noqa: BLE001
            log.warning("验证码识别调用失败：%s", exc)
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(one, range(votes)))

    valid = [r for r in results if r]
    if not valid:
        raise CaptchaError(f"视觉模型 {votes} 次均未返回有效坐标")

    if kind == "find_diff":
        # 用中位数而非众数：temperature=0 时坐标会落在同一格的不同位置（如 y=440/450），
        # 众数会因 10px 抖动分裂，中位数能稳定落在格子中心。
        xs = sorted(x for x, _ in valid)
        ys = sorted(y for _, y in valid)
        ax = xs[len(xs) // 2]
        ay = ys[len(ys) // 2]
        log.info("找不同验证码投票：%d 次中位数 (%.0f,%.0f) 原始=%s", len(valid), ax, ay, valid)
        return ax, ay

    # letters: 取出现最多的前两个坐标
    flat = [tuple(p) for pts in valid for p in pts]
    if not flat:
        raise CaptchaError("视觉模型未返回点选坐标")
    q = Counter((round(x / 20) * 20, round(y / 20) * 20) for x, y in flat)
    top = [k for k, _ in q.most_common(2)]
    return top


def _grid_center_click(page, box, point, rows: int = 4, cols: int = 4):
    """把模型返回的相对坐标映射到网格单元，点击该单元中心（比直接点坐标更稳）。"""
    x, y = point
    col = max(0, min(cols - 1, int(x / (box["width"] / cols))))
    row = max(0, min(rows - 1, int(y / (box["height"] / rows))))
    cx = box["x"] + (col + 0.5) * box["width"] / cols
    cy = box["y"] + (row + 0.5) * box["height"] / rows
    page.mouse.click(cx, cy)
    return row + 1, col + 1


def solve(page, cfg: dict, screenshot_dir: str = "output") -> bool:
    """尝试解决当前图形验证码；成功返回 True，失败抛 CaptchaError。"""
    kind = captcha_kind(page)
    if not kind:
        return True

    outdir = Path(screenshot_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    max_attempts = int(cfg.get("max_attempts", 5))

    for attempt in range(1, max_attempts + 1):
        try:
            # 重新定位验证码组件（刷新后 locator 可能失效）
            widget = None
            for k in DETECT_SELECTORS:
                try:
                    loc = page.locator(k).first
                    if loc.is_visible():
                        widget = loc
                        break
                except Exception:  # noqa: BLE001
                    continue
            if widget is None:
                log.info("验证码已消失，视为通过")
                return True

            # 找不同题：定位验证码弹窗容器截图（含网格图片），避免整页缩放导致坐标偏差
            if kind == "find_diff":
                # 优先截取包含网格的 img/canvas；找不到就退而截取提示文字所在弹窗
                shot_target = None
                for sel in ("canvas", "img[src*='captcha']", "img[src*='verify']", "div[class*='captcha'] img"):
                    try:
                        el = page.locator(sel).last
                        if el.is_visible():
                            b = el.bounding_box()
                            if b and b["width"] >= 200 and b["height"] >= 150:
                                shot_target = el
                                break
                    except Exception:  # noqa: BLE001
                        continue
                if shot_target is not None:
                    img_path = outdir / f"captcha_finddiff_{int(time.time())}_{attempt}.png"
                    shot_target.screenshot(path=str(img_path))
                    offset_x = offset_y = 0.0
                    box = shot_target.bounding_box()
                    if box:
                        offset_x, offset_y = box["x"], box["y"]
                else:
                    # 兜底：截取整个视口
                    img_path = outdir / f"captcha_finddiff_{int(time.time())}_{attempt}.png"
                    page.screenshot(path=str(img_path))
                    offset_x = offset_y = 0.0

                from PIL import Image

                img = img_path.read_bytes()
                iw, ih = Image.open(img_path).size
                prompt = (
                    "这是极验图形验证码，提示「点击与所在行其他对象不同的对象」。"
                    "图是 4行×4列 网格，每格一个彩色俄罗斯方块图案，其中只有一个格子里的图案"
                    "与同行其他3个明显不同（形状或朝向不同）。请找出这一个不同的格子，"
                    f"返回该图案中心点在这张截图里的像素坐标。截图尺寸 {iw}x{ih}。"
                    "只返回严格 JSON：{\"x\":数字,\"y\":数字}，不要任何解释。"
                )
                pt = _vote_point(img, prompt, iw, ih, cfg, "find_diff")
                if not pt:
                    raise CaptchaError("未解析到找不同坐标")
                # 坐标是相对截图的，加上截图在页面里的偏移
                page.mouse.click(pt[0] + offset_x, pt[1] + offset_y)
                log.info("找不同验证码点击 (%.0f,%.0f) [截图偏移 %.0f,%.0f]",
                         pt[0] + offset_x, pt[1] + offset_y, offset_x, offset_y)

            else:  # letters 点选字母
                box = widget.bounding_box()
                if not box or box["width"] < 40 or box["height"] < 40:
                    full = outdir / f"captcha_small_widget_{int(time.time())}.png"
                    page.screenshot(path=str(full))
                    raise CaptchaError(f"验证码组件区域过小，box={box}")
                img_path = outdir / f"captcha_letters_{int(time.time())}_{attempt}.png"
                widget.screenshot(path=str(img_path))
                img = img_path.read_bytes()
                group = _extract_group(page)
                prompt = (
                    f"这是图形验证码截图，尺寸 {int(box['width'])}x{int(box['height'])}。"
                    f"提示：点击属于此组的字母：{group}。"
                    f"请找出图中属于这些字母的两个，返回它们相对本截图的中心像素坐标。"
                    '只返回 JSON 数组 [{"x":123,"y":456},{"x":234,"y":567}]，不要解释。'
                )
                pts = _vote_point(img, prompt, int(box["width"]), int(box["height"]), cfg, "letters")
                if not pts or len(pts) < 2:
                    raise CaptchaError("未解析到两个点选坐标")
                for x, y in pts[:2]:
                    page.mouse.click(box["x"] + x, box["y"] + y)
                    page.wait_for_timeout(350)

            page.wait_for_timeout(1200)

            # 提交校验按钮（点选验证码通常点完自动过；有「检查」按钮就点）
            btn = _first(page, CHECK_SELECTORS, timeout=1500)
            if btn is not None:
                btn.click()
            page.wait_for_timeout(2500)

            if not captcha_kind(page):
                log.info("图形验证码通过（第 %d 次尝试）", attempt)
                return True

            log.warning("验证码未通过，刷新重试（%d/%d）", attempt, max_attempts)
            refresh = _first(page, REFRESH_SELECTORS, timeout=1500)
            if refresh is not None:
                refresh.click()
                page.wait_for_timeout(1200)
            else:
                page.reload(wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(1500)
        except Exception as exc:  # noqa: BLE001
            log.warning("验证码处理异常（%d/%d）：%s", attempt, max_attempts, exc)
            time.sleep(1)

    raise CaptchaError(f"验证码尝试 {max_attempts} 次仍未通过，截图见 {outdir}")
