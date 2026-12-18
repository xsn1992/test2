"""hCaptcha 图形验证码自动破解（DeepSeek 登录风控）。

DeepSeek 在机房 IP 下点「发送验证码」会弹出 hCaptcha（不是极验），必须先过它，
DeepSeek 才会真正发邮件，然后才能读邮箱验证码。

hCaptcha 常见两种题型（会随机出）：
  1. 拖拽匹配「将图形拖动到与其匹配的轮廓处」：左侧绿色拼块拖到右侧形状一致的白色轮廓
  2. 点击找不同「点击与所在行其他对象不同的对象」：4×4 网格里点唯一不同项

破解方式：整页截图（坐标=页面绝对坐标，彻底避开 iframe 偏移问题）→ 视觉模型严格读题
判断题型并返回操作坐标 → 多次投票取中位数 → 真人式点击/拖拽 → 直到 challenge frame 消失。

temperature 必须=0。任何失败抛 CaptchaError，由上层告警 + API provider 回退。
"""
from __future__ import annotations

import base64
import concurrent.futures
import json
import logging
import random
import re
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

HCAPTCHA_HOST = "hcaptcha.com"
REFRESH_SELECTORS = ["text=换一张", "text=刷新", "[class*='refresh']", "button[aria-label*='刷新']"]


class CaptchaError(RuntimeError):
    pass


def _first(page, keys: list[str], timeout: int = 1000):
    for k in keys:
        try:
            loc = page.locator(k).first
            loc.wait_for(state="visible", timeout=timeout)
            return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def _all_text(page) -> str:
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


def find_hcaptcha_frame(page):
    """返回 hCaptcha 的 challenge frame 或 None。"""
    try:
        for f in page.frames:
            if f == page.main_frame:
                continue
            u = f.url or ""
            if HCAPTCHA_HOST in u and "frame=challenge" in u:
                return f
    except Exception:  # noqa: BLE001
        pass
    return None


def has_hcaptcha(page) -> bool:
    return find_hcaptcha_frame(page) is not None


def is_email_verify_dialog(page) -> bool:
    text = _all_text(page)
    if has_hcaptcha(page):
        return False
    if "发送验证码" in text or "验证并登录" in text:
        return True
    return "验证账号" in text and "验证码" in text


def _parse_action(content: str) -> dict | None:
    """解析模型输出的统一格式 {"type": ...}。

    type:
      drag   —— {x1,y1,x2,y2} 拖拽（图形匹配轮廓 / 滑块）
      click  —— {x,y} 单击（找不同 / 区域点选）
      clicks —— {points:[[x,y],...]} 多点（点击所有符合的图片）
    """
    text = re.sub(r"^```(?:json)?\s*", "", (content or "").strip())
    text = re.sub(r"\s*```$", "", text)
    # 尝试 JSON 解析
    obj = None
    try:
        obj = json.loads(text)
    except Exception:  # noqa: BLE001
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
            except Exception:  # noqa: BLE001
                obj = None

    def num(d, key):
        v = d.get(key) if isinstance(d, dict) else None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    if isinstance(obj, dict):
        typ = str(obj.get("type", "")).lower()
        # 拖拽
        x1, y1, x2, y2 = num(obj, "x1"), num(obj, "y1"), num(obj, "x2"), num(obj, "y2")
        if typ == "drag" or None not in (x1, y1, x2, y2):
            if None not in (x1, y1, x2, y2):
                return {"type": "drag", "x1": x1, "y1": y1, "x2": x2, "y2": y2}
        # 多点
        pts = obj.get("points") or obj.get("clicks")
        if isinstance(pts, list) and pts:
            parsed = []
            for p in pts:
                if isinstance(p, dict):
                    px, py = num(p, "x"), num(p, "y")
                elif isinstance(p, (list, tuple)) and len(p) >= 2:
                    try:
                        px, py = float(p[0]), float(p[1])
                    except (TypeError, ValueError):
                        continue
                else:
                    continue
                if None not in (px, py):
                    parsed.append((px, py))
            if parsed:
                return {"type": "clicks", "points": parsed}
        # 单击
        x, y = num(obj, "x"), num(obj, "y")
        if None not in (x, y):
            return {"type": "click", "x": x, "y": y}
    # 兜底正则
    def reg(key):
        m = re.search(r'"?' + key + r'"?\s*[:：]\s*(\d+(?:\.\d+)?)', text)
        return float(m.group(1)) if m else None

    x1, y1, x2, y2 = reg("x1"), reg("y1"), reg("x2"), reg("y2")
    if None not in (x1, y1, x2, y2):
        return {"type": "drag", "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    x, y = reg("x"), reg("y")
    if None not in (x, y):
        return {"type": "click", "x": x, "y": y}
    return None


def _vision_action(img_bytes: bytes, prompt: str, cfg: dict) -> dict | None:
    """多次视觉识别，按类型分别取坐标中位数。"""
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
                    "max_tokens": 250,
                },
                timeout=int(cfg.get("timeout", 90)),
            )
            return _parse_action(r.json()["choices"][0]["message"]["content"])
        except Exception as exc:  # noqa: BLE001
            log.warning("视觉识别调用失败：%s", exc)
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(votes, 6)) as ex:
        results = [a for a in ex.map(one, range(votes)) if a]
    if not results:
        return None
    # 按操作类型分组，取多数派
    from collections import Counter

    counts = Counter(a["type"] for a in results)
    typ = counts.most_common(1)[0][0]
    group = [a for a in results if a["type"] == typ]

    if typ == "clicks":
        # 多点：把每次投票的点合并，按邻近聚类后取簇中心（抗单次漏点/漂移）
        all_pts = [p for a in group for p in a["points"]]
        clusters: list[list[tuple[float, float]]] = []
        for x, y in all_pts:
            placed = False
            for cl in clusters:
                cx = sum(px for px, _ in cl) / len(cl)
                cy = sum(py for _, py in cl) / len(cl)
                if abs(x - cx) < 45 and abs(y - cy) < 45:
                    cl.append((x, y))
                    placed = True
                    break
            if not placed:
                clusters.append([(x, y)])
        # 保留票数足够的簇（至少 2 票），按 y 排序
        pts = [
            (sum(px for px, _ in cl) / len(cl), sum(py for _, py in cl) / len(cl))
            for cl in clusters
            if len(cl) >= 2
        ]
        pts.sort(key=lambda p: (p[1] // 40, p[0]))
        out = {"type": "clicks", "points": pts}
    else:
        out = {"type": typ}
        for k in group[0]:
            if k == "type":
                continue
            vals = sorted(a[k] for a in group)
            out[k] = vals[len(vals) // 2]
    log.info("hCaptcha 视觉投票：%d 个有效，类型分布=%s，结果=%s",
             len(results), dict(counts), out)
    return out


def _human_drag(page, x1, y1, x2, y2):
    """真人式拖拽：分段移动 + 随机停顿，模仿人手轨迹。"""
    page.mouse.move(x1, y1)
    page.wait_for_timeout(random.randint(150, 350))
    page.mouse.down()
    page.wait_for_timeout(random.randint(100, 250))
    steps = random.randint(18, 30)
    for i in range(1, steps + 1):
        t = i / steps
        # 轻微贝塞尔扰动，轨迹更自然
        jitter_x = random.uniform(-3, 3) * (1 - abs(2 * t - 1))
        jitter_y = random.uniform(-3, 3) * (1 - abs(2 * t - 1))
        page.mouse.move(x1 + (x2 - x1) * t + jitter_x, y1 + (y2 - y1) * t + jitter_y)
        page.wait_for_timeout(random.randint(20, 50))
    page.wait_for_timeout(random.randint(200, 400))
    page.mouse.up()


def solve_hcaptcha(page, cfg: dict, screenshot_dir: str = "output") -> bool:
    """解决 hCaptcha：整页截图 → 视觉读题+定位 → 真人点击/拖拽 → 直到通过。"""
    outdir = Path(screenshot_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    max_attempts = int(cfg.get("max_attempts", 5))

    for attempt in range(1, max_attempts + 1):
        if find_hcaptcha_frame(page) is None:
            log.info("hCaptcha 已消失，视为通过")
            return True

        W = page.viewport_size["width"] if page.viewport_size else 1440
        H = page.viewport_size["height"] if page.viewport_size else 900
        shot = outdir / f"hcaptcha_{int(time.time())}_{attempt}.png"
        try:
            page.screenshot(path=str(shot))
        except Exception as exc:  # noqa: BLE001
            raise CaptchaError(f"截图失败：{exc}")
        img = shot.read_bytes()

        prompt = (
            f"这是浏览器整页截图，尺寸 {W}x{H}，画面中间有 hCaptcha 验证码窗口。"
            "请严格读出验证码顶部横幅的中文题目，判断是下面哪种题型，并返回对应格式：\n"
            "A 拖拽匹配——题目含「拖动」「匹配轮廓」：左侧有绿色实心拼块，右侧多个白色轮廓，"
            "把拼块拖到形状完全一致的轮廓。返回 {\"type\":\"drag\",\"x1\":起点x,\"y1\":起点y,\"x2\":终点x,\"y2\":终点y}\n"
            "B 找不同——题目含「与所在行其他对象不同」：4×4网格里只有一个与同行其他3个不同。"
            "返回 {\"type\":\"click\",\"x\":该格中心x,\"y\":该格中心y}\n"
            "C 多选图片——题目含「点击所有」「请选择包含X的」：网格里所有符合描述的图片都点。"
            "返回 {\"type\":\"clicks\",\"points\":[[x,y],[x,y],...]}\n"
            "D 单点目标——题目含「点击」「位置」且只找一个物体：返回 {\"type\":\"click\",\"x\":x,\"y\":y}\n"
            f"所有坐标是相对整张 {W}x{H} 截图的像素值。只返回对应格式的 JSON，不要任何解释文字。"
        )
        action = _vision_action(img, prompt, cfg)
        if action is None:
            log.warning("hCaptcha 未识别到操作（%d/%d），换题重试", attempt, max_attempts)
        elif action["type"] == "drag":
            log.info("hCaptcha 拖拽 (%.0f,%.0f)->(%.0f,%.0f)",
                     action["x1"], action["y1"], action["x2"], action["y2"])
            _human_drag(page, action["x1"], action["y1"], action["x2"], action["y2"])
        elif action["type"] == "clicks":
            log.info("hCaptcha 多点 %s", action["points"])
            for px, py in action["points"]:
                page.mouse.click(px, py)
                page.wait_for_timeout(random.randint(150, 350))
            # 多选类通常有「验证/检查/提交」按钮
            submit = _first(page, ["text=验证", "text=检查", "text=确认", "text=提交"], timeout=1500)
            if submit is not None:
                try:
                    submit.click()
                except Exception:  # noqa: BLE001
                    pass
        else:  # click
            log.info("hCaptcha 点击 (%.0f,%.0f)", action["x"], action["y"])
            page.mouse.click(action["x"], action["y"])

        page.wait_for_timeout(2000)
        if find_hcaptcha_frame(page) is None:
            log.info("hCaptcha 通过（第 %d 次尝试，%s）", attempt, action["type"] if action else "无操作")
            return True

        log.warning("hCaptcha 未通过（%d/%d），换新题重试", attempt, max_attempts)
        refresh = _first(page, REFRESH_SELECTORS, timeout=1000)
        if refresh is not None:
            try:
                refresh.click()
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(1200)

    raise CaptchaError(f"hCaptcha 尝试 {max_attempts} 次仍未通过，截图见 {outdir}")


def solve(page, cfg: dict, screenshot_dir: str = "output") -> bool:
    if has_hcaptcha(page):
        return solve_hcaptcha(page, cfg, screenshot_dir)
    return True
