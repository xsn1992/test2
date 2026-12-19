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


def _hcaptcha_visible_box(page):
    """找 hCaptcha challenge 对应的、位于视口内的可见 iframe box。

    hCaptcha 有多个 iframe（checkbox-invisible / challenge），有的 box 是 -9999（隐藏）。
    这里只接受在视口内、尺寸合理的 challenge iframe。
    """
    vp = page.viewport_size or {"width": 1440, "height": 900}
    best = None
    try:
        n = page.locator("iframe").count()
    except Exception:  # noqa: BLE001
        n = 0
    for i in range(n):
        try:
            el = page.locator("iframe").nth(i)
            src = el.get_attribute("src") or ""
            if HCAPTCHA_HOST not in src or "frame=challenge" not in src:
                continue
            b = el.bounding_box()
            if not b:
                continue
            # 必须在视口内且够大
            if b["x"] < 0 or b["y"] < 0 or b["x"] > vp["width"] or b["y"] > vp["height"]:
                continue
            if b["width"] < 200 or b["height"] < 200:
                continue
            best = b
        except Exception:  # noqa: BLE001
            continue
    return best


def _solve_drag_shape(pil_img, cfg: dict, off_x: int, off_y: int, outdir: Path, attempt: int):
    """拖拽匹配题专用：图像处理提取拼块+轮廓 → 做对比图 → 视觉模型选编号 → 返回起止绝对坐标。

    比让模型在整图里数六边形可靠得多（实测对比图投票 8/8 一致）。
    返回 (x1,y1,x2,y2) 绝对坐标，失败返回 None。
    """
    import numpy as np
    from PIL import Image, ImageDraw

    arr = np.array(pil_img.convert("RGB")).astype(int)
    R, G, B = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    H, W = arr.shape[:2]

    # 1) 提取左侧实心拼块：青/绿实心块，限定左半区 + 排除顶部标题横幅(y<28%)和底部UI(y>75%)
    piece_mask = (G > R + 12) & (B > R + 8) & (G > 100) & (B > 100)
    # 拼块在左侧灰色区（约 x:12%~30%），右侧彩色背景也有青色，必须严格排除
    piece_mask[:, int(W * 0.32):] = False
    piece_mask[:int(H * 0.22), :] = False
    piece_mask[int(H * 0.60):, :] = False
    ys, xs = np.where(piece_mask)
    if len(xs) < 30:
        return None
    # 用 5~95 百分位剔除离群干扰像素（否则 bbox 被少量杂点撑大，中心偏移）
    xs = xs[(xs >= np.percentile(xs, 3)) & (xs <= np.percentile(xs, 97))]
    ys = ys[(ys >= np.percentile(ys, 3)) & (ys <= np.percentile(ys, 97))]
    px0, px1 = max(0, int(xs.min()) - 4), min(W, int(xs.max()) + 5)
    py0, py1 = max(0, int(ys.min()) - 4), min(H, int(ys.max()) + 5)
    piece_center = (int((px0 + px1) / 2), int((py0 + py1) / 2))
    piece = arr[py0:py1, px0:px1]

    # 2) 提取右侧白色轮廓：高亮且三通道接近，排除顶部横幅/底部UI，限定右半区
    bright = (R > 140) & (G > 140) & (B > 140) & (abs(R - G) < 45) & (abs(G - B) < 50)
    bright[:, :int(W * 0.42)] = False
    bright[:int(H * 0.22), :] = False
    bright[int(H * 0.75):, :] = False
    visited = np.zeros_like(bright)
    comps = []
    step = 2
    for y in range(0, H, step):
        for x in range(int(W * 0.42), W, step):
            if not bright[y, x] or visited[y, x]:
                continue
            from collections import deque

            q = deque([(y, x)])
            visited[y, x] = True
            pts = []
            while q:
                cy, cx = q.popleft()
                pts.append((cy, cx))
                for dy in (-2, 0, 2):
                    for dx in (-2, 0, 2):
                        ny, nx = cy + dy, cx + dx
                        if 0 <= ny < H and 0 <= nx < W and bright[ny, nx] and not visited[ny, nx]:
                            visited[ny, nx] = True
                            q.append((ny, nx))
            if len(pts) < 80:
                continue
            cys = [p[0] for p in pts]
            cxs = [p[1] for p in pts]
            bw, bh = max(cxs) - min(cxs), max(cys) - min(cys)
            comps.append({
                "cx": int(np.mean(cxs)), "cy": int(np.mean(cys)),
                "x0": min(cxs), "x1": max(cxs), "y0": min(cys), "y1": max(cys), "n": len(pts),
                "bw": bw, "bh": bh,
            })
    # 过滤背景大块（轮廓约几十~百像素宽，背景连通域会大到几百上千）和细碎噪点
    comps = [c for c in comps if 15 <= c["bw"] <= 180 and 15 <= c["bh"] <= 180]
    comps.sort(key=lambda c: c["n"], reverse=True)
    comps = comps[:5]
    if len(comps) < 2:
        return None

    # 3) 做对比图：拼块放大 + 编号轮廓放大
    cell = 100
    canvas = Image.new("RGB", (200 + len(comps) * cell, 210), "white")
    d = ImageDraw.Draw(canvas)
    pimg = Image.fromarray(piece.astype("uint8")).resize((180, 180), Image.LANCZOS)
    canvas.paste(pimg, (5, 25))
    d.text((70, 5), "PIECE", fill="black")
    for i, c in enumerate(comps):
        pad = 8
        sub = arr[max(0, c["y0"] - pad):c["y1"] + pad + 1, max(0, c["x0"] - pad):c["x1"] + pad + 1]
        subimg = Image.fromarray(sub.astype("uint8")).resize((90, 90), Image.LANCZOS)
        x = 200 + i * cell
        canvas.paste(subimg, (x, 25))
        d.text((x + 40, 5), str(i + 1), fill="red")
    cmp_path = outdir / f"shape_match_{int(time.time())}_{attempt}.png"
    canvas.save(str(cmp_path))

    # 4) 视觉模型多选编号（8 次投票取众数）
    b64 = base64.b64encode(cmp_path.read_bytes()).decode()
    api_key = cfg.get("api_key", "")
    base_url = (cfg.get("base_url") or "https://developer.amd.com.cn/radeon/api/v1").rstrip("/")
    model = cfg.get("model") or "DeepSeek-V4.1-Flash"
    prompt = (
        "图中左边 PIECE 是一个由多个六边形拼成的实心图案，右边编号 1..%d 是若干六边形轮廓。"
        "请严格对比六边形的排列形状（哪些六边形相邻、整体轮廓走向），"
        "找出哪个编号的轮廓与 PIECE 形状完全一致（忽略颜色和旋转）。"
        "只回答一个数字，不要解释。" % len(comps)
    )

    def vote(_):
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
                    "temperature": 0, "max_tokens": 20,
                },
                timeout=int(cfg.get("timeout", 90)),
            )
            m = re.search(r"[1-9]", r.json()["choices"][0]["message"]["content"])
            return int(m.group(0)) if m else None
        except Exception as exc:  # noqa: BLE001
            log.warning("形状匹配投票失败：%s", exc)
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        votes = [v for v in ex.map(vote, range(8)) if v]
    if not votes:
        return None
    from collections import Counter

    pick = Counter(votes).most_common(1)[0][0]
    if pick > len(comps):
        return None
    target = comps[pick - 1]
    log.info("拖拽形状匹配：投票=%s 选中编号%d 轮廓中心(裁图)=%d,%d",
             votes, pick, target["cx"], target["cy"])
    # 拼块中心、目标轮廓中心 → 加裁剪偏移 → 页面绝对坐标
    x1, y1 = piece_center[0] + off_x, piece_center[1] + off_y
    x2, y2 = target["cx"] + off_x, target["cy"] + off_y
    return x1, y1, x2, y2


def solve_hcaptcha(page, cfg: dict, screenshot_dir: str = "output") -> bool:
    """解决 hCaptcha：整页截图→裁剪题目窗口→视觉读题定位→真人点击/拖拽→直到通过。"""
    outdir = Path(screenshot_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    max_attempts = int(cfg.get("max_attempts", 5))

    for attempt in range(1, max_attempts + 1):
        if find_hcaptcha_frame(page) is None:
            log.info("hCaptcha 已消失，视为通过")
            return True

        # 等题目 iframe 真正渲染出来（有时 frame 存在但画面还没出现）
        hbox = None
        for _ in range(10):
            hbox = _hcaptcha_visible_box(page)
            if hbox:
                break
            page.wait_for_timeout(800)
        if not hbox:
            log.warning("未找到可见的 hCaptcha 题目窗口（%d/%d），等待后重试", attempt, max_attempts)
            page.wait_for_timeout(1500)
            continue

        W = page.viewport_size["width"] if page.viewport_size else 1440
        H = page.viewport_size["height"] if page.viewport_size else 900
        full_shot = outdir / f"hcaptcha_full_{int(time.time())}_{attempt}.png"
        try:
            page.screenshot(path=str(full_shot))
        except Exception as exc:  # noqa: BLE001
            raise CaptchaError(f"截图失败：{exc}")

        # 从整页截图裁剪出题目窗口（比整页小图定位更准），四周留一点余量
        from PIL import Image

        pad = 10
        cx0 = max(0, int(hbox["x"]) - pad)
        cy0 = max(0, int(hbox["y"]) - pad)
        cx1 = min(W, int(hbox["x"] + hbox["width"]) + pad)
        cy1 = min(H, int(hbox["y"] + hbox["height"]) + pad)
        crop = Image.open(full_shot).crop((cx0, cy0, cx1, cy1))
        shot = outdir / f"hcaptcha_{int(time.time())}_{attempt}.png"
        crop.save(str(shot))
        img = shot.read_bytes()
        iw, ih = crop.size
        off_x, off_y = cx0, cy0
        log.info("hCaptcha 题目窗口 box=%s，裁剪=%dx%d 偏移=(%d,%d)", hbox, iw, ih, off_x, off_y)

        prompt = (
            f"这是 hCaptcha 验证码窗口的截图，尺寸 {iw}x{ih}。"
            "请严格读出顶部横幅的中文题目，判断题型返回对应格式：\n"
            "A 拖拽匹配「拖动」「匹配轮廓」：左侧有浅色实心拼块，右侧多个轮廓，"
            "把拼块拖到形状完全一致的那个轮廓。"
            "返回 {\"type\":\"drag\",\"x1\":起点x,\"y1\":起点y,\"x2\":终点x,\"y2\":终点y}\n"
            "B 找不同「与所在行其他对象不同」：4×4网格里唯一不同项，"
            "返回 {\"type\":\"click\",\"x\":x,\"y\":y}\n"
            "C 多选图片「点击所有」「包含X」：返回 {\"type\":\"clicks\",\"points\":[[x,y],...]}\n"
            "D 极值单选「最小的」「最大的」「找出最小/最大的X」「颜色最深/最浅」："
            "网格里有多个同类物体，只有一个满足极值（如最小的红色物品），"
            "严格按题目限定的颜色和大小比较，返回唯一那个的中心 "
            "{\"type\":\"click\",\"x\":x,\"y\":y}\n"
            "E 规律破坏「破坏行排列规律」「不符合规律」：找出唯一破坏规律的元素，"
            "返回 {\"type\":\"click\",\"x\":x,\"y\":y}\n"
            "F 单点目标：返回 {\"type\":\"click\",\"x\":x,\"y\":y}\n"
            "G 示例图多选「识别示例图片中所有可见的内容」：右上角是示例小图，"
            "3×3 网格里只选包含示例图中出现过的物体的格子（示例图有汽车/猫/小鸭，"
            "就只选含这些物体的格子），绝对不要全选；返回所有匹配格子的中心 "
            "{\"type\":\"clicks\",\"points\":[[x,y],...]}\n"
            f"所有坐标是相对这张 {iw}x{ih} 截图的像素值。只返回 JSON，不要解释。"
        )
        action = _vision_action(img, prompt, cfg)
        if action is None:
            log.warning("hCaptcha 未识别到操作（%d/%d），换题重试", attempt, max_attempts)
        elif action["type"] == "drag":
            # 优先用「形状对比图匹配」精确定位终点（实测比整图数六边形可靠得多）
            drag_pts = None
            try:
                drag_pts = _solve_drag_shape(crop, cfg, off_x, off_y, outdir, attempt)
            except Exception as exc:  # noqa: BLE001
                log.warning("形状匹配法失败，回退视觉直接定位：%s", exc)
            if drag_pts is None:
                drag_pts = (
                    action["x1"] + off_x, action["y1"] + off_y,
                    action["x2"] + off_x, action["y2"] + off_y,
                )
            x1, y1, x2, y2 = drag_pts
            log.info("hCaptcha 拖拽 (%.0f,%.0f)->(%.0f,%.0f)", x1, y1, x2, y2)
            _human_drag(page, x1, y1, x2, y2)
        elif action["type"] == "clicks":
            abs_pts = [(px + off_x, py + off_y) for px, py in action["points"]]
            log.info("hCaptcha 多点 %s", abs_pts)
            for px, py in abs_pts:
                page.mouse.click(px, py)
                page.wait_for_timeout(random.randint(150, 350))
            # 选完图片后 hCaptcha 的按钮会从「跳过」变成「下一个」，再点「验证」。
            # 之前只找「验证/确认/提交」，没点「下一个」，选对了也过不了。
            for _ in range(2):
                submit = _first(
                    page,
                    ["text=下一个", "text=下一步", "text=验证", "text=检查", "text=确认", "text=提交"],
                    timeout=1500,
                )
                if submit is None:
                    break
                try:
                    submit.click()
                except Exception:  # noqa: BLE001
                    pass
                page.wait_for_timeout(1500)
                if find_hcaptcha_frame(page) is None:
                    break
        else:  # click
            cx, cy = action["x"] + off_x, action["y"] + off_y
            log.info("hCaptcha 点击 (%.0f,%.0f)", cx, cy)
            page.mouse.click(cx, cy)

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
